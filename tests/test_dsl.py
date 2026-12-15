"""Unit tests for the streaming OpenSkydive Action, AX, and Vector/Ink DSL parser."""

from __future__ import annotations

import unittest

from openskydive.dsl import (
    ArcShape,
    AxClickCommand,
    AxSetValueCommand,
    CircleShape,
    ClearAnnotationsCommand,
    ClickCommand,
    ConfirmCommand,
    DSLParseError,
    HotkeyCommand,
    LabelShape,
    LineShape,
    MouseHoldCommand,
    MouseReleaseCommand,
    MoveCommand,
    PeekDisplayCommand,
    PlatterShape,
    PolylineShape,
    ReleaseCommand,
    ScrollCommand,
    StreamingCommandFeed,
    TextCommand,
    WaitCommand,
    parse_dsl_line,
    parse_dsl_program,
)
from openskydive.types import MouseButton


class TestDSLParser(unittest.TestCase):
    def test_move_absolute_and_relative(self) -> None:
        c1 = parse_dsl_line("move 640,360 1500")
        self.assertEqual(c1, MoveCommand(x=640.0, y=360.0, relative=False, speed_pts_per_sec=1500.0))
        self.assertEqual(c1.to_dsl(), "move 640,360 1500")

        c2 = parse_dsl_line("move +25,-10")
        self.assertEqual(c2, MoveCommand(x=25.0, y=-10.0, relative=True, speed_pts_per_sec=None))
        self.assertEqual(c2.to_dsl(), "move +25,-10")

        # Mixed relative and absolute must fail closed
        with self.assertRaises(DSLParseError):
            parse_dsl_line("move +25,100")

    def test_click_scroll_hold_and_release(self) -> None:
        self.assertEqual(
            parse_dsl_line("click 120,240 right 2"),
            ClickCommand(button=MouseButton.RIGHT, count=2, x=120.0, y=240.0),
        )
        self.assertEqual(parse_dsl_line("double_click"), ClickCommand(MouseButton.LEFT, 2))
        self.assertEqual(parse_dsl_line("mouse_button_hold middle"), MouseHoldCommand(MouseButton.MIDDLE))
        self.assertEqual(parse_dsl_line("mouse_button_release left"), MouseReleaseCommand(MouseButton.LEFT))
        self.assertEqual(parse_dsl_line("scroll -360,120"), ScrollCommand(dy=-360, dx=120))
        self.assertEqual(parse_dsl_line("release"), ReleaseCommand())

        with self.assertRaises(DSLParseError):
            parse_dsl_line("release now")
        with self.assertRaises(DSLParseError):
            parse_dsl_line("scroll 12.5")

    def test_text_preserves_exact_whitespace(self) -> None:
        cmd = parse_dsl_line("text   hello, OpenSkydive!  ")
        self.assertIsInstance(cmd, TextCommand)
        assert isinstance(cmd, TextCommand)
        self.assertEqual(cmd.text, "  hello, OpenSkydive!  ")

    def test_hotkey_normalization_and_timing(self) -> None:
        hk = parse_dsl_line("hotkey cmd+shift+P")
        self.assertEqual(hk, HotkeyCommand(modifiers=("meta", "shift"), key="p"))
        self.assertEqual(parse_dsl_line("wait 0.5"), WaitCommand(seconds=0.5, is_absolute_monotonic=False))
        self.assertEqual(
            parse_dsl_line("wait @9876.5"), WaitCommand(seconds=9876.5, is_absolute_monotonic=True)
        )
        self.assertEqual(parse_dsl_line("confirm cancel"), ConfirmCommand(cancel=True))
        self.assertEqual(parse_dsl_line("peek 2"), PeekDisplayCommand(display_id=2))

    def test_ax_ref_validation(self) -> None:
        self.assertEqual(parse_dsl_line("ax_click @s8f3k2p9:e8"), AxClickCommand(ref="@s8f3k2p9:e8"))
        self.assertEqual(
            parse_dsl_line("ax_set_value @s8f3k2p9:e2 : quarterly report"),
            AxSetValueCommand(ref="@s8f3k2p9:e2", value="quarterly report"),
        )
        # Bare ref without snapshot prefix must fail closed
        with self.assertRaises(DSLParseError):
            parse_dsl_line("ax_click @e8")

    def test_overlay_vector_primitives_and_invariants(self) -> None:
        c = parse_dsl_line("circle 500,300,42 fill #22c55e40 stroke #22c55e width 4 id ring1")
        self.assertEqual(
            c,
            CircleShape(
                cx=500, cy=300, radius=42, fill_color="#22c55e40", stroke_color="#22c55e", width=4, shape_id="ring1"
            ),
        )
        a = parse_dsl_line("arc 200,200,30,0,180 red width 2")
        self.assertIsInstance(a, ArcShape)

        arr = parse_dsl_line("arrow 10,20,100,120 #3b82f6 width 3 id ptr")
        self.assertIsInstance(arr, LineShape)
        assert isinstance(arr, LineShape)
        self.assertTrue(arr.arrow)

        poly = parse_dsl_line("polyline 10,10 50,25 90,10 cyan width 2")
        self.assertIsInstance(poly, PolylineShape)

        plat = parse_dsl_line("platter 100,100,300,220 tint #3b82f633 radius 12 id box1")
        self.assertIsInstance(plat, PlatterShape)

        lbl = parse_dsl_line("label 120,80 amber size 18 emphasized id l1 : Click Export Here")
        self.assertEqual(
            lbl,
            LabelShape(
                x=120, y=80, text="Click Export Here", color="amber", size=18, emphasized=True, shape_id="l1"
            ),
        )
        self.assertEqual(parse_dsl_line("clear"), ClearAnnotationsCommand())

        # Geometric failures
        with self.assertRaises(DSLParseError):
            parse_dsl_line("line 50,50,50,50 red")  # Zero-length line
        with self.assertRaises(DSLParseError):
            parse_dsl_line("platter 300,200,100,250")  # X2 < X1
        with self.assertRaises(DSLParseError):
            parse_dsl_line("polyline 10,10 10,10")  # Duplicate points only
        with self.assertRaises(DSLParseError):
            parse_dsl_line("circle 10,10,20 notacolor")

    def test_streaming_command_feed_emits_immediately_per_newline(self) -> None:
        feed = StreamingCommandFeed()
        self.assertEqual(feed.push_delta("```dsl\n# plan\nmov"), [])
        self.assertEqual(feed.push_delta("e 400,250"), [])
        # The millisecond \n arrives, MoveCommand emits even though line 2 is incomplete!
        batch1 = feed.push_delta("\nclick le")
        self.assertEqual(batch1, [MoveCommand(x=400.0, y=250.0)])
        batch2 = feed.push_delta("ft 1\nscroll -240")
        self.assertEqual(batch2, [ClickCommand(MouseButton.LEFT, 1)])
        tail = feed.finish()
        self.assertEqual(tail, [ScrollCommand(dy=-240)])

    def test_roundtrip_serialization(self) -> None:
        program = "\n".join(
            [
                "move 320,180 1200",
                "click left 1",
                "scroll -400,0",
                "hotkey ctrl+shift+t",
                "circle 320,180,24 stroke #3b82f6 width 3 id c1",
                "clear",
            ]
        )
        cmds = parse_dsl_program(program)
        re_parsed = parse_dsl_program("\n".join(c.to_dsl() for c in cmds))
        self.assertEqual(cmds, re_parsed)


if __name__ == "__main__":
    unittest.main()
