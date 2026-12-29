# Companion Patches

This directory stores standalone patches for upstream companion tooling used alongside AstrBot-Iris.

## `astrbot-launcher-v0.3.16-windows-webview-tray-memory.patch`

- **Upstream repository**: `AstrBotDevs/astrbot-launcher`
- **Base tag / commit**: `v0.3.16` (`8958a3a`)
- **Platform**: Windows (Tauri + WebView2)

### What it changes

- Adds `src-tauri/src/windows_webview.rs` and hooks `lib.rs` / `setup.rs` so hiding the main window to the Windows system tray (including autostart hide) calls `ICoreWebView2Controller::SetIsVisible(false)`.
- After 65 seconds of continuous hidden state (leaving room for the WebUI's 60 s cleanup timer), lowers `ICoreWebView2_19::SetMemoryUsageTargetLevel` to `LOW` without suspending scripts, navigating away, or disposing the controller.
- Restores `NORMAL` memory target and controller visibility when the window is reopened, guarded by a generation counter against hide/show races.
- Adds unit tests covering continuous-hidden gating and graceful fallback when `ICoreWebView2_19` memory hints are unavailable.

### Usage

Inside a checkout of `AstrBotDevs/astrbot-launcher` at tag `v0.3.16`:

```bash
git checkout v0.3.16
git am /path/to/astrbot-launcher-v0.3.16-windows-webview-tray-memory.patch
# Or apply without creating a commit:
# git apply /path/to/astrbot-launcher-v0.3.16-windows-webview-tray-memory.patch
```

Run the Rust unit tests for the new lifecycle state machine:

```bash
cargo test --manifest-path src-tauri/Cargo.toml windows_webview
```
