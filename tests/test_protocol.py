"""Unit tests for openskydive.v1 wire protocol envelopes and binary media framing."""

from __future__ import annotations

import unittest

from openskydive.protocol import (
     MAX_CONTEXT_BYTES,
    MAX_ENVELOPE_BYTES,
    MAX_TEXT_INPUT_BYTES,
    MEDIA_HEADER_BYTES,
    BinaryMediaFrame,
    MediaKind,
    ProtocolError,
    WireEnvelope,
)


class TestWireProtocol(unittest.TestCase):
    def test_envelope_roundtrip(self) -> None:
        env = WireEnvelope.create(
            "session.created",
            {"session": "run_abc", "mode": "dry-run"},
            session_id="run_abc",
        )
        raw = env.to_json_bytes()
        decoded = WireEnvelope.from_json(raw)
        self.assertEqual(decoded.v, 1)
        self.assertEqual(decoded.type, "session.created")
        self.assertEqual(decoded.session_id, "run_abc")
        self.assertEqual(decoded.data["mode"], "dry-run")

    def test_rejects_unknown_event_type(self) -> None:
        with self.assertRaises(ProtocolError):
            WireEnvelope.create("unknown.event", {})

    def test_text_input_byte_limits(self) -> None:
        with self.assertRaises(ProtocolError):
            WireEnvelope.create("input.text.append", {"text": ""})
        ok_env = WireEnvelope.create("input.text.append", {"text": "a" * MAX_TEXT_INPUT_BYTES})
        self.assertEqual(len(ok_env.data["text"]), MAX_TEXT_INPUT_BYTES)
        with self.assertRaises(ProtocolError):
            WireEnvelope.create("input.text.append", {"text": "a" * (MAX_TEXT_INPUT_BYTES + 1)})

    def test_context_and_envelope_size_limits(self) -> None:
        with self.assertRaises(ProtocolError):
            WireEnvelope.create(
                "session.create",
                {"custom_instructions": "x" * (MAX_CONTEXT_BYTES + 1)},
            )
        oversized = WireEnvelope(
            v=1,
            type="ax.snapshot.result",
            id="ev_1",
            ts=1.0,
            data={"blob": "z" * MAX_ENVELOPE_BYTES},
        )
        with self.assertRaises(ProtocolError):
            oversized.to_json_bytes()

    def test_rejects_unexpected_top_level_fields(self) -> None:
        bad_json = '{"v":1,"type":"audio.clear","id":"1","ts":1.0,"data":{},"extra":123}'
        with self.assertRaises(ProtocolError):
            WireEnvelope.from_json(bad_json)

    def test_binary_media_frame_roundtrip(self) -> None:
        payload = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
        frame = BinaryMediaFrame(
            kind=MediaKind.VIDEO_H264_ANNEXB,
            capture_ntp_sec=1797340000.125,
            frame_seq=42,
            display_generation=3,
            payload=payload,
        )
        packed = frame.pack()
        self.assertEqual(len(packed), MEDIA_HEADER_BYTES + len(payload))
        unpacked = BinaryMediaFrame.unpack(packed)
        self.assertEqual(unpacked.kind, MediaKind.VIDEO_H264_ANNEXB)
        self.assertAlmostEqual(unpacked.capture_ntp_sec, 1797340000.125, places=6)
        self.assertEqual(unpacked.frame_seq, 42)
        self.assertEqual(unpacked.display_generation, 3)
        self.assertEqual(unpacked.payload, payload)

    def test_binary_media_frame_rejects_truncated_or_unknown_kind(self) -> None:
        with self.assertRaises(ProtocolError):
            BinaryMediaFrame.unpack(b"\x01\x02\x03")
        bad = b"\x99" + (b"\x00" * (MEDIA_HEADER_BYTES - 1))
        with self.assertRaises(ProtocolError):
            BinaryMediaFrame.unpack(bad)


if __name__ == "__main__":
    unittest.main()
