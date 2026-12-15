# OpenSkydive

Open-source desktop control and on-screen annotation runtime for Windows, macOS, and Linux.

Built from static binary analysis of OpenAI's `Skydive.app` (`26.1214.1002552`) using [`morluto/rea`](https://github.com/morluto/rea). Full teardown notes and wire findings live in [`docs/REVERSE_ENGINEERING.md`](docs/REVERSE_ENGINEERING.md).

---

OpenSkydive pairs a line-streaming vision/input loop (modeled on `SkydiveEvents/1`) with optional headless accessibility execution via [`vercel-labs/agent-desktop`](https://github.com/vercel-labs/agent-desktop). It runs on Python 3.11+ with zero required third-party packages and works with local models (Ollama, LM Studio, vLLM) or cloud APIs (OpenAI, Anthropic, Gemini, OpenRouter).

## Quick start

```bash
git clone https://github.com/ramitbuilds/OpenSkydive.git
cd OpenSkydive
pip install -e .
```

Check displays, DPI scaling, capture status, and detected API keys:

```bash
openskydive doctor
```

Run without an API key:

```bash
# Instant local command (~0.2 ms, no model call, no screenshot)
openskydive run --mode dry-run --text "scroll down"

# Offline scripted planner in guide mode (draws annotations only, never clicks)
openskydive run --mode guide --provider demo:scripted --text "Where is the export button?"

# Native click-through overlay test on Windows
openskydive overlay-demo --duration 2.5
```

Run with a local or cloud vision model (`vendor:model`):

```bash
openskydive run --mode dry-run --provider ollama:qwen3-vl:4b --text "Focus the search box"
openskydive run --mode dry-run --provider openai:gpt-4.1 --text "Sort the table by date"
openskydive run --mode dry-run --provider anthropic:claude-sonnet-4-5 --text "Open preferences"
openskydive run --mode guide   --provider gemini:gemini-2.5-flash --text "Circle the mute button"
```

The CLI defaults to `dry-run`. Pass `--mode drive` for physical input or `--mode background` for headless accessibility actions.

## How it works

```text
Prompt / MCP
     │
     ▼
Instant compiler (<0.5 ms) ── miss ──► Capture + PiP compositor (PNG)
     │ hit                                        │
     │                                            ▼
     │                                  Streaming VLM (SSE)
     │                                  one DSL command per line
     │                                            │
     ▼                                            ▼
DisplayFrameFence ──► Transactional SafetyGate ──► HumanPriorityMonitor
                                                          │
                       ┌──────────────────────────────────┼──────────────────────────────────┐
                       ▼                                  ▼                                  ▼
                 Overlay window                     Hardware input                    agent-desktop AX
              (guide / all modes)                    (drive mode)                    (background mode)
```

1. **Instant local path:** Common instructions (`scroll down`, `again`, `a little more`, `next tab`, `focus address bar`, `type ...`, `press ctrl+k`) compile locally in ~0.2 ms without a screenshot or model call.
2. **Line-streaming DSL:** For open-ended tasks, the model streams one command per line. `StreamingCommandFeed` parses and dispatches line `N` as soon as its trailing `\n` arrives, while line `N+1` is still generating.
3. **Multi-display PiP:** Secondary monitors are composited as top-right thumbnails (red outline on the display holding the cursor). `peek <display_id>` switches the active view without moving the user's pointer.
4. **Six-clock telemetry:** Every command records `observe_ms`, `transport_ms`, `first_token_ms`, `line_ready_ms`, `safety_ms`, and `dispatch_ms` to a local SQLite WAL store.

## Execution modes

| Mode | Mouse pointer | Behavior |
| :--- | :--- | :--- |
| `dry-run` | Untouched | Plans commands, runs safety checks, and computes target coordinates. Injects nothing. |
| `guide` | Untouched | Draws click-through screen overlays (`circle`, `arrow`, `line`, `platter`, `label`). Refuses all acting commands in code. |
| `background` | Parked | Acts through OS accessibility refs (`ax_click`, `ax_focus`, `ax_set_value`) via `agent-desktop` without moving the cursor. |
| `drive` | Active | Sends native mouse and keyboard input (`SendInput` / `CGEvent` / Wayland-X11) with physical-input override and double-`Esc` stop. |

## DSL reference

```text
# Pointer & scrolling (picture-pixel coordinates)
move 640,220 1800               # smoothstep move at 1800 pts/s
move +24,-12                    # relative offset
click left 1                    # left | right | middle, count 1..3
mouse_button_hold left
mouse_button_release left
scroll -480,0                   # dy[,dx] in integer pixels

# Keyboard, hold state & timing
release                         # clears held buttons/keys; required before text/hotkey/confirm
text Quarterly report
hotkey ctrl+shift+s
wait 0.25                       # duration in seconds, or wait @<monotonic_ts>
peek 2                          # inspect display 2 without moving pointer

# Headless accessibility (requires agent-desktop)
ax_focus @s8f3k2p9:e2
ax_set_value @s8f3k2p9:e2 : OpenSkydive
ax_click @s8f3k2p9:e1

# Click-through overlays
platter 420,180,780,260 tint #3b82f633 radius 12 id card
circle 640,220,28 stroke #22c55e width 3 id target
arrow 510,130,616,202 stroke #38bdf8 width 3 id ptr
label 480,104 #38bdf8 size 16 emphasized id note : Export
clear
```

## Safety

Safety rules are enforced in host Python/OS code (`src/openskydive/safety.py`), not delegated to model prompts:

- **Credential & elevation blocklist:** Blocks input when the foreground window belongs to 1Password, Bitwarden, KeePassXC, Dashlane, NordPass, Proton Pass, Keychain Access, GNOME Seahorse, KWallet, or elevated UAC / secure-input surfaces.
- **Destructive & payment confirmation:** Flags destructive shell/SQL text (`rm -rf`, `Remove-Item -Recurse`, `format`, `mkfs`, `DROP TABLE`, `sudo`, `curl | sh`), Luhn-valid card numbers, and clicks inside checkout/payment/delete windows. Fails closed when unattended.
- **Physical input priority:** On Windows, synthetic `SendInput` packets carry `0x534B5944` (`"SKYD"`) in `dwExtraInfo` so `WH_MOUSE_LL` and `WH_KEYBOARD_LL` hooks ignore OpenSkydive's own events while detecting real user movement immediately. Three quiet periods (`pointer`, `click`, `keyboard`) pause actions when you touch input; pressing `Esc` twice within 1 second aborts the run and releases all held inputs.
- **Frame & window identity checks:** `DisplayFrameFence` pairs pre/post-capture `DisplayIdentity` checks with process-creation-time `WindowIdentity` verification so recycled window handles and monitor changes fail closed.

## MCP server

Expose OpenSkydive to Claude Code, Cursor, Codex, or Antigravity over stdio JSON-RPC 2.0:

```json
{
  "mcpServers": {
    "openskydive": {
      "command": "openskydive",
      "args": ["mcp", "--mode", "dry-run"]
    }
  }
}
```

Tools exposed: `skydive_observe`, `skydive_annotate`, `skydive_execute_dsl`, `skydive_prompt`, `skydive_ax_snapshot`, and `skydive_stop`.

## Comparison with other projects

Audited against source repositories on December 15, 2026:

| Project | Stack | Working OS today | Models | Execution loop | Safety enforcement | MCP |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **OpenAI Skydive** | Swift, Metal, LiveKitWebRTC | macOS 26 (`arm64`) | GPT-6.1 Terra only | WebRTC video/audio + line DSL | Host + cloud transactional gate | No |
| **OpenSkydive** *(this repo)* | Python stdlib + native OS FFI (0 deps) | Windows, macOS, Linux | Any cloud or local VLM | `<0.5 ms` local + SSE line DSL + AX refs | Host code (blocklist, Luhn, holds, 3 quiet timers, double-`Esc`) | Yes |
| **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** | Python + Swift (`clients/` Rust WIP) | macOS 14+ (Win/Linux WIP) | Any cloud or local VLM | Local grammar + line DSL + 1 fps Live | Host code (confirm pill, app mask, double-`Esc`) | Yes |
| **[saadkamal/opensky](https://github.com/saadkamal/opensky)** | Electron / Node.js | Windows, macOS, Linux | Gemini Live, Realtime, Codex, Ollama | 1 fps Live stream or tool calls | Model-prompted (not OS-enforced) | No |
| **[nafisfaysal/OpenSkydive](https://github.com/nafisfaysal/OpenSkydive)** | Swift + Python MLX bridges | macOS (`arm64`) | OpenAI, Ollama, Qwen + Dexter | Discrete single-step JSON + local draft | Host Swift blocklist + review mode | No |
| **[icodehq/opensky](https://github.com/icodehq/opensky)** | Go | Design draft | Planned Ollama / vLLM | Planned | Planned | Planned |

Notes on sibling projects:
- **freefall** has a polished native macOS menu-bar UI with push-to-talk microphone input and spoken replies; its Windows and Linux crates currently target test fakes (`issue #63`).
- **saadkamal/opensky** ships signed desktop installers (`.exe`, `.dmg`, `.AppImage`) and live microphone streaming to Gemini Live, with a heavier Electron footprint and prompt-level action confirmation.
- **nafisfaysal/OpenSkydive** integrates macOS `SpeechAnalyzer` dictation and MLX `Dexter` pointer refinement on Apple Silicon, scoped to single-display macOS sessions.
- **vercel-labs/agent-desktop** is not a voice/vision agent itself, but a Rust CLI/FFI for OS accessibility trees. OpenSkydive bridges it directly for `background` mode while using pixel capture and hardware input for canvas apps, creative tools, and overlays.

## Repository layout

```text
docs/REVERSE_ENGINEERING.md   Static REA teardown of OpenAI Skydive
protocol/openskydive.v1.json  JSON Schema + 17-byte (>BdII) binary media header spec
src/openskydive/
  types.py                    Identities, frame observations, 6-clock telemetry types
  protocol.py                 WireEnvelope (<=64 KiB) and BinaryMediaFrame codec
  dsl.py                      StreamingCommandFeed and action / AX / overlay AST
  safety.py                   SafetyGate, HoldStateTracker, quiet periods, DisplayFrameFence
  instant.py                  Sub-millisecond deterministic local command compiler
  providers.py                Streaming SSE adapters (OpenAI, Anthropic, Gemini, Ollama, vLLM)
  store.py                    SQLite WAL session, task, and latency store
  runtime.py                  Session execution loop
  mcp_server.py               Stdio JSON-RPC 2.0 MCP server
  server.py                   openskydive.v1 protocol session and WebSocket server
  cli.py                      Command-line interface
  platform/                   Win32, macOS Quartz, Linux Wayland/X11, agent-desktop, and mock backends
tests/                        Unit, protocol, safety, streaming, MCP, and Win32 ABI tests
```

## Tests

```bash
PYTHONPATH=src python -W error -m unittest discover -s tests -v
```

## License

MIT. See [`LICENSE`](LICENSE).
