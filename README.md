# Idle Soap ASMR — Computer Vision & ADB Auto-Player

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![OpenCV](https://img.shields.io/badge/OpenCV-Computer%20Vision-5C3EE8?logo=opencv&logoColor=white)
![Android ADB](https://img.shields.io/badge/Android-ADB%20USB%20%26%20Wi--Fi-3DDC84?logo=android&logoColor=white)
![Platform](https://img.shields.io/badge/Windows-Standalone%20GUI%20%2B%20CLI-0078D6?logo=windows&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

An **offline, non-root Android automation & desktop bot** for **Idle Soap ASMR (`games.midnite.isa`)**, powered by **OpenCV + NumPy** screen analysis, **Android UI Accessibility hierarchy (`uiautomator`)** parsing, **`monkey` tap injection**, and **battery-temperature thermal throttling** — packaged with both a **standalone Windows Tkinter GUI (`IdleSoapBot.exe`)** and a **headless CLI**.

---

## Key Features

- **Zero-Root High-Throughput Slicing**: Uses Android's `monkey` input injector (`Tap` + `UserWait`) via ADB for sustained ~10–18 Hz burst tapping instead of slow single `input tap` spawns.
- **Thermal & Power Management**:
  - Configures Android `GameManagerService` (`cmd game set --fps 25 --downscale 0.4`) to dramatically lower GPU load, heat, and battery drain.
  - Monitors live battery temperature via `dumpsys battery` and smoothly scales tap rate/rest intervals across thermal bands, pausing automatically at `--max-temp` (default `43.0°C`) until cooled by `1.5°C`.
- **Smart Progression & Color-Validated Upgrades**:
  - **100% Soap Completion Gate**: Only advances to `Next Soap` when both the `Next Soap` button is unlocked and the soap progress indicator confirms `100%`, persisting progress in `bot_state.json`.
  - **Golden Soap Boost Guard**: Detects active Golden Soap via bubble-resilient gold pixel fraction (`>= 30%`) and skips both `Level Up` and `Cut`/`Income`/`Speed` upgrades while Golden Soap locks them.
  - **Equal Cash Upgrade Balancing**: Inspects pill border & white interior RGB values to buy `Cut`, `Income`, and `Speed` strictly with cash (rejecting magenta `> Free` ad pills), rotating in balanced `1:1:1` order and holding cash up to `18s` when a lagging upgrade needs a little more cash to catch up.
  - **Tier-3 Level-Up Card Selector**: Detects both 2-card and 3-card Level-Up popups; when **Watch Boost & Tier-3 Ads** is enabled on 3-option popups, selects the Tier-3 (rightmost) card, watches the rewarded ad, and returns cleanly.
  - **Boost Stacking Without Redundant Taps**: Template-matches against `autoclicker_mask.png` to skip redundant `Auto-clicker` cards while rotating through active boost slots.
- **Hybrid Render-Tree + Visual Ad Recovery**:
  - Checks Android's live view hierarchy (`uiautomator dump`) **first** after ~2.5s to catch rendered `Close`, `Close Ad`, `Skip`, `Dismiss`, `No thanks`, and `×` buttons anywhere on screen — including **mid-screen WebView `Close` links**, **5-second close options**, and accidental **Play Store bottom-sheet overlays** (while skipping unrendered `std < 2.0` placeholders).
  - Falls back to resolution-scaled, zero-mean OpenCV corner template matching (`X`, `>|`, `>>`, `-->`), puts repeated failed tap coordinates on a `12s` cooldown, auto-mutes media audio (`STREAM_MUSIC` = `0`), and runs a motion-aware watchdog that lets active 45–60s rewarded videos finish cleanly before probing or relaunching (`65s` diagnostics -> `72–80s` probes -> `90–105s` recovery).
- **Standalone Offline Windows App**: Bundles `soap_bot_gui.py` + `adb.exe` via PyInstaller (`--onedir --windowed`) so it runs offline with no Python or IDE needed.

---

## Architecture Overview

```mermaid
flowchart TD
    A["ADB Screen Capture<br/>(exec-out screencap -p / pull fallback)"] --> B{"Level-Up Popup?"}
    B -- Yes --> C["Pick Tier-3 Card (3-opt) / Best Free Merge/Layer"]
    B -- No --> D{"Main Game HUD?"}
    D -- No (Ad / Redirect) --> E["Mute Volume -> UI Tree Close First<br/>-> Visual Icon Fallback -> Wall-Clock Watchdog"]
    D -- Yes --> F{"100% Soap & Next Unlocked?"}
    F -- Yes --> G["Save bot_state.json & Advance Next Soap"]
    F -- No --> H["Check Golden Soap Active"]
    H --> I{"Level Up / Cash Upgrade Ready?<br/>(Skipped if Golden Active)"}
    I -- Yes --> J["Tap Level Up or Buy Coin-Only Cut/Income/Speed"]
    I -- No --> K{"Left-Side Boost Available?<br/>(Skip Auto-clicker)"}
    K -- Yes --> L["Stack Boost & Track Ad State"]
    K -- No --> M["Thermal-Scaled Monkey Tap Burst + Rest"]
```

---

## Requirements

- **OS**: Windows 10/11 (or Linux/macOS for CLI with `adb` on `PATH`)
- **Python**: `3.10+` (tested on `3.12.10`)
- **Android Device**: Non-rooted Android phone with **Developer Options** and **USB Debugging** (or **Wireless Debugging**) enabled
- **ADB**: Android SDK `platform-tools` (`1.0.41+` recommended for fast `exec-out screencap -p`)

Install Python dependencies:

```bash
pip install -r requirements.txt
```

---

## How to Use

### Option 1: Standalone Windows Desktop App (GUI)

Run directly from Python (no console window):

```bash
python soap_bot_gui.py
```

Or package a standalone offline `IdleSoapBot.exe` with PyInstaller:

```powershell
pyinstaller --noconfirm --clean --onedir --windowed --name IdleSoapBot --add-data "autoclicker_mask.png;." soap_bot_gui.py
```

Copy `adb.exe`, `AdbWinApi.dll`, `AdbWinUsbApi.dll`, and `libwinpthread-1.dll` from Android SDK `platform-tools` into an `adb/` subfolder next to `IdleSoapBot.exe` for a 100% portable offline bundle.

**In the GUI:**
1. Connect your phone over USB (with USB Debugging enabled) and click **Refresh** — or enter `IP:Port` (from Android Wireless Debugging) and click **Connect Wi-Fi**.
2. Keep the default recommended toggles:
   - **Watch Boost & Tier-3 Ads** (stacks boosts & selects Option 3 on 3-card Level-Up popups)
   - **Cool Mode (25 FPS / 0.4x)**
   - **Mute Media Volume (0)**
   - **Auto Next Soap (at 100%)**
3. Set **Burst Taps** (`160`) and **Max Temp (C)** (`43.0`), then click **Start Bot**.
4. Use **Pause** / **Resume**, **Stop**, or **Reset Game FPS** (restores default game FPS/resolution when done) anytime.

---

### Option 2: Headless CLI

```bash
# USB connection with rewarded boost & Tier-3 card ads enabled
python soap_bot.py --serial <DEVICE_SERIAL> --watch-boosts --burst 160 --max-temp 43.0

# Wireless ADB connection
python soap_bot.py --serial 192.168.1.50:38645 --watch-boosts

# Reset Android GameManager FPS/downscale back to phone defaults
python soap_bot.py --serial <DEVICE_SERIAL> --reset-game-mode
```

#### Useful CLI Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--serial` | `None` | ADB device serial or `IP:Port` for Wireless Debugging |
| `--burst` | `160` | Base taps per slicing burst (auto-scaled by battery temp) |
| `--max-temp` | `43.0` | Battery °C threshold to pause and cool down |
| `--watch-boosts` | `False` | Watch rewarded ads for left-side boosts & Tier-3 Level-Up cards |
| `--no-cool-mode` | `False` | Disable `25 FPS + 0.4x` Android game downscaling |
| `--restore-audio` | `False` | Restore previous media volume after ads instead of locking at `0` |
| `--rewind` / `--no-rewind` | Auto | Force rewind to Soap `#1` or rely on saved `bot_state.json` |
| `--no-next-soap` | `False` | Stay on the current soap without auto-advancing at `100%` |
| `--cycles` | `0` | Stop after `N` loop iterations (`0` = run continuously) |
| `--reset-game-mode` | `False` | Reset Android GameManager override for `games.midnite.isa` and exit |

---

## Project Structure

```text
├── soap_bot.py            # Core OpenCV/NumPy vision, ADB client, UI close parser & thermal loop
├── soap_bot_gui.py        # Tkinter desktop GUI + PyInstaller smoke-test / CLI entrypoints
├── autoclicker_mask.png   # Binary icon template used to skip redundant Auto-clicker boosts
├── requirements.txt       # Runtime & packaging dependencies
├── .gitignore             # Excludes APKs, debug captures, builds & local runtime state
└── LICENSE                # MIT License
```

> **Disclaimer**: Provided for educational, computer-vision, and UI-automation showcase purposes on your own device.
