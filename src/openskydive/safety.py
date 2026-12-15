"""Defense-in-depth Safety Gate, Hold-State Tracker, Quiet Periods, and DisplayFrameFence.

Enforces in deterministic host code (never delegated to LLM prompts):
  1. Forbidden Target Blocklist (password managers, credential prompts, UAC/sudo).
  2. Execution Mode boundaries (`dry-run`, `guide`, `background`, `drive`).
  3. Skydive Hold-State Invariants (`release` required before `text`, `hotkey`, `confirm`).
  4. Transactional Safety Gate (locks safety level mid-transaction; Luhn & destructive
     command checks; sensitive window confirmation triggers).
  5. Human Priority: Double-Escape emergency kill switch + three independent quiet periods
     (`pointer_quiet_ms`, `click_quiet_ms`, `keyboard_quiet_ms`).
  6. DisplayFrameFence + Identity Sandwich (`display_generation` & `WindowIdentity` checks).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from openskydive.dsl import (
    AxClickCommand,
    AxFocusCommand,
    AxSetValueCommand,
    ClickCommand,
    ConfirmCommand,
    DSLCommand,
    HotkeyCommand,
    MouseHoldCommand,
    MouseReleaseCommand,
    MoveCommand,
    ReleaseCommand,
    TextCommand,
)
from openskydive.types import (
    DisplayIdentity,
    ExecutionMode,
    FrameObservation,
    InterruptionScope,
    MouseButton,
    SafetyOutcome,
    WindowIdentity,
)

# Exact macOS bundle IDs extracted from OpenAI Skydive binary + Windows/Linux equivalents
DEFAULT_FORBIDDEN_TARGETS: frozenset[str] = frozenset(
    {
        # macOS bundle IDs (observed in Skydive.app __TEXT,__cstring)
        "com.apple.keychainaccess",
        "com.apple.localauthenticationremoteservice",
        "com.bitwarden.desktop",
        "com.dashlane.dashlanephonefinal",
        "com.nordsec.nordpass",
        "me.proton.pass.catalyst",
        "me.proton.pass.electron",
        "com.1password.1password",
        "com.agilebits.onepassword7",
        # Windows / Linux process & binary names (lowercased)
        "1password.exe",
        "1password",
        "bitwarden.exe",
        "bitwarden",
        "keepassxc.exe",
        "keepassxc",
        "keepass.exe",
        "dashlane.exe",
        "nordpass.exe",
        "protonpass.exe",
        "credentialuibroker.exe",
        "consent.exe",
        "lsass.exe",
        "seahorse",
        "kwalletmanager5",
        "polkit-gnome-authentication-agent-1",
    }
)

DESTRUCTIVE_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\b", re.I), "destructive shell deletion (rm -rf)"),
    (re.compile(r"\b(?:del|erase)\s+/[a-z]*[fsq]", re.I), "destructive Windows file deletion"),
    (re.compile(r"\bRemove-Item\b.*-Recurse", re.I), "recursive PowerShell deletion"),
    (re.compile(r"\bformat\s+[a-zA-Z]:", re.I), "disk format command"),
    (re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.I), "filesystem format command"),
    (re.compile(r"\bdd\s+if=.*\bof=/dev/", re.I), "raw block device write"),
    (re.compile(r"\bDROP\s+(?:TABLE|DATABASE|SCHEMA)\b", re.I), "destructive SQL DROP statement"),
    (re.compile(r"\bsudo\s+", re.I), "privilege escalation (sudo)"),
    (re.compile(r"\bcurl\b.*\|\s*(?:ba)?sh\b", re.I), "remote shell script execution"),
)

SENSITIVE_WINDOW_KEYWORDS: tuple[str, ...] = (
    "checkout",
    "payment",
    "billing",
    "wire transfer",
    "confirm purchase",
    "place order",
    "delete permanently",
    "empty trash",
    "recycle bin",
)

CONFIRM_REQUIRED_HOTKEYS: frozenset[tuple[tuple[str, ...], str]] = frozenset(
    {
        (("meta",), "backspace"),
        (("shift",), "delete"),
        (("alt",), "f4"),
        (("meta",), "q"),
        (("ctrl", "shift"), "delete"),
    }
)


class SafetyError(RuntimeError):
    """Raised on invariant violations such as mutating policy inside an active transaction."""


@dataclass(frozen=True, slots=True)
class SafetyVerdict:
    """Result of evaluating one DSLCommand through the SafetyGate."""

    outcome: SafetyOutcome
    risk_score: float
    reason: str


def _contains_luhn_card_number(text: str) -> bool:
    """Detect 13..19 digit sequences passing the Luhn checksum (payment cards)."""
    for match in re.finditer(r"(?:\d[ -]?){13,19}", text):
        digits = [int(c) for c in match.group(0) if c.isdigit()]
        if not (13 <= len(digits) <= 19):
            continue
        if len(set(digits)) == 1:
            continue
        total = 0
        parity = len(digits) % 2
        for idx, d in enumerate(digits):
            if idx % 2 == parity:
                d *= 2
                if d > 9:
                    d -= 9
            total += d
        if total % 10 == 0:
            return True
    return False


class HoldStateTracker:
    """Tracks held mouse buttons & modifier/keys and enforces Skydive release rules."""

    def __init__(self) -> None:
        self._held_buttons: set[MouseButton] = set()
        self._held_keys: set[str] = set()

    @property
    def held_buttons(self) -> frozenset[MouseButton]:
        return frozenset(self._held_buttons)

    @property
    def held_keys(self) -> frozenset[str]:
        return frozenset(self._held_keys)

    @property
    def has_any_holds(self) -> bool:
        return bool(self._held_buttons or self._held_keys)

    def check_precondition(self, cmd: DSLCommand) -> str | None:
        """Return an error string if held state forbids executing `cmd`, else None."""
        if isinstance(cmd, MouseHoldCommand) and cmd.button in self._held_buttons:
            return f"{cmd.button.value} is already held. Use release before pressing it again."
        if isinstance(cmd, ClickCommand) and cmd.button in self._held_buttons:
            return f"{cmd.button.value} is already held. Use release before tapping it."
        if isinstance(cmd, TextCommand) and self._held_keys:
            return "Use release before text when any keys or modifiers are held."
        if isinstance(cmd, HotkeyCommand) and self.has_any_holds:
            return "Use release before a hotkey when keys or mouse buttons are held."
        if isinstance(cmd, ConfirmCommand) and self.has_any_holds:
            return "Use release before confirm."
        return None

    def apply(self, cmd: DSLCommand) -> list[str]:
        """Update tracked hold state after `cmd` executes. Returns released descriptors."""
        if isinstance(cmd, MouseHoldCommand):
            self._held_buttons.add(cmd.button)
            return []
        if isinstance(cmd, MouseReleaseCommand):
            if cmd.button in self._held_buttons:
                self._held_buttons.remove(cmd.button)
                return [f"mouse:{cmd.button.value}"]
            return []
        if isinstance(cmd, ReleaseCommand):
            return self.release_all()
        return []

    def hold_key(self, key: str) -> None:
        self._held_keys.add(key.lower())

    def release_all(self) -> list[str]:
        """Clear all held buttons and keys, returning their canonical names for NACKs."""
        released = [f"mouse:{b.value}" for b in sorted(self._held_buttons, key=lambda x: x.value)]
        released.extend(f"key:{k}" for k in sorted(self._held_keys))
        self._held_buttons.clear()
        self._held_keys.clear()
        return released


@dataclass(slots=True)
class SafetyPolicy:
    """Configurable host-enforced safety parameters."""

    mode: ExecutionMode = ExecutionMode.DRY_RUN
    allow_forbidden_targets: bool = False
    require_confirmations: bool = True
    forbidden_targets: frozenset[str] = DEFAULT_FORBIDDEN_TARGETS
    pointer_quiet_period_ms: float = 600.0
    click_quiet_period_ms: float = 900.0
    keyboard_quiet_period_ms: float = 900.0
    escape_double_tap_window_sec: float = 1.0


class SafetyGate:
    """Transactional host-enforced safety evaluator."""

    def __init__(self, policy: SafetyPolicy | None = None) -> None:
        self._policy = policy or SafetyPolicy()
        self._in_transaction = False

    @property
    def policy(self) -> SafetyPolicy:
        return self._policy

    @property
    def mode(self) -> ExecutionMode:
        return self._policy.mode

    @property
    def in_transaction(self) -> bool:
        return self._in_transaction

    def set_mode(self, new_mode: ExecutionMode) -> None:
        if self._in_transaction:
            raise SafetyError("Safety level may not be changed inside a transaction")
        self._policy.mode = new_mode

    def begin_transaction(self) -> None:
        if self._in_transaction:
            raise SafetyError("Nested safety transaction is not allowed")
        self._in_transaction = True

    def end_transaction(self) -> None:
        self._in_transaction = False

    def is_forbidden_window(self, window: WindowIdentity | None) -> tuple[bool, str]:
        if window is None:
            return False, ""
        if window.is_elevated_or_secure and not self._policy.allow_forbidden_targets:
            return True, f"Target window {window.process_name!r} is elevated or in Secure Input mode"
        if not self._policy.allow_forbidden_targets:
            candidates = (
                window.bundle_or_exe.lower().strip(),
                window.process_name.lower().strip(),
            )
            for cand in candidates:
                base = cand.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
                if cand in self._policy.forbidden_targets or base in self._policy.forbidden_targets:
                    return True, f"Target application {base!r} is on the forbidden credential blocklist"
        return False, ""

    def evaluate(
        self,
        cmd: DSLCommand,
        *,
        window: WindowIdentity | None = None,
        hold_tracker: HoldStateTracker | None = None,
    ) -> SafetyVerdict:
        """Evaluate `cmd` against mode rules, forbidden targets, holds, and risk heuristics."""
        mode = self._policy.mode

        # 1. Non-mutating / overlay commands
        if cmd.is_overlay_only or not cmd.is_mutating:
            if hold_tracker is not None:
                hold_err = hold_tracker.check_precondition(cmd)
                if hold_err:
                    return SafetyVerdict(SafetyOutcome.BLOCK, 0.7, hold_err)
            return SafetyVerdict(SafetyOutcome.ALLOW, 0.0, "non-mutating observation or overlay")

        # 2. Guide mode strictly forbids acting commands
        if mode == ExecutionMode.GUIDE:
            return SafetyVerdict(
                SafetyOutcome.BLOCK,
                1.0,
                f"Guide mode explains and annotates only; acting command {type(cmd).__name__} refused",
            )

        # 3. Background mode forbids physical pointer/keyboard hijacking
        if mode == ExecutionMode.BACKGROUND and not isinstance(
            cmd, (AxClickCommand, AxFocusCommand, AxSetValueCommand, ReleaseCommand)
        ):
            return SafetyVerdict(
                SafetyOutcome.BLOCK,
                0.9,
                f"Background mode keeps your pointer parked; physical command {type(cmd).__name__} refused (use ax_* commands)",
            )

        # 4. Forbidden target check (password managers, UAC, secure input)
        forbidden, reason = self.is_forbidden_window(window)
        if forbidden:
            return SafetyVerdict(SafetyOutcome.BLOCK, 1.0, reason)

        # 5. Hold-state preconditions
        if hold_tracker is not None:
            hold_err = hold_tracker.check_precondition(cmd)
            if hold_err:
                return SafetyVerdict(SafetyOutcome.BLOCK, 0.8, hold_err)

        # 6. High-risk payload inspection (text / ax_set_value / hotkeys)
        typed_payload: str | None = None
        if isinstance(cmd, TextCommand):
            typed_payload = cmd.text
        elif isinstance(cmd, AxSetValueCommand):
            typed_payload = cmd.value

        if typed_payload is not None:
            for regex, label in DESTRUCTIVE_TEXT_PATTERNS:
                if regex.search(typed_payload):
                    if self._policy.require_confirmations:
                        return SafetyVerdict(
                            SafetyOutcome.CONFIRM,
                            0.9,
                            f"Confirmation required for {label}",
                        )
            if _contains_luhn_card_number(typed_payload):
                return SafetyVerdict(
                    SafetyOutcome.CONFIRM if self._policy.require_confirmations else SafetyOutcome.BLOCK,
                    0.95,
                    "Payment card number pattern detected in text input",
                )

        if isinstance(cmd, HotkeyCommand):
            norm_mods = tuple(sorted(cmd.modifiers))
            for req_mods, req_key in CONFIRM_REQUIRED_HOTKEYS:
                if norm_mods == tuple(sorted(req_mods)) and cmd.key == req_key:
                    if self._policy.require_confirmations:
                        return SafetyVerdict(
                            SafetyOutcome.CONFIRM,
                            0.75,
                            f"Confirmation required for destructive shortcut {cmd.to_dsl()}",
                        )
            # Pressing Enter/Return inside a checkout/payment/delete window
            if cmd.key in ("enter", "return") and window and window.title:
                low_title = window.title.lower()
                for kw in SENSITIVE_WINDOW_KEYWORDS:
                    if kw in low_title and self._policy.require_confirmations:
                        return SafetyVerdict(
                            SafetyOutcome.CONFIRM,
                            0.8,
                            f"Confirmation required before submitting in sensitive window ({kw!r})",
                        )

        if isinstance(cmd, (ClickCommand, AxClickCommand)) and window and window.title:
            low_title = window.title.lower()
            for kw in SENSITIVE_WINDOW_KEYWORDS:
                if kw in low_title and self._policy.require_confirmations:
                    return SafetyVerdict(
                        SafetyOutcome.CONFIRM,
                        0.7,
                        f"Confirmation required before clicking in sensitive window ({kw!r})",
                    )

        return SafetyVerdict(SafetyOutcome.ALLOW, 0.1, "low-risk desktop action")


@dataclass(slots=True)
class HumanPriorityMonitor:
    """Tracks physical human input, Double-Escape kill switch, and three quiet periods."""

    pointer_quiet_sec: float = 0.600
    click_quiet_sec: float = 0.900
    keyboard_quiet_sec: float = 0.900
    escape_window_sec: float = 1.000

    _last_pointer_move_ts: float = -1e9
    _last_click_or_scroll_ts: float = -1e9
    _last_key_ts: float = -1e9
    _last_escape_ts: float = -1e9
    _emergency_stopped: bool = False
    _escape_interruption_count: int = 0
    _user_input_interruption_count: int = 0

    @classmethod
    def from_policy(cls, policy: SafetyPolicy) -> HumanPriorityMonitor:
        return cls(
            pointer_quiet_sec=policy.pointer_quiet_period_ms / 1000.0,
            click_quiet_sec=policy.click_quiet_period_ms / 1000.0,
            keyboard_quiet_sec=policy.keyboard_quiet_period_ms / 1000.0,
            escape_window_sec=policy.escape_double_tap_window_sec,
        )

    @property
    def emergency_stopped(self) -> bool:
        return self._emergency_stopped

    @property
    def escape_interruption_count(self) -> int:
        return self._escape_interruption_count

    @property
    def user_input_interruption_count(self) -> int:
        return self._user_input_interruption_count

    def reset_emergency_stop(self) -> None:
        self._emergency_stopped = False

    def record_physical_pointer_move(self, now_monotonic: float) -> None:
        self._last_pointer_move_ts = now_monotonic
        self._user_input_interruption_count += 1

    def record_physical_click_or_scroll(self, now_monotonic: float) -> None:
        self._last_click_or_scroll_ts = now_monotonic
        self._user_input_interruption_count += 1

    def record_physical_key(self, key_name: str, now_monotonic: float) -> bool:
        """Record a physical key press. Returns True if Double-Escape triggered emergency stop."""
        self._last_key_ts = now_monotonic
        if key_name.lower() in ("esc", "escape"):
            if (now_monotonic - self._last_escape_ts) <= self.escape_window_sec:
                self._emergency_stopped = True
                self._escape_interruption_count += 1
                self._last_escape_ts = -1e9
                return True
            self._last_escape_ts = now_monotonic
        self._user_input_interruption_count += 1
        return False

    def check_ready_to_act(
        self, cmd: DSLCommand, now_monotonic: float
    ) -> tuple[bool, InterruptionScope | None, float]:
        """Check if agent may dispatch `cmd` at `now_monotonic`.

        Returns `(allowed, interruption_scope_if_blocked, remaining_quiet_sec)`.
        """
        if self._emergency_stopped:
            return False, InterruptionScope.ESCAPE_DOUBLE_TAP, 0.0

        if not cmd.is_mutating:
            return True, None, 0.0

        rem_click = self.click_quiet_sec - (now_monotonic - self._last_click_or_scroll_ts)
        rem_key = self.keyboard_quiet_sec - (now_monotonic - self._last_key_ts)
        rem_ptr = self.pointer_quiet_sec - (now_monotonic - self._last_pointer_move_ts)

        # Matches Skydive's exact three-timer rules:
        # 1. Click/drag/scroll quiet period blocks ALL mutating commands
        # 2. Keyboard quiet period blocks keyboard commands, clicks, and drag starts
        # 3. Pointer quiet period blocks clicks, moves, and drag starts
        active_waits: list[float] = []
        if rem_click > 0:
            active_waits.append(rem_click)
        if rem_key > 0 and isinstance(
            cmd, (TextCommand, HotkeyCommand, ClickCommand, MouseHoldCommand)
        ):
            active_waits.append(rem_key)
        if rem_ptr > 0 and isinstance(cmd, (MoveCommand, ClickCommand, MouseHoldCommand)):
            active_waits.append(rem_ptr)

        if active_waits:
            return False, InterruptionScope.PHYSICAL_USER_INPUT, max(active_waits)
        return True, None, 0.0


@dataclass(slots=True)
class DisplayFrameFence:
    """Synchronizes model actions against frame sequence, display generation, and window identity."""

    latest_frame_seq: int = 0
    display_generation: int = 1
    active_display: DisplayIdentity | None = None
    picture_width: int = 0
    picture_height: int = 0
    pinned_window: WindowIdentity | None = None
    _known_displays: dict[int, DisplayIdentity] = field(default_factory=dict)

    def observe_frame(
        self,
        obs: FrameObservation,
        all_displays: tuple[DisplayIdentity, ...] = (),
    ) -> bool:
        """Ingest a new frame observation. Returns True if display generation bumped."""
        gen_bumped = False
        if self.active_display is not None and not self.active_display.matches_geometry(
            obs.active_display
        ):
            self.display_generation += 1
            gen_bumped = True
        elif obs.display_generation > self.display_generation:
            self.display_generation = obs.display_generation
            gen_bumped = True

        self.latest_frame_seq = max(self.latest_frame_seq, obs.frame_seq)
        self.active_display = obs.active_display
        self.picture_width = obs.picture_width
        self.picture_height = obs.picture_height
        if all_displays:
            self._known_displays = {d.display_id: d for d in all_displays}
        else:
            self._known_displays[obs.active_display.display_id] = obs.active_display
        return gen_bumped

    def validate_command_against_fence(
        self,
        cmd: DSLCommand,
        *,
        expected_display_gen: int | None = None,
        live_foreground_window: WindowIdentity | None = None,
    ) -> tuple[bool, str]:
        """Verify display generation, picture coordinate bounds, and window identity."""
        if expected_display_gen is not None and expected_display_gen != self.display_generation:
            return (
                False,
                "The pointer or active display changed. Wait for a fresh picture.",
            )

        # Identity Sandwich check when a session is pinned to a specific window occupant
        if (
            self.pinned_window is not None
            and live_foreground_window is not None
            and cmd.is_mutating
            and not self.pinned_window.same_occupant(live_foreground_window)
        ):
            return (
                False,
                "Target window identity changed (stale window occupant); refusing action.",
            )

        if self.picture_width > 0 and self.picture_height > 0:
            if isinstance(cmd, MoveCommand) and not cmd.relative:
                if not (0 <= cmd.x < self.picture_width and 0 <= cmd.y < self.picture_height):
                    return (
                        False,
                        f"Absolute mouse coordinates ({cmd.x:g},{cmd.y:g}) must be within the picture ({self.picture_width}x{self.picture_height}).",
                    )
            if isinstance(cmd, ClickCommand) and cmd.x is not None and cmd.y is not None:
                if not (0 <= cmd.x < self.picture_width and 0 <= cmd.y < self.picture_height):
                    return (
                        False,
                        f"Click coordinates ({cmd.x:g},{cmd.y:g}) must be within the picture ({self.picture_width}x{self.picture_height}).",
                    )

        return True, ""
