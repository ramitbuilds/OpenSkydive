"""OpenSkydive v1 wire protocol encoder, decoder, and binary media framing.

Implements the exact byte limits and event taxonomy reverse-engineered from
OpenAI Skydive's `SkydiveEvents/1` DataChannel protocol:
  - Max JSON control envelope: 65,536 UTF-8 bytes
  - Text input (`input.text.append`): 1..8,192 UTF-8 bytes
  - Application context / custom instructions: <= 32,768 UTF-8 bytes
  - Binary media header: 17-byte big-endian `>BdII`
"""

from __future__ import annotations

import json
import struct
import time
import uuid
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

PROTOCOL_VERSION = 1
MAX_ENVELOPE_BYTES = 65_536
MAX_TEXT_INPUT_BYTES = 8_192
MAX_CONTEXT_BYTES = 32_768

MEDIA_HEADER_STRUCT = struct.Struct(">BdII")
MEDIA_HEADER_BYTES = MEDIA_HEADER_STRUCT.size  # 17 bytes


class MediaKind(IntEnum):
    """Binary media frame payload types."""

    VIDEO_H264_ANNEXB = 1
    VIDEO_IMAGE = 2
    AUDIO_PCM48K_STEREO = 3
    AUDIO_OPUS = 4


VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "session.create",
        "session.created",
        "input.text.append",
        "audio.clear",
        "media.frame.meta",
        "computer.commands",
        "computer.command.results",
        "computer.input.nack",
        "computer.inspect.started",
        "computer.label.updated",
        "computer.safety.started",
        "computer.safety.finished",
        "confirm.request",
        "confirm.reply",
        "confirm.cancel",
        "annotations.clear",
        "canvas.list",
        "ax.snapshot.request",
        "ax.snapshot.result",
        "task.activate",
        "task.dismiss",
        "task.finish",
        "task.updated",
        "telemetry.report",
        "error",
    }
)


class ProtocolError(ValueError):
    """Raised when an incoming or outgoing wire frame violates openskydive.v1."""


@dataclass(frozen=True, slots=True)
class WireEnvelope:
    """Validated openskydive.v1 JSON control envelope."""

    type: str
    data: dict[str, Any]
    id: str
    ts: float
    session_id: str | None = None
    v: int = PROTOCOL_VERSION

    @classmethod
    def create(
        cls,
        event_type: str,
        data: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        event_id: str | None = None,
        ts: float | None = None,
    ) -> WireEnvelope:
        env = cls(
            v=PROTOCOL_VERSION,
            type=event_type,
            id=event_id or f"ev_{uuid.uuid4().hex[:16]}",
            session_id=session_id,
            ts=time.time() if ts is None else ts,
            data=data if data is not None else {},
        )
        env.validate()
        return env

    def validate(self) -> None:
        if self.v != PROTOCOL_VERSION:
            raise ProtocolError(f"Event does not match v{PROTOCOL_VERSION} protocol: got v={self.v}")
        if self.type not in VALID_EVENT_TYPES:
            raise ProtocolError(f"Unsupported OpenSkydive event type: {self.type!r}")
        if not self.id or len(self.id) > 128:
            raise ProtocolError("Envelope id must be 1..128 characters")
        if self.ts < 0:
            raise ProtocolError("Envelope timestamp must be non-negative")
        if not isinstance(self.data, dict):
            raise ProtocolError("Envelope data must be a JSON object")

        if self.type == "input.text.append":
            text = self.data.get("text")
            if not isinstance(text, str):
                raise ProtocolError("input.text.append requires string 'text'")
            utf8_len = len(text.encode("utf-8"))
            if utf8_len < 1 or utf8_len > MAX_TEXT_INPUT_BYTES:
                raise ProtocolError(
                    f"Input must contain 1 to {MAX_TEXT_INPUT_BYTES} UTF-8 bytes (got {utf8_len})"
                )

        if self.type == "session.create":
            ctx = self.data.get("custom_instructions", "")
            if isinstance(ctx, str) and len(ctx.encode("utf-8")) > MAX_CONTEXT_BYTES:
                raise ProtocolError(
                    f"Application context exceeds {MAX_CONTEXT_BYTES}-byte limit"
                )

    def to_json_bytes(self) -> bytes:
        self.validate()
        payload = {
            "v": self.v,
            "type": self.type,
            "id": self.id,
            "session_id": self.session_id,
            "ts": round(self.ts, 6),
            "data": self.data,
        }
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(raw) > MAX_ENVELOPE_BYTES:
            raise ProtocolError(
                f"Event exceeds {MAX_ENVELOPE_BYTES} bytes (got {len(raw)} bytes)"
            )
        return raw

    def to_json(self) -> str:
        return self.to_json_bytes().decode("utf-8")

    @classmethod
    def from_json(cls, raw: str | bytes) -> WireEnvelope:
        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(raw_bytes) > MAX_ENVELOPE_BYTES:
            raise ProtocolError(
                f"Event exceeds {MAX_ENVELOPE_BYTES} bytes (got {len(raw_bytes)} bytes)"
            )
        try:
            obj = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolError(f"Event contains invalid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ProtocolError("Top-level event must be a JSON object")

        allowed_keys = {"v", "type", "id", "session_id", "ts", "data"}
        extra = set(obj.keys()) - allowed_keys
        if extra:
            raise ProtocolError(f"Unexpected envelope keys: {sorted(extra)}")
        for req in ("v", "type", "id", "ts", "data"):
            if req not in obj:
                raise ProtocolError(f"Missing required envelope field: {req!r}")

        env = cls(
            v=obj["v"],
            type=obj["type"],
            id=obj["id"],
            session_id=obj.get("session_id"),
            ts=float(obj["ts"]),
            data=obj["data"],
        )
        env.validate()
        return env


@dataclass(frozen=True, slots=True)
class BinaryMediaFrame:
    """17-byte big-endian header + raw H.264/Image/Audio payload."""

    kind: MediaKind
    capture_ntp_sec: float
    frame_seq: int
    display_generation: int
    payload: bytes

    def pack(self) -> bytes:
        if not (0 <= self.frame_seq <= 0xFFFFFFFF):
            raise ProtocolError("frame_seq out of uint32 range")
        if not (0 <= self.display_generation <= 0xFFFFFFFF):
            raise ProtocolError("display_generation out of uint32 range")
        if self.capture_ntp_sec < 0:
            raise ProtocolError("capture_ntp_sec must be non-negative")
        header = MEDIA_HEADER_STRUCT.pack(
            int(self.kind),
            float(self.capture_ntp_sec),
            self.frame_seq,
            self.display_generation,
        )
        return header + self.payload

    @classmethod
    def unpack(cls, raw: bytes | memoryview) -> BinaryMediaFrame:
        view = memoryview(raw)
        if len(view) < MEDIA_HEADER_BYTES:
            raise ProtocolError(
                f"Binary media frame too short: need >= {MEDIA_HEADER_BYTES} bytes, got {len(view)}"
            )
        kind_raw, ntp_sec, seq, disp_gen = MEDIA_HEADER_STRUCT.unpack_from(view, 0)
        try:
            kind = MediaKind(kind_raw)
        except ValueError as exc:
            raise ProtocolError(f"Unknown binary media kind: {kind_raw}") from exc
        return cls(
            kind=kind,
            capture_ntp_sec=ntp_sec,
            frame_seq=seq,
            display_generation=disp_gen,
            payload=bytes(view[MEDIA_HEADER_BYTES:]),
        )
