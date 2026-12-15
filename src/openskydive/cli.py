"""Command-line interface for OpenSkydive."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any

from openskydive import __version__
from openskydive.dsl import parse_dsl_program
from openskydive.mcp_server import OpenSkydiveMCPServer
from openskydive.platform import create_platform
from openskydive.providers import create_provider
from openskydive.runtime import SkydiveSessionRuntime
from openskydive.safety import HumanPriorityMonitor, SafetyPolicy
from openskydive.server import serve_websocket
from openskydive.store import SkydiveStore
from openskydive.types import ExecutionMode

KNOWN_ENV_KEYS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


def _visible_env_keys() -> list[str]:
    """Return names (never secret values!) of configured model API keys."""
    return [k for k in KNOWN_ENV_KEYS if os.environ.get(k)]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="openskydive",
        description="OpenSkydive — High-performance, local-first open-source alternative to OpenAI Skydive.",
    )
    parser.add_argument("--version", action="version", version=f"openskydive {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Inspect OS permissions, displays, capture speed, and keys.")
    p_doc.add_argument("--mock", action="store_true", help="Use virtual mock desktop.")
    p_doc.add_argument("--json", action="store_true", help="Emit machine-readable JSON report.")

    # run
    p_run = sub.add_parser("run", help="Execute a prompt or DSL script (defaults safely to dry-run).")
    p_run.add_argument("--text", type=str, default="", help="Natural-language task prompt.")
    p_run.add_argument("--dsl", type=str, default="", help="Explicit OpenSkydive DSL lines to run.")
    p_run.add_argument(
        "--mode",
        type=str,
        choices=[m.value for m in ExecutionMode],
        default=ExecutionMode.DRY_RUN.value,
        help="Execution mode (default: dry-run).",
    )
    p_run.add_argument(
        "--provider",
        type=str,
        default="demo:scripted",
        help="Model provider spec 'vendor:model' (default: demo:scripted).",
    )
    p_run.add_argument("--db", type=str, default=":memory:", help="SQLite store path.")
    p_run.add_argument("--auto-confirm", action="store_true", help="Auto-approve sensitive confirmations.")
    p_run.add_argument("--mock", action="store_true", help="Run against virtual mock desktop.")
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")

    # overlay-demo
    p_ov = sub.add_parser("overlay-demo", help="Draw a live click-through visual annotation demo.")
    p_ov.add_argument("--duration", type=float, default=2.5, help="Display duration in seconds.")
    p_ov.add_argument("--mock", action="store_true", help="Use mock platform.")

    # mcp
    p_mcp = sub.add_parser("mcp", help="Run OpenSkydive as an MCP JSON-RPC 2.0 server over stdio.")
    p_mcp.add_argument(
        "--mode",
        type=str,
        choices=[m.value for m in ExecutionMode],
        default=ExecutionMode.DRY_RUN.value,
    )
    p_mcp.add_argument("--provider", type=str, default="demo:scripted")
    p_mcp.add_argument("--db", type=str, default=":memory:")
    p_mcp.add_argument("--mock", action="store_true")

    # serve
    p_srv = sub.add_parser("serve", help="Run the openskydive.v1 WebSocket session server.")
    p_srv.add_argument("--host", type=str, default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8765)
    p_srv.add_argument(
        "--mode",
        type=str,
        choices=[m.value for m in ExecutionMode],
        default=ExecutionMode.DRY_RUN.value,
    )
    p_srv.add_argument("--provider", type=str, default="demo:scripted")
    p_srv.add_argument("--mock", action="store_true")

    return parser


def _cmd_doctor(args: argparse.Namespace) -> int:
    plat = create_platform(use_mock=args.mock, enable_live_overlay=False)
    try:
        t0 = time.perf_counter()
        diag = plat.doctor_diagnostics()
        probe_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        report: dict[str, Any] = {
            "version": __version__,
            "python": sys.version.split()[0],
            "probe_ms": probe_ms,
            "configured_api_keys": _visible_env_keys(),
            **diag,
        }
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"OpenSkydive v{__version__} Doctor ({report['platform']})")
            print(f"  Probe latency       : {probe_ms} ms")
            print(f"  Displays detected   : {len(report.get('displays', []))}")
            for d in report.get("displays", []):
                prim = " [primary]" if d.get("is_primary") else ""
                print(
                    f"    - #{d['display_id']} {d.get('name', '')}: {d['width']}x{d['height']} @ ({d['x']},{d['y']}) scale={d['scale']}{prim}"
                )
            print(f"  Screen capture      : {'OK' if report.get('screen_capture') else 'FAILED'}")
            print(
                f"  agent-desktop AX    : {'AVAILABLE' if report.get('agent_desktop_available') else 'not installed (optional: npm i -g agent-desktop)'}"
            )
            keys = ", ".join(report["configured_api_keys"]) or "none (demo:scripted & ollama ready)"
            print(f"  Visible API keys    : {keys}")
        return 0 if report.get("screen_capture") else 1
    finally:
        plat.close()


def _cmd_run(args: argparse.Namespace) -> int:
    if not args.text and not args.dsl:
        print("Error: supply either --text or --dsl", file=sys.stderr)
        return 2

    mode = ExecutionMode(args.mode)
    policy = SafetyPolicy(mode=mode)
    monitor = HumanPriorityMonitor.from_policy(policy)
    enable_hooks = (mode == ExecutionMode.DRIVE) and not args.mock
    plat = create_platform(
        use_mock=args.mock,
        human_monitor=monitor,
        enable_input_hooks=enable_hooks,
        enable_live_overlay=(mode != ExecutionMode.DRY_RUN) and not args.mock,
    )
    provider = create_provider(args.provider)
    store = SkydiveStore(args.db)

    def _confirm(reason: str, cmd: Any) -> bool:
        if args.auto_confirm:
            return True
        if not sys.stdin.isatty():
            return False
        ans = input(f"[OpenSkydive Safety] Confirm '{cmd.to_dsl()}' ({reason})? [y/N]: ").strip().lower()
        return ans in ("y", "yes")

    runtime = SkydiveSessionRuntime(
        platform=plat,
        provider=provider,
        policy=policy,
        store=store,
        confirm_callback=_confirm,
    )
    runtime.human_monitor = monitor

    try:
        if args.dsl:
            cmds = parse_dsl_program(args.dsl)
            turn = runtime.execute_dsl_lines(cmds)
        else:
            turn = runtime.execute_prompt(args.text)

        ok = turn.interrupted_scope is None and all(r.ok for r in turn.receipts)
        payload = {
            "ok": ok,
            "run_id": turn.run_id,
            "tier": turn.tier,
            "mode": mode.value,
            "provider": provider.spec,
            "commands": [c.to_dsl() for c in turn.commands],
            "receipts": [r.to_dict() for r in turn.receipts],
            "clocks": [c.to_dict() for c in turn.clocks],
            "interrupted_scope": turn.interrupted_scope.value if turn.interrupted_scope else None,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"[{mode.value.upper()}] {turn.tier} ({provider.spec}) -> run={turn.run_id}")
            for cmd, rec, clk in zip(turn.commands, turn.receipts, turn.clocks):
                status = "OK" if rec.ok else f"ERR({rec.error})"
                print(
                    f"  {rec.cmd_id}: {cmd.to_dsl():<48} [{rec.via}] {status} ({clk.total_ms:.2f} ms)"
                )
        return 0 if ok else 1
    finally:
        store.close()
        plat.close()


def _cmd_overlay_demo(args: argparse.Namespace) -> int:
    plat = create_platform(use_mock=args.mock, enable_live_overlay=True)
    try:
        disp = plat.list_displays()[0]
        cx, cy = disp.width // 2, disp.height // 2
        dsl_script = "\n".join(
            [
                f"circle {cx},{cy},56 stroke #3b82f6 width 4 id demo_ring",
                f"arrow {max(20, cx - 160)},{max(20, cy - 110)},{cx - 42},{cy - 38} stroke #3b82f6 width 4 id demo_arrow",
                f"label {max(20, cx - 200)},{max(20, cy - 140)} #22c55e size 18 emphasized id demo_lbl : OpenSkydive Live Overlay Ready",
            ]
        )
        for shape in parse_dsl_program(dsl_script):
            plat.draw_overlay(shape, display=disp)  # type: ignore[arg-type]
        time.sleep(max(0.05, args.duration))
        plat.clear_overlays()
        return 0
    finally:
        plat.close()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "doctor":
        return _cmd_doctor(args)
    if args.subcommand == "run":
        return _cmd_run(args)
    if args.subcommand == "overlay-demo":
        return _cmd_overlay_demo(args)
    if args.subcommand == "mcp":
        mode = ExecutionMode(args.mode)
        policy = SafetyPolicy(mode=mode)
        plat = create_platform(use_mock=args.mock, enable_live_overlay=not args.mock)
        store = SkydiveStore(args.db)
        runtime = SkydiveSessionRuntime(
            platform=plat,
            provider=create_provider(args.provider),
            policy=policy,
            store=store,
        )
        try:
            OpenSkydiveMCPServer(runtime).serve_stdio()
            return 0
        finally:
            store.close()
            plat.close()
    if args.subcommand == "serve":
        mode = ExecutionMode(args.mode)

        def _make_rt() -> SkydiveSessionRuntime:
            policy = SafetyPolicy(mode=mode)
            plat = create_platform(use_mock=args.mock, enable_live_overlay=not args.mock)
            return SkydiveSessionRuntime(
                platform=plat,
                provider=create_provider(args.provider),
                policy=policy,
            )

        asyncio.run(serve_websocket(_make_rt, host=args.host, port=args.port))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
