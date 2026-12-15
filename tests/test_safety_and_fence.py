"""Unit tests for SafetyGate, HoldStateTracker, HumanPriorityMonitor, and DisplayFrameFence."""

from __future__ import annotations

import unittest

from openskydive.dsl import parse_dsl_line
from openskydive.safety import (
    DisplayFrameFence,
    HoldStateTracker,
    HumanPriorityMonitor,
    SafetyError,
    SafetyGate,
    SafetyPolicy,
)
from openskydive.types import (
    DisplayIdentity,
    ExecutionMode,
    FrameObservation,
    InterruptionScope,
    SafetyOutcome,
    WindowIdentity,
)


def _cmd(line: str):
    c = parse_dsl_line(line)
    assert c is not None
    return c


class TestSafetyAndFence(unittest.TestCase):
    def test_forbidden_password_manager_targets_blocked(self) -> None:
        gate = SafetyGate(SafetyPolicy(mode=ExecutionMode.DRIVE))
        bitwarden = WindowIdentity(
            handle=10,
            pid=99,
            process_start_ns=123,
            process_name="Bitwarden.exe",
            bundle_or_exe=r"C:\Program Files\Bitwarden\Bitwarden.exe",
            title="Vault",
        )
        verdict = gate.evaluate(_cmd("click left 1"), window=bitwarden)
        self.assertEqual(verdict.outcome, SafetyOutcome.BLOCK)
        self.assertIn("forbidden credential blocklist", verdict.reason)

        # Elevated / secure input window is also blocked
        uac = WindowIdentity(
            handle=11,
            pid=100,
            process_start_ns=124,
            process_name="unknown",
            bundle_or_exe="unknown",
            is_elevated_or_secure=True,
        )
        self.assertEqual(gate.evaluate(_cmd("text secret"), window=uac).outcome, SafetyOutcome.BLOCK)

    def test_guide_and_background_mode_boundaries(self) -> None:
        guide_gate = SafetyGate(SafetyPolicy(mode=ExecutionMode.GUIDE))
        self.assertEqual(
            guide_gate.evaluate(_cmd("circle 100,100,30 red")).outcome, SafetyOutcome.ALLOW
        )
        self.assertEqual(
            guide_gate.evaluate(_cmd("click 100,100")).outcome, SafetyOutcome.BLOCK
        )

        bg_gate = SafetyGate(SafetyPolicy(mode=ExecutionMode.BACKGROUND))
        self.assertEqual(
            bg_gate.evaluate(_cmd("ax_click @s1:e1")).outcome, SafetyOutcome.ALLOW
        )
        self.assertEqual(
            bg_gate.evaluate(_cmd("move 200,200")).outcome, SafetyOutcome.BLOCK
        )

    def test_hold_state_invariants(self) -> None:
        gate = SafetyGate(SafetyPolicy(mode=ExecutionMode.DRIVE))
        holds = HoldStateTracker()
        holds.apply(_cmd("mouse_button_hold left"))

        # Clicking an already-held button or pressing hotkey while held must fail
        self.assertEqual(
            gate.evaluate(_cmd("click left 1"), hold_tracker=holds).outcome,
            SafetyOutcome.BLOCK,
        )
        self.assertEqual(
            gate.evaluate(_cmd("hotkey ctrl+c"), hold_tracker=holds).outcome,
            SafetyOutcome.BLOCK,
        )
        self.assertEqual(
            gate.evaluate(_cmd("confirm"), hold_tracker=holds).outcome,
            SafetyOutcome.BLOCK,
        )

        released = holds.apply(_cmd("release"))
        self.assertEqual(released, ["mouse:left"])
        self.assertEqual(
            gate.evaluate(_cmd("hotkey ctrl+c"), hold_tracker=holds).outcome,
            SafetyOutcome.ALLOW,
        )

    def test_transaction_locks_mode_change(self) -> None:
        gate = SafetyGate(SafetyPolicy(mode=ExecutionMode.DRY_RUN))
        gate.begin_transaction()
        with self.assertRaises(SafetyError):
            gate.set_mode(ExecutionMode.DRIVE)
        gate.end_transaction()
        gate.set_mode(ExecutionMode.GUIDE)
        self.assertEqual(gate.mode, ExecutionMode.GUIDE)

    def test_destructive_commands_and_luhn_require_confirmation(self) -> None:
        gate = SafetyGate(SafetyPolicy(mode=ExecutionMode.DRIVE, require_confirmations=True))
        self.assertEqual(
            gate.evaluate(_cmd("text rm -rf /tmp/prod")).outcome, SafetyOutcome.CONFIRM
        )
        # Valid Luhn test number (4532 0151 1283 0366)
        self.assertEqual(
            gate.evaluate(_cmd("text 4532 0151 1283 0366")).outcome, SafetyOutcome.CONFIRM
        )
        checkout_win = WindowIdentity(
            handle=22,
            pid=500,
            process_start_ns=999,
            process_name="chrome.exe",
            bundle_or_exe="chrome.exe",
            title="Stripe Checkout - Confirm Purchase",
        )
        self.assertEqual(
            gate.evaluate(_cmd("click 400,500"), window=checkout_win).outcome,
            SafetyOutcome.CONFIRM,
        )

    def test_double_escape_and_three_quiet_periods(self) -> None:
        mon = HumanPriorityMonitor(
            pointer_quiet_sec=0.6,
            click_quiet_sec=0.9,
            keyboard_quiet_sec=0.9,
            escape_window_sec=1.0,
        )
        # Physical pointer move blocks move/click for 0.6s, but allows text!
        mon.record_physical_pointer_move(10.0)
        ok_move, scope, rem = mon.check_ready_to_act(_cmd("move 100,100"), 10.2)
        self.assertFalse(ok_move)
        self.assertEqual(scope, InterruptionScope.PHYSICAL_USER_INPUT)
        self.assertGreater(rem, 0.3)

        ok_text, _, _ = mon.check_ready_to_act(_cmd("text hello"), 10.2)
        self.assertTrue(ok_text)

        # Double-Escape within 1.0s triggers emergency stop
        self.assertFalse(mon.record_physical_key("escape", 20.0))
        self.assertTrue(mon.record_physical_key("escape", 20.4))
        self.assertTrue(mon.emergency_stopped)
        ok_after_esc, esc_scope, _ = mon.check_ready_to_act(_cmd("scroll -100"), 25.0)
        self.assertFalse(ok_after_esc)
        self.assertEqual(esc_scope, InterruptionScope.ESCAPE_DOUBLE_TAP)

    def test_display_frame_fence_and_window_identity_sandwich(self) -> None:
        disp1 = DisplayIdentity(1, 0, 0, 1920, 1080, 1.0, True)
        obs = FrameObservation(
            frame_seq=1,
            display_generation=1,
            capture_monotonic_sec=1.0,
            capture_ntp_sec=1.0,
            active_display=disp1,
            image_bytes=b"png",
            media_type="image/png",
            picture_width=1280,
            picture_height=720,
            cursor_x=100,
            cursor_y=100,
        )
        fence = DisplayFrameFence()
        fence.observe_frame(obs)

        # Out-of-bounds picture coordinate fails
        ok, err = fence.validate_command_against_fence(_cmd("move 1500,300"), expected_display_gen=1)
        self.assertFalse(ok)
        self.assertIn("within the picture", err)

        # Recycled HWND with different process_start_ns fails closed!
        orig_win = WindowIdentity(55, 1000, 111_111, "app.exe", "app.exe")
        recycled_win = WindowIdentity(55, 1000, 222_222, "evil.exe", "evil.exe")
        fence.pinned_window = orig_win
        ok_win, win_err = fence.validate_command_against_fence(
            _cmd("click 200,200"),
            expected_display_gen=1,
            live_foreground_window=recycled_win,
        )
        self.assertFalse(ok_win)
        self.assertIn("stale window occupant", win_err)


if __name__ == "__main__":
    unittest.main()
