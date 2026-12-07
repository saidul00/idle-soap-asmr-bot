"""
Idle Soap ASMR (games.midnite.isa) Automated Player via ADB + OpenCV/NumPy/Pillow.

Designed for 1080x2340 portrait screens (scales coordinates automatically if resolution differs).
Optimizes level & soap completion speed via:
  - Compact shell-loop tap bursts in the safe center slicing zone (~90%+ slicing duty cycle)
  - Skipping redundant `dumpsys` calls during active gameplay
  - Prioritizing Cut -> Speed -> Income cash upgrades (strictly rejecting magenta `> Free` ad pills)
  - Optimal Level-Up card selection (Add Layer when <8 slots; Merge when full; Refuse if ad-only)
  - Safe ad/redirect recovery via uiautomator Close/Skip lookup + BACK + am start
  - Optional Android Private DNS (`dns.adguard-dns.com`) toggle for non-root ad blocking
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np


REF_W = 1080
REF_H = 2340

GAME_PACKAGE = "games.midnite.isa"
GAME_ACTIVITY = "com.singular.unitybridge.SingularUnityActivity"
REMOTE_SCREEN_PATH = "/sdcard/soap_bot_screen.png"
REMOTE_MONKEY_PATH = "/sdcard/soap_bot_tap.mks"
ADGUARD_DNS = "dns.adguard-dns.com"
APP_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
BASE_DIR = APP_DIR
STATE_FILE = os.path.join(APP_DIR, "bot_state.json")
STUCK_ADS_DIR = os.path.join(APP_DIR, "stuck_ads")
AUTOCLICKER_MASK_PATH = (
    os.path.join(BUNDLE_DIR, "autoclicker_mask.png")
    if os.path.exists(os.path.join(BUNDLE_DIR, "autoclicker_mask.png"))
    else os.path.join(APP_DIR, "autoclicker_mask.png")
)
_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


@dataclass
class CardOption:
    """Represents a detected free Level-Up card choice."""

    cx: int
    cy: int
    is_free: bool
    is_add_layer: bool
    icon_white_ratio: float


def resolve_adb_path() -> str:
    """Prefers bundled offline adb or modern Android SDK platform-tools adb over legacy PATH adb."""
    for base in (APP_DIR, BUNDLE_DIR):
        bundled_adb = os.path.join(base, "adb", "adb.exe")
        if os.path.exists(bundled_adb):
            return bundled_adb
    local_app = os.environ.get("LOCALAPPDATA", "")
    sdk_adb = os.path.join(local_app, "Android", "Sdk", "platform-tools", "adb.exe") if local_app else ""
    if sdk_adb and os.path.exists(sdk_adb):
        return sdk_adb
    return "adb"


def list_adb_devices(adb_path: Optional[str] = None) -> List[Tuple[str, str]]:
    """Returns connected ADB targets as [(serial, state), ...] without flashing a console window."""
    adb_bin = adb_path or resolve_adb_path()
    try:
        subprocess.run(
            [adb_bin, "start-server"],
            capture_output=True,
            text=True,
            timeout=8.0,
            creationflags=_SUBPROCESS_FLAGS,
        )
        res = subprocess.run(
            [adb_bin, "devices"],
            capture_output=True,
            text=True,
            timeout=8.0,
            creationflags=_SUBPROCESS_FLAGS,
        )
        devices: List[Tuple[str, str]] = []
        for ln in res.stdout.splitlines()[1:]:
            parts = ln.strip().split()
            if len(parts) >= 2:
                devices.append((parts[0], parts[1]))
        return devices
    except Exception:
        return []


_CLOSE_LABEL_RE = re.compile(
    r"^(?:close(?:\s+ad)?|skip(?:\s+(?:ad|video))?|dismiss(?:\s+ad)?|no\s+thanks|not\s+now|[x×✕✖╳])$"
)


def _points_near(a: Tuple[int, int], b: Tuple[int, int], tol: int = 26) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def find_ui_close_in_xml(
    xml_text: str,
    img_bgr: Optional[np.ndarray] = None,
    allow_top_left_unlabeled: bool = False,
    blocked_pts: Optional[List[Tuple[int, int]]] = None,
    allow_unlabeled: bool = True,
) -> Optional[Tuple[int, int]]:
    """
    Finds a Close/Skip button in a uiautomator XML hierarchy:
      1) Clickable nodes with explicit close/skip/dismiss/X labels anywhere on screen
      2) Non-clickable TextView/View nodes with exact close/skip/X text anywhere on screen
         (e.g. WebView mid-screen "Close" links/buttons)
      3) Unlabeled top-right (and optional top-left) native corner close overlays
    """
    if "<hierarchy" not in xml_text:
        return None
    root = ET.fromstring(xml_text[xml_text.index("<hierarchy"):])
    sw, sh = (img_bgr.shape[1], img_bgr.shape[0]) if img_bgr is not None else (REF_W, REF_H)
    tol = max(24, int(round(26 * sw / REF_W)))
    blocked = blocked_pts or []

    def is_blocked(pt: Tuple[int, int]) -> bool:
        return any(_points_near(pt, bp, tol=tol) for bp in blocked)

    clickable_labeled: List[Tuple[int, int]] = []
    text_labeled: List[Tuple[int, int]] = []
    vending_close: List[Tuple[int, int]] = []
    unlabeled_right: List[Tuple[int, int, int, int]] = []
    unlabeled_left: List[Tuple[int, int, int, int]] = []

    def has_visible_content(x1: int, y1: int, x2: int, y2: int) -> bool:
        if img_bgr is None:
            return True
        patch = img_bgr[max(0, y1):min(sh, y2), max(0, x1):min(sw, x2)]
        return patch.size == 0 or float(patch.std()) >= 2.0

    for node in root.iter("node"):
        pkg = node.attrib.get("package", "")
        if node.attrib.get("enabled", "true") != "true":
            continue
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.attrib.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        bw, bh = x2 - x1, y2 - y1
        if bw < 18 or bh < 18:
            continue
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        if not (0 <= cx <= sw and 0 <= cy <= sh):
            continue

        clickable = node.attrib.get("clickable", "false") == "true"
        txt = node.attrib.get("text", "").strip().lower()
        cd = node.attrib.get("content-desc", "").strip().lower()
        rid = node.attrib.get("resource-id", "").strip().lower()

        if pkg == "com.android.vending":
            if bw <= 600 and bh <= 220 and (
                (len(txt) <= 24 and bool(_CLOSE_LABEL_RE.match(txt)))
                or (len(cd) <= 24 and bool(_CLOSE_LABEL_RE.match(cd)))
            ):
                if not is_blocked((cx, cy)):
                    vending_close.append((cx, cy))
            continue

        if bw <= 600 and bh <= 220:
            label_match = (
                (len(txt) <= 24 and bool(_CLOSE_LABEL_RE.match(txt)))
                or (len(cd) <= 24 and bool(_CLOSE_LABEL_RE.match(cd)))
            )
            rid_match = (
                clickable
                and bw <= 320
                and any(k in rid for k in ("close", "skip", "dismiss"))
                and not any(k in rid for k in ("report", "feedback", "info", "privacy"))
            )
            if label_match or rid_match:
                if not is_blocked((cx, cy)) and has_visible_content(x1, y1, x2, y2):
                    (clickable_labeled if clickable else text_labeled).append((cx, cy))
                continue

        if clickable and 20 <= bw <= 220 and 20 <= bh <= 220:
            cls = node.attrib.get("class", "")
            if "WebView" not in cls and y2 <= 450:
                if y1 >= 40 and x1 >= 700:
                    unlabeled_right.append((x1, y1, x2, y2))
                elif allow_top_left_unlabeled and y1 >= 100 and x2 <= 220:
                    unlabeled_left.append((x1, y1, x2, y2))

    if clickable_labeled:
        return clickable_labeled[0]
    if text_labeled:
        return text_labeled[0]
    if vending_close:
        return vending_close[0]
    if not allow_unlabeled:
        return None

    for x1, y1, x2, y2 in unlabeled_right + unlabeled_left:
        pt = ((x1 + x2) // 2, (y1 + y2) // 2)
        if is_blocked(pt):
            continue
        if img_bgr is not None:
            patch = img_bgr[max(0, y1):min(sh, y2), max(0, x1):min(sw, x2)]
            if patch.size > 0 and float((patch.max(axis=2) > 190).mean()) < 0.02:
                continue
        return pt
    return None


class AdbClient:
    """Thin wrapper around ADB commands (auto-uses SDK adb 1.0.41+ when available)."""

    def __init__(self, serial: Optional[str] = None, adb_path: Optional[str] = None) -> None:
        self.adb_bin = adb_path or resolve_adb_path()
        self.serial = serial
        self.base_cmd = [self.adb_bin]
        if serial:
            self.base_cmd.extend(["-s", serial])
        self.local_screen = os.path.join(tempfile.gettempdir(), "soap_bot_screen.png")
        self._monkey_cfg: Optional[Tuple[int, int, int]] = None
        self._use_exec_out = (
            "platform-tools" in self.adb_bin.lower() or os.path.basename(os.path.dirname(self.adb_bin)).lower() == "adb"
        )

    def reconnect(self) -> bool:
        """Reconnects wireless ADB target if the server restarted or Wi-Fi dropped."""
        if not self.serial or ":" not in self.serial:
            return False
        try:
            res = subprocess.run(
                [self.adb_bin, "connect", self.serial],
                capture_output=True,
                text=True,
                timeout=10.0,
                creationflags=_SUBPROCESS_FLAGS,
            )
            ok = "connected to" in res.stdout.lower()
            print(f"[ADB] Reconnect {self.serial}: {res.stdout.strip()}", flush=True)
            if ok:
                # Re-verify exec-out works after reconnect
                self._use_exec_out = (
                    "platform-tools" in self.adb_bin.lower()
                    or os.path.basename(os.path.dirname(self.adb_bin)).lower() == "adb"
                )
                self._monkey_cfg = None
            return ok
        except Exception as exc:
            print(f"[ADB] Reconnect failed: {exc}", flush=True)
            return False

    def run(self, args: List[str], timeout: float = 15.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.base_cmd + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_SUBPROCESS_FLAGS,
        )

    def get_resumed_activity(self) -> str:
        """Returns the current top resumed activity record (joining wrapped lines)."""
        try:
            res = self.run(["shell", "dumpsys", "activity", "activities"], timeout=8.0)
            lines = res.stdout.splitlines()
            for idx, line in enumerate(lines):
                if "topResumedActivity=" in line or "ResumedActivity:" in line:
                    nxt = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
                    combined = f"{line.strip()} {nxt}"
                    if " u0 " in combined or "ActivityRecord{" in combined:
                        return combined
        except Exception:
            pass
        return ""

    def get_media_volume(self) -> Optional[int]:
        """Reads current Android media volume (STREAM_MUSIC=3)."""
        try:
            res = self.run(["shell", "cmd", "media_session", "volume", "--stream", "3", "--get"], timeout=5.0)
            m = re.search(r"volume is\s+(\d+)", res.stdout)
            if m:
                return int(m.group(1))
        except Exception:
            pass
        return None

    def set_media_volume(self, vol: int) -> None:
        """Sets Android media volume (STREAM_MUSIC=3)."""
        try:
            self.run(["shell", "cmd", "media_session", "volume", "--stream", "3", "--set", str(int(vol))], timeout=5.0)
        except Exception:
            pass

    def set_cool_game_mode(self, enable: bool = True) -> None:
        """Caps game rendering at 25 FPS and 0.4x scale via Android GameManagerService to cut heat & power."""
        if enable:
            self.run(["shell", "cmd", "game", "set", "--fps", "25", "--downscale", "0.4", GAME_PACKAGE], timeout=6.0)
            print("[COOL] Set game mode: 25 FPS + 0.4x downscale", flush=True)
        else:
            self.run(["shell", "cmd", "game", "reset", GAME_PACKAGE], timeout=6.0)
            print("[COOL] Reset game mode to default", flush=True)

    def get_battery_temp_c(self) -> Optional[float]:
        """Reads battery temperature in Celsius via lightweight filtered `dumpsys battery`."""
        try:
            res = self.run(["shell", "dumpsys battery | grep -m1 temperature"], timeout=5.0)
            m = re.search(r"temperature:\s*(\d+)", res.stdout)
            if m:
                return int(m.group(1)) / 10.0
        except Exception:
            pass
        return None
    def set_private_dns(self, hostname: Optional[str]) -> None:
        """Sets Android Private DNS (`hostname` for ad-blocking, or None to restore opportunistic)."""
        if hostname:
            self.run(["shell", "settings", "put", "global", "private_dns_mode", "hostname"], timeout=6.0)
            self.run(["shell", "settings", "put", "global", "private_dns_specifier", hostname], timeout=6.0)
            print(f"[DNS] Enabled Private DNS: {hostname}", flush=True)
        else:
            self.run(["shell", "settings", "put", "global", "private_dns_mode", "opportunistic"], timeout=6.0)
            self.run(["shell", "settings", "delete", "global", "private_dns_specifier"], timeout=6.0)
            print("[DNS] Restored Private DNS to opportunistic", flush=True)

    def capture_screen(self) -> Optional[np.ndarray]:
        """Captures device screen to BGR numpy array (via exec-out on SDK adb, or screencap+pull)."""
        try:
            if self._use_exec_out:
                raw = subprocess.run(
                    self.base_cmd + ["exec-out", "screencap", "-p"],
                    capture_output=True,
                    timeout=10.0,
                    creationflags=_SUBPROCESS_FLAGS,
                )
                if raw.returncode == 0 and raw.stdout:
                    arr = np.frombuffer(raw.stdout, dtype=np.uint8)
                    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    if img is not None:
                        return img
                self._use_exec_out = False

            res = self.run(["shell", "screencap", "-p", REMOTE_SCREEN_PATH], timeout=10.0)
            if res.returncode != 0:
                return None
            pull = self.run(["pull", REMOTE_SCREEN_PATH, self.local_screen], timeout=10.0)
            if pull.returncode != 0 or not os.path.exists(self.local_screen):
                return None
            return cv2.imread(self.local_screen, cv2.IMREAD_COLOR)
        except Exception as exc:
            print(f"[WARN] screencap failed: {exc}", flush=True)
            return None

    def tap(self, x: int, y: int) -> None:
        try:
            self.run(["shell", "input", "tap", str(int(x)), str(int(y))], timeout=8.0)
        except Exception as exc:
            print(f"[WARN] tap({x},{y}) failed: {exc}", flush=True)

    def back(self) -> None:
        try:
            self.run(["shell", "input", "keyevent", "4"], timeout=8.0)
        except Exception as exc:
            print(f"[WARN] back() failed: {exc}", flush=True)

    def bring_game_to_front(self) -> None:
        try:
            self.run(["shell", "am", "start", "-n", f"{GAME_PACKAGE}/{GAME_ACTIVITY}"], timeout=10.0)
        except Exception as exc:
            print(f"[WARN] bring_game_to_front() failed: {exc}", flush=True)

    def find_ui_close_point(
        self,
        img_bgr: Optional[np.ndarray] = None,
        allow_top_left_unlabeled: bool = False,
        blocked_pts: Optional[List[Tuple[int, int]]] = None,
        allow_unlabeled: bool = True,
    ) -> Optional[Tuple[int, int]]:
        """Dumps UI hierarchy via uiautomator in a single shell round-trip and resolves close buttons."""
        try:
            res = self.run(
                ["shell", "uiautomator dump /sdcard/soap_ui.xml >/dev/null 2>&1 && cat /sdcard/soap_ui.xml"],
                timeout=6.0,
            )
            return find_ui_close_in_xml(
                res.stdout,
                img_bgr=img_bgr,
                allow_top_left_unlabeled=allow_top_left_unlabeled,
                blocked_pts=blocked_pts,
                allow_unlabeled=allow_unlabeled,
            )
        except Exception:
            pass
        return None

    def tap_burst(self, center: Tuple[int, int], count: int, delay_ms: int = 40) -> None:
        """
        Executes `count` rapid taps using Android's `monkey` script injector with
        configurable `UserWait(delay_ms)` to balance slice throughput and device heat,
        falling back to `input tap` if monkey fails.
        """
        cx, cy = int(center[0]), int(center[1])
        cfg = (cx, cy, int(delay_ms))
        if self._monkey_cfg != cfg:
            script_body = (
                f"type= user\\ncount= 1\\nspeed= 1.0\\nstart data >>\\n"
                f"Tap({cx},{cy})\\nUserWait({int(delay_ms)})\\n"
            )
            prep = self.run(["shell", f"printf '{script_body}' > {REMOTE_MONKEY_PATH}"], timeout=8.0)
            if prep.returncode == 0:
                self._monkey_cfg = cfg

        if self._monkey_cfg == cfg:
            try:
                res = self.run(
                    ["shell", "monkey", "-f", REMOTE_MONKEY_PATH, str(int(count))],
                    timeout=max(20.0, count * (delay_ms + 30) / 1000.0),
                )
                if res.returncode == 0 and "Events injected" in res.stdout:
                    return
            except subprocess.TimeoutExpired:
                print("[WARN] monkey burst timed out, continuing...", flush=True)
                return

        # Fallback: compact `input tap` shell loop
        pairs = max(1, count // 2)
        script = (
            f"i=0; while [ $i -lt {pairs} ]; do "
            f"input tap {cx} {cy}; input tap {cx + 25} {cy - 20}; "
            f"i=$((i+1)); done"
        )
        try:
            self.run(["shell", script], timeout=max(20.0, count * 0.4))
        except subprocess.TimeoutExpired:
            print("[WARN] fallback tap burst timed out, continuing...", flush=True)


def scale_pt(x: int, y: int, w: int, h: int) -> Tuple[int, int]:
    return int(round(x * w / REF_W)), int(round(y * h / REF_H))


def region_mean_rgb(img_bgr: np.ndarray, x1: int, y1: int, x2: int, y2: int) -> Tuple[float, float, float]:
    """Returns mean (R, G, B) over a clamped rectangle."""
    h, w = img_bgr.shape[:2]
    rx1, ry1 = max(0, min(x1, w - 1)), max(0, min(y1, h - 1))
    rx2, ry2 = max(rx1 + 1, min(x2, w)), max(ry1 + 1, min(y2, h))
    patch = img_bgr[ry1:ry2, rx1:rx2]
    b, g, r = patch.mean(axis=(0, 1))
    return float(r), float(g), float(b)


def is_magenta_ad(r: float, g: float, b: float) -> bool:
    """Detects the bright magenta `> Free` / `> Take` rewarded ad pill color."""
    return r > 195 and g < 110 and b > 175


def is_prev_soap_available(img_bgr: np.ndarray) -> bool:
    """Checks if the `Previous Soap` button (x=165, y=470) is visible and bright blue."""
    h, w = img_bgr.shape[:2]
    pr, pg, pb = region_mean_rgb(img_bgr, *scale_pt(25, 455, w, h), *scale_pt(75, 490, w, h))
    return pb > 210 and 100 < pg < 190 and pr < 65


def is_next_soap_present(img_bgr: np.ndarray) -> bool:
    """Checks if the `Next Soap` pill (unlocked blue or locked gray) is visible."""
    h, w = img_bgr.shape[:2]
    lr, lg, lb = region_mean_rgb(img_bgr, *scale_pt(780, 460, w, h), *scale_pt(830, 505, w, h))
    is_blue = (lb > 210 and 100 < lg < 190 and lr < 65)
    is_gray = (max(lr, lg, lb) - min(lr, lg, lb) < 25 and 115 < lr < 185)
    return is_blue or is_gray


def is_main_game_hud(img_bgr: np.ndarray) -> bool:
    """Fast check for the main Idle Soap HUD across all soaps (including Soap #1 where Previous Soap is hidden)."""
    h, w = img_bgr.shape[:2]
    cr, cg, cb = region_mean_rgb(img_bgr, *scale_pt(180, 98, w, h), *scale_pt(290, 108, w, h))
    has_cash_pill = min(cr, cg, cb) > 215 and (max(cr, cg, cb) - min(cr, cg, cb) < 35)
    return has_cash_pill and (is_prev_soap_available(img_bgr) or is_next_soap_present(img_bgr))


def is_level_up_popup(img_bgr: np.ndarray) -> bool:
    """Detects both 2-card and 3-card Level-Up modal overlays (even with bubbles/sunbursts)."""
    h, w = img_bgr.shape[:2]
    # Top background is bright frosted cyan/white (sunburst rays can raise R up to ~245)
    tr, tg, tb = region_mean_rgb(img_bgr, *scale_pt(490, 95, w, h), *scale_pt(590, 125, w, h))
    has_frosted_top = (tb > 195 and tg > 190)

    def is_gray_refuse(x1: int, y1: int, x2: int, y2: int) -> bool:
        rr, rg, rb = region_mean_rgb(img_bgr, *scale_pt(x1, y1, w, h), *scale_pt(x2, y2, w, h))
        return 105 < rr < 185 and 130 < rg < 205 and 130 < rb < 205 and abs(rg - rr) < 45

    has_refuse_center = is_gray_refuse(460, 1955, 620, 2005)
    has_refuse_right = is_gray_refuse(680, 1955, 800, 2005)

    # Check if `Take` (teal) or `> Take` (magenta) pills exist along y=1430..1490
    y1 = int(round(1430 * h / REF_H))
    y2 = int(round(1490 * h / REF_H))
    row = cv2.cvtColor(img_bgr[y1:y2, :], cv2.COLOR_BGR2RGB)
    teal_mask = (row[:, :, 0] < 55) & (row[:, :, 1] > 170) & (row[:, :, 2] > 200)
    magenta_mask = (row[:, :, 0] > 200) & (row[:, :, 1] < 105) & (row[:, :, 2] > 190)
    has_take_buttons = (teal_mask.sum() + magenta_mask.sum()) > int(0.03 * w * (y2 - y1))

    return has_take_buttons and (has_refuse_center or has_refuse_right or has_frosted_top)


def count_filled_soap_slots(img_bgr: np.ndarray) -> int:
    """Counts how many of the 8 `Current Soap Situation` slots appear filled."""
    h, w = img_bgr.shape[:2]
    slot_coords = [
        (210, 555), (210, 625), (210, 695),
        (460, 555), (460, 625), (460, 695),
        (710, 555), (710, 625),
    ]
    filled = 0
    for sx, sy in slot_coords:
        cx, cy = scale_pt(sx, sy, w, h)
        r, g, b = region_mean_rgb(img_bgr, cx - 8, cy - 8, cx + 8, cy + 8)
        if min(r, g, b) < 235:
            filled += 1
    return filled


def load_bot_state() -> Dict[str, object]:
    """Loads persisted soap progression state so restarts resume where left off."""
    default: Dict[str, object] = {"rewind_verified": False, "current_soap": 1, "completed_soaps": 0}
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                default.update(data)
    except Exception:
        pass
    return default


def save_bot_state(state: Dict[str, object]) -> None:
    """Persists soap progression state atomically."""
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as exc:
        print(f"[WARN] failed to save state: {exc}", flush=True)


def find_level_up_cards(img_bgr: np.ndarray, include_ad: bool = False) -> List[CardOption]:
    """Finds Level-Up card options (cyan `Take` free cards and optionally magenta `> Take` ad cards)."""
    h, w = img_bgr.shape[:2]
    y1 = int(round(1425 * h / REF_H))
    y2 = int(round(1495 * h / REF_H))
    x_min = int(round(30 * w / REF_W))
    x_max = int(round(1055 * w / REF_W))
    band_rgb = cv2.cvtColor(img_bgr[y1:y2, :], cv2.COLOR_BGR2RGB)
    min_width = max(50, int(110 * w / REF_W))
    cy = int(round(1460 * h / REF_H))

    def scan_mask(mask: np.ndarray, is_free: bool) -> List[CardOption]:
        col_hits = mask.sum(axis=0) > int(0.35 * (y2 - y1))
        found: List[CardOption] = []
        start = None
        for x in range(x_min, x_max):
            if col_hits[x] and start is None:
                start = x
            elif not col_hits[x] and start is not None:
                if x - start >= min_width:
                    opt = _inspect_card_at(img_bgr, (start + x) // 2, cy)
                    opt.is_free = is_free
                    found.append(opt)
                start = None
        if start is not None and x_max - start >= min_width:
            opt = _inspect_card_at(img_bgr, (start + x_max) // 2, cy)
            opt.is_free = is_free
            found.append(opt)
        return found

    teal_mask = ((band_rgb[:, :, 0] < 55) & (band_rgb[:, :, 1] > 170) & (band_rgb[:, :, 2] > 200)).astype(np.uint8)
    options = scan_mask(teal_mask, is_free=True)
    if include_ad:
        mag_mask = ((band_rgb[:, :, 0] > 195) & (band_rgb[:, :, 1] < 110) & (band_rgb[:, :, 2] > 175)).astype(np.uint8)
        options.extend(scan_mask(mag_mask, is_free=False))
    options.sort(key=lambda c: c.cx)
    return options


def _inspect_card_at(img_bgr: np.ndarray, cx: int, cy: int) -> CardOption:
    h, w = img_bgr.shape[:2]
    hy1 = int(round(925 * h / REF_H))
    hy2 = int(round(965 * h / REF_H))
    hr, hg, hb = region_mean_rgb(img_bgr, cx - 50, hy1, cx + 50, hy2)
    is_add_layer = (hb > 200 and hr > 165 and hg < hr - 15 and hb > hr)

    iy1 = int(round(1040 * h / REF_H))
    iy2 = int(round(1210 * h / REF_H))
    ix1, ix2 = max(0, cx - int(110 * w / REF_W)), min(w, cx + int(110 * w / REF_W))
    icon_patch = cv2.cvtColor(img_bgr[iy1:iy2, ix1:ix2], cv2.COLOR_BGR2RGB)
    white_ratio = float(((icon_patch[:, :, 0] > 240) & (icon_patch[:, :, 1] > 240) & (icon_patch[:, :, 2] > 240)).mean())

    return CardOption(
        cx=cx,
        cy=cy,
        is_free=True,
        is_add_layer=is_add_layer,
        icon_white_ratio=white_ratio,
    )


def choose_optimal_card(
    img_bgr: np.ndarray, prefer_tier3_ad: bool = False
) -> Tuple[Tuple[int, int], bool, str]:
    """
    Selects the Level-Up card choice (or Refuse if none exist).
    When 3 options appear and `prefer_tier3_ad` is enabled, picks the 3rd option (rightmost card)
    and flags it as ad-gated when magenta `> Take`. Otherwise prioritizes free `Merge`, then `Add Layer`.
    """
    h, w = img_bgr.shape[:2]
    cards = find_level_up_cards(img_bgr, include_ad=prefer_tier3_ad)
    if not cards:
        # In 3-card layout with magenta Re-roll on bottom-left (x=200..420), Refuse is on the right (x~740)
        lr, lg, lb = region_mean_rgb(img_bgr, *scale_pt(220, 1955, w, h), *scale_pt(380, 1995, w, h))
        rr, rg, rb = region_mean_rgb(img_bgr, *scale_pt(680, 1955, w, h), *scale_pt(800, 2005, w, h))
        has_reroll_left = is_magenta_ad(lr, lg, lb)
        has_refuse_right = (105 < rr < 195 and 130 < rg < 220 and 130 < rb < 220 and abs(rg - rr) < 45)
        if has_reroll_left or has_refuse_right:
            return scale_pt(740, 1980, w, h), False, "Refuse (no free cards, 3-card layout)"
        return scale_pt(540, 1980, w, h), False, "Refuse (no free cards)"

    filled_slots = count_filled_soap_slots(img_bgr)
    if prefer_tier3_ad and len(cards) >= 3:
        best = cards[-1]
        is_ad = not best.is_free
        tag = "Ad" if is_ad else "Free"
        return (
            (best.cx, best.cy),
            is_ad,
            f"Take Tier-3 option card at ({best.cx}, {best.cy}) [{tag}, slots={filled_slots}/8]",
        )

    free_cards = [c for c in cards if c.is_free]
    pool = free_cards if free_cards else cards

    def score(card: CardOption) -> Tuple[int, float]:
        # Merge cards directly advance toward TierToUnlockNextSoap & free 2 slots
        type_pref = 0 if card.is_add_layer else 1
        return (type_pref, card.icon_white_ratio)

    best = max(pool, key=score)
    is_ad = not best.is_free
    label = "Add Layer" if best.is_add_layer else "Merge/Upgrade"
    tag = "Ad" if is_ad else "free"
    return (best.cx, best.cy), is_ad, f"Take {tag} '{label}' card at ({best.cx}, {best.cy}) [slots={filled_slots}/8]"


def is_next_soap_unlocked(img_bgr: np.ndarray) -> bool:
    """Checks if the `Next Soap` button (x=905, y=470) is bright blue (unlocked)."""
    h, w = img_bgr.shape[:2]
    lr, lg, lb = region_mean_rgb(img_bgr, *scale_pt(780, 460, w, h), *scale_pt(830, 505, w, h))
    rr, rg, rb = region_mean_rgb(img_bgr, *scale_pt(970, 460, w, h), *scale_pt(1020, 505, w, h))
    left_blue = (lb > 210 and 100 < lg < 190 and lr < 65)
    right_blue = (rb > 210 and 100 < rg < 190 and rr < 65)
    return left_blue and right_blue


def is_soap_100_percent(img_bgr: np.ndarray) -> bool:
    """
    Checks that the current soap is 100% completed via either:
      1) Top `Soap #` bar right end (x=642..660, y=255..272) being lime green ~(121, 252, 0), OR
      2) Bottom `Soap Completed` bar (y=1565..1615) being pure green (0, 255, 0).
    """
    h, w = img_bgr.shape[:2]
    rr, rg, rb = region_mean_rgb(img_bgr, *scale_pt(642, 255, w, h), *scale_pt(660, 272, w, h))
    top_done = (rg > 180 and rr < 160 and rb < 60 and (rg - rb) > 140)

    bl_r, bl_g, bl_b = region_mean_rgb(img_bgr, *scale_pt(300, 1565, w, h), *scale_pt(360, 1615, w, h))
    br_r, br_g, br_b = region_mean_rgb(img_bgr, *scale_pt(720, 1565, w, h), *scale_pt(780, 1615, w, h))
    bottom_done = (bl_g > 210 and bl_r < 40 and bl_b < 40 and br_g > 210 and br_r < 40 and br_b < 40)
    return top_done or bottom_done


def _load_autoclicker_mask() -> Optional[np.ndarray]:
    if os.path.exists(AUTOCLICKER_MASK_PATH):
        img = cv2.imread(AUTOCLICKER_MASK_PATH, cv2.IMREAD_GRAYSCALE)
        if img is not None:
            return (img > 127).astype(np.float32)
    return None


_AUTOCLICKER_MASK = _load_autoclicker_mask()


def is_autoclicker_boost(img_bgr: np.ndarray, pill_cy: int) -> bool:
    """Detects the redundant `Auto-clicker` boost card above `pill_cy` (corr >= 0.70 vs <= 0.46)."""
    if _AUTOCLICKER_MASK is None:
        return False
    h, w = img_bgr.shape[:2]
    sx = w / REF_W
    sy = h / REF_H
    x1 = max(0, int(round(38 * sx)))
    x2 = min(w, int(round(182 * sx)))
    y1 = max(0, pill_cy - int(round(164 * sy)))
    y2 = max(y1 + 10, pill_cy - int(round(40 * sy)))
    roi_gray = cv2.cvtColor(img_bgr[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    roi = (roi_gray > 220).astype(np.float32)

    tpl = _AUTOCLICKER_MASK
    if abs(sx - 1.0) > 0.02 or abs(sy - 1.0) > 0.02:
        tw = max(16, int(round(tpl.shape[1] * sx)))
        th = max(16, int(round(tpl.shape[0] * sy)))
        tpl = (cv2.resize(tpl, (tw, th)) > 0.5).astype(np.float32)

    if roi.shape[0] <= tpl.shape[0] or roi.shape[1] <= tpl.shape[1]:
        return False
    res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, _ = cv2.minMaxLoc(res)
    return float(max_val) >= 0.70


def find_free_boost(
    img_bgr: np.ndarray, include_rewarded: bool = False, start_slot: int = 0
) -> Optional[Tuple[int, int, int, bool]]:
    """
    Scans the left-side boost column (x=45..80, y=560..1360) for full-height (~85px)
    magenta `> Free` boost pills (ignoring ~26px active-timer card fragments) or
    non-ad green/blue coupon pills, skipping redundant `Auto-clicker` boosts.
    Returns `(cx, cy, slot_idx, is_rewarded_ad)`.
    """
    h, w = img_bgr.shape[:2]
    x1, x2 = int(round(45 * w / REF_W)), int(round(80 * w / REF_W))
    y_top, y_bot = int(round(560 * h / REF_H)), int(round(1360 * h / REF_H))
    col_rgb = cv2.cvtColor(img_bgr[y_top:y_bot, x1:x2], cv2.COLOR_BGR2RGB)
    min_pill_h = max(25, int(round(50 * h / REF_H)))

    detected: List[Tuple[int, int, bool]] = []
    if include_rewarded:
        mag = (col_rgb[:, :, 0] > 195) & (col_rgb[:, :, 1] < 110) & (col_rgb[:, :, 2] > 175)
        ys = np.where(mag.mean(axis=1) > 0.5)[0] + y_top
        runs: List[List[int]] = []
        for y in ys:
            if not runs or int(y) > runs[-1][1] + 5:
                runs.append([int(y), int(y)])
            else:
                runs[-1][1] = int(y)
        for a, b in runs:
            if (b - a) >= min_pill_h:
                cy = (a + b) // 2
                if is_autoclicker_boost(img_bgr, cy):
                    continue
                detected.append((scale_pt(110, 0, w, h)[0], cy, True))

    # Also detect non-magenta coupon/free pills at standard card positions
    for py_ref in (754, 982, 1211):
        cx, cy = scale_pt(110, py_ref, w, h)
        if is_autoclicker_boost(img_bgr, cy):
            continue
        pr, pg, pb = region_mean_rgb(img_bgr, *scale_pt(45, py_ref - 10, w, h), *scale_pt(75, py_ref + 10, w, h))
        if not is_magenta_ad(pr, pg, pb):
            hr, hg, hb = region_mean_rgb(img_bgr, *scale_pt(55, py_ref - 100, w, h), *scale_pt(155, py_ref - 80, w, h))
            if hr > 185 and hb > 95 and hg < 110:
                if (pg > 165 and pr < 70) or (pb > 200 and pr < 70 and pg > 110):
                    detected.append((cx, cy, False))

    if not detected:
        return None

    # Prefer coupon/free pills first, otherwise cycle through detected rewarded boosts
    for cx, cy, is_rv in detected:
        if not is_rv:
            return cx, cy, 0, False

    idx = start_slot % len(detected)
    cx, cy, is_rv = detected[idx]
    return cx, cy, idx, is_rv


def is_level_up_bar_ready(img_bgr: np.ndarray) -> bool:
    """Checks if the `Level Up` progress bar (y=1585) is full yellow."""
    h, w = img_bgr.shape[:2]
    lr, lg, lb = region_mean_rgb(img_bgr, *scale_pt(300, 1565, w, h), *scale_pt(360, 1615, w, h))
    rr, rg, rb = region_mean_rgb(img_bgr, *scale_pt(720, 1565, w, h), *scale_pt(780, 1615, w, h))
    left_yellow = (lr > 220 and lg > 190 and lb < 50)
    right_yellow = (rr > 220 and rg > 190 and rb < 50)
    return left_yellow and right_yellow


_UPGRADE_SLOTS: Tuple[Tuple[str, int], ...] = (
    ("Cut", 215),
    ("Income", 540),
    ("Speed", 865),
)


def inspect_upgrade_cards(img_bgr: np.ndarray) -> Dict[str, Tuple[str, Tuple[int, int]]]:
    """
    Inspects Cut, Income, and Speed upgrade pills and returns {name: (status, (cx, cy))},
    where status is 'cash' (green border + white interior), 'ad' (magenta `> Free`), or 'locked' (gray).
    """
    h, w = img_bgr.shape[:2]
    cards: Dict[str, Tuple[str, Tuple[int, int]]] = {}
    for name, cx_ref in _UPGRADE_SLOTS:
        br, bg, bb = region_mean_rgb(img_bgr, *scale_pt(cx_ref - 40, 1910, w, h), *scale_pt(cx_ref + 40, 1913, w, h))
        b2r, b2g, b2b = region_mean_rgb(img_bgr, *scale_pt(cx_ref - 40, 1994, w, h), *scale_pt(cx_ref + 40, 1997, w, h))
        ir, ig, ib = region_mean_rgb(img_bgr, *scale_pt(cx_ref - 50, 1916, w, h), *scale_pt(cx_ref + 50, 1920, w, h))
        lr, lg, lb = region_mean_rgb(img_bgr, *scale_pt(cx_ref - 50, 1982, w, h), *scale_pt(cx_ref + 50, 1986, w, h))
        pt = scale_pt(cx_ref, 1955, w, h)

        if (
            is_magenta_ad(ir, ig, ib)
            or is_magenta_ad(lr, lg, lb)
            or is_magenta_ad(br, bg, bb)
            or is_magenta_ad(b2r, b2g, b2b)
        ):
            cards[name] = ("ad", pt)
            continue

        has_top_green = (bg > 160 and br < 85 and bb < 130 and (bg - br) > 100)
        has_bot_green = (b2g > 160 and b2r < 85 and b2b < 130 and (b2g - b2r) > 100)
        has_white_pill = (min(ir, ig, ib) > 230 and min(lr, lg, lb) > 230)
        cards[name] = ("cash" if (has_top_green and has_bot_green and has_white_pill) else "locked", pt)
    return cards


def find_all_affordable_upgrades(img_bgr: np.ndarray) -> Dict[str, Tuple[int, int]]:
    """Returns {name: (cx, cy)} for every cash-affordable Cut/Income/Speed pill (strictly rejecting ads)."""
    return {name: pt for name, (status, pt) in inspect_upgrade_cards(img_bgr).items() if status == "cash"}


def find_affordable_upgrade(
    img_bgr: np.ndarray, priority_order: Optional[List[str]] = None
) -> Optional[Tuple[str, Tuple[int, int]]]:
    """Returns the first affordable Cut/Income/Speed cash upgrade pill according to `priority_order`."""
    affordable = find_all_affordable_upgrades(img_bgr)
    order = priority_order if priority_order is not None else [n for n, _ in _UPGRADE_SLOTS]
    for name in order:
        if name in affordable:
            return name, affordable[name]
    return None


def select_balanced_upgrade(
    img_bgr: np.ndarray,
    counts: Dict[str, int],
    next_idx: int = 0,
    wait_since: Optional[float] = None,
    now: Optional[float] = None,
    max_hold_s: float = 25.0,
    allow_ad: bool = False,
    ad_ready: bool = False,
    max_lead: int = 2,
) -> Tuple[Optional[Tuple[str, Tuple[int, int], bool]], Optional[float], Optional[str]]:
    """
    Keeps Cut, Income, and Speed leveling equally:
    1) Always buys a cash-affordable upgrade whose count is at `min_count`.
    2) If a lagging (`min_count`) slot is stuck on magenta `> Free` and `allow_ad and ad_ready`,
       selects that `> Free` upgrade ad so it never freezes 10+ levels behind.
    3) Holds cash (and caps lead at `max_lead`) rather than endlessly advancing Cut/Income
       while Speed (or another lagging slot) needs cash or ad catch-up.
    """
    cards = inspect_upgrade_cards(img_bgr)
    ts = time.monotonic() if now is None else now
    names = [n for n, _ in _UPGRADE_SLOTS]
    rotated = [names[(next_idx + i) % len(names)] for i in range(len(names))]
    min_cnt = min(int(counts.get(n, 0)) for n in names)
    max_cnt = max(int(counts.get(n, 0)) for n in names)

    # 1. Prefer cash upgrade on any slot at min_count
    for name in rotated:
        if int(counts.get(name, 0)) == min_cnt and cards[name][0] == "cash":
            return (name, cards[name][1], False), None, None

    lagging = [n for n in rotated if int(counts.get(n, 0)) == min_cnt]

    # 2. If a lagging slot is showing magenta `> Free`, use rewarded ad when allowed & cooled down
    if allow_ad and ad_ready:
        for name in lagging:
            if cards[name][0] == "ad":
                if max_cnt > min_cnt or (wait_since is not None and (ts - wait_since) >= 4.0):
                    return (name, cards[name][1], True), None, None

    # 3. Hold cash if only ahead upgrades are cash-affordable, respecting max_lead
    cash_slots = [n for n in rotated if cards[n][0] == "cash"]
    if not cash_slots:
        # Even if no cash slot is green, start wait timer when an ad slot exists at equal count
        if allow_ad and any(cards[n][0] == "ad" for n in lagging):
            return None, (ts if wait_since is None else wait_since), None
        return None, None, None

    new_wait = ts if wait_since is None else wait_since
    if wait_since is None:
        return None, new_wait, lagging[0]

    hold_limit = 60.0 if not allow_ad else max_hold_s
    if (ts - wait_since) >= hold_limit:
        for name in sorted(cash_slots, key=lambda n: (int(counts.get(n, 0)), rotated.index(n))):
            if allow_ad and (int(counts.get(name, 0)) - min_cnt) >= max_lead:
                continue
            return (name, cards[name][1], False), None, None

    return None, new_wait, None


def _build_x_template() -> np.ndarray:
    """Builds a zero-mean 36x36 diagonal X template invariant to dark/light backgrounds."""
    tpl = np.zeros((36, 36), dtype=np.float32)
    cv2.line(tpl, (7, 7), (28, 28), 1.0, 3)
    cv2.line(tpl, (28, 7), (7, 28), 1.0, 3)
    tpl -= tpl.mean()
    return tpl


def _build_skip_template() -> np.ndarray:
    """Builds a zero-mean 36x36 `>|` skip-icon template (play triangle + vertical bar)."""
    tpl = np.zeros((36, 36), dtype=np.float32)
    tri = np.array([[7, 7], [7, 29], [22, 18]], dtype=np.int32)
    cv2.fillConvexPoly(tpl, tri, 1.0)
    cv2.rectangle(tpl, (24, 7), (28, 29), 1.0, -1)
    tpl -= tpl.mean()
    return tpl


def _build_chevron_template() -> np.ndarray:
    """Builds a zero-mean 36x36 `>>` fast-forward skip template."""
    tpl = np.zeros((36, 36), dtype=np.float32)
    for dx in (0, 10):
        cv2.line(tpl, (7 + dx, 9), (16 + dx, 18), 1.0, 3)
        cv2.line(tpl, (7 + dx, 27), (16 + dx, 18), 1.0, 3)
    tpl -= tpl.mean()
    return tpl


def _build_arrow_template() -> np.ndarray:
    """Builds a zero-mean 36x36 `-->` right-arrow skip template."""
    tpl = np.zeros((36, 36), dtype=np.float32)
    cv2.line(tpl, (6, 18), (27, 18), 1.0, 3)
    cv2.line(tpl, (19, 10), (28, 18), 1.0, 3)
    cv2.line(tpl, (19, 26), (28, 18), 1.0, 3)
    tpl -= tpl.mean()
    return tpl


_X_TEMPLATE = _build_x_template()
_SKIP_TEMPLATE = _build_skip_template()
_CHEVRON_TEMPLATE = _build_chevron_template()
_ARROW_TEMPLATE = _build_arrow_template()


def _match_corner_template(
    gray: np.ndarray,
    tpl: np.ndarray,
    rois: List[Tuple[str, Tuple[int, int], Tuple[int, int]]],
    w: int,
    h: int,
    sizes: Tuple[int, ...],
) -> Tuple[float, Optional[Tuple[int, int]]]:
    best_corr = 0.0
    best_pt: Optional[Tuple[int, int]] = None
    scale = w / REF_W
    for _, (x1, y1), (x2, y2) in rois:
        roi = gray[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
        if roi.shape[0] < 50 or roi.shape[1] < 50:
            continue
        for base_sz in sizes:
            sz = max(18, int(round(base_sz * scale)))
            if roi.shape[0] <= sz or roi.shape[1] <= sz:
                continue
            k = cv2.resize(tpl, (sz, sz))
            res = cv2.matchTemplate(roi, k, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(np.abs(res))
            if max_val > best_corr:
                best_corr = max_val
                best_pt = (x1 + max_loc[0] + sz // 2, y1 + max_loc[1] + sz // 2)
    return best_corr, best_pt


def _is_isolated_arrow(gray: np.ndarray, pt: Tuple[int, int], w: int, h: int) -> bool:
    """Rejects CTA buttons like 'Open Google Play ->' that have text immediately left of the arrow."""
    px, py = pt
    sx = w / REF_W
    sy = h / REF_H
    x1 = max(0, int(round(px - 180 * sx)))
    x2 = max(x1 + 10, int(round(px - 42 * sx)))
    y1 = max(0, int(round(py - 18 * sy)))
    y2 = min(h, int(round(py + 18 * sy)))
    strip = gray[y1:y2, x1:x2]
    return strip.size > 0 and float(strip.std()) < 25.0


def find_visual_skip_point(img_bgr: np.ndarray, allow_top_left: bool = False) -> Optional[Tuple[int, int]]:
    """Detects `>|`, `>>`, and isolated `-->` skip buttons in top ad corners (y <= 270)."""
    h, w = img_bgr.shape[:2]
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    rois = [("TR", scale_pt(890, 95, w, h), scale_pt(1070, 275, w, h))]
    if allow_top_left:
        rois.append(("TL", scale_pt(10, 95, w, h), scale_pt(190, 275, w, h)))

    for tpl, thresh, check_iso in (
        (_SKIP_TEMPLATE, 0.67, False),
        (_CHEVRON_TEMPLATE, 0.67, False),
        (_ARROW_TEMPLATE, 0.72, True),
    ):
        corr, pt = _match_corner_template(gray, tpl, rois, w, h, (24, 28, 36, 44))
        if corr >= thresh and pt is not None:
            if check_iso and not _is_isolated_arrow(gray, pt, w, h):
                continue
            return pt
    return None


def find_visual_ad_close_point(
    img_bgr: np.ndarray, allow_top_left: bool = True, min_corr: float = 0.65, check_skip: bool = True
) -> Optional[Tuple[int, int]]:
    """
    Detects dark-on-light and light-on-dark `X` close buttons and `>|` / `>>` / `-->` skip icons
    in top ad corners (y <= 275) via normalized cross-correlation.
    """
    h, w = img_bgr.shape[:2]
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)

    rois = [("TR", scale_pt(890, 95, w, h), scale_pt(1070, 275, w, h))]
    if allow_top_left:
        rois.append(("TL", scale_pt(10, 95, w, h), scale_pt(190, 275, w, h)))

    x_corr, x_pt = _match_corner_template(gray, _X_TEMPLATE, rois, w, h, (28, 36, 46))
    if x_corr >= min_corr and x_pt is not None:
        return x_pt

    if check_skip:
        return find_visual_skip_point(img_bgr, allow_top_left=allow_top_left)

    return None


def save_stuck_ad_diagnostic(adb: AdbClient, img_bgr: Optional[np.ndarray], tag: str) -> None:
    """Saves screenshot and uiautomator hierarchy for diagnosing nuanced stuck ads."""
    try:
        os.makedirs(STUCK_ADS_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        if img_bgr is not None:
            cv2.imwrite(os.path.join(STUCK_ADS_DIR, f"{stamp}_{tag}.png"), img_bgr)
        dump = adb.run(["shell", "uiautomator", "dump", "/sdcard/soap_ui_diag.xml"], timeout=6.0)
        if dump.returncode == 0:
            cat = adb.run(["shell", "cat", "/sdcard/soap_ui_diag.xml"], timeout=6.0)
            with open(os.path.join(STUCK_ADS_DIR, f"{stamp}_{tag}.xml"), "w", encoding="utf-8") as fh:
                fh.write(cat.stdout)
        print(f"[DIAG] Saved stuck ad diagnostics under {STUCK_ADS_DIR}", flush=True)
    except Exception:
        pass


def _active_blocked_pts(
    state: Dict[str, Any], key_prefix: str, now: Optional[float] = None
) -> List[Tuple[int, int]]:
    ts = time.monotonic() if now is None else now
    blocked_key = f"blocked_{key_prefix}"
    entries = state.get(blocked_key, [])
    active: List[Tuple[Tuple[int, int], float]] = []
    pts: List[Tuple[int, int]] = []
    for item in entries:
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], (int, float)):
            if ts < float(item[1]):
                active.append((item[0], float(item[1])))
                pts.append(item[0])
        elif isinstance(item, tuple):
            active.append((item, ts + 12.0))
            pts.append(item)
    state[blocked_key] = active
    return pts


def _record_tap_attempt(
    state: Dict[str, Any],
    pt: Tuple[int, int],
    key_prefix: str,
    max_repeats: int,
    tol: int,
    cooldown_s: float = 12.0,
) -> None:
    """Temporarily cools down a repeatedly tapped ad coordinate if consecutive taps fail to exit."""
    now = time.monotonic()
    last_key = f"last_{key_prefix}_pt"
    rep_key = f"{key_prefix}_repeat"
    blocked_key = f"blocked_{key_prefix}"
    last_pt = state.get(last_key)
    rep = (int(state.get(rep_key, 0)) + 1) if (last_pt is not None and _points_near(pt, last_pt, tol=tol)) else 1
    state[last_key] = pt
    state[rep_key] = rep
    if rep >= max_repeats:
        _active_blocked_pts(state, key_prefix, now=now)
        blocked = state.setdefault(blocked_key, [])
        if not any(_points_near(pt, bp, tol=tol) for bp, _ in blocked):
            blocked.append((pt, now + cooldown_s))
            state[rep_key] = 0


def handle_non_game_screen(
    adb: AdbClient,
    img_bgr: Optional[np.ndarray],
    ad_wait_ticks: int,
    outside_ticks: int,
    expecting_rewarded_ad: bool = False,
    ad_state: Optional[Dict[str, Any]] = None,
) -> Tuple[int, int]:
    """Handles interstitial/rewarded ad activities or external redirects with motion-aware watchdog."""
    state = ad_state if ad_state is not None else {}
    tol = max(24, int(round(26 * (img_bgr.shape[1] / REF_W)))) if img_bgr is not None else 26
    now = time.monotonic()
    blocked_vis = _active_blocked_pts(state, "vis", now=now)
    blocked_ui = _active_blocked_pts(state, "ui", now=now)

    activity = adb.get_resumed_activity()
    if activity and " u0 " in activity and GAME_PACKAGE not in activity:
        outside_ticks += 1
        print(f"[NAV] Outside game ({activity.split()[0]}); sending BACK", flush=True)
        adb.back()
        if outside_ticks >= 2:
            adb.bring_game_to_front()
            outside_ticks = 0
        time.sleep(1.0)
        return ad_wait_ticks, outside_ticks

    outside_ticks = 0
    if activity and GAME_PACKAGE in activity and GAME_ACTIVITY not in activity:
        ad_wait_ticks += 1
        ad_start_ts = float(state.setdefault("ad_start_ts", now))
        ad_elapsed = now - ad_start_ts

        # Track whether the ad video/animation is still actively changing pixels
        last_motion_ts = float(state.setdefault("last_motion_ts", now))
        if img_bgr is not None:
            thumb = cv2.resize(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY), (64, 128))
            prev_thumb = state.get("prev_thumb")
            if prev_thumb is not None and float(np.abs(thumb.astype(np.int16) - prev_thumb.astype(np.int16)).mean()) > 2.5:
                last_motion_ts = now
                state["last_motion_ts"] = last_motion_ts
            state["prev_thumb"] = thumb
        stagnant_s = now - last_motion_ts

        # Fast recovery if an ad activity crashed/rendered solid black for >= 6s
        if ad_wait_ticks >= 3 and ad_elapsed >= 6.0 and img_bgr is not None:
            if int(img_bgr.max()) < 25 or float(img_bgr.std()) < 4.0:
                print("[AD] Blank/black crashed ad detected; relaunching game cleanly", flush=True)
                adb.run(["shell", "am", "force-stop", GAME_PACKAGE], timeout=6.0)
                time.sleep(0.5)
                adb.bring_game_to_front()
                state.clear()
                time.sleep(3.5)
                return 0, 0

        if ad_wait_ticks == 1:
            kind = "rewarded ad" if expecting_rewarded_ad else "ad"
            print(f"[AD] Waiting for {kind} to finish...", flush=True)
            if expecting_rewarded_ad and img_bgr is not None:
                skip_pt = find_visual_skip_point(img_bgr, allow_top_left=False)
                if skip_pt is not None and not any(_points_near(skip_pt, bp, tol=tol) for bp in blocked_vis):
                    print(f"[AD] Tapping skip icon at {skip_pt}", flush=True)
                    _record_tap_attempt(state, skip_pt, "vis", max_repeats=2, tol=tol)
                    adb.tap(*skip_pt)
                    time.sleep(0.9)
                    return ad_wait_ticks, 0

        # 1) Query rendered UI tree FIRST (from ~2.5s+) so 5s Close/Skip buttons (incl. mid-screen
        #    and accidental Play Store bottom-sheet overlays) are closed right at render time.
        if ad_wait_ticks >= 2:
            allow_unlabeled = ad_elapsed >= (12.0 if expecting_rewarded_ad else 2.5)
            allow_tl_unlabeled = ad_elapsed >= (18.0 if expecting_rewarded_ad else 5.0)
            ui_close = adb.find_ui_close_point(
                img_bgr,
                allow_top_left_unlabeled=allow_tl_unlabeled,
                blocked_pts=blocked_ui,
                allow_unlabeled=allow_unlabeled,
            )
            if ui_close:
                print(f"[AD] Tapping UI close/skip button at {ui_close}", flush=True)
                _record_tap_attempt(state, ui_close, "ui", max_repeats=3, tol=tol)
                adb.tap(*ui_close)
                time.sleep(0.9)
                return ad_wait_ticks, 0

        # 2) Fallback visual X / skip detector once 5s mark approaches (or right away on interstitials)
        if ad_wait_ticks >= 2 and img_bgr is not None and (not expecting_rewarded_ad or ad_elapsed >= 4.5):
            vis_close = find_visual_ad_close_point(
                img_bgr,
                allow_top_left=(not expecting_rewarded_ad or ad_elapsed >= 4.5),
                check_skip=True,
            )
            if vis_close and not any(_points_near(vis_close, bp, tol=tol) for bp in blocked_vis):
                print(f"[AD] Tapping visual skip/close icon at {vis_close}", flush=True)
                _record_tap_attempt(state, vis_close, "vis", max_repeats=2, tol=tol)
                adb.tap(*vis_close)
                time.sleep(0.9)
                return ad_wait_ticks, 0

        # 3) Motion-aware wall-clock watchdog (never interrupts 45-60s rewarded videos prematurely)
        diag_thresh = 65.0 if expecting_rewarded_ad else 28.0
        if ad_elapsed >= diag_thresh and not state.get("diag_saved"):
            save_stuck_ad_diagnostic(adb, img_bgr, "stuck_ad")
            state["diag_saved"] = True

        probe_start = 72.0 if expecting_rewarded_ad else 34.0
        probe_idx = int(state.get("probe_idx", 0))
        if (
            probe_idx < 3
            and ad_elapsed >= (probe_start + 4.0 * probe_idx)
            and (not expecting_rewarded_ad or stagnant_s >= 6.0 or ad_elapsed >= 80.0)
            and img_bgr is not None
        ):
            h, w = img_bgr.shape[:2]
            corner_pts = [scale_pt(995, 175, w, h), scale_pt(67, 168, w, h), scale_pt(986, 254, w, h)]
            pt = corner_pts[probe_idx]
            state["probe_idx"] = probe_idx + 1
            print(f"[AD] Watchdog probing standard corner close at {pt}", flush=True)
            adb.tap(*pt)
            time.sleep(0.9)
            return ad_wait_ticks, 0

        relaunch_thresh = 90.0 if expecting_rewarded_ad else 48.0
        if ad_elapsed >= relaunch_thresh and (not expecting_rewarded_ad or stagnant_s >= 10.0 or ad_elapsed >= 105.0):
            print(f"[AD] Watchdog: ad deadlocked >{int(ad_elapsed)}s; relaunching game cleanly", flush=True)
            adb.run(["shell", "am", "force-stop", GAME_PACKAGE], timeout=6.0)
            time.sleep(0.5)
            adb.bring_game_to_front()
            state.clear()
            time.sleep(3.5)
            return 0, 0

        last_back_ts = float(state.get("last_back_ts", 0.0))
        back_start = 48.0 if expecting_rewarded_ad else 12.0
        if ad_elapsed >= back_start and (now - last_back_ts) >= 4.5:
            state["last_back_ts"] = now
            print("[AD] Sending BACK keyevent to dismiss ad", flush=True)
            adb.back()

        time.sleep(0.9)
        return ad_wait_ticks, 0

    # In-game modal/transition (e.g. star wipe or "VIDEO NOT FOUND" dialog); dismiss if stuck
    ad_wait_ticks += 1
    if ad_wait_ticks >= 5:
        print("[UI] Unknown in-game dialog; sending BACK", flush=True)
        adb.back()
        ad_wait_ticks = 0
    time.sleep(0.7)
    return ad_wait_ticks, 0


def is_golden_soap_active(img_bgr: np.ndarray) -> bool:
    """Detects Golden Soap boost via gold pixel fraction in the soap center (bubble/text resilient)."""
    h, w = img_bgr.shape[:2]
    x1, y1 = scale_pt(400, 800, w, h)
    x2, y2 = scale_pt(750, 1180, w, h)
    roi = cv2.cvtColor(img_bgr[y1:y2, x1:x2], cv2.COLOR_BGR2RGB)
    r = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    b = roi[:, :, 2].astype(np.int16)
    gold_mask = (r > 190) & (g > 135) & (b < 110) & ((r - b) > 105)
    return float(gold_mask.mean()) >= 0.30


def run_bot(
    max_cycles: int = 0,
    burst_taps: int = 160,
    advance_soap: bool = True,
    max_temp_c: float = 43.0,
    cool_mode: bool = True,
    rewind_prev: Optional[bool] = None,
    watch_boosts: bool = False,
    serial: Optional[str] = None,
    mute_always: bool = True,
    stop_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    status_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    def wait_or_stop(seconds: float) -> bool:
        if stop_event is not None:
            return stop_event.wait(seconds)
        time.sleep(seconds)
        return False

    def emit_status(run_state: str) -> None:
        if status_cb is None:
            return
        try:
            status_cb(
                {
                    "state": run_state,
                    "cycle": cycle,
                    "temp_c": temp_c,
                    "current_soap": int(state.get("current_soap", 1)),
                    "completed_soaps": int(state.get("completed_soaps", 0)),
                }
            )
        except Exception:
            pass

    adb = AdbClient(serial=serial)
    subprocess.run(
        [adb.adb_bin, "start-server"],
        capture_output=True,
        text=True,
        timeout=10.0,
        creationflags=_SUBPROCESS_FLAGS,
    )
    if serial and ":" in serial:
        subprocess.run(
            [adb.adb_bin, "connect", serial],
            capture_output=True,
            text=True,
            timeout=10.0,
            creationflags=_SUBPROCESS_FLAGS,
        )
    state_res = adb.run(["get-state"], timeout=8.0)
    if "device" not in state_res.stdout:
        dev_res = subprocess.run(
            [adb.adb_bin, "devices"],
            capture_output=True,
            text=True,
            timeout=8.0,
            creationflags=_SUBPROCESS_FLAGS,
        )
        online_devices = [ln for ln in dev_res.stdout.splitlines() if "\tdevice" in ln]
        if not online_devices:
            print("[ERROR] No online ADB device connected.", file=sys.stderr, flush=True)
            if stop_event is not None:
                return
            sys.exit(1)

    if cool_mode:
        adb.set_cool_game_mode(True)
    if mute_always:
        adb.set_media_volume(0)
        print("[AUDIO] Media volume locked at 0", flush=True)

    state = load_bot_state()
    saved_counts = state.get("upgrade_counts", {})
    upgrade_counts: Dict[str, int] = {
        n: int(saved_counts.get(n, 0)) if isinstance(saved_counts, dict) else 0
        for n, _ in _UPGRADE_SLOTS
    }
    if upgrade_counts:
        base_cnt = min(upgrade_counts.values())
        upgrade_counts = {k: v - base_cnt for k, v in upgrade_counts.items()}
    next_upgrade_idx = int(state.get("next_upgrade_idx", 0)) % len(_UPGRADE_SLOTS)
    upgrade_wait_since: Optional[float] = None
    upgrade_hold_logged: Optional[str] = None
    pending_ad_upgrade: Optional[str] = None
    upgrade_ad_retry_after = 0.0

    def record_upgrade(name: str) -> None:
        nonlocal upgrade_counts, next_upgrade_idx
        slot_names = [n for n, _ in _UPGRADE_SLOTS]
        upgrade_counts[name] = upgrade_counts.get(name, 0) + 1
        base_cnt = min(upgrade_counts.values())
        upgrade_counts = {k: v - base_cnt for k, v in upgrade_counts.items()}
        next_upgrade_idx = (slot_names.index(name) + 1) % len(slot_names)
        state["upgrade_counts"] = upgrade_counts
        state["next_upgrade_idx"] = next_upgrade_idx
        save_bot_state(state)
    if rewind_prev is None:
        should_rewind = not bool(state.get("rewind_verified", False))
    else:
        should_rewind = rewind_prev

    print(
        f"[BOT] Connected to ADB device. Starting thermal-managed auto-player "
        f"(burst={burst_taps}, max_temp={max_temp_c:.1f}C, rewind_prev={should_rewind}, "
        f"saved_soap=#{state.get('current_soap', 1)}, watch_boosts={watch_boosts})...",
        flush=True,
    )
    cycle = 0
    ad_wait_ticks = 0
    outside_ticks = 0
    ad_state: Dict[str, Any] = {}
    levelup_retry_after = 0.0
    levelup_misses = 0
    last_boost_tap = 0.0
    expecting_rewarded_ad = False
    next_boost_slot = 0
    temp_c: Optional[float] = adb.get_battery_temp_c()
    cooling_pause = False
    rewind_done = not should_rewind
    saved_media_vol: Optional[int] = None
    capture_failures = 0

    def restore_audio() -> None:
        nonlocal saved_media_vol
        if mute_always:
            return
        if saved_media_vol is not None:
            adb.set_media_volume(saved_media_vol)
            print(f"[AUDIO] Restored media volume to {saved_media_vol}", flush=True)
            saved_media_vol = None

    def mute_for_ad() -> None:
        nonlocal saved_media_vol
        if mute_always:
            cur = adb.get_media_volume()
            if cur is not None and cur != 0:
                adb.set_media_volume(0)
                print("[AUDIO] Re-muted media volume to 0", flush=True)
            return
        if saved_media_vol is None:
            cur = adb.get_media_volume()
            if cur is not None and cur > 0:
                saved_media_vol = cur
                adb.set_media_volume(0)
                print(f"[AUDIO] Muted ad audio (saved vol={saved_media_vol})", flush=True)

    try:
        was_paused = False
        while max_cycles <= 0 or cycle < max_cycles:
            if stop_event is not None and stop_event.is_set():
                break
            if pause_event is not None and pause_event.is_set():
                if not was_paused:
                    print("[BOT] Paused.", flush=True)
                    was_paused = True
                emit_status("paused")
                if wait_or_stop(0.25):
                    break
                continue
            if was_paused:
                print("[BOT] Resumed.", flush=True)
                was_paused = False

            cycle += 1
            if cycle % 5 == 0 or cooling_pause:
                measured = adb.get_battery_temp_c()
                if measured is not None:
                    temp_c = measured

            emit_status("cooling" if cooling_pause else "running")

            if temp_c is not None:
                if temp_c >= max_temp_c:
                    cooling_pause = True
                elif cooling_pause and temp_c <= (max_temp_c - 1.5):
                    cooling_pause = False

            if cooling_pause and rewind_done:
                print(
                    f"[COOL] Battery at {temp_c:.1f}C (>= {max_temp_c:.1f}C); "
                    f"resting 15s until <= {max_temp_c - 1.5:.1f}C...",
                    flush=True,
                )
                if wait_or_stop(15.0):
                    break
                continue

            img = adb.capture_screen()
            if img is None:
                capture_failures += 1
                if capture_failures >= 2:
                    adb.reconnect()
                    capture_failures = 0
                time.sleep(1.0)
                continue
            capture_failures = 0

            h, w = img.shape[:2]

            # 1. Level-Up card pop-up check (picks Tier-3 option with ad when watch_boosts=True)
            if is_level_up_popup(img):
                restore_audio()
                ad_wait_ticks = 0
                outside_ticks = 0
                ad_state.clear()
                levelup_retry_after = 0.0
                levelup_misses = 0
                pt, is_ad_card, desc = choose_optimal_card(img, prefer_tier3_ad=watch_boosts)
                expecting_rewarded_ad = is_ad_card
                if is_ad_card:
                    ad_state["ad_start_ts"] = time.monotonic()
                print(f"[CYCLE {cycle}] Level-Up popup -> {desc}", flush=True)
                adb.tap(*pt)
                time.sleep(1.8 if is_ad_card else 0.6)
                continue

            # 2. Verify we are on the main game HUD; otherwise handle ads/redirects safely
            if not is_main_game_hud(img):
                levelup_misses = 0
                mute_for_ad()
                ad_wait_ticks, outside_ticks = handle_non_game_screen(
                    adb,
                    img,
                    ad_wait_ticks,
                    outside_ticks,
                    expecting_rewarded_ad=expecting_rewarded_ad,
                    ad_state=ad_state,
                )
                continue

            restore_audio()
            prev_ad_ticks = ad_wait_ticks
            ad_wait_ticks = 0
            outside_ticks = 0
            ad_state.clear()
            if pending_ad_upgrade is not None:
                if prev_ad_ticks >= 1:
                    record_upgrade(pending_ad_upgrade)
                    print(
                        f"[CYCLE {cycle}] Credited '{pending_ad_upgrade}' (> Free ad) -> counts={upgrade_counts}",
                        flush=True,
                    )
                    upgrade_ad_retry_after = time.monotonic() + 8.0
                else:
                    upgrade_ad_retry_after = time.monotonic() + 20.0
                pending_ad_upgrade = None
                expecting_rewarded_ad = False
            elif expecting_rewarded_ad:
                # Just returned from a boost rewarded ad: clear cooldown so remaining slots stack immediately!
                expecting_rewarded_ad = False
                last_boost_tap = 0.0

            # 2b. Only rewind to earlier soaps if not already verified/saved in bot_state.json
            if not rewind_done:
                if is_prev_soap_available(img):
                    px, py = scale_pt(165, 470, w, h)
                    print(f"[CYCLE {cycle}] Rewinding to previous soap at ({px}, {py})", flush=True)
                    adb.tap(px, py)
                    time.sleep(1.2)
                    continue
                rewind_done = True
                state["rewind_verified"] = True
                state["current_soap"] = 1
                save_bot_state(state)
                print(f"[CYCLE {cycle}] Reached earliest soap; scanning forward for first unfinished soap", flush=True)

            # 3. Next Soap unlocked check (ONLY advance when current soap is also 100% done)
            if advance_soap and is_next_soap_unlocked(img) and is_soap_100_percent(img):
                nx, ny = scale_pt(905, 470, w, h)
                cur_soap = int(state.get("current_soap", 1))
                state["completed_soaps"] = max(int(state.get("completed_soaps", 0)), cur_soap)
                state["current_soap"] = cur_soap + 1
                state["rewind_verified"] = True
                save_bot_state(state)
                print(
                    f"[CYCLE {cycle}] Soap #{cur_soap} 100% & Next Soap unlocked! "
                    f"Advancing to Soap #{state['current_soap']} at ({nx}, {ny})",
                    flush=True,
                )
                adb.tap(nx, ny)
                levelup_misses = 0
                levelup_retry_after = 0.0
                time.sleep(1.0)
                continue

            # 4. Level Up button & upgrades are locked while Golden Soap boost is active
            now = time.monotonic()
            golden_active = is_golden_soap_active(img)
            if (
                not golden_active
                and now >= levelup_retry_after
                and is_level_up_bar_ready(img)
            ):
                lx, ly = scale_pt(540, 1585, w, h)
                print(f"[CYCLE {cycle}] Level Up bar full! Tapping ({lx}, {ly})", flush=True)
                adb.tap(lx, ly)
                levelup_misses += 1
                # Back off 12s if tapping Level Up leaves us on HUD (e.g. locked during boost)
                backoff = 3.0 if levelup_misses <= 1 else 12.0
                levelup_retry_after = time.monotonic() + backoff
                time.sleep(1.1)
                continue

            # 5. Balanced upgrade check (keeps Cut, Income, Speed equal; uses > Free ad for lagging slots)
            if not golden_active:
                upgrade, upgrade_wait_since, hold_name = select_balanced_upgrade(
                    img,
                    counts=upgrade_counts,
                    next_idx=next_upgrade_idx,
                    wait_since=upgrade_wait_since,
                    now=now,
                    allow_ad=watch_boosts,
                    ad_ready=(now >= upgrade_ad_retry_after),
                )
                if upgrade is not None:
                    name, (ux, uy), is_ad_upg = upgrade
                    upgrade_hold_logged = None
                    if is_ad_upg:
                        pending_ad_upgrade = name
                        expecting_rewarded_ad = True
                        upgrade_ad_retry_after = now + 8.0
                        ad_state["ad_start_ts"] = now
                        print(
                            f"[CYCLE {cycle}] Watching lagging '{name}' (> Free) upgrade ad at ({ux}, {uy})",
                            flush=True,
                        )
                        adb.tap(ux, uy)
                        time.sleep(1.8)
                        continue
                    record_upgrade(name)
                    print(
                        f"[CYCLE {cycle}] Buying balanced '{name}' upgrade at ({ux}, {uy}) -> counts={upgrade_counts}",
                        flush=True,
                    )
                    adb.tap(ux, uy)
                    time.sleep(0.05)
                    continue
                if hold_name is not None and hold_name != upgrade_hold_logged:
                    upgrade_hold_logged = hold_name
                    print(f"[CYCLE {cycle}] Holding cash for lagging '{hold_name}' upgrade", flush=True)
            else:
                upgrade_wait_since = None
                upgrade_hold_logged = None

            # 6. Left-side boost stacking (coupons always; rewarded ads when --watch-boosts is enabled)
            boost_ready = (now - last_boost_tap) >= 8.0
            boost = find_free_boost(img, include_rewarded=(watch_boosts and boost_ready), start_slot=next_boost_slot)
            if boost is not None:
                bx, by, slot_idx, is_rv = boost
                next_boost_slot = (slot_idx + 1) % 3
                last_boost_tap = now
                expecting_rewarded_ad = is_rv
                kind = "rewarded ad boost" if is_rv else "ad-free boost"
                print(f"[CYCLE {cycle}] Stacking {kind} (slot {slot_idx + 1}) at ({bx}, {by})", flush=True)
                adb.tap(bx, by)
                time.sleep(1.8 if is_rv else 0.4)
                continue

            # 6. Smooth proportional thermal-aware soap-slicing burst
            center = scale_pt(630, 1040, w, h)
            if temp_c is not None and temp_c >= (max_temp_c - 2.0):
                eff_burst = min(burst_taps, 95)
                delay_ms = 85
                rest_s = 2.8
                mode_tag = f"warm {temp_c:.1f}C, ~10Hz"
            elif temp_c is not None and temp_c >= (max_temp_c - 3.5):
                eff_burst = min(burst_taps, 130)
                delay_ms = 62
                rest_s = 1.8
                mode_tag = f"steady {temp_c:.1f}C, ~14Hz"
            else:
                eff_burst = burst_taps
                delay_ms = 48
                rest_s = 1.2
                temp_str = f"{temp_c:.1f}C" if temp_c is not None else "n/a"
                mode_tag = f"cool {temp_str}, ~18Hz"

            print(f"[CYCLE {cycle}] Slicing soap ({eff_burst} taps @ {mode_tag})", flush=True)
            adb.tap_burst(center, eff_burst, delay_ms=delay_ms)
            if wait_or_stop(rest_s):
                break

    except KeyboardInterrupt:
        print("\n[BOT] Stopped by user.", flush=True)
    finally:
        restore_audio()
        emit_status("stopped")


def main() -> None:
    parser = argparse.ArgumentParser(description="Idle Soap ASMR Auto-Player")
    parser.add_argument("--serial", type=str, default=None, help="ADB device serial (e.g. 10.130.56.62:38645)")
    parser.add_argument("--cycles", type=int, default=0, help="Max loop cycles (0 = run continuously)")
    parser.add_argument("--burst", type=int, default=160, help="Taps per slicing burst")
    parser.add_argument("--max-temp", type=float, default=43.0, help="Battery temp (C) to pause for cooling")
    parser.add_argument("--no-cool-mode", action="store_true", help="Disable 30 FPS / 0.5x downscale game mode")
    parser.add_argument("--reset-game-mode", action="store_true", help="Reset Android game mode to default and exit")
    parser.add_argument("--watch-boosts", action="store_true", help="Watch rewarded ads for left-side boosts")
    parser.add_argument("--restore-audio", action="store_true", help="Restore volume after ads instead of keeping 0")
    parser.add_argument("--rewind", action="store_true", help="Force rewind to Soap #1 even if state is saved")
    parser.add_argument("--no-rewind", action="store_true", help="Never rewind to earlier soaps")
    parser.add_argument("--no-next-soap", action="store_true", help="Do not auto-advance Next Soap")
    parser.add_argument("--adblock", action="store_true", help=f"Set Android Private DNS to {ADGUARD_DNS} before running")
    parser.add_argument("--restore-dns", action="store_true", help="Restore Android Private DNS to opportunistic")
    args = parser.parse_args()

    adb = AdbClient(serial=args.serial)
    if args.restore_dns:
        adb.set_private_dns(None)
        if not args.watch_boosts:
            return
    if args.reset_game_mode:
        adb.set_cool_game_mode(False)
        return
    if args.adblock:
        adb.set_private_dns(ADGUARD_DNS)

    rewind_arg: Optional[bool] = None
    if args.rewind:
        rewind_arg = True
    elif args.no_rewind:
        rewind_arg = False

    run_bot(
        max_cycles=args.cycles,
        burst_taps=args.burst,
        advance_soap=not args.no_next_soap,
        max_temp_c=args.max_temp,
        cool_mode=not args.no_cool_mode,
        rewind_prev=rewind_arg,
        watch_boosts=args.watch_boosts,
        serial=args.serial,
        mute_always=not args.restore_audio,
    )


if __name__ == "__main__":
    main()
