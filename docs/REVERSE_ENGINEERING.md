# Reverse Engineering OpenAI Skydive & Architecture Blueprint for OpenSkydive

> **Analysis Date:** December 15, 2026  
> **Primary Tooling:** [`morluto/rea`](https://github.com/morluto/rea) (`rea-agents` v7.1.0) + Mach-O 64-bit static binary analysis + Electron `app.asar` static inspection  
> **Target Build:** `ChatGPT-darwin-arm64-26.1212.32238.zip` (Sparkle version `41890`, published `2026-12-15 08:30:00 UTC`)  
> **Nested Target Bundle:** `ChatGPT.app/Contents/Resources/Skydive.app` (`com.openai.sky.dive`, version `26.1214.1002552`, build `1002552`, commit `9e02b9abfd07fe04508ab8e1376fb203496cfede`)

---

## 1. Executive Summary

**OpenAI Skydive** (launched December 14, 2026) is **not** a new standalone model, nor is it an Electron webview feature. Binary-level inspection via **REA (`morluto/rea`)** reveals that Skydive is a **standalone, native arm64 Swift/AppKit/Metal macOS application (`Skydive.app`, 18.3 MB executable)** embedded inside `ChatGPT.app/Contents/Resources/`, paired with a persistent LaunchAgent XPC helper (`SkydiveHelper.app`, 255 KB) and a bundled `LiveKitWebRTC.framework` (12.3 MB).

Skydive achieves its reported **17× (Default) to 26× (Fastest) single-step latency speedup** (and **5.5× end-to-end speedup** on OSWorld 2.1, from ~11 min down to ~2 min) over legacy screenshot-based computer-use agents through **five concrete architectural innovations** recovered from the binary:

1. **WebRTC Pre-Reservation + Aggressive Handshake Field Trials:** Pre-allocates an encrypted SDP/ICE reservation in SQLite (`rtc_reservation`) and enables DTLS 1.3 (`WebRTC-ForceDtls13`), SCTP SNAP (`WebRTC-Sctp-Snap`), piggybacked ICE-DTLS (`WebRTC-IceHandshakeDtls`), and aggressive screenshare BWE probing (`WebRTC-ProbingScreenshareBwe/2.0,2875,80,40,-60,3`).
2. **External Hardware VideoToolbox H.264/H.265 Injection:** Bypasses WebRTC's default software encoder by capturing via `ScreenCaptureKit`, encoding Annex-B NALUs directly with `VideoToolbox` (`Skydive.PrepareH264` / `DesktopCapture.H264AnnexBSamples`), and injecting them via `SkydiveTransceiver.ExternalScreenEncoderFactory` into `LiveKitWebRTC`.
3. **Single-Stream Multi-Display Picture-in-Picture (PiP) Compositing:** Composites multiple monitors into a single H.264 stream (one large active display + clickable display thumbnails with a red border on the mouse's display), letting the model "peek" at other monitors without moving the user's real cursor.
4. **Streaming Line-Oriented Action & Drawing DSL over SCTP DataChannel (`SkydiveEvents/1`):** Rather than waiting for full JSON tool-call completions, the model streams terse, line-delimited commands (`move X,Y [SPEED]`, `scrollDY,DX`, `circle CX,CY,R ...`, `wait TIMESTAMP`) over a WebRTC DataChannel, executing each command as soon as its line completes, synchronized against monotonic capture NTP timestamps (`SkydiveFrameSubmissionFence`).
5. **Dual-Backend Low-Level Input (`IOHIDPostEvent` + `CGEvent` Pointer Lock) & Shared-Control Virtual Cursors:** Uses `IOHIDPostEvent` (lower-level than `CGEventPost`, compatible with games and custom surfaces), supports keeping the user's physical pointer parked while rendering a virtual agent cursor, and enforces physical-input interruption with three distinct quiet-period timers.

---

## 2. Evidence Provenance & Methodology (REA Rigor)

Following [`morluto/rea`](https://github.com/morluto/rea)'s evidence-first discipline, every claim in this document distinguishes between **observed binary facts**, **inferred client/server behavior**, and **unobserved server-side internals**.

### 2.1 Primary Artifacts Inspected

| Artifact | Format | Size | SHA-256 | REA Operation |
| :--- | :--- | ---: | :--- | :--- |
| `Skydive.app` | macOS Bundle (70 entries) | — | `c699614a...8524047` | `inspect-desktop-application` |
| `Skydive.app/Contents/MacOS/Skydive` | Mach-O 64-bit `arm64` | 18,304,080 B | `1d88c39b...4266493` | `inspect-binary-hardening`, `trace-dylib-resolution`, section extraction |
| `SkydiveHelper.app/.../SkydiveHelper` | Mach-O 64-bit `arm64` | 255,040 B | — | `trace-dylib-resolution`, section extraction |
| `LiveKitWebRTC.framework/.../LiveKitWebRTC` | Mach-O 64-bit `arm64` | 12,366,912 B | — | `Info.plist` (`io.livekit.LiveKitWebRTC`, `macosx26.5` / Xcode 26.6) |
| `ChatGPT.app/Contents/Resources/app.asar` | Electron ASAR | — | — | Static IPC / spawn bridge extraction |

### 2.2 Binary Hardening (via `rea inspect-binary-hardening`)
- **Architecture:** `arm64` only (`LSMinimumSystemVersion = 26.0`, macOS 26 Tahoe).
- **Mitigations Observed:** `MH_PIE` enabled, `MH_ALLOW_STACK_EXECUTION` disabled, `___stack_chk_fail` stack protector present, `LC_CODE_SIGNATURE` present, unencrypted (`LC_ENCRYPTION_INFO` absent).
- **Codename Lineage Observed:** `com.openai.Tinysky` → `Hyperdrive` (`ChatGPT.app/Contents/Resources/Hyperdrive.app`, with `app.asar` runtime label remapping `"Open Hyperdrive"` → `"Open Skydive"`) → `Skydive` (`com.openai.sky.dive`).

### 2.3 Explicit Limitations & Unknowns
- **Server-side inference (`https+skydive-v1://chatgpt.com/realtime/sd`) is not locally observable.** Model weights, KV-cache video frame dropping, speculative decoding, and server-side safety classifier architectures are inferred from OpenAI's GPT-6.1 Terra / Skydive disclosures, wire-event telemetry fields, and 2025–2026 academic literature.
- Static inspection was performed offline on Windows without executing macOS binaries; runtime-only dynamic behavior (e.g., exact Statsig DynamicConfig flag values at runtime) remains unknown.

---

## 3. End-to-End System Architecture

```mermaid
flowchart TB
    subgraph Host["ChatGPT.app (Electron Host)"]
        UI["ChatGPT Sidebar / Settings UI"]
        Sock["Unix Domain Socket\n/tmp/codex-skydive-*/settings.sock\n+ 32-byte SKYDIVE_SETTINGS_TOKEN"]
    end

    subgraph Helper["SkydiveHelper.app (LaunchAgent: com.openai.sky.dive.agent)"]
        HotKey["CarbonHotKey + kHISymbolicHotKey\n(Borrows Spotlight / Input Source shortcut)"]
    end

    subgraph SkydiveApp["Skydive.app (Native Swift / AppKit / Metal, com.openai.sky.dive)"]
        direction TB
        subgraph Capture["DesktopCapture Module"]
            SCK["ScreenCaptureKit\n+ AVASTiming.CaptureClock"]
            PiP["Multi-Display PiP Compositor\n+ Optional Composite Cursor"]
            VT["VideoToolbox H.264/H.265\nAnnex-B Encoder (PrepareH264)"]
            AudioIn["48 kHz Stereo PCM\n+ ScreenAudioMixer + Opus"]
        end

        subgraph Transport["SkydiveTransceiver Module (LiveKitWebRTC.framework)"]
            Res["WebRTC Pre-Reservation\n(SQLite rtc_reservation)"]
            ExtEnc["ExternalScreenEncoderFactory\n(Zero-reencode Annex-B injection)"]
            DC["SCTP DataChannel\n(SkydiveEvents/1 JSON, <=64 KiB)"]
        end

        subgraph Control["DesktopControl & AccessibilitySupport Modules"]
            Parser["Line Command Executor\n+ DisplayFrameFence"]
            Safety["Transactional Safety Gate\n+ Forbidden Target Blocklist"]
            Input["Dual Input Backend:\nIOHIDPostEvent / CGEvent Pointer Lock\n+ AXUIElement"]
            Guard["PhysicalInputMonitor\n+ 3 Quiet Periods + Double-Esc"]
            Overlay["DesktopDrawingOverlay\n+ Inkwash Metal Shaders\n(SubmittedInk.metallib)"]
        end

        subgraph Persistence["Local Persistence (SQLite v1/v4)"]
            DB["tasks, note_files, context_items,\nhistory_entries, sealed blobs, rtc_reservation"]
        end
    end

    subgraph Cloud["OpenAI Cloud Backend (chatgpt.com/realtime/sd)"]
        SFU["LiveKit / WebRTC Transceiver\n(DTLS 1.3 + SCTP SNAP)"]
        Model["GPT-6.1 Terra Multimodal Realtime Engine\n(Continuous Video + Native Audio Tokens)"]
        SafetyCloud["Activation-Probe / Multi-Tier Safety Stack"]
    end

    UI <--> Sock <--> SkydiveApp
    HotKey -->|XPC MachService| SkydiveApp
    SCK --> PiP --> VT --> ExtEnc --> SFU
    AudioIn --> SFU
    Res -.-> SFU
    SFU <--> Model <--> SafetyCloud
    SFU <--> DC
    DC --> Parser --> Safety --> Input
    DC --> Overlay
    Guard -.->|Cancel & release holds| Input
    Guard -.->|computer.input.nack| DC
    SkydiveApp <--> DB
```

---

## 4. Binary-Level Subsystem Breakdown

### 4.1 Swift Module Inventory (Recovered from `__objc_classname` & `__swift5_reflstr`)

| Swift Module | Classes | Responsibility |
| :--- | ---: | :--- |
| `Skydive` | 115 | Core session lifecycle (`DesktopSession`, `SkydiveAppSession`), launcher/composer UI (`LauncherPanel`, `ComposerFlight`, `BlossomMetalRenderer`), virtual input & interruption (`VirtualInput`, `PhysicalInputMonitor`, `UserInputInterruption`, `SharedControlCursors`), SQLite persistence (`PrimaryTaskStore`, `ContextJournal`, `AccountDatabase`). |
| `Statsig` | 42 | Feature flags, dynamic configs, experiment layers (`ab.chatgpt.com`, `featureassets.org`). |
| `DesktopControl` | 33 | Low-level input (`IOHIDMouse`, `DesktopInput`, `DesktopText`, `ClickPacing`, `LocalCommandExecutor`), vector & raster ink overlay (`DesktopDrawingOverlay`, `RasterInkSurface`, `RasterInkPen`, `RasterInkMarker`, `InkPlayback`, `InkPacing`, `InkMotion`, `DesktopCanvasWindows`). |
| `SkyPermissions` | 16 | Guided macOS TCC onboarding (`PermissionGuidePanel`, `PermissionGuideArrowWindow`, `SystemSettingsAccessCoordinator`, `FullDiskAccessSettings`). |
| `SkydiveTransceiver` | 14 | WebRTC session & custom media injection (`TransceiverPeer`, `WebRTCReservation`, `ExternalScreenEncoderFactory`, `ExternalScreenEncoder`, `PreparedScreenEncoder`, `DirectAudioDevice`, `SignalingRedirectRejector`). |
| `AccessibilitySupport` | 13 | `AXUIElement` tree reading, focus observation, scroll/label inspection. |
| `DesktopCapture` | 8 | `ScreenCaptureKit` capture, `ScreenVideoEncoder`, `H264AnnexBSamples`, `ScreenAudioEncoder`, `ScreenAudioMixer`, `DesktopRecording`. |
| `RemoteDesktop` | 4 | `Skydive RemoteScreen v2` (`RemoteDesktopPeer`, `RemoteDesktopPairing`, `RemoteDesktopPlayback`) — enables Skydive to control remote/paired machines as well as the local Mac! |
| `SwiftProtobuf` | 4 | Wire telemetry (`protobuf_analytics_events.v1.SkydiveSessionLifecycle`, `SkydiveSessionUsage`, `SkydiveEngineConnectionRetried`, etc.). |
| `SkydiveSupport` | 1 | Shared `CarbonHotKey` / `ShortcutRegistration` between `Skydive.app` and `SkydiveHelper.app`. |

---

### 4.2 Process Topology & Electron Host Bridge

From `ChatGPT.app/Contents/Resources/app.asar`:
- When the user activates Skydive in ChatGPT, the Electron main process creates a temporary directory `/tmp/codex-skydive-XXXXXX/settings.sock`, generates a 32-byte hex secret (`SKYDIVE_SETTINGS_TOKEN`), and spawns `Skydive.app` with environment variables:
  - `SKYDIVE_SETTINGS_SOCKET`
  - `SKYDIVE_SETTINGS_TOKEN`
  - `SKYDIVE_HELPER` (`"1"` or `"0"`)
  - `SKYDIVE_BACKGROUND_LAUNCH` (`"1"` or `"0"`)
- `Skydive.app` connects back over the Unix domain socket using line-delimited JSON to synchronize settings, account state, and Codex auth credentials (`Skydive.ChatGPTLoginSession`, `Skydive.CodexSettingsConnection.io`).
- **`SkydiveHelper.app`** (`Contents/Library/LaunchAgents/SkydiveHelper.plist`, `KeepAlive: { SuccessfulExit: false }`, `MachServices: com.openai.sky.dive.agent`) stays resident in the background to hold the global Carbon hotkey (`kHISymbolicHotKey*`, optionally borrowing macOS Spotlight or Input Source shortcuts and checking Raycast's `raycastGlobalHotkey`) so Skydive wakes instantaneously even when closed.

---

### 4.3 Sub-Second WebRTC Transport & Media Pipeline

#### Signaling & Endpoints
- **Realtime Signaling URI:** `https+skydive-v1://chatgpt.com/realtime/sd`
- **Protocol / User-Agent:** `Skydive/1.0 (macOS) SkydiveEvents/1` (plus `X-Skydive-Preview` header)
- **Supporting Backend APIs:**
  - `https://chatgpt.com/backend-api/wham/usage` (quota / usage tracking)
  - `https://chatgpt.com/backend-api/conversation/voice/skydive/feedback/complete` (session feedback)
  - `https://chatgpt.com/ces/v1/rgstr` & `https://prodregistryv2.org/v1/rgstr` (analytics/telemetry)

#### WebRTC Pre-Reservation (`Skydive WebRTC reservation v1`)
To eliminate the 500 ms–1.5 s cold WebRTC ICE/SDP setup penalty:
- Skydive pre-allocates a WebRTC reservation and persists it encrypted in SQLite:
  ```sql
  CREATE TABLE IF NOT EXISTS rtc_reservation (
    singleton INTEGER PRIMARY KEY, id TEXT, pid INTEGER, encrypted BLOB
  )
  ```
- On session start, it reuses the pre-negotiated answer (`Used the reserved WebRTC answer`), falling back to a standard offer if the reserved channel fails (`Reserved WebRTC channel did not open. Trying a regular offer`).
- **Exact WebRTC Field Trials String (verbatim from binary):**
  ```text
  WebRTC-ForceDtls13/Enabled/
  WebRTC-Sctp-Snap/Enabled/
  WebRTC-IceHandshakeDtls/Enabled/
  WebRTC-ProbingScreenshareBwe/2.0,2875,80,40,-60,3/
  WebRTC-Pacer-PadInSilence/Enabled/
  WebRTC-Bwe-ProbingBehavior/min_packet_size:0/
  ```
  - **Why this matters:** `ForceDtls13` + `IceHandshakeDtls` + `Sctp-Snap` collapse ICE + DTLS + SCTP DataChannel open into minimum round trips (instrumented via `offer_to_data_channel_open_ms` and `data_channel_open_to_session_created_ms`). `ProbingScreenshareBwe` + `PadInSilence` keep bandwidth estimation warm even on static screens so the first sudden UI animation does not suffer keyframe starvation or blur.

#### Video & Audio Encoding Pipeline
- **Video:** `ScreenCaptureKit` captures the active display (excluding Skydive's own UI unless `skydive.includeSkydiveUI` is enabled). Frames are timestamped with `AVASTiming.CaptureClock` (`input_video_capture_ntp_ms`, `webrtc_frame_timestamp_ns`) and hardware-encoded via `VideoToolbox` into **H.264 Annex-B** (or H.265 when supported) inside `DesktopCapture.ScreenVideoEncoder` (`Skydive.PrepareH264`). Pre-encoded Annex-B frames are fed directly into `LiveKitWebRTC` via `ExternalScreenEncoderFactory` — avoiding a double encode/copy.
- **Multi-Display PiP Compositing:** When multiple displays are attached, Skydive composites one large active view alongside thumbnails of all displays (red border = display currently containing the mouse) into the single video stream. The model can click a thumbnail (`move X,Y` + click) to "peek" at another monitor without moving the user's real pointer.
- **Audio:** **48 kHz stereo PCM** (`Skydive audio requires 48 kHz stereo PCM`) encoded with Opus (`skydive.opusPacketMilliseconds`). Supports optional system audio mixing (`ScreenAudioMixer`, `skydive.sendSystemAudio`) and instant barge-in flush via `{"type":"audio_clear"}`.
- **Frame Synchronization Fence:** `SkydiveFrameSubmissionFence` / `DisplayFrameFence` tracks `frameSubmissionToReplyMsSum` and `displayToReplyMsSum`, preventing the model from acting on stale frames after display switches (`The pointer changed displays. Wait for a fresh picture`).

---

### 4.4 Wire Protocol (`SkydiveEvents/1` over SCTP DataChannel)

All control messages travel as UTF-8 JSON over the WebRTC SCTP DataChannel (hard limit: **65,536 bytes** per event; text input limit: **1–8,192 UTF-8 bytes**; application context limit: **32,768 bytes**; task bootstrap limit: **7 MiB**; session bootstrap limit: **8 MiB**).

| Event Type | Direction | Purpose |
| :--- | :--- | :--- |
| `session.created` | Server → Client | Confirms session binding to WebRTC answer & restored task revision |
| `input.text.append` | Client → Server | Streams user text input / launcher steering prompt |
| `computer.commands` | Server → Client | Batch of line-oriented desktop/drawing commands to execute |
| `computer.command.results` | Client → Server | Per-command execution receipts + monotonic timestamps |
| `computer.input.nack` | Client → Server | Signals user interruption (`escape`, mouse/keyboard takeover, launcher steering) and lists released holds |
| `computer.inspect.started` | Server → Client | Signals model inspection phase |
| `computer.label.updated` | Server → Client | Updates status platter label (e.g., Listening / Thinking / Working) |
| `computer.safety.started` / `.finished` | Server → Client | Transactional safety evaluation gate (`Checking this action for safety…`) |
| `confirm.cancel` | Bidirectional | Cancels a pending user confirmation review |
| `annotations.clear` / `canvas.list` | Bidirectional | Clears or enumerates per-display overlay drawings |
| `task.activate` / `.dismiss` / `.finish` | Bidirectional | Server-managed task lifecycle transitions |
| `memory.attachment.request` / `.chunk` / `.unavailable` | Bidirectional | Chunked encrypted attachment transfer |
| `memory.history.request` / `.page` | Bidirectional | Paged history retrieval from local SQLite archive |
| `tool.result.submit` | Client → Server | Submits structured tool execution results |
| `telemetry.report` | Client → Server | Latency & usage telemetry (`speechToFirstActionMs`, `submitToFirstActionMs`, etc.) |

---

### 4.5 Action DSL & Overlay Drawing DSL (`DesktopControl`)

Skydive's model does **not** emit verbose JSON objects per click; it emits a **compact, line-oriented DSL** where each line executes as soon as its newline token arrives:

#### Desktop Control Primitives (Picture-Pixel Coordinates)
- **Pointer Movement & Dragging:**
  - `move X,Y [SPEED]` — absolute coordinates inside the picture, or `+dx,-dy` relative offsets; optional speed in points/sec (omitted uses preset: Balanced / Deliberate / Fast). Straight drags use `mouse_button_hold` → single timed `move X,Y [SPEED]` → `mouse_button_release` (client interpolates path); curved drags use intermediate waypoints.
- **Clicking & Scrolling:**
  - `left` / `right` / `middle` mouse buttons (`mouse_button_hold`, `mouse_button_release`, click pacing via `ClickPacing`).
  - `scrollDY` or `scrollDY,DX` (integer pixels).
- **Keyboard & Text:**
  - `text ...` — literal UTF-8 text injection (default `0.25 ms` inter-event delay after key-down and key-up, configurable to `0`).
  - `hotkey ...` / `symbolic_hotkeys` — key combinations and macOS symbolic hotkeys.
  - `release` — zero-argument safety primitive that clears **all** held keys, modifiers, and mouse buttons (enforced before `text`, `confirm`, or `symbolic_hotkeys`).
- **Timing & Synchronization:**
  - `wait TIMESTAMP` — waits until a finite, nonnegative monotonic reference timestamp in seconds (explicitly designed for games and time-sensitive UI controls!).

#### On-Screen Visual Overlay & Ink DSL (`DesktopDrawingOverlay` + `Inkwash` Metal Engine)
Rendered in click-through transparent `DesktopCanvasWindows` using Metal (`SubmittedInk.metallib`, `BlossomSurface.metal`, `DockMotionBlur.metal`, and the MIT-licensed `Inkwash` library):
- **Vector Primitives:**
  - `circle CX,CY,R [COLOR] [fill COLOR] [stroke COLOR] [width N] [id NAME]`
  - `arc CX,CY,R,START,END [COLOR] [stroke COLOR] [width N] [id NAME]`
  - `line X1,Y1,X2,Y2 [COLOR] [stroke COLOR] [width N] [id NAME]`
  - `polyline X1,Y1 X2,Y2 ... [COLOR] [stroke COLOR] [width N] [id NAME]`
  - `platter X1,Y1,X2,Y2 [tint COLOR] [radius N] [id NAME]`
  - `label X,Y [COLOR] [style STYLE | size N] [font "NAME"] [emphasized] [id NAME] : TEXT`
- **Animated Raster Ink Primitives (default `4×` playback speed, `@1`–`@10000`):**
  - `bg move [@SPEED] X,Y`, `bg down`, `bg up`, `bg on [COLOR]`, `bg off`
  - `text1 [COLOR] [SIZE] X,Y:TEXT`
  - `clear` (resets all desktop shapes, labels, and ink)

---

### 4.6 Input Synthesis, Virtual Cursors & Safety Stack

1. **Dual Input Injection Backends:**
   - Primary: `DesktopControl.IOHIDMouse` via **`IOHIDPostEvent`** (requires Accessibility TCC permission; works in games and custom renderers where high-level `CGEvent` fails).
   - Fallback: **`CGEvent (Pointer Lock)`** (`cgEventPointerLock`) for apps/environments where `IOHID` coordinates are out of range.
   - Structural fallback/inspection: `AccessibilitySupport` (`AXUIElement` focus, scrollbars, labels).
2. **Shared Control vs. System Cursor Takeover:**
   - `System Cursor (Takeover)` moves the real macOS pointer.
   - Alternative cursor styles (`SharedControlCursors`, `AgentCursorView`, `PointerPassthrough`) keep the user's physical cursor parked while Skydive acts.
3. **Human Priority & Three Quiet Periods:**
   - `PhysicalInputMonitor` + `UserInputInterruption` detect physical mouse/keyboard input and **Double-Escape** (`Escape pressed twice`), immediately cancelling the current command batch, releasing all held keys/buttons, and sending `computer.input.nack` to the server.
   - Three configurable cooldown timers prevent the agent from fighting the user:
     - `skydive.pointerQuietPeriodMilliseconds` (after mouse movement)
     - `skydive.clickQuietPeriodMilliseconds` (after click/drag/scroll)
     - `skydive.keyboardQuietPeriodMilliseconds` (after key/modifier input)
4. **Forbidden Targets & Privacy Guardrails:**
   - Built-in bundle ID blocklist (`ComputerUseAllowForbiddenTargets`) protects password managers: `com.apple.keychainaccess`, `com.bitwarden.desktop`, `com.dashlane.dashlanephonefinal`, `com.nordsec.nordpass`, `me.proton.pass.catalyst`, `me.proton.pass.electron`.
   - `SecureInputFocus` detects macOS Secure Keyboard Entry (password fields) and prevents credential leakage.
   - `PeriodSubstitutionGuard` temporarily disables macOS double-space-to-period substitution while typing.

---

### 4.7 Local SQLite State, Encrypted Memory & Context Compaction

Skydive maintains a local SQLite database (`PRAGMA user_version=4`) with:
- **Streaming Context Journal:** `context_inputs`, `context_input_media`, `context_windows`, `context_items` (links every model turn to exact video/audio `input_sequence` offsets and receipts).
- **Task & Note Store:** `tasks`, `note_files`, `files` (encrypted `ciphertext` column), `history_blobs` (up to 8 MiB `sealed` blobs), `history_entries`, `history_typed_requests`.
- **Context Compaction:** Tracks `_compactionCount` and `skydive.contextResetPercent` to summarize/compact long-running desktop sessions without losing task state.

---

## 5. Server-Side AI/ML Architecture & Research Synthesis (2025–2026)

While the binary reveals the client and wire protocol, OpenAI's disclosures (GPT-6.1 Terra, OSWorld 2.1) combined with 2025–2026 academic research explain **how the server-side model achieves 17×–26× faster computer use**:

1. **Native Continuous Audio-Video Token Interleaving (No ASR/Screenshot Round-Trips):**
   - Legacy CUAs pay `capture → PNG encode → upload → full VLM prefill → JSON decode → click → sleep(1s) → repeat` (~2–6 s/step).
   - Skydive's backend (GPT-6.1 Terra realtime stack) ingests H.264 frames and 48 kHz Opus audio continuously into a **persistent KV-cache** with incremental visual token ingestion and spatiotemporal token pruning (mirroring **ExeVRM**, arXiv:2603.10178, and **CUA-Suite / VideoCUA**, arXiv:2603.24440). Because the context is already hot when the user finishes speaking, time-to-first-action (`speechToFirstActionMs`) collapses to hundreds of milliseconds.
2. **Pretraining on Unlabeled & Human Video Trajectories:**
   - **VideoAgentTrek** (arXiv:2510.19488) demonstrated mining 1.52M interaction steps from 39k unlabeled tutorial videos via an Inverse Dynamics Model (*Video2Action*).
   - **CUA-Suite** (arXiv:2603.24440) showed that 30 fps continuous screen recordings + kinematic cursor traces dramatically outperform sparse screenshot datasets for fluid drag/scroll/game control.
   - **Video-as-Experience / VEX** (arXiv:2611.04137) showed a 9B audio-visual agent using a *watch-act-rewatch* loop to verify task progress directly from execution video.
3. **End-to-End Native Grounding vs. Hybrid AX/Vision Pipelines:**
   - **UI-TARS / UI-TARS-2** (Jan/Sep 2025, ByteDance Seed) and **Fara-7B** (Nov 2025, Microsoft) proved that multi-turn RL on unified pixel-coordinate action spaces achieves frontier grounding without brittle DOM/OCR pipelines.
   - **OmniParser v2** (Feb 2025) and **OS-Atlas** (Oct 2024) provide strong open-source visual grounding fallbacks when paired with general-purpose VLMs.
   - **OSWorld 2.0 / 2.1** (arXiv:2606.29537) formalized benchmarks for streaming interactions, dynamic UI state changes, and mid-task user steering — the exact benchmark OpenAI cited for Skydive (~2 min vs. ~11 min).

---

## 6. Open-Source Ecosystem Comparison (as of Dec 15, 2026)

| Dimension | **OpenAI Skydive** (Observed) | **`walidboulanouar/freefall`** | **`saadkamal/opensky`** | **`nafisfaysal/OpenSkydive`** | **`icodehq/opensky`** |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Stack** | Native Swift + Metal + `LiveKitWebRTC` | Python Brain + Swift macOS + Rust Win/Linux (WIP) | Cross-platform desktop (Electron/Node + native tools) | Pure Swift macOS + local Python MLX bridges | Go sidecar (early draft) |
| **Platforms** | macOS 26+ (arm64); Win pending | macOS 14+ (Win/Linux WIP) | macOS, Windows, Linux (signed binaries) | macOS (Apple Silicon) | Linux/Win/macOS (planned) |
| **Transport** | WebRTC (H.264/H.265 + 48kHz Opus + SCTP DataChannel) + Pre-Reservation | Local WS (`freefall-protocol.v1.json`: JPEG + 24kHz PCM16) | Gemini Live / OpenAI Realtime / Codex CLI / Ollama / MiniCPM Live | Discrete Vision/OCR + local pipes (NDJSON) | Local RPC |
| **Model Support** | OpenAI GPT-6.1 Terra only (ChatGPT Pro / Business Premium) | Any (OpenAI, Anthropic, Gemini, OpenRouter, Ollama, LM Studio, vLLM) | Gemini 4 Live, GPT-Realtime-2.1, Codex, OpenRouter, Qwen3-VL, MiniCPM Live | OpenAI, Ollama, Apple Intelligence, Qwen + Dexter (MLX) | Local-first (Ollama/vLLM) |
| **Action Grammar** | Line-oriented DSL (`move`, `scroll`, `text`, `wait`, `release`) + Vector/Ink DSL | Line-oriented DSL (`click`, `type`, `press`, `drag`, `scroll`) + `ink.draw` | Structured tool calls + instant local command fast-path (~309 ms) | Single-step structured JSON + exact-label fast-path | Planned tool registry |
| **Input & Cursor** | `IOHIDPostEvent` + `CGEvent` Pointer Lock + Parked Virtual Cursor | AX Background Mode (pointer stays put) + Drive + Guide + Dry-run | Native OS input + overlay labels | `CGEvent` + Review mode (default) + Practice mode | Native OS + AX |
| **Safety** | Transactional safety gate + Forbidden password-manager blocklist + 3 quiet periods + Double-Esc | Code-enforced confirmation gate + Dry-run default + Private app-masking + Double-Esc | Model-requested confirmation + Esc stop | Native Swift safety gate + Review default + image-patch verification | Planned policy gate |
| **Key Gap vs. Skydive** | Closed, macOS 26 only, $100+/mo, cloud-only | 1 fps JPEG in Live mode (no H.264 WebRTC yet); Win/Linux incomplete | Gemini Live capped at 1 fps; safety not OS-enforced | Discrete step loop (not continuous streaming) | Prototype only |

### 6.1 Where `vercel-labs/agent-desktop` Fits (Vision-First vs. Accessibility-First)

[`vercel-labs/agent-desktop`](https://github.com/vercel-labs/agent-desktop) (Apache-2.0, Rust + C FFI `libagent_desktop_ffi` across macOS/Windows/Linux) is **not** how OpenAI Skydive works — they sit on opposite ends of the desktop-control design spectrum:

| Dimension | **OpenAI Skydive** (Vision-First) | **`vercel-labs/agent-desktop`** (AX-Tree-First) |
| :--- | :--- | :--- |
| **Primary Observation** | Continuous `ScreenCaptureKit` → `VideoToolbox` H.264 video stream + 48 kHz Opus audio | Point-in-time OS Accessibility Tree snapshots (`AX` / `UIA` / `AT-SPI`) as JSON |
| **Targeting & Actions** | Picture-pixel coordinates (`move X,Y`, `IOHIDPostEvent` / `CGEvent`) | Snapshot-scoped element refs (`@s8f3k2p9:e8`), headless semantic actions by default |
| **Canvas / Creative Apps / Games** | Works natively (Photoshop, DaVinci Resolve, games, WebGL) | Blind where the AX tree is empty or opaque |
| **Background / Headless Speed** | Primarily operates on visible displays (plus parked virtual cursor) | 50–200 ms headless reads/actions without stealing focus or moving the pointer |
| **Safety & Identity Engineering** | `PhysicalInputMonitor`, 3 quiet periods, Double-Esc, forbidden bundle blocklist | Fail-closed Strict Ref Resolution, process-generation Window Identity, Identity Sandwich, Evidence Tri-State (`Known`/`Absent`/`Unknown`) |

> **Architectural Takeaway for OpenSkydive:** Rather than re-implementing brittle OS accessibility wrappers from scratch, **OpenSkydive can embed `libagent_desktop_ffi` directly** for its `Background` / semantic execution tier and cross-platform Window/Display identity verification, while pairing it with a Skydive-style continuous video/audio + low-level hardware input + click-through overlay engine for creative apps, browsers, and real-time voice steering.

---

## 7. Engineering Blueprint for **OpenSkydive**

To build **OpenSkydive** as a true, cross-platform, open-source engineering rival to OpenAI Skydive — combining Skydive's low-latency transport/input engineering with Freefall's local-first safety and model freedom — we recommend the following architecture:

### 7.1 Core Design Principles
1. **Separate the Thin Native Host from the Pluggable Brain:**
   - **Native Host Daemon (Rust + OS-native modules, ~10 MB, no Electron):** Handles GPU screen capture, hardware H.264/JPEG encoding, OS input injection, physical input monitoring, click-through transparent overlay rendering, and code-enforced safety gates.
   - **Model Brain (Python/Rust service or direct provider adapters):** Connects over a versioned local protocol (WebSocket + binary framing, or WebRTC for remote/cloud brains) and supports **three latency tiers**:
     - *Tier 0 (<5 ms, 0 tokens):* Deterministic local command grammar ("scroll down", "next tab", "stop", exact AX/OCR label match).
     - *Tier 1 (~300–800 ms, Streaming Live):* Full-duplex audio+video streaming via **Gemini Live**, **OpenAI Realtime**, or local **MiniCPM-o / Qwen-Omni** servers.
     - *Tier 2 (~1–2 s, Split Planner + Grounder):* Frontier/local VLM planner (streaming one command per line) + fast local grounding model (**UI-TARS-2 / Fara-7B / Qwen3-VL-2B / OmniParser v2** + OS Accessibility tree).
2. **Adopt Skydive's Proven Low-Latency Primitives:**
   - **Change-Gated Hardware Capture + Monotonic Frame Fence:** Use `ScreenCaptureKit` (macOS), **Windows.Graphics.Capture (WGC) / DXGI Desktop Duplication** (Windows), and **PipeWire / XDG Desktop Portal** (Linux Wayland) with hardware H.264 encoding (VideoToolbox / NVENC / Media Foundation / VAAPI) and monotonic frame sequence IDs.
   - **Multi-Display PiP Compositing:** Composite secondary monitors as low-fps thumbnails beside the active display so any single-image/video VLM can inspect multi-monitor workspaces without moving the user's pointer.
   - **Line-Oriented Streaming Action & Ink DSL:** Execute each command line as soon as its newline token arrives; include `release`, `wait TIMESTAMP`, interpolated drags, and a clean vector/ink overlay DSL (`circle`, `rect`, `arrow`, `label`, `clear`).
   - **Three-Layer Human Priority & Safety (Enforced in Native Code):**
     - Hardcoded + user-extensible **Forbidden Target Blocklist** (password managers, secure input fields, elevated UAC/sudo prompts).
     - **Three Quiet Periods** (pointer, click, keyboard) + **Double-Esc** global kill switch that immediately releases all held keys/buttons and emits `computer.input.nack`.
     - **Four Execution Modes:** `Dry-Run` (default on CLI), `Guide` (overlay annotations only, zero input), `Background` (AX/UIA semantic actions without stealing the user's mouse), and `Drive` (full hardware input injection with explicit opt-in and confirmation countdown for send/delete/pay/auth actions).

### 7.2 Cross-Platform Native Layer Matrix

| Capability | Windows (Win10/11) | macOS (14+) | Linux (Wayland / X11) |
| :--- | :--- | :--- | :--- |
| **Screen Capture** | `Windows.Graphics.Capture` (WGC) / DXGI | `ScreenCaptureKit` | PipeWire (`xdg-desktop-portal`) / XShm |
| **Hardware Encode** | Media Foundation / NVENC / AMF | `VideoToolbox` (H.264 Annex-B) | VAAPI / NVENC |
| **Input Injection** | `SendInput` (UIPI-aware) + UI Automation | `IOHIDPostEvent` + `CGEvent` + `AXUIElement` | `uinput` / `ydotool` / `libei` / `xdotool` |
| **Physical Input Guard** | `WH_MOUSE_LL` + `WH_KEYBOARD_LL` hooks | `CGEventTap` (listen-only) | `evdev` / `libinput` monitor |
| **Click-Through Overlay** | Layered `WS_EX_TRANSPARENT \| WS_EX_LAYERED \| WS_EX_TOPMOST` Direct2D/DirectComposition window | Non-activating `NSPanel` + `ignoresMouseEvents = true` + Metal/CALayer | Layer-shell (`zwlr_layer_shell_v1`) / X11 shape-mask window |
| **Audio Capture** | WASAPI (48 kHz / 24 kHz) + Silero VAD | `AVAudioEngine` / CoreAudio + VAD | PipeWire / PulseAudio + Silero VAD |

### 7.3 Phased Implementation Roadmap for OpenSkydive

- **Phase 1 — Core Native Host & Wire Protocol (Weeks 1–2):**
  - Define `protocol/openskydive.v1.json` (JSON Schema + binary media frame header), building on the proven `SkydiveEvents/1` and `freefall-protocol.v1` event sets.
  - Implement the Windows + macOS native host (WGC / ScreenCaptureKit capture, `SendInput` / `CGEvent` executor, `WH_MOUSE_LL` / `CGEventTap` physical input guard, Double-Esc kill switch, transparent click-through overlay).
- **Phase 2 — Streaming Brain & Multi-Provider Adapters (Weeks 3–4):**
  - Implement Tier-0 instant local command parser + Tier-1 live adapters (Gemini Live, OpenAI Realtime, local MiniCPM/Qwen-Omni) + Tier-2 line-streaming VLM planner + AX/UIA element grounder.
  - Add 6-clock latency telemetry (`obs`, `net`, `inf`, `line`, `disp`, `fb`) to local JSONL for reproducible benchmarking.
- **Phase 3 — Safety, Privacy & Multi-Display Polish (Weeks 5–6):**
  - Ship code-enforced confirmation countdown pill, password-manager blocklist, private single-app masking, multi-display PiP compositing, and MCP server (`openskydive mcp`) for Claude Code / Cursor / Codex integration.
- **Phase 4 — WebRTC Transport & Local RL/Eval Harness (Weeks 7–8):**
  - Add optional WebRTC (`webrtc-rs` / LiveKit) transport with H.264 Annex-B passthrough for remote/cloud brains, plus an automated fixture-app & OSWorld-style latency/accuracy benchmark suite.
