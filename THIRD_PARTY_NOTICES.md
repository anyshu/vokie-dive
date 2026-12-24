# Third-Party Notices

This repository adapts selected algorithms and design patterns from the following MIT-licensed open-source projects:

- **best-agent** (https://github.com/Simon-He95/best-agent) — MIT License, Copyright (c) 2026 Simon He.
  - Adapted: dirty-rect OCR tile grid (`OCRTileGrid`, `computeOCRTileGrid`, `computeDirtyRect`, `remapOCRBox`, `mergeDirtyOCRBlocks`) and full-frame hash idea in `macos-host/Sources/SkydiveHost/ScreenObserver.swift`; non-preempting ambient barge-in phrases and concurrent read-only browser observation in `python/orchestrator.py`; browser media episode-switch transition isolation (`annotate_media_transition`) in `python/browser_bridge.py` and `macos-host/Sources/SkydiveHost/BrowserBridge.swift`.
- **Freefall** (https://github.com/walidboulanouar/freefall) — MIT License, Copyright (c) 2026 Freefall contributors.
  - Adapted: credential redaction patterns and linear-time URL userinfo scrubbing in `python/redact.py`; per-app notes concept in `python/app_notes.py`; consecutive all-refused turns fuse in `python/orchestrator.py`.
- **Opensky** (https://github.com/saadkamal/opensky) — MIT License, Copyright (c) 2026 Opensky contributors.
  - Adapted: 9-vertical-line directional scroll motion verification (`scrollMoved`) in `macos-host/Sources/SkydiveHost/ScreenObserver.swift`; pre-type foreground window drift guard (`expected_pid` / `stale_target`) and user pointer takeover stop in `macos-host/Sources/SkydiveHost/ActionExecutor.swift`.
- **open-skydive** (https://github.com/Valen-Team/open-skydive) — MIT License, Copyright (c) 2026 Valen-Team.
  - Adapted: localized macOS Dock (`com.apple.dock` / `程序坞`) and hardware cursor sprite (`kCGCursorWindowLevelKey`) window filtering (`isSystemOverlayOrCursorWindow`) in `macos-host/Sources/SkydiveHost/ScreenObserver.swift`.
- **localdive** (https://github.com/EschatiaLabs/localdive) — MIT License, Copyright (c) 2026 EschatiaLabs.
  - Adapted: localized system authorization dialog detection (`is_system_auth_dialog`) in `python/orchestrator.py`; non-loopback plaintext HTTP API key rejection (`validate_remote_endpoint_security`) and reasoning-model probe token budget in `python/vlm_brain.py`.
- **FlashCUA** (https://github.com/Pranjal2041/FlashCUA) — Copyright (c) 2026 Pranjal Aggarwal & Sean Welleck, Carnegie Mellon University (with internal customizations from `gitbfb/main` @ `0e33fe9`).
  - Integrated as an isolated optional execution engine: Rust QUIC+FEC transport (`native/livenet/`), C FFI bridge (`macos-host/Sources/CLiveNet/`), Swift streaming RIL/HEVC/overlay/execution engine (`macos-host/Sources/FlashCUAEngine/`), and standalone Python wire/RIL/OpenAI-bridge package (`python/flashcua/`). Note: upstream repository does not include a separate LICENSE file.

## MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
