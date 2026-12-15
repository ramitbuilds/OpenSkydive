"""Central OpenSkydive Session Runtime.

Coordinates:
  - Tier-0 Instant Local Command Compiler (<1 ms, 0 tokens, no screenshot needed when direct)
  - Tier-1/2 Streaming Multimodal VLM Planner -> `StreamingCommandFeed` (executes each
    command line immediately upon arrival of its newline token)
  - Transactional `SafetyGate`, `HoldStateTracker`, `HumanPriorityMonitor`, & `DisplayFrameFence`
  - `openskydive.v1` `WireEnvelope` event emission + 6-clock latency telemetry + SQLite Store
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from openskydive.dsl import (
    AxClickCommand,
    AxFocusCommand,
    AxSetValueCommand,
    ClearAnnotationsCommand,
    ClickCommand,
    ConfirmCommand,
    DoneCommand,
    DSLCommand,
    FailCommand,
    HotkeyCommand,
    MouseHoldCommand,
    MouseReleaseCommand,
    MoveCommand,
    OpenCommand,
    PeekDisplayCommand,
    ReleaseCommand,
    ScrollCommand,
    StreamingCommandFeed,
    TextCommand,
    WaitCommand,
)
from openskydive.instant import InstantCommandCompiler
from openskydive.platform.base import DesktopPlatform
from openskydive.protocol import WireEnvelope
from openskydive.providers import ModelProvider
from openskydive.safety import (
    DisplayFrameFence,
    HoldStateTracker,
    HumanPriorityMonitor,
    SafetyGate,
    SafetyPolicy,
)
from openskydive.store import SkydiveStore
from openskydive.types import (
    ActionClockReport,
    CommandReceipt,
    ExecutionMode,
    FrameObservation,
    InterruptionScope,
    SafetyOutcome,
)

ConfirmationCallback = Callable[[str, DSLCommand], bool]
EventSink = Callable[[WireEnvelope], None]


@dataclass(slots=True)
class TurnResult:
    """Structured summary of one user request turn."""

    run_id: str
    task_id: int
    tier: str  # "tier0-instant" | "tier2-streaming-vlm" | "direct-dsl"
    commands: list[DSLCommand] = field(default_factory=list)
    receipts: list[CommandReceipt] = field(default_factory=list)
    clocks: list[ActionClockReport] = field(default_factory=list)
    interrupted_scope: InterruptionScope | None = None
    released_on_interrupt: list[str] = field(default_factory=list)
    done_summary: str | None = None
    failed_reason: str | None = None


@dataclass(slots=True)
class GoalResult:
    """Structured summary of a multi-turn closed-loop goal execution."""

    run_id: str
    goal: str
    completed: bool
    summary: str
    turns: list[TurnResult] = field(default_factory=list)
    interrupted_scope: InterruptionScope | None = None


class SkydiveSessionRuntime:
    """High-assurance execution loop uniting Perception, Brain, Safety, and OS Host."""

    def __init__(
        self,
        *,
        platform: DesktopPlatform,
        provider: ModelProvider,
        policy: SafetyPolicy | None = None,
        store: SkydiveStore | None = None,
        confirm_callback: ConfirmationCallback | None = None,
        event_sink: EventSink | None = None,
        custom_instructions: str = "",
    ) -> None:
        self.platform = platform
        self.provider = provider
        self.safety = SafetyGate(policy or SafetyPolicy())
        self.holds = HoldStateTracker()
        self.human_monitor = HumanPriorityMonitor.from_policy(self.safety.policy)
        self.fence = DisplayFrameFence()
        self.instant = InstantCommandCompiler()
        self.store = store or SkydiveStore(":memory:")
        self._confirm_callback = confirm_callback
        self._event_sink = event_sink
        self.custom_instructions = custom_instructions

        self.run_id = f"run_{uuid.uuid4().hex[:16]}"
        self._cmd_counter = 0
        self._peek_display_id: int | None = None
        # Per-run cancellation: each run owns an Event, so a stopped (zombie) worker can never be
        # "un-cancelled" by a newer run that starts while the old one is still unwinding.
        self._tls = threading.local()
        self._current_cancel = threading.Event()
        self.store.start_session(
            self.run_id,
            mode=self.safety.mode.value,
            provider=self.provider.spec,
        )
        self._emit(
            "session.created",
            {
                "session": self.run_id,
                "mode": self.safety.mode.value,
                "provider": self.provider.spec,
                "platform": self.platform.platform_name,
            },
        )

    def _emit(self, event_type: str, data: dict) -> None:
        if self._event_sink is not None:
            env = WireEnvelope.create(event_type, data, session_id=self.run_id)
            self._event_sink(env)

    def _next_cmd_id(self) -> str:
        self._cmd_counter += 1
        return f"cmd_{self._cmd_counter:04d}"

    def observe(self, *, max_width: int = 1280) -> FrameObservation:
        """Capture a fresh screen frame and update the DisplayFrameFence."""
        obs = self.platform.capture_frame(
            display_id=self._peek_display_id,
            max_width=max_width,
        )
        all_disps = self.platform.list_displays()
        self.fence.observe_frame(obs, all_displays=all_disps)
        self._emit(
            "media.frame.meta",
            {
                "seq": obs.frame_seq,
                "display_gen": self.fence.display_generation,
                "display_id": obs.active_display.display_id,
                "width": obs.picture_width,
                "height": obs.picture_height,
                "hash": obs.frame_hash,
            },
        )
        return obs

    def new_cancel_event(self) -> threading.Event:
        """Create the cancellation token for a new run; `request_cancel()` targets the latest one."""
        ev = threading.Event()
        self._current_cancel = ev
        return ev

    def bind_cancel(self, ev: threading.Event) -> None:
        """Bind a run's cancellation token to the calling (worker) thread."""
        self._tls.cancel = ev

    def request_cancel(self) -> None:
        """Signal the active run to stop before its next command; safe from any thread."""
        self._current_cancel.set()

    def is_cancelled(self) -> bool:
        ev = getattr(self._tls, "cancel", None)
        return ev is not None and ev.is_set()

    def _interruptible_sleep(self, seconds: float) -> None:
        ev = getattr(self._tls, "cancel", None)
        if ev is None:
            time.sleep(seconds)
        else:
            ev.wait(seconds)

    def emergency_stop(self, scope: InterruptionScope = InterruptionScope.ESCAPE_DOUBLE_TAP) -> list[str]:
        """Immediately halt execution, release all OS + tracked holds, and emit NACK."""
        released_host = self.platform.release_all_inputs()
        released_tracked = self.holds.release_all()
        merged = sorted(set(released_host) | set(released_tracked))
        self._emit(
            "computer.input.nack",
            {"scope": scope.value, "cmd_ids": [], "released": merged},
        )
        return merged

    def execute_prompt(
        self,
        user_prompt: str,
        *,
        max_width: int = 1280,
        recent_steps: tuple[str, ...] = (),
    ) -> TurnResult:
        """Run one spoken or typed instruction through Tier-0 fast path or Tier-2 streaming VLM."""
        # Validate wire input length invariant (1..8192 UTF-8 bytes)
        WireEnvelope.create(
            "input.text.append", {"text": user_prompt}, session_id=self.run_id
        )
        task_id = self.store.create_task(self.run_id, user_prompt[:120], state="active")
        self.store.append_history(self.run_id, role="user", text=user_prompt, task_id=task_id)

        # 1. Check Tier-0 deterministic local command compiler first (<1 ms, 0 tokens!)
        t0 = time.perf_counter()
        instant_cmds = self.instant.compile(user_prompt)
        if instant_cmds is not None and self.safety.mode != ExecutionMode.GUIDE:
            line_ready_ms = (time.perf_counter() - t0) * 1000.0
            needs_frame = any(
                isinstance(c, MoveCommand)
                or (isinstance(c, ClickCommand) and c.x is not None)
                for c in instant_cmds
            )
            if needs_frame:
                obs_t0 = time.perf_counter()
                obs = self.observe(max_width=320)
                observe_ms = (time.perf_counter() - obs_t0) * 1000.0
            else:
                disps = self.platform.list_displays()
                cx, cy = self.platform.get_cursor_position()
                obs = FrameObservation(
                    frame_seq=self.fence.latest_frame_seq,
                    display_generation=self.fence.display_generation,
                    capture_monotonic_sec=time.monotonic(),
                    capture_ntp_sec=time.time(),
                    active_display=disps[0],
                    image_bytes=b"",
                    media_type="image/none",
                    picture_width=disps[0].width,
                    picture_height=disps[0].height,
                    cursor_x=cx,
                    cursor_y=cy,
                    foreground_window=self.platform.get_foreground_window(),
                )
                observe_ms = 0.0
            res = TurnResult(run_id=self.run_id, task_id=task_id, tier="tier0-instant")
            self._execute_batch(
                instant_cmds,
                obs=obs,
                expected_display_gen=self.fence.display_generation,
                observe_ms=observe_ms,
                first_token_ms=0.0,
                line_ready_ms=line_ready_ms,
                turn_result=res,
            )
            final_state = "stopped" if res.interrupted_scope else "done"
            self.store.update_task_state(task_id, final_state)
            return res

        # 2. Tier-2 Streaming VLM Perception -> Incremental Line Execution
        self._emit("computer.inspect.started", {"task_id": task_id})
        obs_start = time.perf_counter()
        obs = self.observe(max_width=max_width)
        observe_ms = (time.perf_counter() - obs_start) * 1000.0

        ax_summary = ""
        if self.safety.mode == ExecutionMode.BACKGROUND:
            try:
                snap = self.platform.ax_snapshot()
                elems = snap.get("elements") or []
                ax_summary = "\n".join(
                    f"  {e.get('ref_id')}: role={e.get('role')} name={e.get('name')!r}"
                    for e in elems[:80]
                )
            except Exception:  # noqa: BLE001
                ax_summary = ""

        res = TurnResult(run_id=self.run_id, task_id=task_id, tier="tier2-streaming-vlm")
        feed = StreamingCommandFeed()
        expected_gen = self.fence.display_generation

        inf_start = time.perf_counter()
        first_token_ms: float | None = None
        raw_assistant_lines: list[str] = []

        stream_kwargs: dict = {
            "user_prompt": user_prompt,
            "observation": obs,
            "mode": self.safety.mode,
            "custom_instructions": self.custom_instructions,
            "ax_summary": ax_summary,
        }
        if recent_steps:
            stream_kwargs["recent_steps"] = recent_steps

        stream = self.provider.stream_plan(**stream_kwargs)
        try:
            for delta in stream:
                if self.is_cancelled():
                    res.interrupted_scope = InterruptionScope.LAUNCHER_STEERING
                    break
                now_perf = time.perf_counter()
                if first_token_ms is None:
                    first_token_ms = (now_perf - inf_start) * 1000.0

                ready_cmds = feed.push_delta(delta)
                if ready_cmds:
                    line_ms = (now_perf - inf_start) * 1000.0
                    for c in ready_cmds:
                        raw_assistant_lines.append(c.to_dsl())
                    cont = self._execute_batch(
                        ready_cmds,
                        obs=obs,
                        expected_display_gen=expected_gen,
                        observe_ms=observe_ms,
                        first_token_ms=first_token_ms,
                        line_ready_ms=line_ms,
                        turn_result=res,
                    )
                    observe_ms = 0.0  # Attribute observation cost to the first batch
                    if not cont:
                        break
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()  # Drops the HTTP stream immediately on stop/interrupt.

        if res.interrupted_scope is None and not self.is_cancelled():
            tail_cmds = feed.finish()
            if tail_cmds:
                line_ms = (time.perf_counter() - inf_start) * 1000.0
                for c in tail_cmds:
                    raw_assistant_lines.append(c.to_dsl())
                self._execute_batch(
                    tail_cmds,
                    obs=obs,
                    expected_display_gen=expected_gen,
                    observe_ms=observe_ms,
                    first_token_ms=first_token_ms or 0.0,
                    line_ready_ms=line_ms,
                    turn_result=res,
                )

        if raw_assistant_lines:
            self.store.append_history(
                self.run_id,
                role="assistant",
                text="\n".join(raw_assistant_lines),
                task_id=task_id,
                frame_seq=obs.frame_seq,
            )

        final_state = "stopped" if res.interrupted_scope else "done"
        self.store.update_task_state(
            task_id,
            final_state,
            reason=res.interrupted_scope.value if res.interrupted_scope else None,
        )
        return res

    def execute_goal(
        self,
        goal: str,
        *,
        max_steps: int = 10,
        max_width: int = 1280,
        step_delay_sec: float = 0.2,
    ) -> GoalResult:
        """Closed-loop multi-turn execution: observe -> stream DSL -> act -> re-observe until done."""
        turns: list[TurnResult] = []
        history: list[str] = []
        last_sig: tuple[str, ...] | None = None
        repeat_count = 0
        sig_counts: dict[tuple[str, ...], int] = {}

        for step_idx in range(1, max(1, max_steps) + 1):
            if self.is_cancelled():
                return GoalResult(
                    run_id=self.run_id,
                    goal=goal,
                    completed=False,
                    summary="Stopped by user",
                    turns=turns,
                    interrupted_scope=InterruptionScope.LAUNCHER_STEERING,
                )
            turn = self.execute_prompt(
                goal,
                max_width=max_width,
                recent_steps=tuple(history),
            )
            turns.append(turn)

            if turn.interrupted_scope is not None:
                return GoalResult(
                    run_id=self.run_id,
                    goal=goal,
                    completed=False,
                    summary=f"Interrupted at step {step_idx}: {turn.interrupted_scope.value}",
                    turns=turns,
                    interrupted_scope=turn.interrupted_scope,
                )

            if turn.failed_reason is not None:
                return GoalResult(
                    run_id=self.run_id,
                    goal=goal,
                    completed=False,
                    summary=turn.failed_reason or f"Failed at step {step_idx}",
                    turns=turns,
                )

            if turn.done_summary is not None or turn.tier == "tier0-instant":
                return GoalResult(
                    run_id=self.run_id,
                    goal=goal,
                    completed=True,
                    summary=turn.done_summary or "Completed",
                    turns=turns,
                )

            if not turn.commands or any(not r.ok for r in turn.receipts):
                failed_receipt = next((r for r in turn.receipts if not r.ok), None)
                err = (failed_receipt.error if failed_receipt and failed_receipt.error else "No commands emitted")
                if (
                    failed_receipt is not None
                    and failed_receipt.via == "fence-blocked"
                    and "within the picture" in err
                    and step_idx < max_steps
                ):
                    history.append(f"step {step_idx} error: {err} Retry using coordinates inside the image bounds.")
                    continue
                return GoalResult(
                    run_id=self.run_id,
                    goal=goal,
                    completed=False,
                    summary=f"Stopped at step {step_idx}: {err}",
                    turns=turns,
                )

            sig = tuple(c.to_dsl() for c in turn.commands)
            sig_counts[sig] = sig_counts.get(sig, 0) + 1
            if sig == last_sig or sig_counts[sig] >= 3:
                repeat_count += 1
                if repeat_count >= 2 or sig_counts[sig] >= 3:
                    return GoalResult(
                        run_id=self.run_id,
                        goal=goal,
                        completed=False,
                        summary=f"Anti-stall guard stopped repeated action sequence at step {step_idx}",
                        turns=turns,
                    )
            else:
                last_sig = sig
                repeat_count = 0

            for c, r in zip(turn.commands, turn.receipts):
                history.append(f"step {step_idx}: {c.to_dsl()} -> {'ok' if r.ok else r.error}")

            if step_idx < max_steps and step_delay_sec > 0:
                self._interruptible_sleep(step_delay_sec)

        return GoalResult(
            run_id=self.run_id,
            goal=goal,
            completed=False,
            summary=f"Reached max_steps={max_steps} without explicit done",
            turns=turns,
        )

    def execute_dsl_lines(self, commands: list[DSLCommand]) -> TurnResult:
        """Execute a pre-parsed batch of DSL commands directly (for MCP / scripting)."""
        task_id = self.store.create_task(self.run_id, "direct-dsl-batch", state="active")
        t0 = time.perf_counter()
        obs = self.observe()
        obs_ms = (time.perf_counter() - t0) * 1000.0
        res = TurnResult(run_id=self.run_id, task_id=task_id, tier="direct-dsl")
        self._execute_batch(
            commands,
            obs=obs,
            expected_display_gen=self.fence.display_generation,
            observe_ms=obs_ms,
            first_token_ms=0.0,
            line_ready_ms=0.0,
            turn_result=res,
        )
        self.store.update_task_state(
            task_id, "stopped" if res.interrupted_scope else "done"
        )
        return res

    def _execute_batch(
        self,
        commands: list[DSLCommand],
        *,
        obs: FrameObservation,
        expected_display_gen: int,
        observe_ms: float,
        first_token_ms: float | None,
        line_ready_ms: float,
        turn_result: TurnResult,
    ) -> bool:
        """Execute commands sequentially. Returns False if interrupted or aborted."""
        for idx, cmd in enumerate(commands):
            if self.is_cancelled():
                # Stop pressed: never dispatch another command from this run.
                turn_result.interrupted_scope = InterruptionScope.LAUNCHER_STEERING
                return False
            cmd_id = self._next_cmd_id()
            turn_result.commands.append(cmd)
            self._emit(
                "computer.commands",
                {"cmds": [{"cmd_id": cmd_id, "line": cmd.to_dsl()}], "frame_seq": obs.frame_seq},
            )

            # 1. Human priority & Double-Escape check
            now_mono = time.monotonic()
            allowed_now, scope, wait_rem = self.human_monitor.check_ready_to_act(cmd, now_mono)
            if not allowed_now and scope is not None:
                released = self.emergency_stop(scope)
                turn_result.interrupted_scope = scope
                turn_result.released_on_interrupt = released
                receipt = CommandReceipt(
                    cmd_id=cmd_id,
                    ok=False,
                    executed_at_sec=now_mono,
                    via="interrupted",
                    error=f"Interrupted by {scope.value} (quiet remaining {wait_rem:.2f}s)",
                )
                clock = ActionClockReport(
                    cmd_id=cmd_id,
                    observe_ms=round(observe_ms if idx == 0 else 0.0, 3),
                    first_token_ms=round(first_token_ms or 0.0, 3),
                    line_ready_ms=round(line_ready_ms, 3),
                    safety_ms=0.0,
                    dispatch_ms=0.0,
                )
                self._finalize_command(cmd, receipt, clock, turn_result)
                return False

            # 2. DisplayFrameFence & live foreground window Identity Sandwich
            live_fg = self.platform.get_foreground_window()
            fence_ok, fence_err = self.fence.validate_command_against_fence(
                cmd,
                expected_display_gen=expected_display_gen,
                live_foreground_window=live_fg,
            )
            if not fence_ok:
                if expected_display_gen != self.fence.display_generation:
                    released = self.emergency_stop(InterruptionScope.DISPLAY_GENERATION_CHANGED)
                    turn_result.interrupted_scope = InterruptionScope.DISPLAY_GENERATION_CHANGED
                    turn_result.released_on_interrupt = released
                receipt = CommandReceipt(
                    cmd_id=cmd_id,
                    ok=False,
                    executed_at_sec=time.monotonic(),
                    via="fence-blocked",
                    error=fence_err,
                )
                clock = ActionClockReport(
                    cmd_id=cmd_id,
                    observe_ms=round(observe_ms if idx == 0 else 0.0, 3),
                    first_token_ms=round(first_token_ms or 0.0, 3),
                    line_ready_ms=round(line_ready_ms, 3),
                    safety_ms=0.0,
                    dispatch_ms=0.0,
                )
                self._finalize_command(cmd, receipt, clock, turn_result)
                return False

            # 3. Transactional Safety Gate
            s_start = time.perf_counter()
            self._emit("computer.safety.started", {"cmd_id": cmd_id})
            self.safety.begin_transaction()
            try:
                verdict = self.safety.evaluate(
                    cmd, window=live_fg, hold_tracker=self.holds
                )
            finally:
                self.safety.end_transaction()
            safety_ms = (time.perf_counter() - s_start) * 1000.0
            self._emit(
                "computer.safety.finished",
                {
                    "cmd_id": cmd_id,
                    "outcome": verdict.outcome.value,
                    "risk": verdict.risk_score,
                    "reason": verdict.reason,
                },
            )

            if verdict.outcome == SafetyOutcome.BLOCK:
                receipt = CommandReceipt(
                    cmd_id=cmd_id,
                    ok=False,
                    executed_at_sec=time.monotonic(),
                    via="safety-blocked",
                    error=verdict.reason,
                )
                clock = ActionClockReport(
                    cmd_id=cmd_id,
                    observe_ms=round(observe_ms if idx == 0 else 0.0, 3),
                    first_token_ms=round(first_token_ms or 0.0, 3),
                    line_ready_ms=round(line_ready_ms, 3),
                    safety_ms=round(safety_ms, 3),
                    dispatch_ms=0.0,
                )
                self._finalize_command(cmd, receipt, clock, turn_result)
                turn_result.interrupted_scope = InterruptionScope.SAFETY_BLOCKED
                return False

            if verdict.outcome == SafetyOutcome.CONFIRM:
                self._emit(
                    "confirm.request",
                    {"cmd_id": cmd_id, "summary": verdict.reason, "line": cmd.to_dsl()},
                )
                approved = (
                    self._confirm_callback(verdict.reason, cmd)
                    if self._confirm_callback is not None
                    else False  # Fail closed by default when no human UI approves!
                )
                if not approved:
                    receipt = CommandReceipt(
                        cmd_id=cmd_id,
                        ok=False,
                        executed_at_sec=time.monotonic(),
                        via="confirm-denied",
                        error=f"User confirmation denied or unavailable: {verdict.reason}",
                    )
                    clock = ActionClockReport(
                        cmd_id=cmd_id,
                        observe_ms=round(observe_ms if idx == 0 else 0.0, 3),
                        first_token_ms=round(first_token_ms or 0.0, 3),
                        line_ready_ms=round(line_ready_ms, 3),
                        safety_ms=round(safety_ms, 3),
                        dispatch_ms=0.0,
                    )
                    self._finalize_command(cmd, receipt, clock, turn_result)
                    turn_result.interrupted_scope = InterruptionScope.SAFETY_BLOCKED
                    return False

            # 4. Dispatch to Platform (or simulate in dry-run)
            if self.is_cancelled():
                turn_result.interrupted_scope = InterruptionScope.LAUNCHER_STEERING
                return False
            d_start = time.perf_counter()
            receipt = self._dispatch_single(cmd_id, cmd, obs)
            dispatch_ms = (time.perf_counter() - d_start) * 1000.0
            if receipt.ok:
                self.holds.apply(cmd)

            clock = ActionClockReport(
                cmd_id=cmd_id,
                observe_ms=round(observe_ms if idx == 0 else 0.0, 3),
                first_token_ms=round(first_token_ms or 0.0, 3),
                line_ready_ms=round(line_ready_ms, 3),
                safety_ms=round(safety_ms, 3),
                dispatch_ms=round(dispatch_ms, 3),
            )
            self._finalize_command(cmd, receipt, clock, turn_result)
            if isinstance(cmd, DoneCommand):
                turn_result.done_summary = cmd.summary or "Done"
                return False
            if isinstance(cmd, FailCommand):
                turn_result.failed_reason = cmd.reason or "Failed"
                return False
            if not receipt.ok:
                return False

        return True

    def _finalize_command(
        self,
        cmd: DSLCommand,
        receipt: CommandReceipt,
        clock: ActionClockReport,
        turn_result: TurnResult,
    ) -> None:
        turn_result.receipts.append(receipt)
        turn_result.clocks.append(clock)
        self.store.record_action_telemetry(self.run_id, cmd.to_dsl(), receipt, clock)
        self._emit("computer.command.results", {"results": [receipt.to_dict()]})
        self._emit("telemetry.report", clock.to_dict())

    def _dispatch_single(
        self, cmd_id: str, cmd: DSLCommand, obs: FrameObservation
    ) -> CommandReceipt:
        mode = self.safety.mode

        # Dry-run simulates mutating commands while recording exact planned desktop coordinates
        if mode == ExecutionMode.DRY_RUN and cmd.is_mutating:
            planned: dict = {"dsl": cmd.to_dsl()}
            if isinstance(cmd, MoveCommand) and not cmd.relative:
                dx, dy = obs.picture_to_desktop(cmd.x, cmd.y)
                planned["desktop_target"] = [dx, dy]
                self.platform.set_agent_cursor(dx, dy, state="Dry-Run", label="Move target")
            elif isinstance(cmd, ClickCommand) and cmd.x is not None and cmd.y is not None:
                dx, dy = obs.picture_to_desktop(cmd.x, cmd.y)
                planned["desktop_target"] = [dx, dy]
                self.platform.set_agent_cursor(dx, dy, state="Dry-Run", label="Click target")
            return CommandReceipt(
                cmd_id=cmd_id,
                ok=True,
                executed_at_sec=time.monotonic(),
                via="dry-run",
                details=planned,
            )

        try:
            if cmd.is_overlay_only:
                if isinstance(cmd, ClearAnnotationsCommand):
                    self.platform.clear_overlays()
                    self._emit("annotations.clear", {})
                else:
                    self.platform.draw_overlay(cmd, display=obs.active_display)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="overlay",
                    details={"dsl": cmd.to_dsl()},
                )

            if isinstance(cmd, OpenCommand):
                opened_via = self._execute_open_target(cmd.target)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="open",
                    details={"dsl": cmd.to_dsl(), "launched": opened_via},
                )

            if isinstance(cmd, PeekDisplayCommand):
                known_ids = {d.display_id for d in self.platform.list_displays()}
                if cmd.display_id not in known_ids:
                    return CommandReceipt(
                        cmd_id=cmd_id,
                        ok=False,
                        executed_at_sec=time.monotonic(),
                        via="peek",
                        error=f"Unknown display_id={cmd.display_id}",
                    )
                self._peek_display_id = cmd.display_id
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="peek",
                    details={"peek_display_id": cmd.display_id},
                )

            if isinstance(cmd, WaitCommand):
                if cmd.is_absolute_monotonic:
                    rem = cmd.seconds - time.monotonic()
                    if rem > 0:
                        time.sleep(min(rem, 60.0))
                else:
                    if cmd.seconds > 0:
                        self._interruptible_sleep(cmd.seconds)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="wait",
                )

            if isinstance(cmd, ConfirmCommand):
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="confirm",
                    details={"cancel": cmd.cancel},
                )

            if isinstance(cmd, DoneCommand):
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="goal-done",
                    details={"summary": cmd.summary},
                )

            if isinstance(cmd, FailCommand):
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=False,
                    executed_at_sec=time.monotonic(),
                    via="goal-fail",
                    error=cmd.reason or "Goal failed",
                )

            if isinstance(cmd, MoveCommand):
                if cmd.relative:
                    cx, cy = self.platform.get_cursor_position()
                    scale_x = obs.active_display.width / max(1, obs.picture_width)
                    scale_y = obs.active_display.height / max(1, obs.picture_height)
                    dx = cx + round(cmd.x * scale_x)
                    dy = cy + round(cmd.y * scale_y)
                else:
                    dx, dy = obs.picture_to_desktop(cmd.x, cmd.y)
                if not obs.active_display.contains_point(dx, dy):
                    return CommandReceipt(
                        cmd_id=cmd_id,
                        ok=False,
                        executed_at_sec=time.monotonic(),
                        via="host-input",
                        error=f"Mouse move must end within active display ({dx},{dy})",
                    )
                self.platform.set_agent_cursor(dx, dy, state="Working")
                self.platform.move_pointer(dx, dy, speed_pts_per_sec=cmd.speed_pts_per_sec)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                    details={"desktop_target": [dx, dy]},
                )

            if isinstance(cmd, ClickCommand):
                details: dict = {"dsl": cmd.to_dsl()}
                if cmd.x is not None and cmd.y is not None:
                    dx, dy = obs.picture_to_desktop(cmd.x, cmd.y)
                    details["desktop_target"] = [dx, dy]
                    self.platform.set_agent_cursor(dx, dy, state="Clicking")
                    self.platform.move_pointer(dx, dy)
                self.platform.click_pointer(cmd.button, count=cmd.count)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                    details=details,
                )

            if isinstance(cmd, MouseHoldCommand):
                self.platform.mouse_button(cmd.button, down=True)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                )

            if isinstance(cmd, MouseReleaseCommand):
                self.platform.mouse_button(cmd.button, down=False)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                )

            if isinstance(cmd, ScrollCommand):
                self.platform.scroll_pointer(cmd.dy, cmd.dx)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                )

            if isinstance(cmd, TextCommand):
                self.platform.type_text(cmd.text)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                )

            if isinstance(cmd, HotkeyCommand):
                self.platform.press_hotkey(cmd.modifiers, cmd.key)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                )

            if isinstance(cmd, ReleaseCommand):
                released = self.platform.release_all_inputs()
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via=f"{self.platform.platform_name}-input",
                    details={"released": released},
                )

            if isinstance(cmd, AxClickCommand):
                res = self.platform.ax_act("click", cmd.ref)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="agent-desktop-ax",
                    details=res,
                )

            if isinstance(cmd, AxFocusCommand):
                res = self.platform.ax_act("focus", cmd.ref)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="agent-desktop-ax",
                    details=res,
                )

            if isinstance(cmd, AxSetValueCommand):
                res = self.platform.ax_act("set-value", cmd.ref, value=cmd.value)
                return CommandReceipt(
                    cmd_id=cmd_id,
                    ok=True,
                    executed_at_sec=time.monotonic(),
                    via="agent-desktop-ax",
                    details=res,
                )

        except Exception as exc:  # noqa: BLE001
            return CommandReceipt(
                cmd_id=cmd_id,
                ok=False,
                executed_at_sec=time.monotonic(),
                via="dispatch-error",
                error=str(exc),
            )

        return CommandReceipt(
            cmd_id=cmd_id,
            ok=False,
            executed_at_sec=time.monotonic(),
            via="unsupported",
            error=f"Unhandled command type: {type(cmd).__name__}",
        )

    def _execute_open_target(self, target: str) -> str:
        """Launch an application, known user folder, or http/https URL without cursor hijacking."""
        import os
        import subprocess
        import sys
        from pathlib import Path

        cleaned = target.strip()
        if getattr(self.platform, "platform_name", "") == "mock":
            return f"mock:{cleaned}"

        lower = cleaned.lower()
        win_apps: dict[str, str] = {
            "chrome": "chrome",
            "google chrome": "chrome",
            "edge": "msedge",
            "microsoft edge": "msedge",
            "calculator": "calc.exe",
            "calc": "calc.exe",
            "notepad": "notepad.exe",
            "settings": "ms-settings:",
            "explorer": "explorer.exe",
            "files": "explorer.exe",
            "terminal": "wt.exe",
            "cmd": "cmd.exe",
            "vscode": "code",
            "vs code": "code",
            "code": "code",
            "spotify": "spotify:",
        }
        folder_names = {"downloads", "desktop", "documents", "pictures", "videos"}

        if lower in folder_names:
            folder = str(Path.home() / lower.capitalize())
            if sys.platform == "win32":
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
            return folder

        if lower.startswith(("http://", "https://")):
            if sys.platform == "win32":
                os.startfile(cleaned)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", cleaned])
            else:
                subprocess.Popen(["xdg-open", cleaned])
            return cleaned

        if sys.platform == "win32":
            launch = win_apps.get(lower, cleaned)
            try:
                os.startfile(launch)  # type: ignore[attr-defined]
            except OSError:
                subprocess.Popen([launch], shell=False)
            return launch

        if sys.platform == "darwin":
            subprocess.Popen(["open", "-a", cleaned])
            return cleaned

        subprocess.Popen([cleaned])
        return cleaned
