"""Zero-SDK streaming multimodal VLM provider adapters.

Supports any `vendor:model` specification using pure standard-library HTTPS/SSE:
  - `demo:scripted`            -> Offline zero-key deterministic visual planner
  - `openai:<model>`           -> OpenAI `/v1/chat/completions` streaming SSE
  - `openrouter:<model>`       -> OpenRouter `/api/v1/chat/completions` streaming SSE
  - `ollama:<model>`           -> Local Ollama `http://127.0.0.1:11434/v1/chat/completions`
  - `lmstudio:<model>`         -> Local LM Studio `http://127.0.0.1:1234/v1/chat/completions`
  - `vllm:<model>`             -> Local vLLM `http://127.0.0.1:8000/v1/chat/completions`
  - `anthropic:<model>`        -> Anthropic `/v1/messages` streaming SSE
  - `gemini:<model>`           -> Google Gemini `:streamGenerateContent?alt=sse`
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any

from openskydive.types import ExecutionMode, FrameObservation


def build_skydive_system_prompt(
    obs: FrameObservation,
    mode: ExecutionMode,
    *,
    custom_instructions: str = "",
    ax_summary: str = "",
    recent_steps: tuple[str, ...] = (),
) -> str:
    """Build the system prompt instructing any VLM to stream OpenSkydive DSL lines."""
    pip_note = ""
    if obs.pip_thumbnails:
        thumbs = ", ".join(
            f"display {t.display_id} at ({t.x},{t.y} {t.width}x{t.height})"
            for t in obs.pip_thumbnails
        )
        pip_note = (
            f"\nMulti-display PiP thumbnails (red border = mouse display): {thumbs}. "
            "Emit `peek DISPLAY_ID` to inspect another display without moving the mouse."
        )

    fg_note = ""
    if obs.foreground_window is not None:
        fg_note = (
            f"\nForeground window: {obs.foreground_window.process_name!r} "
            f"(title: {obs.foreground_window.title!r})"
        )

    mode_rule = {
        ExecutionMode.GUIDE: (
            "MODE: GUIDE. You MUST ONLY emit overlay drawing commands (`circle`, `arrow`, "
            "`line`, `platter`, `label`, `clear`) and `done`. NEVER emit `click`, `move`, `text`, or `hotkey`."
        ),
        ExecutionMode.BACKGROUND: (
            "MODE: BACKGROUND. Keep the user's pointer parked. Use ONLY `ax_click @snap:ref`, "
            "`ax_focus @snap:ref`, `ax_set_value @snap:ref : TEXT`, overlay commands, and `done`."
        ),
        ExecutionMode.DRY_RUN: (
            "MODE: DRY-RUN. Emit the exact desktop and overlay commands needed to fulfill the request, ending with `done` when finished."
        ),
        ExecutionMode.DRIVE: (
            "MODE: DRIVE. Emit the next 1..4 immediate actions to advance the goal based on the current screen, "
            "or emit `done <summary>` when the goal is visibly complete, or `fail <reason>` if impossible."
        ),
    }[mode]

    lines = [
        "You are OpenSkydive, a real-time computer-use execution engine.",
        "Respond ONLY with valid OpenSkydive DSL commands, ONE command per line. No prose, no markdown code fences.",
        "Use the latest screenshot and active window context. Ignore your own floating pill UI.",
        "Respect human phrasing: when the user puts a phrase in quotes (\"...\" or '...'), type or search that exact phrase literally instead of rewriting it into a URL.",
        f"Active picture: {obs.picture_width}x{obs.picture_height} px (display {obs.active_display.display_id}), cursor at ({obs.cursor_x},{obs.cursor_y}). All X,Y coordinates MUST satisfy 0 <= X < {obs.picture_width} and 0 <= Y < {obs.picture_height}.",
        "Batch 1-6 predictable steps, then inspect the updated screen on the next turn. Only emit `done SUMMARY` after verifying completion in the screenshot.",
        fg_note,
        mode_rule,
        pip_note,
        "\nSupported DSL Grammar (picture-pixel coordinates):",
        "  move X,Y [SPEED]",
        "  click [X,Y] [left|right|middle] [1|2|3]",
        "  mouse_button_hold [left|right|middle]",
        "  mouse_button_release [left|right|middle]",
        "  scroll DY[,DX]",
        "  text LITERAL_UTF8_TEXT",
        "  hotkey MOD+KEY",
        "  open APP_OR_URL  (prefer open + hotkey over clicking Start Menu/taskbar icons)",
        "  release",
        "  wait SECONDS",
        "  peek DISPLAY_ID",
        "  ax_click @SNAPSHOT:REF",
        "  ax_focus @SNAPSHOT:REF",
        "  ax_set_value @SNAPSHOT:REF : VALUE",
        "  circle CX,CY,R [COLOR] [fill COLOR] [stroke COLOR] [width N] [id NAME]",
        "  arrow X1,Y1,X2,Y2 [COLOR] [width N] [id NAME]",
        "  line X1,Y1,X2,Y2 [COLOR] [width N] [id NAME]",
        "  platter X1,Y1,X2,Y2 [tint COLOR] [radius N] [id NAME]",
        "  label X,Y [COLOR] [size N] [emphasized] [id NAME] : TEXT",
        "  clear",
        "  done [SUMMARY]",
        "  fail [REASON]",
    ]
    if recent_steps:
        hist = "\n".join(f"  - {s}" for s in recent_steps[-10:])
        lines.append(f"\nActions already taken in this task (do not repeat completed steps):\n{hist}")
    if ax_summary:
        lines.append(f"\nAccessibility Snapshot Refs:\n{ax_summary}")
    if custom_instructions.strip():
        lines.append(f"\nUser Custom Instructions:\n{custom_instructions.strip()}")
    return "\n".join(line for line in lines if line)


class ModelProviderError(RuntimeError):
    """Raised on HTTP/authentication/network failures from a model backend."""


class ModelProvider(ABC):
    """Streaming VLM provider yielding UTF-8 text deltas."""

    @property
    @abstractmethod
    def spec(self) -> str: ...

    @abstractmethod
    def stream_plan(
        self,
        *,
        user_prompt: str,
        observation: FrameObservation,
        mode: ExecutionMode,
        custom_instructions: str = "",
        ax_summary: str = "",
        recent_steps: tuple[str, ...] = (),
    ) -> Iterator[str]: ...


def _iter_sse_data_lines(resp: Any) -> Iterator[str]:
    """Yield `data:` JSON strings from a standard W3C Server-Sent Events HTTP response."""
    for raw_bytes in resp:
        line = raw_bytes.decode("utf-8", errors="replace").strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            if payload:
                yield payload


class DemoScriptedProvider(ModelProvider):
    """Offline zero-API-key provider for instant demos, onboarding dry-runs, and tests."""

    def __init__(self, model_name: str = "scripted") -> None:
        self._model_name = model_name

    @property
    def spec(self) -> str:
        return f"demo:{self._model_name}"

    def stream_plan(
        self,
        *,
        user_prompt: str,
        observation: FrameObservation,
        mode: ExecutionMode,
        custom_instructions: str = "",
        ax_summary: str = "",
        recent_steps: tuple[str, ...] = (),
    ) -> Iterator[str]:
        if recent_steps:
            yield "done Scripted demo step completed\n"
            return
        cx = max(40, observation.picture_width // 2)
        cy = max(40, observation.picture_height // 2)
        ax_x = max(10, cx - 90)
        ax_y = max(10, cy - 60)

        if mode == ExecutionMode.GUIDE or "where" in user_prompt.lower() or "point" in user_prompt.lower() or "guide" in user_prompt.lower():
            plan = [
                f"circle {cx},{cy},36 stroke #3b82f6 width 3 id target_ring\n",
                f"arrow {ax_x},{ax_y},{max(12, cx - 26)},{max(12, cy - 20)} stroke #3b82f6 width 3 id guide_arrow\n",
                f"label {ax_x},{max(8, ax_y - 24)} #3b82f6 size 16 emphasized id guide_lbl : {user_prompt[:48]}\n",
            ]
        elif mode == ExecutionMode.BACKGROUND:
            plan = [
                "ax_focus @s1:e2\n",
                f"ax_set_value @s1:e2 : {user_prompt[:64]}\n",
                "ax_click @s1:e1\n",
            ]
        else:
            plan = [
                f"circle {cx},{cy},28 stroke #22c55e width 3 id pre_click\n",
                f"move {cx},{cy} 1800\n",
                "click left 1\n",
            ]
        yield from plan


class OpenAICompatibleProvider(ModelProvider):
    """Streaming SSE adapter for OpenAI, OpenRouter, Ollama, LM Studio, and vLLM."""

    def __init__(
        self,
        *,
        vendor: str,
        model: str,
        base_url: str,
        api_key: str | None,
        timeout_sec: float = 20.0,
    ) -> None:
        self._vendor = vendor
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout_sec = timeout_sec

    @property
    def spec(self) -> str:
        return f"{self._vendor}:{self._model}"

    def stream_plan(
        self,
        *,
        user_prompt: str,
        observation: FrameObservation,
        mode: ExecutionMode,
        custom_instructions: str = "",
        ax_summary: str = "",
        recent_steps: tuple[str, ...] = (),
    ) -> Iterator[str]:
        if self._vendor in ("openai", "openrouter", "nvidia") and not self._api_key:
            env_map = {
                "openai": "OPENAI_API_KEY",
                "openrouter": "OPENROUTER_API_KEY",
                "nvidia": "NVIDIA_API_KEY",
            }
            raise ModelProviderError(f"Missing {env_map[self._vendor]} for provider {self.spec}")

        sys_prompt = build_skydive_system_prompt(
            observation,
            mode,
            custom_instructions=custom_instructions,
            ax_summary=ax_summary,
            recent_steps=recent_steps,
        )
        b64_img = base64.b64encode(observation.image_bytes).decode("ascii")
        data_uri = f"data:{observation.media_type};base64,{b64_img}"

        body: dict[str, Any] = {
            "model": self._model,
            "stream": True,
            "temperature": 0.1,
            "max_tokens": 1024,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {"type": "image_url", "image_url": {"url": data_uri, "detail": "high"}},
                    ],
                },
            ],
        }
        if self._vendor == "nvidia":
            body["chat_template_kwargs"] = {"enable_thinking": False}
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": "OpenSkydive/0.1",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        req = urllib.request.Request(
            f"{self._base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                for data_str in _iter_sse_data_lines(resp):
                    chunk = json.loads(data_str)
                    choices = chunk.get("choices") or []
                    if choices:
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            yield content
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise ModelProviderError(f"{self.spec} HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ModelProviderError(f"{self.spec} connection error: {exc}") from exc
        except TimeoutError as exc:
            raise ModelProviderError(
                f"{self.spec} timed out after {self._timeout_sec:g}s — endpoint did not respond. Try switching models in Settings."
            ) from exc


class AnthropicProvider(ModelProvider):
    """Streaming SSE adapter for Anthropic `/v1/messages`."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str = "https://api.anthropic.com/v1",
        timeout_sec: float = 45.0,
    ) -> None:
        self._model = model
        self._api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self._base_url = base_url.rstrip("/")
        self._timeout_sec = timeout_sec

    @property
    def spec(self) -> str:
        return f"anthropic:{self._model}"

    def stream_plan(
        self,
        *,
        user_prompt: str,
        observation: FrameObservation,
        mode: ExecutionMode,
        custom_instructions: str = "",
        ax_summary: str = "",
        recent_steps: tuple[str, ...] = (),
    ) -> Iterator[str]:
        if not self._api_key:
            raise ModelProviderError("Missing ANTHROPIC_API_KEY for Anthropic provider")

        sys_prompt = build_skydive_system_prompt(
            observation,
            mode,
            custom_instructions=custom_instructions,
            ax_summary=ax_summary,
            recent_steps=recent_steps,
        )
        b64_img = base64.b64encode(observation.image_bytes).decode("ascii")
        body = {
            "model": self._model,
            "max_tokens": 1024,
            "temperature": 0.1,
            "stream": True,
            "system": sys_prompt,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": observation.media_type,
                                "data": b64_img,
                            },
                        },
                        {"type": "text", "text": user_prompt},
                    ],
                }
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "anthropic-version": "2023-06-01",
            "x-api-key": self._api_key,
        }
        req = urllib.request.Request(
            f"{self._base_url}/messages",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                for data_str in _iter_sse_data_lines(resp):
                    ev = json.loads(data_str)
                    if ev.get("type") == "content_block_delta":
                        delta = ev.get("delta") or {}
                        text = delta.get("text")
                        if isinstance(text, str) and text:
                            yield text
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise ModelProviderError(f"{self.spec} HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ModelProviderError(f"{self.spec} connection error: {exc}") from exc
        except TimeoutError as exc:
            raise ModelProviderError(
                f"{self.spec} timed out after {self._timeout_sec:g}s — endpoint did not respond. Try switching models in Settings."
            ) from exc


class GeminiProvider(ModelProvider):
    """Streaming SSE adapter for Google Gemini `streamGenerateContent`."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        timeout_sec: float = 45.0,
    ) -> None:
        self._model = model
        self._api_key = (
            api_key
            or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY")
        )
        self._base_url = base_url.rstrip("/")
        self._timeout_sec = timeout_sec

    @property
    def spec(self) -> str:
        return f"gemini:{self._model}"

    def stream_plan(
        self,
        *,
        user_prompt: str,
        observation: FrameObservation,
        mode: ExecutionMode,
        custom_instructions: str = "",
        ax_summary: str = "",
        recent_steps: tuple[str, ...] = (),
    ) -> Iterator[str]:
        if not self._api_key:
            raise ModelProviderError("Missing GEMINI_API_KEY / GOOGLE_API_KEY for Gemini provider")

        sys_prompt = build_skydive_system_prompt(
            observation,
            mode,
            custom_instructions=custom_instructions,
            ax_summary=ax_summary,
            recent_steps=recent_steps,
        )
        b64_img = base64.b64encode(observation.image_bytes).decode("ascii")
        body = {
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "generationConfig": {"temperature": 0.1},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": observation.media_type,
                                "data": b64_img,
                            }
                        },
                        {"text": user_prompt},
                    ],
                }
            ],
        }
        quoted_model = urllib.parse.quote(self._model, safe="-_.")
        url = (
            f"{self._base_url}/models/{quoted_model}:streamGenerateContent"
            f"?alt=sse&key={urllib.parse.quote(self._api_key)}"
        )
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_sec) as resp:
                for data_str in _iter_sse_data_lines(resp):
                    chunk = json.loads(data_str)
                    for cand in chunk.get("candidates") or []:
                        content = cand.get("content") or {}
                        for part in content.get("parts") or []:
                            txt = part.get("text")
                            if isinstance(txt, str) and txt:
                                yield txt
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise ModelProviderError(f"{self.spec} HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ModelProviderError(f"{self.spec} connection error: {exc}") from exc
        except TimeoutError as exc:
            raise ModelProviderError(
                f"{self.spec} timed out after {self._timeout_sec:g}s — endpoint did not respond. Try switching models in Settings."
            ) from exc


def create_provider(spec: str, *, api_key: str | None = None) -> ModelProvider:
    """Parse a `vendor:model` string and return the matching streaming ModelProvider."""
    if ":" not in spec:
        raise ValueError(
            f"Invalid provider spec {spec!r}: expected 'vendor:model' (e.g., 'demo:scripted', 'openai:gpt-4.1', 'ollama:qwen3-vl:4b')"
        )
    vendor, model = spec.split(":", 1)
    vendor = vendor.strip().lower()
    model = model.strip()
    if not vendor or not model:
        raise ValueError(f"Invalid provider spec {spec!r}")

    if vendor in ("demo", "fake"):
        return DemoScriptedProvider(model)
    if vendor == "openai":
        return OpenAICompatibleProvider(
            vendor="openai",
            model=model,
            base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            api_key=api_key or os.environ.get("OPENAI_API_KEY"),
        )
    if vendor == "openrouter":
        return OpenAICompatibleProvider(
            vendor="openrouter",
            model=model,
            base_url="https://openrouter.ai/api/v1",
            api_key=api_key or os.environ.get("OPENROUTER_API_KEY"),
        )
    if vendor == "nvidia":
        return OpenAICompatibleProvider(
            vendor="nvidia",
            model=model,
            base_url=os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"),
            api_key=api_key or os.environ.get("NVIDIA_API_KEY"),
        )
    if vendor == "ollama":
        return OpenAICompatibleProvider(
            vendor="ollama",
            model=model,
            base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"),
            api_key=api_key or os.environ.get("OLLAMA_API_KEY", "ollama"),
        )
    if vendor == "lmstudio":
        return OpenAICompatibleProvider(
            vendor="lmstudio",
            model=model,
            base_url=os.environ.get("LMSTUDIO_BASE_URL", "http://127.0.0.1:1234/v1"),
            api_key=api_key or "lm-studio",
        )
    if vendor == "vllm":
        return OpenAICompatibleProvider(
            vendor="vllm",
            model=model,
            base_url=os.environ.get("VLLM_BASE_URL", "http://127.0.0.1:8000/v1"),
            api_key=api_key or os.environ.get("VLLM_API_KEY", "EMPTY"),
        )
    if vendor == "anthropic":
        return AnthropicProvider(model=model, api_key=api_key)
    if vendor == "gemini":
        return GeminiProvider(model=model, api_key=api_key)

    raise ValueError(f"Unsupported provider vendor: {vendor!r}")


_VENDOR_ENV_VARS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "vllm": "VLLM_API_KEY",
}


def infer_env_var_for_provider(spec: str) -> str | None:
    """Return the primary API key environment variable name for a `vendor:model` spec."""
    vendor = spec.split(":", 1)[0].strip().lower()
    return _VENDOR_ENV_VARS.get(vendor)
