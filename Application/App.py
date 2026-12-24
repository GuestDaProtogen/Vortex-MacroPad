# -*- coding: utf-8 -*-
"""
Vortex Macro Pad - desktop driver (PySide6)

Serial protocol (115200 baud, one command per line):
  PC  -> pad : MET:<title>|<artist>|<vuL>|<vuR>|<volume>|<elapsed>|<total>
               VU:<vuL>|<vuR>                                      VU levels 0-8, sent as soon as they're measured
                                                                   (only to firmware that answered VER:2 or later)
               VER                                                 ask for the firmware's protocol version
               CFG:<appMode>|<k1>|<k2>|<k3>|<k4>|<rgbMode>|<r>|<g>|<b>|<brightness>
               DIS:<name>|<status>|... (4 users)
               AST:<outIdx>|<eqIdx>|<outName>|<eqName>|<message>   audio switch state
               GETCFG                                              ask the pad for its config
               BAS:<0-255>                                         bass level for the Music LED mode
               0x02 + 1024 bytes                                   screen mirror frame
  pad -> PC  : BTN:<key>        Discord mode key press
               AUM:<0|1>        Music mode audio menu closed / opened
               AUD:<key>        audio menu key (0 Out A, 1 Out B, 2 EQ A, 3 EQ B)
               PCF:<same fields as CFG>   pad config (reply to GETCFG or changed on the pad)
               VER:<n>          protocol version (older firmware doesn't answer VER)

Requires:
  pip install PySide6 pyserial pillow numpy soundcard pycaw comtypes psutil
              winrt-Windows.Media.Control winrt-Windows.Foundation winrt-Windows.Foundation.Collections
Optional:
  pip install discord.py   (Discord mode)
  pip install mss          (faster Screen Mirror, falls back to Pillow)
  pip install unidecode    (accented titles shown as plain letters on the OLED)
"""

import os
import sys
import re
import copy
import json
import time
import queue
import asyncio
import threading
import subprocess
import shutil
import base64
import warnings
import multiprocessing
from datetime import datetime

# comtypes must use the same COM apartment as Qt on the GUI thread
sys.coinit_flags = 2  # COINIT_APARTMENTTHREADED

import numpy as np
import serial
import serial.tools.list_ports
from PySide6 import QtCore, QtGui, QtWidgets

try:
    from unidecode import unidecode
except Exception:  # optional
    unidecode = None

warnings.filterwarnings("ignore", message="data discontinuity")
warnings.filterwarnings("ignore", message="COMError attempting to get property")
np.fromstring = np.frombuffer  # older soundcard releases still call numpy.fromstring

Qt = QtCore.Qt

# ============================================================================
# CONSTANTS
# ============================================================================
APP_TITLE = "Vortex Macro Pad"
ACCENT = "#1f8fe5"

BAUD_RATE = 115200
START_BYTE = b"\x02"
ACK_BYTE = b"\x06"
UPDATE_INTERVAL = 0.04      # MET packet rate for older firmware (25 Hz)
MET_INTERVAL = 1.0          # newer firmware: song line whenever it changes, and at least this often
VU_KEEPALIVE = 0.25         # resend unchanged VU/BAS this often, so the pad knows the stream is alive
FAST_VU_PROTOCOL = 2        # firmware that answers VER:2 or later takes VU: lines
SAMPLE_RATE = 48000
OLED_W, OLED_H = 128, 64

# USB vendor ids the macropad can show up with (Adafruit TinyUSB, Raspberry Pi, Seeed)
MACROPAD_VIDS = {0x239A, 0x2E8A, 0x2886}

KEY_MAPPING = {
    "0": 0x27, "1": 0x1E, "2": 0x1F, "3": 0x20, "4": 0x21,
    "5": 0x22, "6": 0x23, "7": 0x24, "8": 0x25, "9": 0x26,
    "A": 0x04, "B": 0x05, "C": 0x06, "D": 0x07, "E": 0x08,
    "F": 0x09, "G": 0x0A, "H": 0x0B, "I": 0x0C, "J": 0x0D,
    "K": 0x0E, "L": 0x0F, "M": 0x10, "N": 0x11, "O": 0x12,
    "P": 0x13, "Q": 0x14, "R": 0x15, "S": 0x16, "T": 0x17,
    "U": 0x18, "V": 0x19, "W": 0x1A, "X": 0x1B, "Y": 0x1C, "Z": 0x1D,
    "PLAY": 0xF0, "NEXT": 0xF1, "PREV": 0xF2,
    "VOL+": 0xF3, "VOL-": 0xF4, "MUTE": 0xF5,
    ";": 0x33, "=": 0x2E, ",": 0x36, "-": 0x2D,
    ".": 0x37, "/": 0x38, "`": 0x35, "[": 0x2F,
    "]": 0x30, "'": 0x34, "\\": 0x31,
    "F1": 0x3A, "F2": 0x3B, "F3": 0x3C, "F4": 0x3D,
    "F5": 0x3E, "F6": 0x3F, "F7": 0x40, "F8": 0x41,
    "F9": 0x42, "F10": 0x43, "F11": 0x44, "F12": 0x45,
    "ESC": 0x29, "TAB": 0x2B, "ENT": 0x28, "SPC": 0x2C,
    "BSP": 0x2A, "DEL": 0x4C,
    "UP": 0x52, "DN": 0x51, "LF": 0x50, "RT": 0x4F,
    "CAPS": 0x39, "PRT": 0x46,
    "LCTL": 0xE0, "LSFT": 0xE1, "LALT": 0xE2, "LGUI": 0xE3,
}
CODE_TO_KEY = {v: k for k, v in KEY_MAPPING.items()}
DEFAULT_KEYS = ["A", "S", "L", ";"]
RGB_MODES = ["Cycle", "Custom", "Off", "Music"]   # index = firmware rgbMode
BASS_SENS_DEFAULT = 1.0

# mode id -> (label, worker kind, pad appMode)
MODES = {
    "rhythm":  ("Rhythm Mode",   "metrics", 0),
    "music":   ("Music Mode",    "metrics", 1),
    "discord": ("Discord Mode",  "discord", 2),
    "mirror":  ("Screen Mirror", "mirror",  None),
}
APPMODE_TO_MODE = {0: "rhythm", 1: "music", 2: "discord"}

# ============================================================================
# PATHS
# ============================================================================
FROZEN = getattr(sys, "frozen", False)
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
SETTINGS_DIR = os.environ.get("VORTEX_SETTINGS_DIR") or os.path.join(
    os.environ.get("APPDATA") or APP_DIR, "VortexMacroPad")
SETTINGS_PATH = os.path.join(SETTINGS_DIR, "settings.json")
LOG_PATH = os.path.join(SETTINGS_DIR, "vortex_macropad.log")
LEGACY_DISCORD_CONFIG = os.path.join(APP_DIR, "discord_config.json")


def asset_path(*parts):
    for base in (BUNDLE_DIR, APP_DIR):
        p = os.path.join(base, "Assets", *parts)
        if os.path.exists(p):
            return p
    return os.path.join(APP_DIR, "Assets", *parts)


# ============================================================================
# SMALL HELPERS
# ============================================================================
def pad_text(s, limit):
    """Make a string safe for the pad: plain ASCII, no separators, limited length."""
    s = str(s or "")
    if unidecode is not None:
        try:
            s = unidecode(s)
        except Exception:
            pass
    s = s.replace("|", "/")
    s = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in s)
    return s.strip()[:limit]


def short_device_name(name):
    """'Speakers (Realtek(R) Audio)' -> 'Speakers'."""
    name = (name or "").strip()
    if name.endswith(")") and " (" in name:
        head = name.split(" (", 1)[0].strip()
        if head:
            return head
    return name


def com_init():
    """Initialise COM on the calling thread (safe to call more than once)."""
    try:
        import comtypes
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
    except Exception:
        pass  # already initialised in this thread


def process_running(exe_name):
    target = exe_name.lower()
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            if (p.info.get("name") or "").lower() == target:
                return True
        return False
    except ImportError:
        try:
            out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe_name}"],
                                 capture_output=True, text=True,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            return target in out.lower()
        except Exception:
            return False


# ---------------- Equalizer APO / Peace ----------------
def eqapo_config_dir():
    try:
        import winreg
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\EqualizerAPO", 0,
                                    winreg.KEY_READ | view) as k:
                    path, _ = winreg.QueryValueEx(k, "ConfigPath")
                    if path and os.path.isdir(path):
                        return path
            except OSError:
                continue
    except Exception:
        pass
    default = r"C:\Program Files\EqualizerAPO\config"
    return default if os.path.isdir(default) else ""


def find_peace_exe(custom=""):
    if custom and os.path.isfile(custom):
        return custom
    cfg = eqapo_config_dir()
    for name in ("Peace.exe", "Peace64.exe"):
        p = os.path.join(cfg, name) if cfg else ""
        if p and os.path.isfile(p):
            return p
    return ""


def list_peace_presets(peace_exe=""):
    folder = os.path.dirname(peace_exe) if peace_exe else eqapo_config_dir()
    try:
        names = [f[:-6] for f in os.listdir(folder) if f.lower().endswith(".peace")]
        return sorted(names, key=str.lower)
    except Exception:
        return []


def peace_selected_config(peace_exe=""):
    """Configuration Peace had selected last time it saved its settings."""
    folder = os.path.dirname(peace_exe) if peace_exe else eqapo_config_dir()
    try:
        with open(os.path.join(folder, "peace.ini"), "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.startswith("Selected Configuration="):
                    return line.split("=", 1)[1].strip().rstrip("*")
    except Exception:
        pass
    return ""


# ============================================================================
# SETTINGS (saved to %APPDATA%\VortexMacroPad\settings.json)
# ============================================================================
DEFAULT_SETTINGS = {
    "port": "",
    "auto_connect": True,
    "start_minimized": False,
    "mode": "music",
    "last_pad_mode": "music",
    "page": "console",
    "device": {
        "rgb_mode": "Cycle",
        "brightness": 150,
        "color": [0, 255, 255],
        "bass_sensitivity": BASS_SENS_DEFAULT,   # Music LED mode
        "keys": list(DEFAULT_KEYS),
        "pending_push": False,   # changed while the pad was unplugged -> push on connect
    },
    "audio": {
        "vu_sensitivity": 18.0,
        "outputs": [{"id": "", "name": ""}, {"id": "", "name": ""}],
        "set_communications": True,
        "eq_presets": ["", ""],
        "peace_path": "",
        "peace_hide": True,      # keep Peace's window in the tray when an EQ is applied
        "active_eq": -1,
    },
    "mirror": {
        "source": "",            # "" = main display, "virtual", or a display's device path
        "source_name": "",
        "fit": "fill",
        "style": "dither",
        "threshold": 128,
        "invert": False,
        "fps": 20,
        "vdd_width": 1280,
        "vdd_height": 640,
        "vdd_keep_on": False,    # keep the virtual display while the app runs, not only while mirroring it
    },
    "discord": {
        "bot_token": "",
        "guild_id": 0,
        "voice_channel_id": 0,
        "users": [{"name": "", "id": 0} for _ in range(4)],
    },
    "window": {"geometry": ""},
}


def _deep_merge(base, override):
    out = copy.deepcopy(base)
    if isinstance(override, dict):
        for k, v in override.items():
            if k in out and isinstance(out[k], dict) and isinstance(v, dict):
                out[k] = _deep_merge(out[k], v)
            else:
                out[k] = v
    return out


class SettingsStore:
    """Thread-safe JSON settings. Changes are written shortly after they happen and on exit."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULT_SETTINGS)
        self.existed = os.path.exists(path)
        self.load_error = None
        self._dirty_since = None
        if self.existed:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.data = _deep_merge(DEFAULT_SETTINGS, json.load(f))
            except Exception as e:
                self.load_error = e
                try:  # keep the broken file instead of silently overwriting it
                    os.replace(path, path + ".broken")
                except Exception:
                    pass
        self._sanitize()

    def _sanitize(self):
        d = self.data
        if d.get("mode") not in MODES:
            d["mode"] = "music"
        if d.get("last_pad_mode") not in APPMODE_TO_MODE.values():
            d["last_pad_mode"] = "music"
        dev = d["device"]
        saved_keys = list(dev.get("keys") or [])
        dev["keys"] = [saved_keys[i] if i < len(saved_keys) and saved_keys[i] in KEY_MAPPING
                       else DEFAULT_KEYS[i] for i in range(4)]
        if dev.get("rgb_mode") not in RGB_MODES:
            dev["rgb_mode"] = "Cycle"
        try:
            dev["brightness"] = max(5, min(255, int(dev.get("brightness", 150))))
        except Exception:
            dev["brightness"] = 150
        try:
            dev["color"] = [max(0, min(255, int(c))) for c in (list(dev.get("color")) + [0, 0, 0])[:3]]
        except Exception:
            dev["color"] = [0, 255, 255]
        try:
            dev["bass_sensitivity"] = max(0.3, min(3.0, float(dev.get("bass_sensitivity", BASS_SENS_DEFAULT))))
        except Exception:
            dev["bass_sensitivity"] = BASS_SENS_DEFAULT
        au = d["audio"]
        outs = list(au.get("outputs") or [])
        while len(outs) < 2:
            outs.append({"id": "", "name": ""})
        au["outputs"] = [{"id": str(o.get("id", "")), "name": str(o.get("name", ""))}
                         if isinstance(o, dict) else {"id": "", "name": ""} for o in outs[:2]]
        eqs = list(au.get("eq_presets") or []) + ["", ""]
        au["eq_presets"] = [str(e or "") for e in eqs[:2]]
        try:
            au["vu_sensitivity"] = max(1.0, min(60.0, float(au.get("vu_sensitivity", 18.0))))
        except Exception:
            au["vu_sensitivity"] = 18.0
        if au.get("active_eq") not in (-1, 0, 1):
            au["active_eq"] = -1
        mi = d["mirror"]
        mi["source"] = str(mi.get("source") or "")
        mi["source_name"] = str(mi.get("source_name") or "")
        if mi.get("fit") not in MIRROR_FITS:
            mi["fit"] = "fill"
        if mi.get("style") not in MIRROR_STYLES:
            mi["style"] = "dither"
        mi["invert"] = bool(mi.get("invert"))
        mi["vdd_keep_on"] = bool(mi.get("vdd_keep_on"))
        for key, lo, hi, dflt in (("threshold", 1, 254, 128), ("fps", 2, 30, 20),
                                  ("vdd_width", 640, 7680, 1280), ("vdd_height", 320, 4320, 640)):
            try:
                mi[key] = max(lo, min(hi, int(mi.get(key, dflt))))
            except Exception:
                mi[key] = dflt
        dc = d["discord"]
        users = list(dc.get("users") or [])
        while len(users) < 4:
            users.append({"name": "", "id": 0})
        dc["users"] = users[:4]

    def get(self, path, default=None):
        with self.lock:
            node = self.data
            for part in path.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return copy.deepcopy(node)

    def set(self, path, value):
        with self.lock:
            parts = path.split(".")
            node = self.data
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            if node.get(parts[-1]) == value:
                return
            node[parts[-1]] = copy.deepcopy(value)
            if self._dirty_since is None:
                self._dirty_since = time.time()

    def save_if_due(self, delay=0.8):
        with self.lock:
            due = self._dirty_since is not None and time.time() - self._dirty_since >= delay
        if due:
            self.save()

    def save(self):
        with self.lock:
            payload = json.dumps(self.data, indent=2)
            self._dirty_since = None
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, self.path)
            return True
        except Exception:
            with self.lock:
                if self._dirty_since is None:
                    self._dirty_since = time.time()
            return False


def migrate_legacy_discord_config(store):
    """Import discord_config.json from the old app once."""
    if store.get("discord.bot_token") or not os.path.exists(LEGACY_DISCORD_CONFIG):
        return False
    try:
        with open(LEGACY_DISCORD_CONFIG, "r", encoding="utf-8") as f:
            legacy = json.load(f)
        merged = _deep_merge(DEFAULT_SETTINGS["discord"], legacy)
        store.set("discord", merged)
        store._sanitize()
        return True
    except Exception:
        return False


# ============================================================================
# MEDIA INFO (Windows media session)
# ============================================================================
class MediaReader:
    def __init__(self):
        self.session = None
        self.last_refresh = 0.0
        self.unavailable = False
        self.error = ""          # set when a winrt package is missing
        self.tl = {"base_position": 0, "base_time": 0.0, "duration": 0, "playing": False,
                   "title": "No Media", "artist": "System Idle"}

    async def read(self):
        """Returns (title, artist, elapsed_s, total_s, playing)."""
        if self.unavailable:
            return "No Media", "System Idle", 0, 0, False
        try:
            from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as SM
        except Exception as e:
            self.unavailable = True
            self.error = str(e)
            return "No Media", "System Idle", 0, 0, False

        tl = self.tl
        now = time.time()
        try:
            if self.session is None or now - self.last_refresh > 3:
                mgr = await SM.request_async()
                self.session = mgr.get_current_session()
                self.last_refresh = now
                if self.session is None:
                    tl.update(title="No Media", artist="System Idle", playing=False,
                              base_position=0, duration=0)

            if self.session is not None:
                simulated = tl["base_position"]
                if tl["playing"]:
                    simulated += int(now - tl["base_time"])

                if now - tl["base_time"] > 3:
                    props = await self.session.try_get_media_properties_async()
                    timeline = self.session.get_timeline_properties()
                    playback = self.session.get_playback_info()

                    tl["title"] = props.title or "No Title"
                    tl["artist"] = props.artist or "No Artist"
                    if timeline and timeline.position is not None:
                        real = int(timeline.position.total_seconds())
                        tl["base_position"] = real if abs(real - simulated) > 2 else simulated
                    tl["base_time"] = now
                    if timeline and timeline.max_seek_time is not None:
                        tl["duration"] = int(timeline.max_seek_time.total_seconds())
                    tl["playing"] = (playback.playback_status == 4)

            elapsed = tl["base_position"] + (int(now - tl["base_time"]) if tl["playing"] else 0)
            total = tl["duration"]
            if total > 0:
                elapsed = min(elapsed, total)
            return tl["title"], tl["artist"], elapsed, total, tl["playing"]
        except ImportError as e:
            # awaiting a winrt call needs winrt-Windows.Foundation; without it nothing can work
            self.unavailable = True
            self.error = str(e)
            self.session = None
            return "No Media", "System Idle", 0, 0, False
        except Exception:
            self.session = None
            return "No Media", "System Idle", 0, 0, False


def fmt_time(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


# ============================================================================
# BASS METER (Music LED mode)
# ============================================================================
class BassMeter:
    """Turns loopback audio into a 0-255 bass level for the pad's Music LED mode.

    Measures the 35-150 Hz energy of the last ~43 ms on all channels (so the LFE
    channel of a 5.1 device counts too) and compares it with the loudest bass of
    the last few seconds, so it reacts the same at any volume. Songs with little
    bass are compared with their overall loudness instead, so hi-hats and vocals
    don't flash it. Everything under a threshold is dropped: the LED flashes on
    kicks and goes dark between them. The pad does the fade-out itself.
    """
    WIN = 2048
    LO_HZ, HI_HZ = 35.0, 150.0
    GATE = 0.002            # quieter than this = silence
    PEAK_FLOOR = 0.01       # keeps very quiet music from being blown up to full flashes
    PEAK_HALF_LIFE = 4.0    # seconds for the remembered loudest hit to halve
    FULL_SHARE = 0.35       # bass must reach this share of the overall loudness to flash fully

    def __init__(self, rate):
        self.rate = rate
        self.win = np.hanning(self.WIN).astype(np.float32)
        freqs = np.fft.rfftfreq(self.WIN, 1.0 / rate)
        self.band = (freqs >= self.LO_HZ) & (freqs <= self.HI_HZ)
        self.norm = self.WIN / 4.0      # a full-scale sine reads about 1.0
        self.ring = None
        self.peak = self.PEAK_FLOOR
        self.full_peak = 0.0

    def feed(self, data, sensitivity=BASS_SENS_DEFAULT):
        data = np.asarray(data, dtype=np.float32)
        if data.ndim == 1:
            data = data[:, None]
        n, ch = data.shape
        if n == 0:
            return 0
        if self.ring is None or self.ring.shape[1] != ch:
            self.ring = np.zeros((self.WIN, ch), np.float32)
        if n >= self.WIN:
            self.ring[:] = data[-self.WIN:]
        else:
            self.ring[:-n] = self.ring[n:]
            self.ring[-n:] = data
        spec = np.fft.rfft(self.ring * self.win[:, None], axis=0)
        power = spec.real ** 2 + spec.imag ** 2
        e = float(np.sqrt(np.sum(power[self.band]))) / self.norm
        e_full = float(np.sqrt(np.sum(power))) / self.norm
        decay = 0.5 ** ((n / self.rate) / self.PEAK_HALF_LIFE)
        self.peak = max(e, self.peak * decay, self.PEAK_FLOOR)
        self.full_peak = max(e_full, self.full_peak * decay)
        if e < self.GATE:
            return 0
        ref = max(self.peak, self.FULL_SHARE * self.full_peak)
        t = min(0.85, 0.35 / max(0.05, sensitivity))   # higher sensitivity = lower threshold
        x = (e / ref - t) / (1.0 - t)
        return int(round(255 * min(1.0, max(0.0, x))))


# ============================================================================
# DISPLAYS (monitor list, screen capture, Parsec virtual display)
# ============================================================================
import ctypes
import struct
import uuid
from ctypes import wintypes as wt

MIRROR_FITS = {"fill": "Fill (crop to the pad's shape)", "fit": "Fit (black bars)", "stretch": "Stretch"}
MIRROR_STYLES = {"dither": "Dithered (photos, video)", "sharp": "Sharp (text, apps)"}
VDD_INSTALLER_URL = "https://builds.parsec.app/vdd/parsec-vdd-0.41.0.0.exe"
VDD_SIGNER = "Parsec Cloud, Inc."
VDD_EDID_ID = "PSCCDD0"           # the virtual monitor's id (see nomi-san/parsec-vdd core/parsec-vdd.h)
VDD_REG_KEY = r"SOFTWARE\Parsec\vdd\0"   # custom resolution slot 0 (slots 2-4 can be rewritten by Parsec's own host)
VDD_PRESETS = [(1024, 512), (1280, 640), (1920, 960), (1280, 720), (1920, 1080)]
VDD_BUILTIN_MODES = {(3840, 2160), (3440, 1440), (2560, 1440), (2560, 1080), (1920, 1080), (1600, 900), (1280, 720)}

try:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
except Exception:          # not Windows
    _user32 = _gdi32 = _kernel32 = _setupapi = _shell32 = None


def _fn(dll, name, restype, *argtypes):
    f = getattr(dll, name)
    f.restype = restype
    f.argtypes = list(argtypes)
    return f


class _RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", _RECT), ("rcWork", _RECT),
                ("dwFlags", wt.DWORD), ("szDevice", wt.WCHAR * 32)]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]


class _DC_PATH_SOURCE(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("statusFlags", ctypes.c_uint32)]


class _DC_PATH_TARGET(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_uint32), ("rotation", ctypes.c_uint32),
                ("scaling", ctypes.c_uint32), ("refreshNum", ctypes.c_uint32), ("refreshDen", ctypes.c_uint32),
                ("scanLineOrdering", ctypes.c_uint32), ("targetAvailable", wt.BOOL),
                ("statusFlags", ctypes.c_uint32)]


class _DC_PATH_INFO(ctypes.Structure):          # DISPLAYCONFIG_PATH_INFO, 72 bytes
    _fields_ = [("sourceInfo", _DC_PATH_SOURCE), ("targetInfo", _DC_PATH_TARGET), ("flags", ctypes.c_uint32)]


class _DC_MODE_INFO(ctypes.Structure):          # DISPLAYCONFIG_MODE_INFO, 64 bytes
    _fields_ = [("infoType", ctypes.c_uint32), ("id", ctypes.c_uint32), ("adapterId", _LUID),
                ("data", ctypes.c_byte * 48)]


class _DC_HEADER(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32), ("adapterId", _LUID), ("id", ctypes.c_uint32)]


class _DC_SOURCE_NAME(ctypes.Structure):
    _fields_ = [("header", _DC_HEADER), ("viewGdiDeviceName", wt.WCHAR * 32)]


class _DC_TARGET_NAME(ctypes.Structure):
    _fields_ = [("header", _DC_HEADER), ("flags", ctypes.c_uint32), ("outputTechnology", ctypes.c_uint32),
                ("edidManufactureId", ctypes.c_uint16), ("edidProductCodeId", ctypes.c_uint16),
                ("connectorInstance", ctypes.c_uint32), ("monitorFriendlyDeviceName", wt.WCHAR * 64),
                ("monitorDevicePath", wt.WCHAR * 128)]


class _DM_DISPLAY(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG), ("orientation", wt.DWORD), ("fixedOutput", wt.DWORD)]


class _DEVMODEW(ctypes.Structure):              # 220 bytes
    _fields_ = [("dmDeviceName", wt.WCHAR * 32), ("dmSpecVersion", wt.WORD), ("dmDriverVersion", wt.WORD),
                ("dmSize", wt.WORD), ("dmDriverExtra", wt.WORD), ("dmFields", wt.DWORD),
                ("display", _DM_DISPLAY), ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short),
                ("dmYResolution", ctypes.c_short), ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
                ("dmFormName", wt.WCHAR * 32), ("dmLogPixels", wt.WORD), ("dmBitsPerPel", wt.DWORD),
                ("dmPelsWidth", wt.DWORD), ("dmPelsHeight", wt.DWORD), ("dmDisplayFlags", wt.DWORD),
                ("dmDisplayFrequency", wt.DWORD), ("dmICMMethod", wt.DWORD), ("dmICMIntent", wt.DWORD),
                ("dmMediaType", wt.DWORD), ("dmDitherType", wt.DWORD), ("dmReserved1", wt.DWORD),
                ("dmReserved2", wt.DWORD), ("dmPanningWidth", wt.DWORD), ("dmPanningHeight", wt.DWORD)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def from_str(cls, s):
        u = uuid.UUID(s)
        g = cls(u.time_low, u.time_mid, u.time_hi_version)
        g.Data4[:] = list(u.bytes[8:])
        return g


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("InterfaceClassGuid", _GUID), ("Flags", wt.DWORD),
                ("Reserved", ctypes.c_size_t)]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", wt.DWORD),
                ("OffsetHigh", wt.DWORD), ("hEvent", wt.HANDLE)]


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND), ("lpVerb", wt.LPCWSTR),
                ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR), ("lpDirectory", wt.LPCWSTR),
                ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY), ("dwHotKey", wt.DWORD),
                ("hIconOrMonitor", wt.HANDLE), ("hProcess", wt.HANDLE)]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(_RECT), wt.LPARAM)

if _user32 is not None:
    _SetThreadDpiAwarenessContext = _fn(_user32, "SetThreadDpiAwarenessContext", ctypes.c_void_p, ctypes.c_void_p)
    _EnumDisplayMonitors = _fn(_user32, "EnumDisplayMonitors", wt.BOOL, wt.HDC, ctypes.c_void_p,
                               _MONITORENUMPROC, wt.LPARAM)
    _GetMonitorInfoW = _fn(_user32, "GetMonitorInfoW", wt.BOOL, wt.HMONITOR, ctypes.POINTER(_MONITORINFOEXW))
    _GetDisplayConfigBufferSizes = _fn(_user32, "GetDisplayConfigBufferSizes", wt.LONG, ctypes.c_uint32,
                                       ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32))
    _QueryDisplayConfig = _fn(_user32, "QueryDisplayConfig", wt.LONG, ctypes.c_uint32,
                              ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(_DC_PATH_INFO),
                              ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(_DC_MODE_INFO), ctypes.c_void_p)
    _DisplayConfigGetDeviceInfo = _fn(_user32, "DisplayConfigGetDeviceInfo", wt.LONG, ctypes.POINTER(_DC_HEADER))
    _EnumDisplaySettingsW = _fn(_user32, "EnumDisplaySettingsW", wt.BOOL, wt.LPCWSTR, wt.DWORD,
                                ctypes.POINTER(_DEVMODEW))
    _ChangeDisplaySettingsExW = _fn(_user32, "ChangeDisplaySettingsExW", wt.LONG, wt.LPCWSTR,
                                    ctypes.POINTER(_DEVMODEW), wt.HWND, wt.DWORD, ctypes.c_void_p)
    _GetDC = _fn(_user32, "GetDC", wt.HDC, wt.HWND)
    _ReleaseDC = _fn(_user32, "ReleaseDC", ctypes.c_int, wt.HWND, wt.HDC)
    _CreateCompatibleDC = _fn(_gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
    _CreateDIBSection = _fn(_gdi32, "CreateDIBSection", wt.HBITMAP, wt.HDC, ctypes.POINTER(_BITMAPINFO),
                            wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD)
    _SelectObject = _fn(_gdi32, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
    _DeleteObject = _fn(_gdi32, "DeleteObject", wt.BOOL, wt.HGDIOBJ)
    _DeleteDC = _fn(_gdi32, "DeleteDC", wt.BOOL, wt.HDC)
    _PatBlt = _fn(_gdi32, "PatBlt", wt.BOOL, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                  wt.DWORD)
    _SetStretchBltMode = _fn(_gdi32, "SetStretchBltMode", ctypes.c_int, wt.HDC, ctypes.c_int)
    _SetBrushOrgEx = _fn(_gdi32, "SetBrushOrgEx", wt.BOOL, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
    _StretchBlt = _fn(_gdi32, "StretchBlt", wt.BOOL, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                      ctypes.c_int, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD)
    _GdiFlush = _fn(_gdi32, "GdiFlush", wt.BOOL)
    _SetupDiGetClassDevsW = _fn(_setupapi, "SetupDiGetClassDevsW", ctypes.c_void_p, ctypes.POINTER(_GUID),
                                wt.LPCWSTR, wt.HWND, wt.DWORD)
    _SetupDiEnumDeviceInterfaces = _fn(_setupapi, "SetupDiEnumDeviceInterfaces", wt.BOOL, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.POINTER(_GUID), wt.DWORD,
                                       ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA))
    _SetupDiGetDeviceInterfaceDetailW = _fn(_setupapi, "SetupDiGetDeviceInterfaceDetailW", wt.BOOL,
                                            ctypes.c_void_p, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
                                            ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p)
    _SetupDiDestroyDeviceInfoList = _fn(_setupapi, "SetupDiDestroyDeviceInfoList", wt.BOOL, ctypes.c_void_p)
    _CreateFileW = _fn(_kernel32, "CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                       wt.DWORD, wt.DWORD, wt.HANDLE)
    _CloseHandle = _fn(_kernel32, "CloseHandle", wt.BOOL, wt.HANDLE)
    _CreateEventW = _fn(_kernel32, "CreateEventW", wt.HANDLE, ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
    _DeviceIoControl = _fn(_kernel32, "DeviceIoControl", wt.BOOL, wt.HANDLE, wt.DWORD, ctypes.c_void_p,
                           wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                           ctypes.POINTER(_OVERLAPPED))
    _GetOverlappedResultEx = _fn(_kernel32, "GetOverlappedResultEx", wt.BOOL, wt.HANDLE,
                                 ctypes.POINTER(_OVERLAPPED), ctypes.POINTER(wt.DWORD), wt.DWORD, wt.BOOL)
    _GetOverlappedResult = _fn(_kernel32, "GetOverlappedResult", wt.BOOL, wt.HANDLE,
                               ctypes.POINTER(_OVERLAPPED), ctypes.POINTER(wt.DWORD), wt.BOOL)
    _CancelIoEx = _fn(_kernel32, "CancelIoEx", wt.BOOL, wt.HANDLE, ctypes.POINTER(_OVERLAPPED))
    _WaitForSingleObject = _fn(_kernel32, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    _GetExitCodeProcess = _fn(_kernel32, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, ctypes.POINTER(wt.DWORD))
    _ShellExecuteExW = _fn(_shell32, "ShellExecuteExW", wt.BOOL, ctypes.POINTER(_SHELLEXECUTEINFOW))

_INVALID_HANDLE = ctypes.c_void_p(-1).value


class dpi_aware:
    """Per-monitor DPI awareness for this thread, so every coordinate is in real pixels."""
    def __enter__(self):
        self.old = None
        try:
            self.old = _SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        except Exception:
            pass
        return self

    def __exit__(self, *exc):
        if self.old:
            try:
                _SetThreadDpiAwarenessContext(ctypes.c_void_p(self.old))
            except Exception:
                pass


def _monitor_names():
    """GDI name (\\\\.\\DISPLAY1) -> (friendly monitor name, stable monitor device path)."""
    names = {}
    n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
    paths = modes = None
    for _ in range(3):
        if _GetDisplayConfigBufferSizes(2, ctypes.byref(n_paths), ctypes.byref(n_modes)) != 0:  # QDC_ONLY_ACTIVE_PATHS
            return names
        paths = (_DC_PATH_INFO * max(1, n_paths.value))()
        modes = (_DC_MODE_INFO * max(1, n_modes.value))()
        rc = _QueryDisplayConfig(2, ctypes.byref(n_paths), paths, ctypes.byref(n_modes), modes, None)
        if rc == 0:
            break
        if rc != 122:  # ERROR_INSUFFICIENT_BUFFER: the layout changed, ask again
            return names
    else:
        return names
    for i in range(n_paths.value):
        p = paths[i]
        src = _DC_SOURCE_NAME()
        src.header.type, src.header.size = 1, ctypes.sizeof(_DC_SOURCE_NAME)
        src.header.adapterId, src.header.id = p.sourceInfo.adapterId, p.sourceInfo.id
        if _DisplayConfigGetDeviceInfo(ctypes.byref(src.header)) != 0:
            continue
        tgt = _DC_TARGET_NAME()
        tgt.header.type, tgt.header.size = 2, ctypes.sizeof(_DC_TARGET_NAME)
        tgt.header.adapterId, tgt.header.id = p.targetInfo.adapterId, p.targetInfo.id
        if _DisplayConfigGetDeviceInfo(ctypes.byref(tgt.header)) == 0:
            friendly = tgt.monitorFriendlyDeviceName
            if not friendly and tgt.outputTechnology in (6, 11, 13, 0x80000000):  # LVDS / eDP / UDI / internal
                friendly = "Built-in screen"
            names[src.viewGdiDeviceName] = (friendly, tgt.monitorDevicePath)
    return names


def list_monitors():
    """Displays that are on, primary first then left to right, in real pixels:
    [{id, gdi, name, rect: (x, y, w, h), primary, virtual}]"""
    if _user32 is None:
        return []
    mons = []

    def cb(hmon, hdc, prc, lp):
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if _GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            mons.append({"gdi": mi.szDevice, "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top),
                         "primary": bool(mi.dwFlags & 1)})
        return True

    try:
        with dpi_aware():
            proc = _MONITORENUMPROC(cb)
            _EnumDisplayMonitors(None, None, proc, 0)
            names = _monitor_names()
    except Exception:
        return mons
    if names:
        # a display that has no active connection is being removed (e.g. the virtual one
        # for a moment after it's unplugged): leave it out
        mons = [m for m in mons if m["gdi"] in names]
    for m in mons:
        friendly, path = names.get(m["gdi"], ("", ""))
        m["id"] = path or m["gdi"]
        m["virtual"] = VDD_EDID_ID.lower() in path.lower() or friendly.lower().startswith("parsecvda")
        m["name"] = "Pad virtual display" if m["virtual"] else (friendly or m["gdi"].replace("\\\\.\\", ""))
    mons.sort(key=lambda m: (not m["primary"], m["rect"][0], m["rect"][1]))
    return mons


def monitor_label(i, m):
    x, y, w, h = m["rect"]
    extra = " (main)" if m["primary"] else ""
    return f"Display {i + 1}: {m['name']}  ({w}x{h}){extra}"


def display_modes(gdi):
    """Resolutions the display offers, largest first."""
    out = set()
    dm = _DEVMODEW()
    dm.dmSize = ctypes.sizeof(_DEVMODEW)
    i = 0
    while i < 2000 and _EnumDisplaySettingsW(gdi, i, ctypes.byref(dm)):
        out.add((dm.dmPelsWidth, dm.dmPelsHeight))
        i += 1
    return sorted(out, key=lambda wh: (-wh[0] * wh[1], -wh[0]))


def set_display_resolution(gdi, w, h):
    """Returns (ok, message). Needs no admin rights; Windows remembers it for this display."""
    dm = _DEVMODEW()
    dm.dmSize = ctypes.sizeof(_DEVMODEW)
    if not _EnumDisplaySettingsW(gdi, 0xFFFFFFFF, ctypes.byref(dm)):  # ENUM_CURRENT_SETTINGS
        return False, "can't read the display's current mode"
    if (dm.dmPelsWidth, dm.dmPelsHeight) == (w, h):
        return True, "already set"
    if (w, h) not in display_modes(gdi):
        return False, "not offered"
    dm.dmPelsWidth, dm.dmPelsHeight = w, h
    dm.dmFields = 0x00080000 | 0x00100000  # DM_PELSWIDTH | DM_PELSHEIGHT
    rc = _ChangeDisplaySettingsExW(gdi, ctypes.byref(dm), None, 0x1, None)  # CDS_UPDATEREGISTRY
    return rc == 0, ("set" if rc == 0 else f"Windows refused it (code {rc})")


def mirror_layout(src, fit, out_w, out_h):
    """Source and destination rectangles for scaling a display onto the pad."""
    x, y, w, h = src
    if w <= 0 or h <= 0 or fit == "stretch":
        return src, (0, 0, out_w, out_h)
    sa, da = w / h, out_w / out_h
    if fit == "fill":
        if sa > da:
            nw = max(1, round(h * da))
            return (x + (w - nw) // 2, y, nw, h), (0, 0, out_w, out_h)
        nh = max(1, round(w / da))
        return (x, y + (h - nh) // 2, w, nh), (0, 0, out_w, out_h)
    if sa > da:  # fit: bars above and below
        dh = max(1, round(out_w / sa))
        return src, (0, (out_h - dh) // 2, out_w, dh)
    dw = max(1, round(out_h * sa))
    return src, ((out_w - dw) // 2, 0, dw, out_h)


class ScreenGrabber:
    """Copies part of the desktop straight into a small bitmap (GDI StretchBlt, HALFTONE
    averaging), so a 4K screen costs about the same as a 1080p one."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.mem = _CreateCompatibleDC(None)
        bmi = _BITMAPINFO()
        hd = bmi.bmiHeader
        hd.biSize, hd.biWidth, hd.biHeight = ctypes.sizeof(_BITMAPINFOHEADER), w, -h  # top-down
        hd.biPlanes, hd.biBitCount, hd.biCompression = 1, 32, 0
        self.bits = ctypes.c_void_p()
        self.bmp = _CreateDIBSection(self.mem, ctypes.byref(bmi), 0, ctypes.byref(self.bits), None, 0)
        if not self.bmp or not self.bits.value:
            _DeleteDC(self.mem)
            raise OSError("could not create the capture bitmap")
        self.old = _SelectObject(self.mem, self.bmp)
        self.buf = (ctypes.c_uint8 * (w * h * 4)).from_address(self.bits.value)

    def grab(self, src, dst):
        """Returns a (h, w) float array of brightness 0-255."""
        sx, sy, sw, sh = src
        dx, dy, dw, dh = dst
        with dpi_aware():
            screen = _GetDC(None)
            try:
                _PatBlt(self.mem, 0, 0, self.w, self.h, 0x00000042)  # BLACKNESS
                _SetStretchBltMode(self.mem, 4)                      # HALFTONE
                _SetBrushOrgEx(self.mem, 0, 0, None)
                _StretchBlt(self.mem, dx, dy, dw, dh, screen, sx, sy, sw, sh, 0x00CC0020 | 0x40000000)
            finally:
                _ReleaseDC(None, screen)
        _GdiFlush()
        a = np.frombuffer(self.buf, dtype=np.uint8).reshape(self.h, self.w, 4)
        return a[..., 2] * 0.299 + a[..., 1] * 0.587 + a[..., 0] * 0.114

    def close(self):
        if self.mem:
            _SelectObject(self.mem, self.old)
            _DeleteObject(self.bmp)
            _DeleteDC(self.mem)
            self.mem = None


def frame_to_oled(gray, dst, style="dither", threshold=128, invert=False):
    """2x-size brightness array -> 1024 bytes for the pad (1 bit per pixel, MSB first)."""
    from PIL import Image
    g = gray
    if invert:
        g = g.copy()
        dx, dy, dw, dh = dst
        g[dy:dy + dh, dx:dx + dw] = 255.0 - g[dy:dy + dh, dx:dx + dw]  # keep the black bars black
    img = Image.fromarray(np.clip(g, 0, 255).astype(np.uint8), "L")
    if img.size != (OLED_W, OLED_H):
        img = img.resize((OLED_W, OLED_H), Image.BOX)
    if style == "sharp":
        img = img.point(lambda v: 255 if v >= threshold else 0).convert("1", dither=Image.Dither.NONE)
    else:
        img = img.convert("1")  # Floyd-Steinberg dithering
    return img.tobytes()


def message_frame(*lines):
    """A pad frame with a few centred lines of text."""
    c = Canvas()
    y = (OLED_H - len(lines) * 10) // 2
    for s in lines:
        c.text_center(y, s[:21])
        y += 10
    return np.packbits(c.px, axis=1).tobytes()


def run_elevated(exe, params, timeout_ms=180000):
    """Run a program as administrator (Windows asks first). Returns its exit code,
    or None if the user said no."""
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = 0x00000040 | 0x00000100   # SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    sei.lpVerb, sei.lpFile, sei.lpParameters, sei.nShow = "runas", exe, params, 0
    if not _ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        if err == 1223:   # ERROR_CANCELLED: the admin prompt was declined
            return None
        raise OSError(err, f"could not start {os.path.basename(exe)} (error {err})")
    if not sei.hProcess:
        return 0
    try:
        _WaitForSingleObject(sei.hProcess, timeout_ms)
        code = wt.DWORD()
        _GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return code.value
    finally:
        _CloseHandle(sei.hProcess)


def authenticode_signer(path):
    """(status, signer subject) from Windows' own signature check."""
    ps = ("$s = Get-AuthenticodeSignature -LiteralPath $env:VORTEX_SIG_FILE; "
          "Write-Output $s.Status; Write-Output $s.SignerCertificate.Subject")
    env = dict(os.environ, VORTEX_SIG_FILE=path)
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                       text=True, env=env, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = (r.stdout or "").strip().splitlines()
    return (out[0].strip() if out else ""), (out[1].strip() if len(out) > 1 else "")


def vdd_registry_mode():
    """The custom resolution saved for the Parsec driver, or None."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, VDD_REG_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return int(winreg.QueryValueEx(k, "width")[0]), int(winreg.QueryValueEx(k, "height")[0])
    except Exception:
        return None


class ParsecVDD:
    """Talks to the Parsec Virtual Display driver (free, signed by Parsec): adds one
    virtual monitor and keeps it alive. The driver removes it about a second after
    the pings stop, so a crash never leaves a stray display behind.
    Control codes from nomi-san/parsec-vdd (core/parsec-vdd.h)."""
    ADAPTER_GUID = "{00b41627-04c4-429e-a26e-0265cf50c8fa}"
    IOCTL_ADD, IOCTL_REMOVE, IOCTL_UPDATE, IOCTL_VERSION = 0x0022e004, 0x0022a008, 0x0022a00c, 0x0022e010
    PING_INTERVAL = 0.05   # the header asks for a ping at least every 100 ms

    def __init__(self, log):
        self.log = log
        self.handle = None
        self.index = None
        self.lock = threading.Lock()
        self._ping_stop = threading.Event()
        self._ping_thread = None

    @property
    def plugged(self):
        return self.index is not None

    @classmethod
    def device_path(cls):
        if _setupapi is None:
            return None
        guid = _GUID.from_str(cls.ADAPTER_GUID)
        info = _SetupDiGetClassDevsW(ctypes.byref(guid), None, None, 0x2 | 0x10)  # PRESENT | DEVICEINTERFACE
        if not info or info == _INVALID_HANDLE:
            return None
        try:
            idata = _SP_DEVICE_INTERFACE_DATA()
            idata.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
            i = 0
            while _SetupDiEnumDeviceInterfaces(info, None, ctypes.byref(guid), i, ctypes.byref(idata)):
                need = wt.DWORD()
                _SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(idata), None, 0, ctypes.byref(need), None)
                if need.value:
                    buf = ctypes.create_string_buffer(need.value)
                    ctypes.memmove(buf, struct.pack("<I", 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6), 4)
                    if _SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(idata), buf, need, None, None):
                        return ctypes.wstring_at(ctypes.addressof(buf) + 4)
                i += 1
            return None
        finally:
            _SetupDiDestroyDeviceInfoList(info)

    @classmethod
    def installed(cls):
        try:
            return cls.device_path() is not None
        except Exception:
            return False

    def _ioctl(self, code, data=b""):
        inbuf = (ctypes.c_ubyte * 32)()
        ctypes.memmove(inbuf, data, min(len(data), 32))
        out = wt.DWORD(0)
        ov = _OVERLAPPED()
        ov.hEvent = _CreateEventW(None, True, False, None)
        try:
            ok = _DeviceIoControl(self.handle, code, inbuf, 32, ctypes.byref(out), 4, None, ctypes.byref(ov))
            if not ok:
                err = ctypes.get_last_error()
                if err != 997:  # ERROR_IO_PENDING
                    raise OSError(err, f"virtual display driver call failed (error {err})")
            n = wt.DWORD()
            if not _GetOverlappedResultEx(self.handle, ctypes.byref(ov), ctypes.byref(n), 5000, False):
                err = ctypes.get_last_error()
                _CancelIoEx(self.handle, ctypes.byref(ov))
                _GetOverlappedResult(self.handle, ctypes.byref(ov), ctypes.byref(n), True)  # buffers must outlive it
                raise OSError(err, f"virtual display driver did not answer (error {err})")
            return out.value
        finally:
            _CloseHandle(ov.hEvent)

    def plug(self):
        """Add the virtual display. Raises OSError with a readable message."""
        with self.lock:
            if self.index is not None:
                return self.index
            path = self.device_path()
            if not path:
                raise OSError("the Parsec Virtual Display driver is not installed")
            h = _CreateFileW(path, 0x80000000 | 0x40000000, 0x1 | 0x2, None, 3,  # GENERIC_RW, SHARE_RW, OPEN_EXISTING
                             0x80 | 0x20000000 | 0x40000000 | 0x80000000, None)  # NORMAL|NO_BUFFERING|OVERLAPPED|WRITE_THROUGH
            if not h or h == _INVALID_HANDLE:
                raise OSError(f"could not open the virtual display driver (error {ctypes.get_last_error()})")
            self.handle = h
            try:
                self.index = self._ioctl(self.IOCTL_ADD)
                self._ioctl(self.IOCTL_UPDATE)
            except Exception:
                _CloseHandle(h)
                self.handle, self.index = None, None
                raise
            self._ping_stop.clear()
            self._ping_thread = threading.Thread(target=self._ping_loop, name="vdd-keepalive", daemon=True)
            self._ping_thread.start()
            return self.index

    def unplug(self):
        with self.lock:
            self._ping_stop.set()
            if self.handle is None:
                self.index = None
                return
            try:
                if self.index is not None:
                    self._ioctl(self.IOCTL_REMOVE, struct.pack(">H", self.index & 0xFFFF))
                    self._ioctl(self.IOCTL_UPDATE)
            except Exception:
                pass  # it goes away by itself once the pings stop
            finally:
                _CloseHandle(self.handle)
                self.handle, self.index = None, None

    def _ping_loop(self):
        while not self._ping_stop.wait(self.PING_INTERVAL):
            with self.lock:
                if self.handle is None:
                    return
                try:
                    self._ioctl(self.IOCTL_UPDATE)
                except Exception as e:
                    self.log(f"Virtual display stopped answering: {e}")
                    _CloseHandle(self.handle)
                    self.handle, self.index = None, None
                    return


# ============================================================================
# SERIAL SESSION (one per connection; owns the port and does all writes)
# ============================================================================
class Session:
    def __init__(self, backend, port, kind):
        self.be = backend
        self.port = port
        self.kind = kind
        self.stop_ev = threading.Event()
        self.ser = None
        self.opened = False
        self.awaiting_pcf_until = 0.0
        self.ignore_pcf_until = 0.0
        self.pad_protocol = 0      # from the pad's VER:<n> answer; 0 = older firmware
        self.loop = None
        self._rx = bytearray()
        self.thread = threading.Thread(target=self._run, name=f"session-{kind}", daemon=True)

    def start(self):
        self.thread.start()

    def alive(self):
        return self.thread.is_alive()

    def stop(self):
        self.stop_ev.set()

    # ---- low level ----
    def write_line(self, line):
        self.ser.write((line.rstrip("\r\n") + "\n").encode("utf-8", "replace"))

    def write_lines(self, lines):
        """Several lines in one write (one USB transfer instead of one per line)."""
        self.ser.write("".join(l.rstrip("\r\n") + "\n" for l in lines).encode("utf-8", "replace"))

    def read_lines(self):
        n = self.ser.in_waiting
        if n:
            self._rx += self.ser.read(n)
        lines = []
        while True:
            i = self._rx.find(b"\n")
            if i < 0:
                break
            raw = bytes(self._rx[:i])
            del self._rx[:i + 1]
            s = raw.decode("utf-8", "ignore").strip()
            if s:
                lines.append(s)
        if len(self._rx) > 4096:
            self._rx.clear()
        return lines

    # ---- config sync ----
    def send_cfg(self):
        self.write_line(self.be.build_cfg_line())
        self.be.store.set("device.pending_push", False)
        if self.awaiting_pcf_until:
            # a late GETCFG answer must not overwrite what we just sent
            self.awaiting_pcf_until = 0.0
            self.ignore_pcf_until = time.time() + 1.0

    def handshake(self):
        """Pad keeps its own settings unless the user changed them here while it was unplugged."""
        if self.be.store.get("device.pending_push"):
            self.send_cfg()
        else:
            self.write_line("GETCFG")
            self.awaiting_pcf_until = time.time() + 1.5  # older firmware never answers

    def pump(self, read=True):
        be = self.be
        if be.cfg_dirty.is_set():
            be.cfg_dirty.clear()
            self.send_cfg()
        while True:
            try:
                line = be.cmd_q.get_nowait()
            except queue.Empty:
                break
            self.write_line(line)
        if read:
            for line in self.read_lines():
                be.handle_line(line, self)
        if self.awaiting_pcf_until and time.time() > self.awaiting_pcf_until:
            self.awaiting_pcf_until = 0.0
            self.send_cfg()

    def send_bass(self):
        """Music LED mode: the pad flashes its LED with this level and fades it out itself."""
        if self.be.store.get("device.rgb_mode") == "Music":
            self.write_line(f"BAS:{self.be.take_bass()}")

    def on_button(self, idx):
        pass  # overridden by Discord mode

    # ---- main ----
    def _run(self):
        be = self.be
        try:
            self.ser = serial.Serial(self.port, BAUD_RATE, timeout=0.1, write_timeout=2.0)
        except Exception as e:
            be.on_session_failed(self, e)
            return
        self.opened = True
        be.on_session_open(self)
        try:
            self.ser.reset_input_buffer()
            if self.kind == "metrics":
                self._run_metrics()
            elif self.kind == "discord":
                asyncio.run(self._run_discord())
            else:
                self._run_mirror()
        except Exception as e:
            if not self.stop_ev.is_set():
                be.log(f"Connection to {self.port} lost: {e}")
        finally:
            try:
                self.ser.close()
            except Exception:
                pass
            be.on_session_closed(self)

    def _run_metrics(self):
        """Rhythm / Music mode. Wakes for every new audio block (about every 10 ms).

        Firmware that answered VER:2 or later gets the VU levels (and the bass level) on
        their own the moment they're measured, and the song line only when it changes.
        Older firmware gets everything in one MET line at a fixed 25 Hz, as before:
        it reads one line per screen refresh, so more lines would only queue up there."""
        be = self.be
        threading.Thread(target=self._media_loop, name=f"media-{self.port}", daemon=True).start()
        self.handshake()
        self.write_line("VER")   # see handle_line; older firmware ignores it
        vu_sent, vu_at = (0, 0), 0.0
        bass_sent, bass_at = -1, 0.0
        info_sent, met_at = None, 0.0
        last_ast = 0.0
        while not self.stop_ev.is_set():
            be.vu_event.wait(UPDATE_INTERVAL)   # set by the audio thread for every new block
            be.vu_event.clear()
            self.pump()
            now = time.monotonic()
            fast = self.pad_protocol >= FAST_VU_PROTOCOL
            music_led = be.store.get("device.rgb_mode") == "Music"
            out = []
            if fast:
                vu = be.take_vu()
                if vu != vu_sent or now - vu_at >= VU_KEEPALIVE:
                    out.append(f"VU:{vu[0]}|{vu[1]}")
                    vu_sent, vu_at = vu, now
                if music_led:
                    bass = be.take_bass()
                    if bass != bass_sent or now - bass_at >= VU_KEEPALIVE:
                        out.append(f"BAS:{bass}")
                        bass_sent, bass_at = bass, now
            title, artist, elapsed, total, _playing = be.media
            info = (title, artist, be.volume, elapsed, total)
            if fast:
                met_due = info != info_sent or now - met_at >= MET_INTERVAL
            else:
                met_due = now - met_at >= UPDATE_INTERVAL
            if met_due:
                l, r = vu_sent if fast else be.take_vu()
                out.append(f"MET:{pad_text(title, 79)}|{pad_text(artist, 79)}|{l}|{r}|"
                           f"{info[2]}|{fmt_time(elapsed)}|{fmt_time(total)}")
                info_sent, met_at = info, now
                if not fast and music_led:
                    out.append(f"BAS:{be.take_bass()}")
            if be.ast_dirty.is_set() or now - last_ast >= 2.0:
                be.ast_dirty.clear()
                out.append(be.build_ast_line())
                last_ast = now
            if out:
                self.write_lines(out)

    def _media_loop(self):
        """Song info from Windows, on its own thread: its WinRT calls can take a while
        and must never hold up the VU meter."""
        be = self.be
        media = MediaReader()

        async def run():
            while not self.stop_ev.is_set():
                title, artist, elapsed, total, playing = await media.read()
                if media.error:
                    be.warn_media_unavailable(media.error)
                be.set_media(title, artist, elapsed, total, playing)
                await asyncio.sleep(0.2)

        try:
            asyncio.run(run())
        except Exception as e:
            be.log(f"Song info reader stopped: {e}")

    # ---- Discord ----
    async def _run_discord(self):
        be = self.be
        self.loop = asyncio.get_running_loop()
        self.handshake()
        try:
            import discord
        except ImportError:
            discord = None
            be.log("Discord mode needs discord.py:  pip install discord.py")

        cfg = be.store.get("discord")
        token = (cfg.get("bot_token") or "").strip()
        if discord is None or not token:
            if discord is not None:
                be.log("Discord bot token is empty. Fill it in under Discord Setup.")
            await self._discord_serial_loop(None, None)
            return

        self._token_used = token
        bot = make_discord_bot(discord, self, cfg)
        be.discord_bot = bot
        try:
            async with bot:
                task = asyncio.create_task(bot.start(token))
                await self._discord_serial_loop(bot, task)
        except discord.LoginFailure:
            be.log("Discord: invalid bot token.")
        except Exception as e:
            be.log(f"Discord error: {e}")
        finally:
            be.discord_bot = None

    async def _discord_serial_loop(self, bot, task):
        self._mute_queue = []
        while not self.stop_ev.is_set():
            self.pump()
            self.send_bass()
            if bot is not None:
                while self._mute_queue:
                    asyncio.create_task(bot.toggle_mute(self._mute_queue.pop(0)))
                if task is not None and task.done():
                    exc = task.exception() if not task.cancelled() else None
                    if exc:
                        self.be.log(f"Discord bot stopped: {exc}")
                    task = None
            await asyncio.sleep(0.05)

    def _discord_button(self, idx):
        if hasattr(self, "_mute_queue"):
            self._mute_queue.append(idx)

    # ---- Screen mirror ----
    def _run_mirror(self):
        be = self.be
        self.send_cfg()
        try:
            grabber = ScreenGrabber(OLED_W * 2, OLED_H * 2)
        except Exception as e:
            be.log(f"Screen capture is not available: {e}")
            while not self.stop_ev.is_set():
                self.pump(read=False)
                time.sleep(0.1)
            return
        be.log("Screen mirroring started.")
        state = {"mon": None, "at": 0.0, "note": None}

        def target():
            # look the display up again every 2 s: it may be unplugged, added or resized
            now = time.time()
            if now - state["at"] > 2.0:
                state["at"] = now
                state["mon"] = be.mirror_target()
                key = (state["mon"] or {}).get("id")
                if key != state["note"]:
                    state["note"] = key
                    m = state["mon"]
                    if m:
                        x, y, w, h = m["rect"]
                        be.log(f"Mirroring {m['name']} ({w}x{h}).")
            return state["mon"]

        def send_frame():
            cfg = be.store.get("mirror")
            mon = target()
            if mon is None:
                if cfg["source"] == "virtual":
                    data = message_frame("WAITING FOR THE", "VIRTUAL DISPLAY")
                else:
                    data = message_frame("DISPLAY NOT FOUND", "PICK ONE IN", "MIRROR SETUP")
            else:
                src, dst = mirror_layout(mon["rect"], cfg["fit"], grabber.w, grabber.h)
                data = frame_to_oled(grabber.grab(src, dst), dst, cfg["style"], cfg["threshold"], cfg["invert"])
            be.set_mirror_frame(data)
            self.send_bass()   # text lines only go between frames
            self.ser.write(START_BYTE + data)
            return time.time()

        try:
            last_sent = send_frame()
            while not self.stop_ev.is_set():
                self.pump(read=False)
                b = self.ser.read(1)
                if b == ACK_BYTE:
                    gap = 1.0 / max(1, int(be.store.get("mirror.fps") or 20)) - (time.time() - last_sent)
                    if gap > 0:
                        time.sleep(gap)
                    last_sent = send_frame()
                elif time.time() - last_sent > 1.0:
                    last_sent = send_frame()  # lost ACK, resend
        finally:
            grabber.close()


def make_discord_bot(discord, session, cfg):
    """Build the bot class lazily so discord.py stays optional."""
    be = session.be

    class DiscordMuteBot(discord.Client):
        def __init__(self, guild_id, vc_id, users, **kw):
            super().__init__(**kw)
            self.guild_id = guild_id
            self.vc_id = vc_id
            self.user_configs = users

        async def on_ready(self):
            be.log(f"Discord bot logged in as {self.user.name}")
            await self.send_status_update()

        async def on_voice_state_update(self, member, before, after):
            if member.id in [u.get("id") for u in self.user_configs if u.get("id")]:
                await self.send_status_update()

        async def _guild(self):
            guild = self.get_guild(self.guild_id)
            if guild is None:
                try:
                    guild = await self.fetch_guild(self.guild_id)
                except Exception as e:
                    be.log(f"Discord server not found: {e}")
            return guild

        async def _member(self, guild, uid):
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except Exception:
                    member = None
            return member

        async def send_status_update(self):
            guild = await self._guild()
            if guild is None:
                return
            parts, preview = [], []
            for u in self.user_configs:
                uid = u.get("id")
                name = (u.get("name") or "")[:15]
                if not uid:
                    parts.append("-|N")
                    preview.append(("-", "N"))
                    continue
                member = await self._member(guild, uid)
                if member:
                    disp = name or member.display_name[:15]
                    status = "D"
                    if member.voice and member.voice.channel and member.voice.channel.id == self.vc_id:
                        status = "M" if member.voice.mute else "T"
                else:
                    disp, status = (name or "Unknown"), "D"
                disp = pad_text(disp, 15) or "-"
                parts.append(f"{disp}|{status}")
                preview.append((disp, status))
            be.discord_users = preview
            try:
                session.write_line("DIS:" + "|".join(parts))
            except Exception as e:
                be.log(f"Failed to write to serial: {e}")

        async def toggle_mute(self, idx):
            if not (0 <= idx < len(self.user_configs)):
                return
            uid = self.user_configs[idx].get("id")
            if not uid:
                be.log(f"Key {idx + 1} has no Discord user.")
                return
            guild = await self._guild()
            if guild is None:
                return
            member = await self._member(guild, uid)
            if member is None:
                be.log(f"User {uid} not found in the server.")
            elif not member.voice:
                be.log(f"Cannot mute: {member.display_name} is not in a voice channel.")
            else:
                try:
                    await member.edit(mute=not member.voice.mute)
                    be.log(f"Server mute for {member.display_name}: {not member.voice.mute}")
                except Exception as e:
                    be.log(f"Failed to change server mute: {e}")

    intents = discord.Intents.default()
    intents.guilds = True
    intents.voice_states = True
    intents.members = True
    session.on_button = session._discord_button
    return DiscordMuteBot(int(cfg.get("guild_id") or 0), int(cfg.get("voice_channel_id") or 0),
                          cfg.get("users") or [], intents=intents)


# ============================================================================
# BACKEND
# ============================================================================
class Backend:
    def __init__(self, store, no_connect=False):
        self.store = store
        self.log_q = queue.Queue()
        self.events = queue.Queue()          # (kind, payload) for the GUI thread
        self.cmd_q = queue.Queue()           # raw lines for the pad
        self.quit_ev = threading.Event()
        self.rebind_ev = threading.Event()
        self.ast_dirty = threading.Event()
        self.cfg_dirty = threading.Event()
        self.restart_ev = threading.Event()
        self.lock = threading.RLock()
        self._log_lock = threading.Lock()
        self._action_lock = threading.Lock()

        self.want_connected = bool(store.get("auto_connect")) and not no_connect
        self.session = None
        self.status = "off"                  # off | searching | connecting | connected
        self.status_port = ""
        self._retry_at = 0.0
        self._retry_delay = 2.0
        self._last_conn_error = None

        # live data (read by the GUI previews)
        self.levels = (0, 0)
        self.volume = 0
        self.vu_gain = float(store.get("audio.vu_sensitivity"))
        self.bass_sens = float(store.get("device.bass_sensitivity"))
        self.bass_level = 0                  # 0-255, latest bass level (Music LED mode)
        self._bass_hold = 0                  # loudest level since the last BAS packet
        self._vu_hold = (0, 0)               # loudest VU levels since the last VU / MET packet
        self._level_lock = threading.Lock()
        self.vu_event = threading.Event()    # set for every new audio block
        self._media_warned = False
        self.vdd = ParsecVDD(self.log)       # virtual display for Screen Mirror
        self.vdd_busy = False                # installing the driver / saving a resolution
        self._vdd_installed = False
        self._vdd_checked_at = 0.0
        self._vdd_mode_due = 0.0             # keep trying to set its resolution until then
        self.vu_source = ""
        self.media = ("No Media", "System Idle", 0, 0, False)
        self.pad_menu_open = False
        self.default_out_id = ""
        self.default_out_name = ""
        self.audio_msg = ""
        self.audio_msg_at = 0.0
        self.discord_users = [("-", "N")] * 4
        self.discord_bot = None
        self.mirror_frame = None

        self._last_log = None
        self._log_repeats = 0
        self._log_file = None
        self._open_log_file()

    # ---------------- logging ----------------
    def _open_log_file(self):
        try:
            os.makedirs(SETTINGS_DIR, exist_ok=True)
            mode = "w" if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1_000_000 else "a"
            self._log_file = open(LOG_PATH, mode, encoding="utf-8")
        except Exception:
            self._log_file = None

    def _emit(self, msg):
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        self.log_q.put(line)
        if self._log_file:
            try:
                self._log_file.write(line + "\n")
                self._log_file.flush()
            except Exception:
                pass

    def log(self, msg):
        msg = str(msg)
        with self._log_lock:
            if msg == self._last_log:
                self._log_repeats += 1
                return
            if self._log_repeats:
                self._emit(f"(previous message repeated {self._log_repeats} more times)")
            self._last_log = msg
            self._log_repeats = 0
            self._emit(msg)

    # ---------------- lifecycle ----------------
    def start(self):
        for target, name in ((self._supervisor, "supervisor"),
                             (self._endpoint_worker, "audio-endpoint"),
                             (self._vu_worker, "vu-capture"),
                             (self._vdd_worker, "virtual-display")):
            threading.Thread(target=target, name=name, daemon=True).start()

    def shutdown(self, timeout=3.0):
        self.quit_ev.set()
        s = self.session
        if s is not None:
            s.stop()
            s.thread.join(timeout)
        try:
            self.vdd.unplug()
        except Exception:
            pass
        if self._log_file:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None

    # ---------------- connection management ----------------
    def connect(self):
        self.want_connected = True
        self._retry_at = 0.0
        self._retry_delay = 2.0

    def disconnect(self):
        self.want_connected = False
        self.log("Disconnecting from the macropad.")

    def reconnect(self):
        self.want_connected = True
        self._retry_at = 0.0
        self._retry_delay = 2.0
        self.restart_ev.set()
        self.log("Reconnecting to the macropad...")

    def session_alive(self):
        s = self.session
        return s is not None and s.alive() and s.opened

    def resolve_port(self):
        try:
            ports = list(serial.tools.list_ports.comports())
        except Exception:
            ports = []
        saved = self.store.get("port")
        names = {p.device for p in ports}
        if saved and saved in names:
            return saved
        for p in ports:
            if p.vid in MACROPAD_VIDS:
                return p.device
        return ""

    def _supervisor(self):
        while not self.quit_ev.is_set():
            try:
                self._supervise_once()
            except Exception as e:
                self.log(f"Connection manager error: {e}")
            self.quit_ev.wait(0.25)

    def _supervise_once(self):
        s = self.session
        kind = MODES[self.store.get("mode")][1]
        if s is not None and not s.alive():
            self.session = None
            s = None
            self._retry_at = time.time() + self._retry_delay
            self._retry_delay = min(self._retry_delay * 1.5, 15.0)
        if s is not None:
            saved = self.store.get("port")
            if (not self.want_connected or s.kind != kind
                    or (saved and saved != s.port) or self.restart_ev.is_set()):
                self.restart_ev.clear()
                s.stop()
                s.thread.join(5.0)
                self.session = None
                self._retry_at = 0.0
                self._retry_delay = 2.0
            return
        self.restart_ev.clear()
        if not self.want_connected:
            self._set_status("off")
            return
        if time.time() < self._retry_at:
            return
        port = self.resolve_port()
        if not port:
            self._set_status("searching")
            self.log("Waiting for the macropad... (plug it in or pick a COM port in Pad Settings)")
            self._retry_at = time.time() + 2.0
            return
        self._set_status("connecting", port)
        self.session = Session(self, port, kind)
        self.session.start()

    def _set_status(self, status, port=""):
        self.status = status
        self.status_port = port

    def on_session_open(self, session):
        self._retry_delay = 2.0
        self._last_conn_error = None
        self._set_status("connected", session.port)
        self.log(f"Connected to the macropad on {session.port} ({MODES[self.store.get('mode')][0]}).")
        self.ast_dirty.set()

    def on_session_failed(self, session, err):
        msg = f"Could not open {session.port}: {err}"
        if "PermissionError" in str(err) or "Access is denied" in str(err):
            msg = f"{session.port} is busy (another program is using it). Retrying..."
        self.log(msg)
        self._set_status("searching", session.port)

    def on_session_closed(self, session):
        self.pad_menu_open = False
        if session.opened:
            self.log(f"Disconnected from {session.port}.")
        if self.session is session or self.session is None:
            self._set_status("searching" if self.want_connected else "off", session.port)

    # ---------------- modes & config ----------------
    def mode(self):
        return self.store.get("mode")

    def set_mode(self, mode, from_pad=False):
        if mode not in MODES:
            return
        old = self.mode()
        if mode == old:
            return
        self.store.set("mode", mode)
        if mode in APPMODE_TO_MODE.values():
            self.store.set("last_pad_mode", mode)
        self.log(f"Mode -> {MODES[mode][0]}" + (" (changed on the pad)" if from_pad else ""))
        if MODES[old][1] == MODES[mode][1] and not from_pad:
            self.push_config()  # same worker, just tell the pad
        # otherwise the supervisor restarts the session with the right worker
        self.events.put(("mode", mode))

    def pad_app_mode(self):
        mode = self.mode()
        am = MODES[mode][2]
        if am is None:  # screen mirror: keep the pad on rhythm/music underneath
            am = 0 if self.store.get("last_pad_mode") == "rhythm" else 1
        return am

    def build_cfg_line(self):
        d = self.store.get("device")
        keys = [KEY_MAPPING.get(k, KEY_MAPPING[DEFAULT_KEYS[i]]) for i, k in enumerate(d["keys"])]
        rm = RGB_MODES.index(d["rgb_mode"]) if d["rgb_mode"] in RGB_MODES else 0
        r, g, b = d["color"]
        return (f"CFG:{self.pad_app_mode()}|{keys[0]}|{keys[1]}|{keys[2]}|{keys[3]}|"
                f"{rm}|{r}|{g}|{b}|{int(d['brightness'])}")

    def push_config(self):
        if self.session_alive():
            self.cfg_dirty.set()
        else:
            self.store.set("device.pending_push", True)

    def handle_line(self, line, session):
        if line.startswith("AUD:"):
            try:
                idx = int(line[4:])
            except ValueError:
                return
            self.audio_key(idx)
        elif line.startswith("AUM:"):
            self.pad_menu_open = line[4:].strip() == "1"
            if self.pad_menu_open:
                self.ast_dirty.set()
        elif line.startswith("PCF:"):
            self.handle_pcf(line[4:], session)
        elif line.startswith("BTN:"):
            try:
                session.on_button(int(line[4:]))
            except ValueError:
                pass
        elif line.startswith("VER:"):
            try:
                session.pad_protocol = int(line[4:])
            except ValueError:
                return
            if session.pad_protocol >= FAST_VU_PROTOCOL:
                self.log(f"Pad firmware protocol {session.pad_protocol}: VU meter updates as soon as "
                         "the sound is measured.")
        else:
            self.log(f"RX: {line}")

    def handle_pcf(self, payload, session):
        parts = payload.split("|")
        if len(parts) != 10:
            return
        try:
            am, k1, k2, k3, k4, rm, r, g, b, br = (int(p) for p in parts)
        except ValueError:
            return
        if time.time() < session.ignore_pcf_until:
            return
        cur = self.store.get("device")
        keys = [CODE_TO_KEY.get(code, cur["keys"][i]) for i, code in enumerate((k1, k2, k3, k4))]
        self.store.set("device.keys", keys)
        self.store.set("device.rgb_mode", RGB_MODES[rm] if 0 <= rm < len(RGB_MODES) else "Cycle")
        self.store.set("device.color", [max(0, min(255, v)) for v in (r, g, b)])
        self.store.set("device.brightness", max(5, min(255, br)))
        self.events.put(("device", None))

        if session.awaiting_pcf_until:   # answer to our GETCFG
            session.awaiting_pcf_until = 0.0
            self.log("Loaded the pad's saved settings.")
            if am != self.pad_app_mode():
                session.send_cfg()
        else:                             # changed with the encoder menu on the pad
            self.log("Settings changed on the pad, saved.")
            pad_mode = APPMODE_TO_MODE.get(am)
            if pad_mode and self.mode() != "mirror" and pad_mode != self.mode():
                self.set_mode(pad_mode, from_pad=True)

    def send_raw_line(self, text):
        if not self.session_alive():
            self.log("Not connected - command not sent.")
            return
        self.cmd_q.put(text)
        self.log(f"TX: {text}")

    # ---------------- live data setters ----------------
    def set_media(self, title, artist, elapsed, total, playing):
        self.media = (title, artist, elapsed, total, playing)

    def warn_media_unavailable(self, error):
        if not self._media_warned:
            self._media_warned = True
            self.log(f"Can't read the song info from Windows ({error}). Run: pip install "
                     "winrt-Windows.Media.Control winrt-Windows.Foundation winrt-Windows.Foundation.Collections")

    def take_bass(self):
        """Loudest bass since the last call, so short kicks between packets aren't lost."""
        with self._level_lock:
            v = self._bass_hold
            self._bass_hold = self.bass_level
        return v

    def take_vu(self):
        """Loudest VU levels since the last call, so short hits between packets aren't lost."""
        with self._level_lock:
            held = self._vu_hold
            self._vu_hold = self.levels
        return held

    def _publish_levels(self, l, r, bass):
        """Called by the audio thread for every block; wakes the serial session."""
        with self._level_lock:
            self.levels = (l, r)
            hl, hr = self._vu_hold
            self._vu_hold = (max(hl, l), max(hr, r))
            self.bass_level = bass
            if bass > self._bass_hold:
                self._bass_hold = bass
        self.vu_event.set()

    def _clear_levels(self):
        with self._level_lock:
            self.levels = self._vu_hold = (0, 0)
            self.bass_level = self._bass_hold = 0
        self.vu_event.set()

    def set_bass_sensitivity(self, value):
        value = max(0.3, min(3.0, float(value)))
        self.bass_sens = value
        self.store.set("device.bass_sensitivity", round(value, 2))

    # ---------------- screen mirror & virtual display ----------------
    def mirror_target(self):
        """The display Screen Mirror should show, or None (virtual display not there yet)."""
        src = self.store.get("mirror.source")
        mons = list_monitors()
        if src == "virtual":
            return next((m for m in mons if m["virtual"]), None)
        m = next((m for m in mons if m["id"] == src), None) if src else None
        if m is None:   # main display, or the chosen one is unplugged
            m = next((m for m in mons if m["primary"]), mons[0] if mons else None)
        return m

    def vdd_installed(self, refresh=False):
        now = time.time()
        if refresh or now - self._vdd_checked_at > 5.0:
            self._vdd_checked_at = now
            self._vdd_installed = ParsecVDD.installed()
        return self._vdd_installed

    def vdd_wanted(self):
        mi = self.store.get("mirror")
        return bool(mi["vdd_keep_on"] or (self.mode() == "mirror" and mi["source"] == "virtual"))

    def _vdd_worker(self):
        warned = False
        while not self.quit_ev.wait(0.5):
            if self.vdd_busy:
                continue
            try:
                want = self.vdd_wanted()
                if want and not self.vdd.plugged:
                    if not self.vdd_installed():
                        if not warned:
                            warned = True
                            self.log("The virtual display needs the Parsec Virtual Display driver. "
                                     "Install it under Mirror Setup.")
                        continue
                    self.vdd.plug()
                    self.log("Virtual display turned on.")
                    self._vdd_mode_due = time.time() + 15.0
                    self.events.put(("vdd", None))
                elif not want:
                    warned = False
                    if self.vdd.plugged:
                        self.vdd.unplug()
                        self.log("Virtual display turned off.")
                        self.events.put(("vdd", None))
                if self.vdd.plugged and self._vdd_mode_due:
                    self._apply_vdd_resolution()
            except Exception as e:
                self.log(f"Virtual display: {e}")
                self.quit_ev.wait(3.0)
        self.vdd.unplug()

    def _apply_vdd_resolution(self):
        mon = next((m for m in list_monitors() if m["virtual"]), None)
        if mon is None:   # Windows hasn't attached it yet
            if time.time() > self._vdd_mode_due:
                self._vdd_mode_due = 0.0
                self.log("Windows added the virtual display but didn't turn it on. Open Display settings "
                         "and choose 'Extend these displays' for it.")
            return
        self._vdd_mode_due = 0.0
        w, h = self.store.get("mirror.vdd_width"), self.store.get("mirror.vdd_height")
        ok, msg = set_display_resolution(mon["gdi"], w, h)
        if ok:
            if msg != "already set":
                self.log(f"Virtual display set to {w}x{h}.")
        elif msg == "not offered":
            if vdd_registry_mode() == (w, h):
                self.log(f"The driver has {w}x{h} saved but doesn't offer it yet. Restart Windows to finish, "
                         "or pick another size.")
            else:
                self.log(f"The virtual display doesn't offer {w}x{h} yet. Click 'Apply resolution' under "
                         "Mirror Setup to add it (Windows asks for admin permission once).")
        else:
            self.log(f"Couldn't set the virtual display to {w}x{h}: {msg}")
        self.events.put(("vdd", None))

    def vdd_install_driver(self):
        if not self.vdd_busy:
            self.vdd_busy = True
            threading.Thread(target=self._vdd_install, name="vdd-install", daemon=True).start()

    def _vdd_install(self):
        import tempfile
        import urllib.request
        folder = None
        try:
            folder = tempfile.mkdtemp(prefix="vortex-vdd-")
            path = os.path.join(folder, os.path.basename(VDD_INSTALLER_URL))
            self.log(f"Downloading the Parsec Virtual Display driver from {VDD_INSTALLER_URL} ...")
            with urllib.request.urlopen(VDD_INSTALLER_URL, timeout=60) as r, open(path, "wb") as f:
                shutil.copyfileobj(r, f)
            status, signer = authenticode_signer(path)
            if status != "Valid" or VDD_SIGNER not in signer:
                self.log(f"Not installing: the download isn't signed by {VDD_SIGNER} "
                         f"(signature check: {status or 'no signature'}).")
                return
            self.log(f"Download verified (signed by {VDD_SIGNER}). Windows will ask for permission to install it.")
            code = run_elevated(path, "", timeout_ms=600000)
            if code is None:
                self.log("Driver install cancelled.")
            elif self.vdd_installed(refresh=True):
                self.log("Virtual display driver installed.")
            else:
                self.log(f"The installer finished (code {code}) but the driver isn't ready. Restarting Windows "
                         "usually fixes that.")
        except Exception as e:
            self.log(f"Driver install failed: {e}")
        finally:
            self.vdd_busy = False
            self.events.put(("vdd", None))
            if folder:
                shutil.rmtree(folder, ignore_errors=True)

    def vdd_apply_resolution(self, w, h):
        w, h = max(640, min(7680, int(w))), max(320, min(4320, int(h)))
        self.store.set("mirror.vdd_width", w)
        self.store.set("mirror.vdd_height", h)
        if not self.vdd_busy:
            self.vdd_busy = True
            threading.Thread(target=self._vdd_apply, args=(w, h), name="vdd-resolution", daemon=True).start()

    def _vdd_apply(self, w, h):
        try:
            if not self.vdd_installed(refresh=True):
                self.log(f"Saved {w}x{h}. The virtual display needs the Parsec driver first (Install driver).")
                return
            mon = next((m for m in list_monitors() if m["virtual"]), None)
            offered = mon is not None and (w, h) in display_modes(mon["gdi"])
            if not offered and (w, h) not in VDD_BUILTIN_MODES and vdd_registry_mode() != (w, h):
                self.log(f"Adding {w}x{h} to the virtual display driver. Windows will ask for admin permission.")
                self.vdd.unplug()   # the driver adapter restarts; it comes back on below if it's needed
                script = (
                    "$ErrorActionPreference = 'Stop'\n"
                    f"$k = 'HKLM:\\{VDD_REG_KEY}'\n"
                    "if (-not (Test-Path $k)) { New-Item -Path $k -Force | Out-Null }\n"
                    f"Set-ItemProperty -Path $k -Name width -Value {int(w)} -Type DWord\n"
                    f"Set-ItemProperty -Path $k -Name height -Value {int(h)} -Type DWord\n"
                    "Set-ItemProperty -Path $k -Name hz -Value 60 -Type DWord\n"
                    "$d = Get-PnpDevice -PresentOnly | Where-Object { $_.HardwareID -contains 'Root\\Parsec\\VDA' }\n"
                    "foreach ($x in $d) { & pnputil.exe /restart-device \"$($x.InstanceId)\" | Out-Null }\n"
                    "exit 0\n")
                encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
                code = run_elevated("powershell.exe", f"-NoProfile -NonInteractive -WindowStyle Hidden "
                                                      f"-EncodedCommand {encoded}")
                if code is None:
                    self.log("Cancelled; the resolution was saved here but not added to the driver.")
                    return
                if code != 0 or vdd_registry_mode() != (w, h):
                    self.log(f"Couldn't add {w}x{h} to the driver (code {code}).")
                    return
                self.log(f"{w}x{h} added to the driver.")
                self.quit_ev.wait(2.0)   # let the adapter come back
            if self.vdd_wanted() or self.vdd.plugged:
                self._vdd_mode_due = time.time() + 15.0   # the worker sets it once the display is there
            else:
                self.log(f"Saved. The virtual display will use {w}x{h} next time it turns on.")
        except Exception as e:
            self.log(f"Virtual display resolution: {e}")
        finally:
            self.vdd_busy = False
            self.events.put(("vdd", None))

    def set_mirror_frame(self, data):
        try:
            bits = np.unpackbits(np.frombuffer(data, dtype=np.uint8))[:OLED_W * OLED_H]
            self.mirror_frame = bits.reshape(OLED_H, OLED_W).astype(bool)
        except Exception:
            self.mirror_frame = None

    # ---------------- VU meter ----------------
    def set_vu_sensitivity(self, value):
        value = max(1.0, min(60.0, float(value)))
        self.vu_gain = value
        self.store.set("audio.vu_sensitivity", round(value, 1))

    def rebind_vu(self):
        self.log("Rebinding VU source...")
        self.rebind_ev.set()

    def _vu_worker(self):
        try:
            import soundcard as sc
        except Exception as e:
            self.log(f"VU meter unavailable (soundcard): {e}")
            return

        def guid_tail(dev_id):
            m = re.search(r"\}\.\{([0-9a-fA-F\-]+)\}", dev_id or "")
            return m.group(1).lower() if m else (dev_id or "").lower()

        def pick_loopback():
            spk = sc.default_speaker()
            if not spk:
                return None
            loopbacks = [m for m in sc.all_microphones(include_loopback=True)
                         if getattr(m, "isloopback", False)]
            want = guid_tail(getattr(spk, "id", ""))
            exact = [m for m in loopbacks if guid_tail(getattr(m, "id", "")) == want]
            by_name = [m for m in loopbacks if spk.name.lower() in (m.name or "").lower()]
            pick = exact or by_name or loopbacks
            return pick[0] if pick else None

        while not self.quit_ev.is_set():
            self.rebind_ev.clear()
            try:
                mic = pick_loopback()
            except Exception:
                mic = None
            if mic is None:
                self._clear_levels()
                self.quit_ev.wait(1.0)
                continue
            self.vu_source = mic.name
            self.log(f"VU source: {mic.name}")
            bass = BassMeter(SAMPLE_RATE)
            try:
                with mic.recorder(samplerate=SAMPLE_RATE) as rec:
                    while not self.quit_ev.is_set() and not self.rebind_ev.is_set():
                        # no frame count: each packet as soon as Windows has it (~10 ms of sound),
                        # instead of waiting until 1024 frames (21 ms) have piled up
                        data = rec.record()
                        if data.size == 0:
                            continue
                        gain = self.vu_gain
                        if data.ndim == 1:
                            l_peak = r_peak = float(np.max(np.abs(data)))
                        else:
                            l_peak = float(np.max(np.abs(data[:, 0])))
                            r_peak = float(np.max(np.abs(data[:, 1]))) if data.shape[1] > 1 else l_peak
                        self._publish_levels(int(min(8.0, l_peak * gain)), int(min(8.0, r_peak * gain)),
                                             bass.feed(data, self.bass_sens))
            except Exception as e:
                self.log(f"VU capture error: {e}")
                self.quit_ev.wait(1.0)
            self._clear_levels()

    # ---------------- default output watcher (volume + device) ----------------
    def _endpoint_worker(self):
        com_init()
        try:
            from ctypes import POINTER, cast
            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        except Exception as e:
            self.log(f"Volume / output watcher unavailable (pycaw): {e}")
            return
        enum = None
        vol = None
        cur_id = None
        while not self.quit_ev.is_set():
            try:
                if enum is None:
                    enum = AudioUtilities.GetDeviceEnumerator()
                dev = enum.GetDefaultAudioEndpoint(0, 1)   # eRender, eMultimedia
                did = dev.GetId()
                if did != cur_id or vol is None:
                    vol = cast(dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None),
                               POINTER(IAudioEndpointVolume))
                    if did != cur_id:
                        try:
                            name = AudioUtilities.CreateDevice(dev).FriendlyName or "Default"
                        except Exception:
                            name = "Default"
                        changed = cur_id is not None
                        cur_id = did
                        with self.lock:
                            self.default_out_id = did
                            self.default_out_name = name
                        if changed:
                            self.log(f"Default output is now: {name}")
                            self.rebind_ev.set()   # make the VU meter follow the new output
                        self.ast_dirty.set()
                        self.events.put(("default_out", name))
                self.volume = int(round(vol.GetMasterVolumeLevelScalar() * 100))
            except Exception:
                enum = None
                vol = None
            self.quit_ev.wait(0.25)

    # ---------------- audio switching ----------------
    def request_output_devices(self):
        threading.Thread(target=self._list_devices_worker, daemon=True).start()

    def _list_devices_worker(self):
        com_init()
        items = []
        try:
            from pycaw.pycaw import AudioUtilities
            from pycaw.constants import EDataFlow, DEVICE_STATE
            for d in AudioUtilities.GetAllDevices(EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value):
                items.append((d.FriendlyName or d.id, d.id))
        except Exception as e:
            self.log(f"Could not list audio devices: {e}")
        items.sort(key=lambda x: x[0].lower())
        self.events.put(("devices", items))

    def audio_key(self, idx):
        """Audio menu key from the pad (or the test buttons in the app)."""
        if idx not in (0, 1, 2, 3):
            return
        threading.Thread(target=self._audio_key_worker, args=(idx,), daemon=True).start()

    def _audio_key_worker(self, idx):
        if not self._action_lock.acquire(blocking=False):
            return
        try:
            if idx < 2:
                ok, msg = self.switch_output(idx)
            else:
                ok, msg = self.apply_eq(idx - 2)
        except Exception as e:
            ok, msg = False, "ERROR"
            self.log(f"Audio switch error: {e}")
        finally:
            self._action_lock.release()
        with self.lock:
            self.audio_msg = pad_text(msg, 25)
            self.audio_msg_at = time.time()
        self.ast_dirty.set()

    def switch_output(self, i):
        label = "Output A" if i == 0 else "Output B"
        out = self.store.get("audio.outputs")[i]
        if not out.get("id"):
            self.log(f"{label} is not set. Pick a device under Audio Switcher.")
            return False, f"{label.upper()} NOT SET"
        com_init()
        from pycaw.pycaw import AudioUtilities
        from pycaw.constants import EDataFlow, DEVICE_STATE, ERole
        active = {d.id for d in AudioUtilities.GetAllDevices(EDataFlow.eRender.value,
                                                             DEVICE_STATE.ACTIVE.value)}
        name = out.get("name") or label
        if out["id"] not in active:
            self.log(f"{label} ({name}) is not connected.")
            return False, "DEVICE NOT FOUND"
        roles = [ERole.eConsole, ERole.eMultimedia]
        if self.store.get("audio.set_communications"):
            roles.append(ERole.eCommunications)
        try:
            AudioUtilities.SetDefaultDevice(out["id"], roles)
        except Exception as e:
            self.log(f"Could not switch to {name}: {e}")
            return False, "SWITCH FAILED"
        with self.lock:
            self.default_out_id = out["id"]
            self.default_out_name = name
        self.log(f"Default output -> {name}")
        return True, f"OUT: {short_device_name(name)}"

    def apply_eq(self, j):
        label = "EQ A" if j == 0 else "EQ B"
        preset = (self.store.get("audio.eq_presets")[j] or "").strip()
        if not preset:
            self.log(f"{label} is not set. Pick a Peace preset under Audio Switcher.")
            return False, f"{label} NOT SET"
        exe = find_peace_exe(self.store.get("audio.peace_path"))
        if not exe:
            self.log("Peace.exe not found. Set its location under Audio Switcher.")
            return False, "PEACE NOT FOUND"
        if not os.path.exists(os.path.join(os.path.dirname(exe), preset + ".peace")):
            self.log(f"Peace preset '{preset}' was not found next to Peace.exe.")
            return False, "PRESET NOT FOUND"
        running = process_running(os.path.basename(exe))
        # Peace's documented command line: "<configuration>" "start" "stay|hide" "silent"
        #   "hide": Peace switches the configuration and stays in (or goes to) the tray,
        #           so its window does not pop up. If Peace is not running it starts in the tray.
        #   "stay": a running Peace keeps its window as it is (open stays open).
        hide = bool(self.store.get("audio.peace_hide")) or not running
        args = [exe, preset, "start", "hide" if hide else "stay", "silent"]
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(args, cwd=os.path.dirname(exe), creationflags=flags, close_fds=True)
        self.store.set("audio.active_eq", j)
        self.log(f"EQ -> {preset} (Peace)")
        return True, f"EQ: {preset}"

    def active_output_index(self):
        with self.lock:
            cur = self.default_out_id
        for i, o in enumerate(self.store.get("audio.outputs")):
            if o.get("id") and o["id"] == cur:
                return i
        return -1

    def build_ast_line(self):
        out_idx = self.active_output_index()
        eq_idx = self.store.get("audio.active_eq")
        presets = self.store.get("audio.eq_presets")
        with self.lock:
            out_name = pad_text(short_device_name(self.default_out_name), 21)
            msg = self.audio_msg if time.time() - self.audio_msg_at < 3.0 else ""
            self.audio_msg = ""
        eq_name = pad_text(presets[eq_idx], 21) if eq_idx in (0, 1) else ""
        return f"AST:{out_idx}|{eq_idx}|{out_name}|{eq_name}|{msg}"

    # ---------------- Discord ----------------
    def discord_apply(self):
        """Hot-swap users/server/channel; restart if the token changed."""
        cfg = self.store.get("discord")
        bot = self.discord_bot
        s = self.session
        if self.mode() != "discord" or s is None or not s.alive():
            self.log("Discord settings saved.")
            return
        if bot is None or getattr(s, "_token_used", None) not in (None, cfg.get("bot_token")):
            self.restart_ev.set()
            self.log("Discord settings saved, restarting the bot...")
            return
        bot.guild_id = int(cfg.get("guild_id") or 0)
        bot.vc_id = int(cfg.get("voice_channel_id") or 0)
        bot.user_configs = cfg.get("users") or []
        if s.loop is not None:
            asyncio.run_coroutine_threadsafe(bot.send_status_update(), s.loop)
        self.log("Discord settings saved and applied.")


# ============================================================================
# OLED PREVIEW RENDERER (128x64, mirrors what the firmware draws)
# ============================================================================
# Classic 5x7 font, ASCII 0x20-0x7F, column bytes (bit 0 = top row)
_FONT5X7 = [
    0x00,0x00,0x00,0x00,0x00,  0x00,0x00,0x5F,0x00,0x00,  0x00,0x07,0x00,0x07,0x00,
    0x14,0x7F,0x14,0x7F,0x14,  0x24,0x2A,0x7F,0x2A,0x12,  0x23,0x13,0x08,0x64,0x62,
    0x36,0x49,0x55,0x22,0x50,  0x00,0x05,0x03,0x00,0x00,  0x00,0x1C,0x22,0x41,0x00,
    0x00,0x41,0x22,0x1C,0x00,  0x14,0x08,0x3E,0x08,0x14,  0x08,0x08,0x3E,0x08,0x08,
    0x00,0x50,0x30,0x00,0x00,  0x08,0x08,0x08,0x08,0x08,  0x00,0x60,0x60,0x00,0x00,
    0x20,0x10,0x08,0x04,0x02,  0x3E,0x51,0x49,0x45,0x3E,  0x00,0x42,0x7F,0x40,0x00,
    0x42,0x61,0x51,0x49,0x46,  0x21,0x41,0x45,0x4B,0x31,  0x18,0x14,0x12,0x7F,0x10,
    0x27,0x45,0x45,0x45,0x39,  0x3C,0x4A,0x49,0x49,0x30,  0x01,0x71,0x09,0x05,0x03,
    0x36,0x49,0x49,0x49,0x36,  0x06,0x49,0x49,0x29,0x1E,  0x00,0x36,0x36,0x00,0x00,
    0x00,0x56,0x36,0x00,0x00,  0x08,0x14,0x22,0x41,0x00,  0x14,0x14,0x14,0x14,0x14,
    0x00,0x41,0x22,0x14,0x08,  0x02,0x01,0x51,0x09,0x06,  0x32,0x49,0x79,0x41,0x3E,
    0x7E,0x11,0x11,0x11,0x7E,  0x7F,0x49,0x49,0x49,0x36,  0x3E,0x41,0x41,0x41,0x22,
    0x7F,0x41,0x41,0x22,0x1C,  0x7F,0x49,0x49,0x49,0x41,  0x7F,0x09,0x09,0x09,0x01,
    0x3E,0x41,0x49,0x49,0x7A,  0x7F,0x08,0x08,0x08,0x7F,  0x00,0x41,0x7F,0x41,0x00,
    0x20,0x40,0x41,0x3F,0x01,  0x7F,0x08,0x14,0x22,0x41,  0x7F,0x40,0x40,0x40,0x40,
    0x7F,0x02,0x0C,0x02,0x7F,  0x7F,0x04,0x08,0x10,0x7F,  0x3E,0x41,0x41,0x41,0x3E,
    0x7F,0x09,0x09,0x09,0x06,  0x3E,0x41,0x51,0x21,0x5E,  0x7F,0x09,0x19,0x29,0x46,
    0x46,0x49,0x49,0x49,0x31,  0x01,0x01,0x7F,0x01,0x01,  0x3F,0x40,0x40,0x40,0x3F,
    0x1F,0x20,0x40,0x20,0x1F,  0x7F,0x20,0x18,0x20,0x7F,  0x63,0x14,0x08,0x14,0x63,
    0x03,0x04,0x78,0x04,0x03,  0x61,0x51,0x49,0x45,0x43,  0x00,0x7F,0x41,0x41,0x00,
    0x02,0x04,0x08,0x10,0x20,  0x00,0x41,0x41,0x7F,0x00,  0x04,0x02,0x01,0x02,0x04,
    0x40,0x40,0x40,0x40,0x40,  0x00,0x01,0x02,0x04,0x00,  0x20,0x54,0x54,0x54,0x78,
    0x7F,0x48,0x44,0x44,0x38,  0x38,0x44,0x44,0x44,0x20,  0x38,0x44,0x44,0x48,0x7F,
    0x38,0x54,0x54,0x54,0x18,  0x08,0x7E,0x09,0x01,0x02,  0x0C,0x52,0x52,0x52,0x3E,
    0x7F,0x08,0x04,0x04,0x78,  0x00,0x44,0x7D,0x40,0x00,  0x20,0x40,0x44,0x3D,0x00,
    0x7F,0x10,0x28,0x44,0x00,  0x00,0x41,0x7F,0x40,0x00,  0x7C,0x04,0x18,0x04,0x78,
    0x7C,0x08,0x04,0x04,0x78,  0x38,0x44,0x44,0x44,0x38,  0x7C,0x14,0x14,0x14,0x08,
    0x08,0x14,0x14,0x18,0x7C,  0x7C,0x08,0x04,0x04,0x08,  0x48,0x54,0x54,0x54,0x20,
    0x04,0x3F,0x44,0x40,0x20,  0x3C,0x40,0x40,0x20,0x7C,  0x1C,0x20,0x40,0x20,0x1C,
    0x3C,0x40,0x30,0x40,0x3C,  0x44,0x28,0x10,0x28,0x44,  0x0C,0x50,0x50,0x50,0x3C,
    0x44,0x64,0x54,0x4C,0x44,  0x00,0x08,0x36,0x41,0x00,  0x00,0x00,0x7F,0x00,0x00,
    0x00,0x41,0x36,0x08,0x00,  0x08,0x04,0x08,0x10,0x08,  0x00,0x00,0x00,0x00,0x00,
]

# Tiny 3x5 font for labels: 5 rows per glyph, each digit = 3 bits (MSB = left pixel)
_FONT3X5 = {
    "A": "25755", "B": "65656", "C": "34443", "D": "65556", "E": "74647", "F": "74644",
    "G": "34553", "H": "55755", "I": "72227", "J": "11152", "K": "55655", "L": "44447",
    "M": "57755", "N": "57775", "O": "25552", "P": "65644", "Q": "25563", "R": "65655",
    "S": "34216", "T": "72222", "U": "55557", "V": "55552", "W": "55775", "X": "55255",
    "Y": "55222", "Z": "71247", "0": "75557", "1": "26227", "2": "61247", "3": "61216",
    "4": "55711", "5": "74616", "6": "34757", "7": "71222", "8": "75757", "9": "75711",
    " ": "00000", "=": "07070", "-": "00700", "+": "02720", ":": "02020", ".": "00002",
    "/": "11244", "%": "51245",
}

# Same 16x16 icons as the firmware (MacroPadCode.ino)
ICONS16 = {
    "headphones": [
        "................", "....########....", "..##........##..", ".#............#.",
        ".#............#.", "#..............#", "#..............#", "#..............#",
        "####........####", "#####......#####", "#####......#####", "#####......#####",
        "#####......#####", "#####......#####", ".###........###.", "................",
    ],
    "speaker": [
        "................", "..############..", "..#..........#..", "..#....##....#..",
        "..#...#..#...#..", "..#....##....#..", "..#..........#..", "..#...####...#..",
        "..#..#....#..#..", "..#.#......#.#..", "..#.#..##..#.#..", "..#.#..##..#.#..",
        "..#.#......#.#..", "..#..#....#..#..", "..#...####...#..", "..############..",
    ],
    "eq": [
        "................", "...#.....#....#.", "...#.....#....#.", "...#....###...#.",
        "...#....###...#.", "..###...###...#.", "..###....#....#.", "..###....#...###",
        "...#.....#...###", "...#.....#...###", "...#.....#....#.", "...#.....#....#.",
        "...#.....#....#.", "...#.....#....#.", "...#.....#....#.", "................",
    ],
}
ICONS8 = {
    "prev": ["........", "#..#..#.", "#.##.##.", "#######.", "#.##.##.", "#..#..#.", "........", "........"],
    "play": ["........", "#...#.#.", "##..#.#.", "###.#.#.", "##..#.#.", "#...#.#.", "........", "........"],
    "mute": ["........", "..#.....", ".##.#.#.", "###..#..", ".##.#.#.", "..#.....", "........", "........"],
    "next": ["........", ".#..#..#", ".##.##.#", ".#######", ".##.##.#", ".#..#..#", "........", "........"],
}


def _art_to_array(rows):
    return np.array([[c == "#" for c in r] for r in rows], dtype=bool)


ICON_ARR = {k: _art_to_array(v) for k, v in {**ICONS16, **ICONS8}.items()}


def _glyph5x7(code):
    i = (code - 0x20) * 5
    cols = _FONT5X7[i:i + 5] or [0] * 5
    return np.array([[(cols[x] >> y) & 1 for x in range(5)] for y in range(8)], dtype=bool)


def _glyph3x5(digits):
    return np.array([[(int(d) >> (2 - x)) & 1 for x in range(3)] for d in digits], dtype=bool)


GLYPHS_5X7 = {code: _glyph5x7(code) for code in range(0x20, 0x80)}
GLYPHS_3X5 = {ch: _glyph3x5(d) for ch, d in _FONT3X5.items()}


class Canvas:
    """1-bit 128x64 drawing surface with the few primitives the previews need."""

    def __init__(self):
        self.px = np.zeros((OLED_H, OLED_W), dtype=bool)
        self.clip = (0, 0, OLED_W, OLED_H)

    def clear(self):
        self.px[:] = False

    def _fill(self, x0, y0, x1, y1, v):
        cx0, cy0, cx1, cy1 = self.clip
        x0, y0 = max(x0, cx0), max(y0, cy0)
        x1, y1 = min(x1, cx1), min(y1, cy1)
        if x1 > x0 and y1 > y0:
            if v == "xor":
                self.px[y0:y1, x0:x1] ^= True
            else:
                self.px[y0:y1, x0:x1] = v

    def box(self, x, y, w, h, v=True):
        self._fill(x, y, x + w, y + h, v)

    def hline(self, x, y, w, v=True):
        self._fill(x, y, x + w, y + 1, v)

    def vline(self, x, y, h, v=True):
        self._fill(x, y, x + 1, y + h, v)

    def frame(self, x, y, w, h, v=True):
        self.hline(x, y, w, v)
        self.hline(x, y + h - 1, w, v)
        self.vline(x, y + 1, h - 2, v)
        self.vline(x + w - 1, y + 1, h - 2, v)

    def rframe(self, x, y, w, h, v=True):
        self.hline(x + 2, y, w - 4, v)
        self.hline(x + 2, y + h - 1, w - 4, v)
        self.vline(x, y + 2, h - 4, v)
        self.vline(x + w - 1, y + 2, h - 4, v)
        for dx, dy in ((1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2)):
            self.box(x + dx, y + dy, 1, 1, v)

    def rbox(self, x, y, w, h, v=True):
        self.box(x, y, w, h, v)
        for dx, dy in ((0, 0), (1, 0), (0, 1), (w - 1, 0), (w - 2, 0), (w - 1, 1),
                       (0, h - 1), (1, h - 1), (0, h - 2), (w - 1, h - 1), (w - 2, h - 1), (w - 1, h - 2)):
            self.box(x + dx, y + dy, 1, 1, not v)

    def blit(self, x, y, arr, v=True):
        """Set the pixels where arr is True (transparent elsewhere)."""
        h, w = arr.shape
        cx0, cy0, cx1, cy1 = self.clip
        x0, y0 = max(x, cx0), max(y, cy0)
        x1, y1 = min(x + w, cx1), min(y + h, cy1)
        if x1 <= x0 or y1 <= y0:
            return
        region = self.px[y0:y1, x0:x1]
        region[arr[y0 - y:y1 - y, x0 - x:x1 - x]] = v

    def icon(self, x, y, name, v=True):
        self.blit(x, y, ICON_ARR[name], v)

    @staticmethod
    def text_width(s, small=False):
        return max(0, len(s) * (4 if small else 6) - 1)

    def text(self, x, y, s, v=True, small=False):
        """Draw text with its top-left at (x, y)."""
        for ch in s:
            if small:
                self.blit(x, y, GLYPHS_3X5.get(ch.upper(), GLYPHS_3X5[" "]), v)
                x += 4
            else:
                code = ord(ch)
                self.blit(x, y, GLYPHS_5X7.get(code, GLYPHS_5X7[0x3F]), v)
                x += 6
        return x

    def text_center(self, y, s, v=True, small=False, x0=0, x1=OLED_W):
        w = self.text_width(s, small)
        self.text(x0 + (x1 - x0 - w) // 2, y, s, v, small)


def render_oled(canvas, be, store, menu_test=False, vol_popup=False):
    """Approximate the pad's screen for the current mode."""
    c = canvas
    c.clear()
    mode = store.get("mode")
    connected = be.session_alive()

    if mode == "mirror" and be.mirror_frame is not None and connected:
        c.px[:] = be.mirror_frame
        return

    if mode == "music" or mode == "mirror":
        if be.pad_menu_open or menu_test:
            _render_audio_menu(c, be, store)
        else:
            _render_music(c, be, vol_popup)
    elif mode == "rhythm":
        _render_rhythm(c, store)
    elif mode == "discord":
        _render_discord(c, be)

    if not connected:
        c.box(30, 22, 68, 18, False)
        c.frame(30, 22, 68, 18, True)
        c.box(32, 24, 64, 14, True)
        c.text_center(27, "OFFLINE", v=False)


def _render_music(c, be, vol_popup):
    title, artist, elapsed, total, playing = be.media
    l, r = be.levels
    for i in range(8):
        y = 40 - i * 5
        curve = abs(4 - i)
        if i < l:
            c.box(2 + curve, y, 5, 3)
        if i < r:
            c.box(121 - curve, y, 5, 3)
    for x, name in ((14, "prev"), (46, "play"), (77, "mute"), (107, "next")):
        c.icon(x, 56, name)

    if vol_popup:
        c.icon(56, 8, "speaker")
        c.text_center(30, f"Volume: {be.volume}%")
        return

    t = pad_text(title, 79) or "No Media"
    left, right = 18, 110
    tw = c.text_width(t)
    c.clip = (left, 0, right, 20)
    if tw > right - left:
        span = tw + (right - left)
        off = int(time.time() * 33) % span
        c.text(right - off, 7, t)
    else:
        c.text(left + (right - left - tw) // 2, 7, t)
    c.clip = (0, 0, OLED_W, OLED_H)

    a = pad_text(artist, 79)
    c.clip = (12, 0, 116, 30)
    c.text_center(18, a[:17], small=False, x0=12, x1=116)
    c.clip = (0, 0, OLED_W, OLED_H)

    el, tot = fmt_time(elapsed), fmt_time(total)
    bar_x = 22
    bar_w = 84
    c.frame(bar_x, 32, bar_w, 6)
    prog = min(1.0, elapsed / total) if total > 0 else 0.0
    fill = int((bar_w - 4) * prog)
    if fill > 0:
        c.box(bar_x + 2, 34, fill, 2)
    c.text(bar_x, 41, el, small=True)
    c.text(bar_x + bar_w - c.text_width(tot, True), 41, tot, small=True)


def _render_audio_menu(c, be, store):
    c.text(2, 1, "AUDIO SWITCH")
    c.text(86, 2, "CLICK=EXIT", small=True)
    c.hline(0, 10, 128)
    out_idx = be.active_output_index()
    eq_idx = store.get("audio.active_eq")
    icons = ["headphones", "speaker", "eq", "eq"]
    labels = ["OUT A", "OUT B", "EQ A", "EQ B"]
    for i in range(4):
        x, y = 2 + i * 32, 13
        active = (out_idx == i) if i < 2 else (eq_idx == i - 2)
        if active:
            c.rbox(x, y, 28, 28, True)
        else:
            c.rframe(x, y, 28, 28, True)
        c.icon(x + 6, y + 2, icons[i], v=not active)
        w = c.text_width(labels[i], True)
        c.text(x + (28 - w) // 2, y + 20, labels[i], v=not active, small=True)
    with be.lock:
        out_name = pad_text(short_device_name(be.default_out_name), 17)
    presets = store.get("audio.eq_presets")
    eq_name = pad_text(presets[eq_idx], 17) if eq_idx in (0, 1) else "-"
    c.text(2, 46, "OUT")
    c.text(22, 46, out_name or "-")
    c.text(2, 55, "EQ")
    c.text(22, 55, eq_name or "-")


def _render_rhythm(c, store):
    keys = store.get("device.keys")
    c.text(10, 4, "KPS")
    c.text(12, 20, "0")
    c.vline(40, 0, 64)
    for i in range(4):
        x, y = 48 + i * 20, 48
        c.frame(x, y, 16, 16)
        c.text(x + 5, y + 4, keys[i][:4])


def _render_discord(c, be):
    users = list(be.discord_users) + [("-", "N")] * 4
    for i in range(4):
        y = i * 16
        c.frame(2, y + 2, 12, 12)
        c.text(5, y + 4, str(i + 1))
        name, status = users[i]
        c.text(18, y + 4, (name or "-")[:12])
        if status == "M":
            c.box(96, y + 3, 30, 10)
            c.text(99, y + 5, "MUTE", v=False, small=True)
        elif status == "T":
            c.frame(96, y + 3, 30, 10)
            c.text(99, y + 5, "TALK", small=True)
        elif status == "D":
            c.text(97, y + 5, "OFFLINE", small=True)
        else:
            c.text(101, y + 5, "NONE", small=True)
        if i < 3:
            c.hline(0, y + 15, 128)


# ============================================================================
# GUI
# ============================================================================
FAMILY_AUDIOWIDE = None
FAMILY_NOTO = None


def load_fonts():
    global FAMILY_AUDIOWIDE, FAMILY_NOTO
    for fname in ("Audiowide-Regular.ttf", "NotoSans-Regular.ttf"):
        p = asset_path("Font", fname)
        if os.path.exists(p):
            fid = QtGui.QFontDatabase.addApplicationFont(p)
            fams = QtGui.QFontDatabase.applicationFontFamilies(fid) if fid != -1 else []
            if fams:
                if "Audiowide" in fname:
                    FAMILY_AUDIOWIDE = fams[0]
                else:
                    FAMILY_NOTO = fams[0]


def brand_font(px):
    f = QtGui.QFont(FAMILY_AUDIOWIDE or "Segoe UI")
    if not FAMILY_AUDIOWIDE:
        f.setBold(True)
    f.setPixelSize(px)
    return f


def brand_style(px):
    """Widget-level stylesheet so the global label rule can't shrink the brand text."""
    family = FAMILY_AUDIOWIDE or "Segoe UI"
    weight = "normal" if FAMILY_AUDIOWIDE else "bold"
    return (f"color: white; background: transparent; font-family: '{family}'; "
            f"font-size: {px}px; font-weight: {weight};")


def make_arrow_icon():
    """Draw the combo box chevron once and return its path (QSS needs a file)."""
    path = os.path.join(SETTINGS_DIR, "ui", "arrow_down.png")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pm = QtGui.QPixmap(24, 24)
        pm.fill(Qt.transparent)
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        pen = QtGui.QPen(QtGui.QColor(255, 255, 255, 200), 3)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.drawPolyline([QtCore.QPointF(5, 9), QtCore.QPointF(12, 16), QtCore.QPointF(19, 9)])
        p.end()
        pm.save(path, "PNG")
        return path.replace("\\", "/")
    except Exception:
        return ""


def build_qss(arrow_path=""):
    arrow = (f"QFrame#card QComboBox::down-arrow {{ image: url({arrow_path}); width: 12px; height: 12px; }}"
             if arrow_path else "")
    return GLOBAL_QSS + arrow


GLOBAL_QSS = f"""
QToolTip {{ background: #141a24; color: white; border: 1px solid rgba(255,255,255,0.15); padding: 4px 6px; }}
QMenu {{ background: #141a24; color: white; border: 1px solid rgba(255,255,255,0.12); padding: 4px; }}
QMenu::item {{ padding: 6px 22px 6px 14px; border-radius: 4px; }}
QMenu::item:selected {{ background: {ACCENT}; }}
QMenu::separator {{ height: 1px; background: rgba(255,255,255,0.12); margin: 4px 6px; }}

QFrame#card QLabel {{ color: rgba(255,255,255,0.88); font-size: 13px; background: transparent; }}
QFrame#card QLabel[role="h"] {{ color: white; font-size: 15px; font-weight: 600; }}
QFrame#card QLabel[role="hint"] {{ color: rgba(255,255,255,0.48); font-size: 12px; }}
QFrame#card QLabel[role="value"] {{ color: white; font-size: 13px; min-width: 44px; }}
QFrame#section {{ background: rgba(0,0,0,0.38); border-radius: 12px; }}

QFrame#card QLineEdit, QFrame#card QComboBox, QFrame#card QSpinBox {{
    background: rgba(255,255,255,0.10); border: 1px solid rgba(255,255,255,0.07);
    border-radius: 8px; padding: 6px 10px; color: white; font-size: 13px;
    selection-background-color: {ACCENT};
}}
QFrame#card QLineEdit:focus, QFrame#card QComboBox:focus, QFrame#card QSpinBox:focus {{ border: 1px solid {ACCENT}; }}
QFrame#card QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox QAbstractItemView {{
    background: #141a24; color: white; border: 1px solid rgba(255,255,255,0.12);
    selection-background-color: {ACCENT}; outline: 0;
}}

QFrame#card QPushButton[kind="primary"] {{
    background: {ACCENT}; color: white; border: none; border-radius: 8px;
    padding: 7px 16px; font-size: 13px;
}}
QFrame#card QPushButton[kind="primary"]:hover {{ background: #3aa0ee; }}
QFrame#card QPushButton[kind="ghost"] {{
    background: rgba(255,255,255,0.10); color: white; border: none; border-radius: 8px;
    padding: 7px 14px; font-size: 13px;
}}
QFrame#card QPushButton[kind="ghost"]:hover {{ background: rgba(255,255,255,0.18); }}
QFrame#card QPushButton:disabled {{ color: rgba(255,255,255,0.35); }}

QFrame#card QSlider::groove:horizontal {{ height: 4px; background: rgba(255,255,255,0.15); border-radius: 2px; }}
QFrame#card QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QFrame#card QSlider::handle:horizontal {{
    background: white; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px;
}}

QFrame#card QCheckBox {{ color: rgba(255,255,255,0.88); font-size: 13px; spacing: 8px; background: transparent; }}
QFrame#card QCheckBox::indicator {{
    width: 16px; height: 16px; border-radius: 4px;
    border: 1px solid rgba(255,255,255,0.35); background: rgba(255,255,255,0.06);
}}
QFrame#card QCheckBox::indicator:checked {{ background: {ACCENT}; border: 1px solid {ACCENT}; }}

QFrame#card QScrollArea {{ background: transparent; border: none; }}
QFrame#card QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: rgba(255,255,255,0.18); border-radius: 3px; min-height: 30px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
"""


class TitleBar(QtWidgets.QWidget):
    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.setFixedHeight(42)
        h = QtWidgets.QHBoxLayout(self)
        h.setContentsMargins(16, 6, 10, 4)
        h.setSpacing(6)

        self.title = QtWidgets.QLabel("VORTEX")
        self.title.setFont(brand_font(17))
        self.title.setStyleSheet(brand_style(17))
        h.addWidget(self.title)
        h.addStretch(1)

        self.status = QtWidgets.QToolButton()
        self.status.setCursor(Qt.PointingHandCursor)
        self.status.setToolTip("Connection - click for Pad Settings")
        self.status.clicked.connect(lambda: win.show_page("device"))
        h.addWidget(self.status)
        h.addSpacing(8)

        self.btn_tray = QtWidgets.QToolButton()
        self.btn_tray.setText("▾")
        self.btn_tray.setToolTip("Hide to tray")
        self.btn_min = QtWidgets.QToolButton()
        self.btn_min.setText("—")
        self.btn_min.setToolTip("Minimize")
        self.btn_close = QtWidgets.QToolButton()
        self.btn_close.setText("✕")
        self.btn_close.setToolTip("Quit (settings are saved)")
        for b in (self.btn_tray, self.btn_min, self.btn_close):
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet("""
                QToolButton { color: white; background: transparent; border: none;
                              padding: 2px 10px; font-size: 15px; }
                QToolButton:hover { background: rgba(255,255,255,0.08); border-radius: 6px; }
            """)
            h.addWidget(b)
        self.btn_close.setStyleSheet(self.btn_close.styleSheet() +
                                     "QToolButton:hover { background: rgba(232,17,35,0.85); }")
        self.btn_tray.clicked.connect(win.hide_to_tray)
        self.btn_min.clicked.connect(win.showMinimized)
        self.btn_close.clicked.connect(win.full_quit)
        self.set_status("off", "")

    def set_status(self, status, port):
        if getattr(self, "_status_key", None) == (status, port):
            return
        self._status_key = (status, port)
        colors ={"connected": "#3ddc84", "connecting": "#f5a623", "searching": "#f5a623", "off": "#8a8f98"}
        texts = {"connected": port or "Connected", "connecting": f"Connecting {port}".strip(),
                 "searching": "Searching...", "off": "Offline"}
        col = colors.get(status, "#8a8f98")
        self.status.setText(f"●  {texts.get(status, status)}")
        self.status.setStyleSheet(f"""
            QToolButton {{ color: {col}; background: rgba(255,255,255,0.06); border: none;
                          border-radius: 10px; padding: 3px 10px; font-size: 12px; }}
            QToolButton:hover {{ background: rgba(255,255,255,0.12); }}
        """)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.win.windowHandle():
            self.win.windowHandle().startSystemMove()
            e.accept()

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.win.toggle_maximized()


class MenuButton(QtWidgets.QPushButton):
    def __init__(self, text, indicator=True):
        super().__init__(text)
        self.indicator = indicator
        self.active = False
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(36)
        self.setFocusPolicy(Qt.NoFocus)
        self._apply()

    def set_active(self, on):
        on = bool(on)
        if on != self.active:
            self.active = on
            self._apply()

    def _apply(self):
        bar = "5px" if (self.active and self.indicator) else "0px"
        pad = "13px" if (self.active and self.indicator) else "18px"
        self.setStyleSheet(f"""
            QPushButton {{ color: white; text-align: left; padding-left: {pad}; font-size: 14px;
                          border: none; background: transparent; border-left: {bar} solid {ACCENT}; }}
            QPushButton:hover {{ background: rgba(255,255,255,0.05); }}
        """)


class LeftMenu(QtWidgets.QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setFixedWidth(228)
        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(10, 8, 6, 4)
        v.setSpacing(3)

        top = QtWidgets.QHBoxLayout()
        top.setSpacing(10)
        self.logo = QtWidgets.QLabel()
        self.logo.setFixedSize(50, 50)
        self.logo.setStyleSheet("background: transparent;")
        lp = asset_path("vortex logo png.png")
        if os.path.exists(lp):
            pm = QtGui.QPixmap(lp)
            dpr = self.devicePixelRatioF() or 1.0
            pm = pm.scaled(int(50 * dpr), int(50 * dpr), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pm.setDevicePixelRatio(dpr)
            self.logo.setPixmap(pm)
        brand = QtWidgets.QVBoxLayout()
        brand.setSpacing(0)
        b1 = QtWidgets.QLabel("VORTEX")
        b1.setFont(brand_font(27))
        b1.setStyleSheet(brand_style(27))
        b2 = QtWidgets.QLabel("Macro Pad")
        b2.setStyleSheet("color: rgba(255,255,255,0.85); font-size: 15px; background: transparent;")
        brand.addWidget(b1)
        brand.addWidget(b2)
        top.addWidget(self.logo, 0, Qt.AlignVCenter)
        top.addLayout(brand)
        top.addStretch(1)
        v.addLayout(top)
        v.addSpacing(12)

        def sep():
            line = QtWidgets.QFrame()
            line.setFixedHeight(1)
            line.setStyleSheet("background: rgba(255,255,255,0.18);")
            wrap = QtWidgets.QVBoxLayout()
            wrap.setContentsMargins(8, 5, 10, 5)
            wrap.addWidget(line)
            return wrap

        self.mode_buttons = {}
        for key in ("rhythm", "music", "discord", "mirror"):
            b = MenuButton(MODES[key][0])
            b.clicked.connect(lambda _=False, k=key: win.choose_mode(k))
            self.mode_buttons[key] = b
            v.addWidget(b)
        v.addLayout(sep())

        self.page_buttons = {}
        for key, label in (("console", "Console"), ("device", "Pad Settings"),
                           ("audio", "Audio Switcher"), ("screen", "Mirror Setup"),
                           ("discord", "Discord Setup")):
            b = MenuButton(label)
            b.clicked.connect(lambda _=False, k=key: win.show_page(k))
            self.page_buttons[key] = b
            v.addWidget(b)
        v.addLayout(sep())

        self.btn_rebind = MenuButton("Rebind VU Source", False)
        self.btn_reconnect = MenuButton("Reconnect Pad", False)
        self.btn_peace = MenuButton("Open Peace EQ", False)
        for b in (self.btn_rebind, self.btn_reconnect, self.btn_peace):
            v.addWidget(b)
        v.addStretch(1)
        self.btn_quit = MenuButton("Quit", False)
        v.addWidget(self.btn_quit)

        self.btn_rebind.clicked.connect(win.be.rebind_vu)
        self.btn_reconnect.clicked.connect(win.be.reconnect)
        self.btn_peace.clicked.connect(win.open_peace)
        self.btn_quit.clicked.connect(win.full_quit)

    def refresh(self, mode, page):
        for k, b in self.mode_buttons.items():
            b.set_active(k == mode)
        for k, b in self.page_buttons.items():
            b.set_active(k == page)


class OledWidget(QtWidgets.QWidget):
    """128x64 preview of the pad's blue-on-black OLED: lit pixels are blue, unlit ones black."""
    ON = (45, 160, 255)
    OFF = (0, 0, 0)
    BEZEL = (34, 38, 48)   # the frame around the glass, so the black panel stands out from the window

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.canvas = Canvas()
        self.setFixedSize(300, 164)
        self.setToolTip("Live preview of the macropad screen")
        self._rgb = np.zeros((OLED_H, OLED_W, 3), dtype=np.uint8)

    def paintEvent(self, e):
        render_oled(self.canvas, self.win.be, self.win.store,
                    vol_popup=self.win.volume_popup_active())
        px = self.canvas.px
        self._rgb[:] = self.OFF
        self._rgb[px] = self.ON
        img = QtGui.QImage(self._rgb.data, OLED_W, OLED_H, OLED_W * 3, QtGui.QImage.Format_RGB888)

        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        outer = QtCore.QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        p.setPen(Qt.NoPen)
        p.setBrush(QtGui.QColor(*self.BEZEL))
        p.drawRoundedRect(outer, 16, 16)
        inner = outer.adjusted(9, 9, -9, -9)
        p.setBrush(QtGui.QColor(*self.OFF))
        p.drawRoundedRect(inner, 12, 12)
        scale = int(min((inner.width() - 12) / OLED_W, (inner.height() - 10) / OLED_H) * 2) / 2.0
        tw, th = OLED_W * scale, OLED_H * scale
        target = QtCore.QRectF(inner.center().x() - tw / 2, inner.center().y() - th / 2, tw, th)
        p.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, False)
        p.drawImage(target, img)
        p.end()


class LogView(QtWidgets.QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setMaximumBlockCount(3000)
        self.setStyleSheet(f"""
            QPlainTextEdit {{ background: rgba(0,0,0,0.65); border: none; color: {ACCENT};
                              font-family: Consolas; font-size: 12px; padding: 10px; }}
        """)

    def append_line(self, line):
        sb = self.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 4
        self.appendPlainText(line)
        if at_bottom:
            sb.setValue(sb.maximum())


def section(title, hint=None):
    box = QtWidgets.QFrame()
    box.setObjectName("section")
    v = QtWidgets.QVBoxLayout(box)
    v.setContentsMargins(16, 12, 16, 14)
    v.setSpacing(8)
    t = QtWidgets.QLabel(title)
    t.setProperty("role", "h")
    v.addWidget(t)
    if hint:
        h = QtWidgets.QLabel(hint)
        h.setProperty("role", "hint")
        h.setWordWrap(True)
        v.addWidget(h)
    grid = QtWidgets.QGridLayout()
    grid.setHorizontalSpacing(10)
    grid.setVerticalSpacing(8)
    v.addLayout(grid)
    return box, grid


def hint_label(text):
    h = QtWidgets.QLabel(text)
    h.setProperty("role", "hint")
    h.setWordWrap(True)
    return h


def button(text, kind="ghost"):
    b = QtWidgets.QPushButton(text)
    b.setProperty("kind", kind)
    b.setCursor(Qt.PointingHandCursor)
    return b


def scroll_page(*sections):
    area = QtWidgets.QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QtWidgets.QFrame.NoFrame)
    inner = QtWidgets.QWidget()
    v = QtWidgets.QVBoxLayout(inner)
    v.setContentsMargins(0, 0, 6, 0)
    v.setSpacing(12)
    for s in sections:
        v.addWidget(s)
    v.addStretch(1)
    area.setWidget(inner)
    return area


class DevicePage(QtWidgets.QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.be, self.store = win.be, win.store
        self._loading = False

        # Connection
        conn, g = section("Connection")
        g.addWidget(QtWidgets.QLabel("COM port"), 0, 0)
        self.port_cb = QtWidgets.QComboBox()
        self.port_cb.setMinimumWidth(280)
        g.addWidget(self.port_cb, 0, 1)
        self.btn_refresh = button("Refresh")
        g.addWidget(self.btn_refresh, 0, 2)
        self.btn_connect = button("Connect", "primary")
        g.addWidget(self.btn_connect, 0, 3)
        g.setColumnStretch(1, 1)
        self.chk_auto = QtWidgets.QCheckBox("Connect automatically when the app starts")
        self.chk_min = QtWidgets.QCheckBox("Start hidden in the system tray")
        g.addWidget(self.chk_auto, 1, 0, 1, 4)
        g.addWidget(self.chk_min, 2, 0, 1, 4)

        # Lighting
        light, g2 = section("Lighting")
        g2.addWidget(QtWidgets.QLabel("RGB mode"), 0, 0)
        self.rgb_cb = QtWidgets.QComboBox()
        self.rgb_cb.addItems(RGB_MODES)
        g2.addWidget(self.rgb_cb, 0, 1)
        g2.addWidget(QtWidgets.QLabel("Brightness"), 1, 0)
        self.bright = QtWidgets.QSlider(Qt.Horizontal)
        self.bright.setRange(5, 255)
        g2.addWidget(self.bright, 1, 1)
        self.bright_val = QtWidgets.QLabel()
        self.bright_val.setProperty("role", "value")
        g2.addWidget(self.bright_val, 1, 2)
        g2.addWidget(QtWidgets.QLabel("Custom color"), 2, 0)
        crow = QtWidgets.QHBoxLayout()
        self.color_btn = QtWidgets.QPushButton()
        self.color_btn.setFixedSize(60, 28)
        self.color_btn.setCursor(Qt.PointingHandCursor)
        self.color_hex = QtWidgets.QLabel()
        crow.addWidget(self.color_btn)
        crow.addSpacing(8)
        crow.addWidget(self.color_hex)
        crow.addStretch(1)
        g2.addLayout(crow, 2, 1)
        # Music LED mode
        self.bass_lab = QtWidgets.QLabel("Bass sensitivity")
        g2.addWidget(self.bass_lab, 3, 0)
        self.bass = QtWidgets.QSlider(Qt.Horizontal)
        self.bass.setRange(30, 300)   # x0.01
        g2.addWidget(self.bass, 3, 1)
        self.bass_val = QtWidgets.QLabel()
        self.bass_val.setProperty("role", "value")
        g2.addWidget(self.bass_val, 3, 2)
        self.btn_bass_reset = button("Default")
        g2.addWidget(self.btn_bass_reset, 3, 3)
        self.bass_hint = hint_label("Music mode flashes the custom color with the bass of whatever is "
                                    "playing and lets it fade out. Higher sensitivity = softer bass "
                                    "lights it too.")
        g2.addWidget(self.bass_hint, 4, 0, 1, 4)
        g2.setColumnStretch(1, 1)

        # Keys
        keys, g3 = section("Keys (Rhythm mode)",
                           "Music mode keys are fixed: Prev · Play/Pause · Mute · Next. "
                           "Click the encoder in Music mode to open the audio switch menu.")
        self.key_cbs = []
        krow = QtWidgets.QHBoxLayout()
        for i in range(4):
            lab = QtWidgets.QLabel(f"K{i + 1}")
            cb = QtWidgets.QComboBox()
            cb.addItems(list(KEY_MAPPING.keys()))
            cb.setMinimumWidth(80)
            krow.addWidget(lab)
            krow.addWidget(cb)
            krow.addSpacing(10)
            self.key_cbs.append(cb)
        krow.addStretch(1)
        g3.addLayout(krow, 0, 0)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(scroll_page(conn, light, keys))

        self.btn_refresh.clicked.connect(self.refresh_ports)
        self.btn_connect.clicked.connect(self.toggle_connect)
        self.port_cb.activated.connect(self.on_port_chosen)
        self.chk_auto.toggled.connect(lambda on: self.store.set("auto_connect", bool(on)))
        self.chk_min.toggled.connect(lambda on: self.store.set("start_minimized", bool(on)))
        self.rgb_cb.currentTextChanged.connect(self.on_rgb_mode)
        self.bright.valueChanged.connect(self.on_brightness)
        self.bass.valueChanged.connect(self.on_bass)
        self.btn_bass_reset.clicked.connect(lambda: self.bass.setValue(int(round(BASS_SENS_DEFAULT * 100))))
        self.color_btn.clicked.connect(self.pick_color)
        for i, cb in enumerate(self.key_cbs):
            cb.currentTextChanged.connect(lambda t, i=i: self.on_key(i, t))

        self.refresh_ports()
        self.load()

    def load(self):
        self._loading = True
        d = self.store.get("device")
        self.chk_auto.setChecked(bool(self.store.get("auto_connect")))
        self.chk_min.setChecked(bool(self.store.get("start_minimized")))
        self.rgb_cb.setCurrentText(d["rgb_mode"])
        self.bright.setValue(int(d["brightness"]))
        self.bright_val.setText(str(int(d["brightness"])))
        self.bass.setValue(int(round(float(d["bass_sensitivity"]) * 100)))
        self.bass_val.setText(f"{float(d['bass_sensitivity']):.2f}x")
        self._show_bass_row(d["rgb_mode"] == "Music")
        for cb, k in zip(self.key_cbs, d["keys"]):
            cb.setCurrentText(k)
        self._show_color(d["color"])
        self._loading = False

    def _show_color(self, rgb):
        r, g, b = rgb
        self.color_btn.setStyleSheet(f"QPushButton {{ background: rgb({r},{g},{b}); border-radius: 6px;"
                                     f" border: 1px solid rgba(255,255,255,0.3); }}")
        self.color_hex.setText(f"#{r:02X}{g:02X}{b:02X}")

    def refresh_ports(self):
        saved = self.store.get("port")
        self.port_cb.blockSignals(True)
        self.port_cb.clear()
        self.port_cb.addItem("Auto-detect", "")
        found = False
        for p in serial.tools.list_ports.comports():
            tag = "  ★ macropad" if p.vid in MACROPAD_VIDS else ""
            self.port_cb.addItem(f"{p.device} - {p.description}{tag}", p.device)
            found = found or p.device == saved
        if saved and not found:
            self.port_cb.addItem(f"{saved} (not plugged in)", saved)
        idx = self.port_cb.findData(saved)
        self.port_cb.setCurrentIndex(max(0, idx))
        self.port_cb.blockSignals(False)

    def on_port_chosen(self, _idx):
        port = self.port_cb.currentData() or ""
        self.store.set("port", port)
        self.be.log(f"COM port set to {port or 'auto-detect'}.")
        self.be.connect()

    def toggle_connect(self):
        if self.be.want_connected:
            self.be.disconnect()
        else:
            self.be.connect()
        self.update_connect_button()

    def update_connect_button(self):
        self.btn_connect.setText("Disconnect" if self.be.want_connected else "Connect")

    def _show_bass_row(self, on):
        for w in (self.bass_lab, self.bass, self.bass_val, self.btn_bass_reset, self.bass_hint):
            w.setVisible(on)

    def on_rgb_mode(self, text):
        self._show_bass_row(text == "Music")
        if self._loading:
            return
        self.store.set("device.rgb_mode", text)
        self.win.schedule_cfg()

    def on_bass(self, v):
        self.bass_val.setText(f"{v / 100:.2f}x")
        if self._loading:
            return
        self.be.set_bass_sensitivity(v / 100)

    def on_brightness(self, v):
        self.bright_val.setText(str(v))
        if self._loading:
            return
        self.store.set("device.brightness", int(v))
        self.win.schedule_cfg()

    def pick_color(self):
        r, g, b = self.store.get("device.color")
        col = QtWidgets.QColorDialog.getColor(QtGui.QColor(r, g, b), self, "Custom RGB color")
        if not col.isValid():
            return
        rgb = [col.red(), col.green(), col.blue()]
        self.store.set("device.color", rgb)
        self._show_color(rgb)
        if self.rgb_cb.currentText() != "Custom":
            self.rgb_cb.setCurrentText("Custom")  # also schedules the push
        else:
            self.win.schedule_cfg()

    def on_key(self, i, text):
        if self._loading or text not in KEY_MAPPING:
            return
        keys = self.store.get("device.keys")
        keys[i] = text
        self.store.set("device.keys", keys)
        self.win.schedule_cfg()


class AudioPage(QtWidgets.QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.be, self.store = win.be, win.store
        self._devices = []

        outs, g = section("Output devices",
                          "Keys 1 and 2 in the pad's audio menu. The VU meter follows the new output.")
        self.out_cbs = []
        for i, (label, icon) in enumerate((("Output A", "🎧  Headphones"), ("Output B", "🔊  Speakers"))):
            g.addWidget(QtWidgets.QLabel(f"{label}  ·  {icon}"), i, 0)
            cb = QtWidgets.QComboBox()
            cb.setMinimumWidth(260)
            cb.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
            g.addWidget(cb, i, 1)
            test = button("Switch now")
            test.clicked.connect(lambda _=False, i=i: self.be.audio_key(i))
            g.addWidget(test, i, 2)
            cb.currentIndexChanged.connect(lambda _i, i=i: self.on_output(i))
            self.out_cbs.append(cb)
        g.setColumnStretch(1, 1)
        row = QtWidgets.QHBoxLayout()
        self.btn_refresh = button("Refresh devices")
        self.chk_comm = QtWidgets.QCheckBox("Also make it the default communication device")
        row.addWidget(self.btn_refresh)
        row.addSpacing(10)
        row.addWidget(self.chk_comm)
        row.addStretch(1)
        g.addLayout(row, 2, 0, 1, 3)
        self.cur_out = hint_label("Current default output: -")
        g.addWidget(self.cur_out, 3, 0, 1, 3)

        eqs, g2 = section("Peace EQ presets",
                          "Keys 3 and 4 in the pad's audio menu. Presets are your saved Peace "
                          "configurations (.peace files).")
        self.eq_cbs = []
        for j, label in enumerate(("EQ A", "EQ B")):
            g2.addWidget(QtWidgets.QLabel(label), j, 0)
            cb = QtWidgets.QComboBox()
            cb.setEditable(True)
            cb.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
            cb.setMinimumWidth(260)
            g2.addWidget(cb, j, 1)
            test = button("Apply now")
            test.clicked.connect(lambda _=False, j=j: self.be.audio_key(2 + j))
            g2.addWidget(test, j, 2)
            cb.currentTextChanged.connect(lambda t, j=j: self.on_eq(j, t))
            self.eq_cbs.append(cb)
        g2.addWidget(QtWidgets.QLabel("Peace.exe"), 2, 0)
        self.peace_edit = QtWidgets.QLineEdit()
        self.peace_edit.setPlaceholderText("Auto-detect (Equalizer APO config folder)")
        g2.addWidget(self.peace_edit, 2, 1)
        self.btn_browse = button("Browse...")
        g2.addWidget(self.btn_browse, 2, 2)
        self.peace_status = hint_label("")
        g2.addWidget(self.peace_status, 3, 0, 1, 3)
        self.chk_peace_hide = QtWidgets.QCheckBox("Keep Peace hidden in the tray when an EQ is applied")
        self.chk_peace_hide.setToolTip("Off: if Peace's window is open it stays open after the switch.")
        g2.addWidget(self.chk_peace_hide, 4, 0, 1, 3)
        g2.setColumnStretch(1, 1)

        vu, g3 = section("VU meter", "How strongly the pad's VU bars react to sound. "
                                     "Watch the bars on the pad preview above while music plays.")
        g3.addWidget(QtWidgets.QLabel("Sensitivity"), 0, 0)
        self.sens = QtWidgets.QSlider(Qt.Horizontal)
        self.sens.setRange(10, 600)   # x0.1
        g3.addWidget(self.sens, 0, 1)
        self.sens_val = QtWidgets.QLabel()
        self.sens_val.setProperty("role", "value")
        g3.addWidget(self.sens_val, 0, 2)
        self.btn_sens_reset = button("Default")
        g3.addWidget(self.btn_sens_reset, 0, 3)
        self.vu_src = hint_label("Source: -")
        g3.addWidget(self.vu_src, 1, 0, 1, 2)
        self.btn_rebind = button("Rebind source")
        g3.addWidget(self.btn_rebind, 1, 2, 1, 2)
        g3.setColumnStretch(1, 1)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(scroll_page(outs, eqs, vu))

        self.btn_refresh.clicked.connect(self.be.request_output_devices)
        self.chk_comm.toggled.connect(lambda on: self.store.set("audio.set_communications", bool(on)))
        self.btn_browse.clicked.connect(self.browse_peace)
        self.peace_edit.editingFinished.connect(self.on_peace_path)
        self.sens.valueChanged.connect(self.on_sens)
        self.btn_sens_reset.clicked.connect(lambda: self.sens.setValue(180))
        self.btn_rebind.clicked.connect(self.be.rebind_vu)

        self.chk_peace_hide.toggled.connect(lambda on: self.store.set("audio.peace_hide", bool(on)))

        self.chk_comm.setChecked(bool(self.store.get("audio.set_communications")))
        self.chk_peace_hide.setChecked(bool(self.store.get("audio.peace_hide")))
        self.peace_edit.setText(self.store.get("audio.peace_path") or "")
        self.sens.setValue(int(round(float(self.store.get("audio.vu_sensitivity")) * 10)))
        self.on_sens(self.sens.value())
        self.fill_devices([])
        self.fill_presets()
        self.be.request_output_devices()

    # ---- outputs ----
    def fill_devices(self, items):
        self._devices = items
        outs = self.store.get("audio.outputs")
        for i, cb in enumerate(self.out_cbs):
            cb.blockSignals(True)
            cb.clear()
            cb.addItem("— not set —", "")
            for name, did in items:
                cb.addItem(name, did)
            saved = outs[i]
            idx = cb.findData(saved["id"]) if saved["id"] else 0
            if saved["id"] and idx < 0:
                cb.addItem(f"{saved['name'] or saved['id']} (not connected)", saved["id"])
                idx = cb.count() - 1
            cb.setCurrentIndex(max(0, idx))
            cb.blockSignals(False)

    def on_output(self, i):
        cb = self.out_cbs[i]
        did = cb.currentData() or ""
        name = cb.currentText().replace(" (not connected)", "") if did else ""
        outs = self.store.get("audio.outputs")
        outs[i] = {"id": did, "name": name}
        self.store.set("audio.outputs", outs)
        self.be.ast_dirty.set()

    def set_current_output(self, name):
        self.cur_out.setText(f"Current default output: {name}")

    # ---- EQ ----
    def fill_presets(self):
        exe = find_peace_exe(self.store.get("audio.peace_path"))
        presets = list_peace_presets(exe)
        saved = self.store.get("audio.eq_presets")
        for j, cb in enumerate(self.eq_cbs):
            cb.blockSignals(True)
            cb.clear()
            cb.addItems(presets)
            cb.setEditText(saved[j])
            cb.blockSignals(False)
        if exe:
            self.peace_status.setText(f"Peace found: {exe}  ·  {len(presets)} presets")
        else:
            self.peace_status.setText("Peace not found - install Peace for Equalizer APO or set Peace.exe above.")

    def on_eq(self, j, text):
        presets = self.store.get("audio.eq_presets")
        presets[j] = text.strip()
        self.store.set("audio.eq_presets", presets)
        self.be.ast_dirty.set()

    def browse_peace(self):
        start = os.path.dirname(find_peace_exe(self.peace_edit.text())) or "C:\\"
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Locate Peace.exe", start,
                                                        "Peace (Peace*.exe);;Programs (*.exe)")
        if path:
            self.peace_edit.setText(os.path.normpath(path))
            self.on_peace_path()

    def on_peace_path(self):
        self.store.set("audio.peace_path", self.peace_edit.text().strip())
        self.fill_presets()

    # ---- VU ----
    def on_sens(self, v):
        value = v / 10.0
        self.sens_val.setText(f"{value:.1f}×")
        self.be.set_vu_sensitivity(value)


class MirrorPage(QtWidgets.QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.be, self.store = win.be, win.store
        self._loading = False

        # What to show
        src, g = section("What to show", "Screen Mirror sends this display to the pad's screen. "
                                          "Changes apply right away.")
        g.addWidget(QtWidgets.QLabel("Display"), 0, 0)
        self.src_cb = QtWidgets.QComboBox()
        g.addWidget(self.src_cb, 0, 1)
        self.btn_src_refresh = button("Refresh")
        g.addWidget(self.btn_src_refresh, 0, 2)
        g.addWidget(QtWidgets.QLabel("Fit"), 1, 0)
        self.fit_cb = QtWidgets.QComboBox()
        for k, label in MIRROR_FITS.items():
            self.fit_cb.addItem(label, k)
        g.addWidget(self.fit_cb, 1, 1)
        g.setColumnStretch(1, 1)

        # Look
        look, g2 = section("Look", "The pad has 128x64 on/off pixels. Dithered keeps pictures recognisable, "
                                   "Sharp keeps text crisp.")
        g2.addWidget(QtWidgets.QLabel("Style"), 0, 0)
        self.style_cb = QtWidgets.QComboBox()
        for k, label in MIRROR_STYLES.items():
            self.style_cb.addItem(label, k)
        g2.addWidget(self.style_cb, 0, 1, 1, 2)
        self.thr_lab = QtWidgets.QLabel("Threshold")
        g2.addWidget(self.thr_lab, 1, 0)
        self.thr = QtWidgets.QSlider(Qt.Horizontal)
        self.thr.setRange(1, 254)
        g2.addWidget(self.thr, 1, 1)
        self.thr_val = QtWidgets.QLabel()
        self.thr_val.setProperty("role", "value")
        g2.addWidget(self.thr_val, 1, 2)
        g2.addWidget(QtWidgets.QLabel("Max FPS"), 2, 0)
        self.fps = QtWidgets.QSlider(Qt.Horizontal)
        self.fps.setRange(2, 30)
        g2.addWidget(self.fps, 2, 1)
        self.fps_val = QtWidgets.QLabel()
        self.fps_val.setProperty("role", "value")
        g2.addWidget(self.fps_val, 2, 2)
        self.chk_invert = QtWidgets.QCheckBox("Invert (light pixels for dark areas)")
        g2.addWidget(self.chk_invert, 3, 0, 1, 3)
        g2.setColumnStretch(1, 1)

        # Virtual display
        vd, g3 = section("Virtual display",
                         "An extra screen that only the pad shows: drag windows onto it like any monitor. "
                         "It's added while Screen Mirror shows it and removed afterwards. Uses the free "
                         "Parsec Virtual Display driver.")
        g3.addWidget(QtWidgets.QLabel("Driver"), 0, 0)
        self.drv_lab = QtWidgets.QLabel("-")
        g3.addWidget(self.drv_lab, 0, 1, 1, 3)
        self.btn_install = button("Install driver", "primary")
        g3.addWidget(self.btn_install, 0, 4)
        g3.addWidget(QtWidgets.QLabel("Resolution"), 1, 0)
        self.preset_cb = QtWidgets.QComboBox()
        self.preset_cb.addItem("Custom", "")
        for w, h in VDD_PRESETS:
            note = " (same shape as the pad)" if w == 2 * h else ""
            self.preset_cb.addItem(f"{w} x {h}{note}", f"{w}x{h}")
        g3.addWidget(self.preset_cb, 1, 1)
        self.vw = QtWidgets.QSpinBox()
        self.vw.setRange(640, 7680)
        self.vh = QtWidgets.QSpinBox()
        self.vh.setRange(320, 4320)
        for sb in (self.vw, self.vh):
            sb.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
            sb.setFixedWidth(78)
            sb.setAlignment(Qt.AlignCenter)
        x = QtWidgets.QLabel("x")
        wh = QtWidgets.QHBoxLayout()
        wh.setSpacing(6)
        wh.addWidget(self.vw)
        wh.addWidget(x)
        wh.addWidget(self.vh)
        g3.addLayout(wh, 1, 2, 1, 2)
        self.btn_apply_res = button("Apply resolution")
        g3.addWidget(self.btn_apply_res, 1, 4)
        self.chk_keep = QtWidgets.QCheckBox("Keep the virtual display on while the app runs "
                                            "(windows stay where you put them)")
        g3.addWidget(self.chk_keep, 2, 0, 1, 5)
        self.vd_status = hint_label("")
        g3.addWidget(self.vd_status, 3, 0, 1, 4)
        self.btn_disp = button("Display settings")
        g3.addWidget(self.btn_disp, 3, 4)
        g3.setColumnStretch(1, 1)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(scroll_page(src, look, vd))

        self.src_cb.activated.connect(self.on_source)
        self.btn_src_refresh.clicked.connect(self.fill_sources)
        self.fit_cb.currentIndexChanged.connect(lambda _i: self._set("mirror.fit", self.fit_cb.currentData()))
        self.style_cb.currentIndexChanged.connect(self.on_style)
        self.thr.valueChanged.connect(self.on_threshold)
        self.fps.valueChanged.connect(self.on_fps)
        self.chk_invert.toggled.connect(lambda on: self._set("mirror.invert", bool(on)))
        self.chk_keep.toggled.connect(lambda on: self._set("mirror.vdd_keep_on", bool(on)))
        self.preset_cb.activated.connect(self.on_preset)
        self.vw.valueChanged.connect(self._sync_preset)
        self.vh.valueChanged.connect(self._sync_preset)
        self.btn_apply_res.clicked.connect(self.on_apply_res)
        self.btn_install.clicked.connect(self.on_install)
        self.btn_disp.clicked.connect(lambda: QtGui.QDesktopServices.openUrl(QtCore.QUrl("ms-settings:display")))

        self.status_timer = QtCore.QTimer(self)
        self.status_timer.setInterval(1500)
        self.status_timer.timeout.connect(self.refresh_status)
        self.load()

    def _set(self, path, value):
        if not self._loading:
            self.store.set(path, value)

    def load(self):
        self._loading = True
        m = self.store.get("mirror")
        self.fit_cb.setCurrentIndex(max(0, self.fit_cb.findData(m["fit"])))
        self.style_cb.setCurrentIndex(max(0, self.style_cb.findData(m["style"])))
        self.thr.setValue(m["threshold"])
        self.thr_val.setText(str(m["threshold"]))
        self.fps.setValue(m["fps"])
        self.fps_val.setText(str(m["fps"]))
        self.chk_invert.setChecked(m["invert"])
        self.chk_keep.setChecked(m["vdd_keep_on"])
        self.vw.setValue(m["vdd_width"])
        self.vh.setValue(m["vdd_height"])
        self._show_threshold(m["style"] == "sharp")
        self._loading = False
        self._sync_preset()
        self.fill_sources()

    def fill_sources(self):
        cur = self.store.get("mirror.source")
        self.src_cb.blockSignals(True)
        self.src_cb.clear()
        self.src_cb.addItem("Main display", "")
        found = cur in ("", "virtual")
        for i, m in enumerate([m for m in list_monitors() if not m["virtual"]]):
            self.src_cb.addItem(monitor_label(i, m), m["id"])
            found = found or m["id"] == cur
        need = "" if self.be.vdd_installed() else "  (install the driver below)"
        self.src_cb.addItem("Pad virtual display" + need, "virtual")
        if not found:
            self.src_cb.addItem(f"{self.store.get('mirror.source_name') or 'Saved display'} (not connected)", cur)
        self.src_cb.setCurrentIndex(max(0, self.src_cb.findData(cur)))
        self.src_cb.blockSignals(False)
        self.refresh_status()

    def on_source(self, _idx):
        data = self.src_cb.currentData()
        self.store.set("mirror.source", data or "")
        self.store.set("mirror.source_name", self.src_cb.currentText().split("  (")[0])
        if data == "virtual" and self.store.get("mode") != "mirror":
            self.be.log("Virtual display picked. It turns on when you switch to Screen Mirror.")
        self.refresh_status()

    def _show_threshold(self, on):
        for w in (self.thr_lab, self.thr, self.thr_val):
            w.setVisible(on)

    def on_style(self, _i):
        style = self.style_cb.currentData()
        self._show_threshold(style == "sharp")
        self._set("mirror.style", style)

    def on_threshold(self, v):
        self.thr_val.setText(str(v))
        self._set("mirror.threshold", int(v))

    def on_fps(self, v):
        self.fps_val.setText(str(v))
        self._set("mirror.fps", int(v))

    def on_preset(self, _i):
        wh = self.preset_cb.currentData()
        if wh:
            w, h = (int(v) for v in wh.split("x"))
            self.vw.setValue(w)
            self.vh.setValue(h)

    def _sync_preset(self, *_):
        idx = self.preset_cb.findData(f"{self.vw.value()}x{self.vh.value()}")
        self.preset_cb.setCurrentIndex(idx if idx >= 0 else 0)

    def on_apply_res(self):
        self.be.vdd_apply_resolution(self.vw.value(), self.vh.value())
        self.refresh_status()

    def on_install(self):
        ans = QtWidgets.QMessageBox.question(
            self, "Install virtual display driver",
            "This downloads the Parsec Virtual Display driver from\n"
            f"{VDD_INSTALLER_URL}\n\n"
            f"It's only run if Windows confirms it's signed by {VDD_SIGNER}. "
            "Windows will then ask for admin permission to install it.\n\nContinue?")
        if ans == QtWidgets.QMessageBox.Yes:
            self.be.vdd_install_driver()
            self.refresh_status()

    def refresh_status(self):
        be = self.be
        installed = be.vdd_installed()
        busy = be.vdd_busy
        self.drv_lab.setText("Working..." if busy else ("Parsec Virtual Display - ready" if installed
                                                        else "Not installed"))
        self.btn_install.setVisible(not installed)
        self.btn_install.setEnabled(not busy)
        self.btn_apply_res.setEnabled(not busy)
        if not installed:
            text = "Install the driver to use a virtual display."
        elif be.vdd.plugged:
            mon = next((m for m in list_monitors() if m["virtual"]), None)
            if mon:
                x, y, w, h = mon["rect"]
                text = f"On as {mon['gdi'].lstrip(chr(92) + '.')}: {w}x{h}, at {x},{y} on the desktop."
            else:
                text = "On, waiting for Windows to show it..."
        else:
            text = ("Off. It turns on while Screen Mirror shows it." if not self.chk_keep.isChecked()
                    else "Off.")
        self.vd_status.setText(text)

    def showEvent(self, e):
        self.status_timer.start()
        super().showEvent(e)

    def hideEvent(self, e):
        self.status_timer.stop()
        super().hideEvent(e)


class DiscordPage(QtWidgets.QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.be, self.store = win.be, win.store

        bot, g = section("Bot & voice channel",
                         "Discord Mode server-mutes the people below with keys 1-4. "
                         "Needs discord.py (pip install discord.py) and a bot with Mute Members permission.")
        g.addWidget(QtWidgets.QLabel("Bot token"), 0, 0)
        self.token = QtWidgets.QLineEdit()
        self.token.setEchoMode(QtWidgets.QLineEdit.Password)
        g.addWidget(self.token, 0, 1, 1, 3)
        g.addWidget(QtWidgets.QLabel("Server ID"), 1, 0)
        self.guild = QtWidgets.QLineEdit()
        g.addWidget(self.guild, 1, 1)
        g.addWidget(QtWidgets.QLabel("Voice channel ID"), 1, 2)
        self.vc = QtWidgets.QLineEdit()
        g.addWidget(self.vc, 1, 3)
        g.setColumnStretch(1, 1)
        g.setColumnStretch(3, 1)

        users, g2 = section("Keys -> users")
        self.users = []
        for i in range(4):
            g2.addWidget(QtWidgets.QLabel(f"Key {i + 1} name"), i, 0)
            n = QtWidgets.QLineEdit()
            n.setMaxLength(15)
            g2.addWidget(n, i, 1)
            g2.addWidget(QtWidgets.QLabel("User ID"), i, 2)
            u = QtWidgets.QLineEdit()
            g2.addWidget(u, i, 3)
            self.users.append((n, u))
        g2.setColumnStretch(1, 1)
        g2.setColumnStretch(3, 2)
        self.btn_apply = button("Save & apply", "primary")
        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.btn_apply)
        g2.addLayout(row, 4, 0, 1, 4)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(scroll_page(bot, users))

        d = self.store.get("discord")
        self.token.setText(d.get("bot_token", ""))
        self.guild.setText(str(d.get("guild_id") or ""))
        self.vc.setText(str(d.get("voice_channel_id") or ""))
        for (n, u), cfg in zip(self.users, d["users"]):
            n.setText(cfg.get("name", ""))
            u.setText(str(cfg.get("id") or ""))

        for w in [self.token, self.guild, self.vc] + [x for pair in self.users for x in pair]:
            w.editingFinished.connect(self.save)
        self.btn_apply.clicked.connect(lambda: (self.save(), self.be.discord_apply()))

    def save(self):
        def as_int(s):
            s = s.strip()
            return int(s) if s.isdigit() else 0
        self.store.set("discord", {
            "bot_token": self.token.text().strip(),
            "guild_id": as_int(self.guild.text()),
            "voice_channel_id": as_int(self.vc.text()),
            "users": [{"name": n.text().strip(), "id": as_int(u.text())} for n, u in self.users],
        })


class MainWindow(QtWidgets.QWidget):
    MARGIN = 10

    def __init__(self, be, store):
        super().__init__()
        self.be, self.store = be, store
        self.setWindowTitle(APP_TITLE)
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(980, 680)
        self.resize(1120, 760)
        icon_path = asset_path("icon.ico")
        self.app_icon = QtGui.QIcon(icon_path) if os.path.exists(icon_path) else \
            self.style().standardIcon(QtWidgets.QStyle.SP_ComputerIcon)
        self.setWindowIcon(self.app_icon)
        self._quitting = False
        self._last_volume = None
        self._vol_changed_at = 0.0

        self.card = QtWidgets.QFrame(self)
        self.card.setObjectName("card")
        self.card.setStyleSheet("""
            QFrame#card { background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                              stop:0 rgba(18,22,32,250), stop:1 rgba(8,10,14,250));
                          border-radius: 20px; }
        """)
        self.root = QtWidgets.QVBoxLayout(self)
        self.root.setContentsMargins(self.MARGIN, self.MARGIN, self.MARGIN, self.MARGIN)
        self.root.addWidget(self.card)

        v = QtWidgets.QVBoxLayout(self.card)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.titlebar = TitleBar(self)
        v.addWidget(self.titlebar)

        content = QtWidgets.QHBoxLayout()
        content.setContentsMargins(14, 4, 18, 18)
        content.setSpacing(14)
        v.addLayout(content, 1)

        self.left = LeftMenu(self)
        content.addWidget(self.left)

        center = QtWidgets.QVBoxLayout()
        center.setSpacing(12)
        content.addLayout(center, 1)

        top = QtWidgets.QHBoxLayout()
        top.setSpacing(18)
        self.oled = OledWidget(self)
        top.addWidget(self.oled)
        top.addStretch(1)
        center.addLayout(top)

        self.pages = QtWidgets.QStackedWidget()
        self.log_view = LogView()
        self.device_page = DevicePage(self)
        self.audio_page = AudioPage(self)
        self.mirror_page = MirrorPage(self)
        self.discord_page = DiscordPage(self)
        self.page_widgets = {"console": self.log_view, "device": self.device_page,
                             "audio": self.audio_page, "screen": self.mirror_page,
                             "discord": self.discord_page}
        for w in self.page_widgets.values():
            self.pages.addWidget(w)
        center.addWidget(self.pages, 1)

        bottom = QtWidgets.QHBoxLayout()
        bottom.setSpacing(10)
        self.serial_input = QtWidgets.QLineEdit()
        self.serial_input.setPlaceholderText("Type here to send Serial Command")
        self.serial_input.setStyleSheet("""
            QLineEdit { background: rgba(255,255,255,0.12); border: none; border-radius: 10px;
                        padding: 11px 14px; color: white; font-size: 13px; }
        """)
        bottom.addWidget(self.serial_input, 1)
        self.btn_send = QtWidgets.QToolButton()
        self.btn_send.setText("➜")
        self.btn_send.setCursor(Qt.PointingHandCursor)
        self.btn_send.setFixedSize(42, 42)
        self.btn_send.setStyleSheet("""
            QToolButton { background: rgba(255,255,255,0.12); border: none; border-radius: 10px;
                          color: white; font-size: 18px; }
            QToolButton:hover { background: rgba(255,255,255,0.18); }
        """)
        bottom.addWidget(self.btn_send)
        center.addLayout(bottom)
        self.serial_input.returnPressed.connect(self.send_serial_text)
        self.btn_send.clicked.connect(self.send_serial_text)

        self.cfg_timer = QtCore.QTimer(self)
        self.cfg_timer.setSingleShot(True)
        self.cfg_timer.setInterval(300)
        self.cfg_timer.timeout.connect(self.be.push_config)

        self.tray = None
        self._build_tray()

        page = store.get("page")
        self.show_page(page if page in self.page_widgets else "console")
        self.left.refresh(store.get("mode"), self.current_page)

        geo = store.get("window.geometry")
        if geo:
            try:
                self.restoreGeometry(QtCore.QByteArray.fromBase64(geo.encode("ascii")))
            except Exception:
                pass

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(50)

        # the screen preview gets its own, faster timer so its VU bars keep up with the music
        self.oled_timer = QtCore.QTimer(self)
        self.oled_timer.setTimerType(Qt.PreciseTimer)
        self.oled_timer.timeout.connect(self._repaint_oled)
        self.oled_timer.start(16)

    # ---------------- tray ----------------
    def _build_tray(self):
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QtWidgets.QSystemTrayIcon(self.app_icon, self)
        self.tray.setToolTip(APP_TITLE)
        menu = QtWidgets.QMenu()
        menu.addAction("Show", self.show_from_tray)
        menu.addAction("Hide to tray", self.hide_to_tray)
        menu.addSeparator()
        modes = menu.addMenu("Mode")
        self.tray_mode_actions = {}
        group = QtGui.QActionGroup(self)
        for key in MODES:
            a = modes.addAction(MODES[key][0])
            a.setCheckable(True)
            group.addAction(a)
            a.triggered.connect(lambda _=False, k=key: self.choose_mode(k))
            self.tray_mode_actions[key] = a
        audio = menu.addMenu("Audio switch")
        for i, label in enumerate(("Output A (headphones)", "Output B (speakers)", "EQ preset A", "EQ preset B")):
            audio.addAction(label, lambda i=i: self.be.audio_key(i))
        menu.addAction("Rebind VU source", self.be.rebind_vu)
        menu.addSeparator()
        menu.addAction("Quit", self.full_quit)
        self.tray.setContextMenu(menu)
        self._tray_menu = menu
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_activated(self, reason):
        if reason in (QtWidgets.QSystemTrayIcon.Trigger, QtWidgets.QSystemTrayIcon.DoubleClick):
            self.show_from_tray()

    def hide_to_tray(self):
        if self.tray is None:
            self.showMinimized()
            return
        self.hide()

    def show_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ---------------- navigation ----------------
    def show_page(self, page):
        if page not in self.page_widgets:
            return
        self.current_page = page
        self.pages.setCurrentWidget(self.page_widgets[page])
        self.store.set("page", page)
        self.left.refresh(self.store.get("mode"), page)
        if page == "device":
            self.device_page.refresh_ports()
            self.device_page.update_connect_button()
        elif page == "audio":
            self.audio_page.fill_presets()
        elif page == "screen":
            self.mirror_page.fill_sources()

    def choose_mode(self, mode):
        self.be.set_mode(mode)
        self.left.refresh(self.store.get("mode"), self.current_page)

    def schedule_cfg(self):
        self.cfg_timer.start()

    def send_serial_text(self):
        text = self.serial_input.text().strip()
        if text:
            self.be.send_raw_line(text)
            self.serial_input.clear()

    def open_peace(self):
        exe = find_peace_exe(self.store.get("audio.peace_path"))
        if not exe:
            self.be.log("Peace.exe not found. Set its location under Audio Switcher.")
            return
        # "" "start" starts Peace, or hands over to the copy that is already running
        flags = getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen([exe, "", "start"], cwd=os.path.dirname(exe), creationflags=flags, close_fds=True)

    def volume_popup_active(self):
        return time.time() - self._vol_changed_at < 1.0

    # ---------------- periodic UI update ----------------
    def _tick(self):
        for _ in range(200):
            try:
                line = self.be.log_q.get_nowait()
            except queue.Empty:
                break
            self.log_view.append_line(line)

        while True:
            try:
                kind, payload = self.be.events.get_nowait()
            except queue.Empty:
                break
            if kind == "devices":
                self.audio_page.fill_devices(payload)
            elif kind == "default_out":
                self.audio_page.set_current_output(payload)
            elif kind == "device":
                self.device_page.load()
            elif kind == "port":
                self.device_page.refresh_ports()
            elif kind == "mode":
                self.left.refresh(payload, self.current_page)
            elif kind == "vdd":
                self.mirror_page.fill_sources()

        mode = self.store.get("mode")
        self.left.refresh(mode, self.current_page)
        if self.tray is not None and mode in self.tray_mode_actions:
            self.tray_mode_actions[mode].setChecked(True)
        self.titlebar.set_status(self.be.status, self.be.status_port)
        src = f"Source: {self.be.vu_source or '-'}"
        if self.audio_page.vu_src.text() != src:
            self.audio_page.vu_src.setText(src)

        vol = self.be.volume
        if self._last_volume is not None and vol != self._last_volume:
            self._vol_changed_at = time.time()
        self._last_volume = vol

        self.store.save_if_due()

    def _repaint_oled(self):
        if self.isVisible() and not self.isMinimized():
            self.oled.update()

    # ---------------- window behaviour ----------------
    def toggle_maximized(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def changeEvent(self, e):
        if e.type() == QtCore.QEvent.WindowStateChange:
            m = 0 if self.isMaximized() else self.MARGIN
            self.root.setContentsMargins(m, m, m, m)
        super().changeEvent(e)

    def paintEvent(self, e):
        # an almost invisible margin so the window edges can be grabbed for resizing
        p = QtGui.QPainter(self)
        p.fillRect(self.rect(), QtGui.QColor(0, 0, 0, 1))
        p.end()

    def _edges_at(self, pos):
        if self.isMaximized():
            return Qt.Edge(0)
        m = self.MARGIN + 2
        edges = Qt.Edge(0)
        if pos.x() <= m:
            edges |= Qt.LeftEdge
        if pos.x() >= self.width() - m:
            edges |= Qt.RightEdge
        if pos.y() <= m:
            edges |= Qt.TopEdge
        if pos.y() >= self.height() - m:
            edges |= Qt.BottomEdge
        return edges

    def mouseMoveEvent(self, e):
        edges = self._edges_at(e.position().toPoint())
        if edges in (Qt.LeftEdge | Qt.TopEdge, Qt.RightEdge | Qt.BottomEdge):
            self.setCursor(Qt.SizeFDiagCursor)
        elif edges in (Qt.RightEdge | Qt.TopEdge, Qt.LeftEdge | Qt.BottomEdge):
            self.setCursor(Qt.SizeBDiagCursor)
        elif edges & (Qt.LeftEdge | Qt.RightEdge):
            self.setCursor(Qt.SizeHorCursor)
        elif edges & (Qt.TopEdge | Qt.BottomEdge):
            self.setCursor(Qt.SizeVerCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            edges = self._edges_at(e.position().toPoint())
            if edges and self.windowHandle():
                self.windowHandle().startSystemResize(edges)
                e.accept()
                return
        super().mousePressEvent(e)

    def closeEvent(self, e):
        if self._quitting:
            e.accept()
        else:
            e.ignore()
            self.full_quit()

    def save_state(self):
        try:
            self.store.set("window.geometry", bytes(self.saveGeometry().toBase64()).decode("ascii"))
        except Exception:
            pass
        self.store.save()

    def full_quit(self):
        if self._quitting:
            return
        self._quitting = True
        self.be.log("Saving settings and quitting...")
        self.save_state()
        self.timer.stop()
        self.oled_timer.stop()
        if self.tray is not None:
            self.tray.hide()
        self.be.shutdown()
        QtWidgets.QApplication.quit()


def apply_dark_palette(app):
    app.setStyle("Fusion")
    pal = QtGui.QPalette()
    base = QtGui.QColor(20, 26, 36)
    pal.setColor(QtGui.QPalette.Window, base)
    pal.setColor(QtGui.QPalette.WindowText, Qt.white)
    pal.setColor(QtGui.QPalette.Base, QtGui.QColor(14, 18, 26))
    pal.setColor(QtGui.QPalette.AlternateBase, base)
    pal.setColor(QtGui.QPalette.Text, Qt.white)
    pal.setColor(QtGui.QPalette.Button, QtGui.QColor(32, 40, 54))
    pal.setColor(QtGui.QPalette.ButtonText, Qt.white)
    pal.setColor(QtGui.QPalette.Highlight, QtGui.QColor(ACCENT))
    pal.setColor(QtGui.QPalette.HighlightedText, Qt.white)
    pal.setColor(QtGui.QPalette.ToolTipBase, base)
    pal.setColor(QtGui.QPalette.ToolTipText, Qt.white)
    pal.setColor(QtGui.QPalette.PlaceholderText, QtGui.QColor(255, 255, 255, 110))
    app.setPalette(pal)


def run_selftest():
    """Load every part without opening a window or the pad's port, and write the result
    to selftest.txt in the settings folder. Used to check a packaged .exe."""
    lines = []

    def check(name, fn):
        # each check on its own thread, like the app: soundcard and pycaw need different COM modes
        result = []

        def run():
            try:
                result.append(f"OK    {name}: {fn()}")
            except Exception as e:
                result.append(f"FAIL  {name}: {type(e).__name__}: {e}")
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(30)
        lines.append(result[0] if result else f"FAIL  {name}: timed out")

    def media():
        m = MediaReader()
        r = asyncio.run(m.read())
        if m.error:
            raise RuntimeError(m.error)
        return f"{r[0]} - {r[1]}"

    def output_device():
        com_init()
        from pycaw.pycaw import AudioUtilities
        dev = AudioUtilities.GetDeviceEnumerator().GetDefaultAudioEndpoint(0, 1)
        return AudioUtilities.CreateDevice(dev).FriendlyName

    def capture():
        g = ScreenGrabber(OLED_W * 2, OLED_H * 2)
        try:
            mon = list_monitors()[0]
            src, dst = mirror_layout(mon["rect"], "fill", g.w, g.h)
            return f"{len(frame_to_oled(g.grab(src, dst), dst))} bytes per frame"
        finally:
            g.close()

    check("song info (winrt)", media)
    check("audio capture (soundcard)", lambda: __import__("soundcard").default_speaker().name)
    check("default output (pycaw)", output_device)
    check("serial ports", lambda: [p.device for p in serial.tools.list_ports.comports()])
    check("displays", lambda: [monitor_label(i, m) for i, m in enumerate(list_monitors())])
    check("screen capture", capture)
    check("virtual display driver", lambda: "installed" if ParsecVDD.installed() else "not installed")
    check("discord.py", lambda: __import__("discord").__version__)
    check("accented titles", lambda: pad_text("Café Ñandú", 40))
    check("fonts", lambda: [f for f in ("Audiowide-Regular.ttf", "NotoSans-Regular.ttf")
                            if os.path.exists(asset_path("Font", f))])
    check("bass meter", lambda: BassMeter(SAMPLE_RATE).feed(np.zeros((1024, 2), np.float32)))
    os.makedirs(SETTINGS_DIR, exist_ok=True)
    with open(os.path.join(SETTINGS_DIR, "selftest.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 0 if all(line.startswith("OK") for line in lines) else 1


def main():
    multiprocessing.freeze_support()
    args = sys.argv[1:]
    if "--selftest" in args:
        return run_selftest()
    no_connect = "--no-connect" in args
    force_min = "--minimized" in args

    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setQuitOnLastWindowClosed(False)
    os.makedirs(SETTINGS_DIR, exist_ok=True)

    lock = QtCore.QLockFile(os.path.join(SETTINGS_DIR, "app.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(200):
        QtWidgets.QMessageBox.information(None, APP_TITLE,
                                          "Vortex Macro Pad is already running.\nLook for it in the system tray.")
        return 0

    apply_dark_palette(app)
    load_fonts()
    if FAMILY_NOTO:
        f = QtGui.QFont(FAMILY_NOTO)
        f.setPointSize(10)
        app.setFont(f)
    app.setStyleSheet(build_qss(make_arrow_icon()))

    store = SettingsStore(SETTINGS_PATH)
    be = Backend(store, no_connect=no_connect)
    be.log("Vortex Macro Pad started.")
    be.log(f"Settings file: {SETTINGS_PATH}")
    if store.load_error:
        be.log(f"Settings file was unreadable ({store.load_error}); a copy was kept as settings.json.broken.")
    if migrate_legacy_discord_config(store):
        be.log("Imported Discord settings from discord_config.json.")
    if store.get("audio.active_eq") == -1:
        sel = peace_selected_config(find_peace_exe(store.get("audio.peace_path")))
        presets = store.get("audio.eq_presets")
        if sel and sel in presets:
            store.set("audio.active_eq", presets.index(sel))

    win = MainWindow(be, store)
    be.start()

    app.aboutToQuit.connect(win.save_state)
    app.commitDataRequest.connect(lambda *_: win.save_state())

    if (store.get("start_minimized") or force_min) and win.tray is not None:
        be.log("Running in the system tray.")
    else:
        win.show()
    try:
        return app.exec()
    finally:
        try:
            be.shutdown(1.0)
        except Exception:
            pass
        lock.unlock()


if __name__ == "__main__":
    sys.exit(main())
