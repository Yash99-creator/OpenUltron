"""Ultron Cursor HUD (Windows): a liquid-glass red orb and status bubble that
follow the mouse cursor as a floating, click-through HUD synchronized with the
running OpenUltron backend.

Run:
    .venv\\Scripts\\pythonw.exe -m ultron.cursor_overlay
    .venv\\Scripts\\ultron.exe cursor            # same, with a console for messages
    (the Ultron desktop app starts it as ``--managed`` when "cursor_hud" is on)

How it works:
- Two Win32 layered popup windows (the orb and the speech bubble) drawn with
  UpdateLayeredWindow and per-pixel alpha (PIL + numpy).  They carry
  WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW |
  WS_EX_NOACTIVATE: frameless, transparent, always on top, and every mouse
  click passes straight through to the app underneath.
- Lifecycle sync: a poll thread checks ``GET /health`` and the existing
  ``GET /v1/ultron/events?client=hud&listening=0`` feed.  When the backend goes
  down the orb and bubble hide at once (a managed HUD exits so the desktop app
  can start it again); when the backend is running it attaches automatically.
- Voice / command sync: the desktop ears (and the quick prompt) report their
  turn to ``POST /v1/ultron/voice/event`` (wake word, live transcript, tool
  steps, final reply) and ``/v1/ultron/events`` returns it under ``"voice"``.
  The orb and bubble follow those events through ``idle``, ``listening``,
  ``thinking``, ``acting``, ``ready`` and ``error``, so saying "Ultron" brings
  the HUD up on the cursor with the live transcript / status badge and the
  final reply plus action confirmation.
- Quick prompt: a global hotkey (default Ctrl+Space) shows/hides the HUD and
  opens a tiny native Win32 prompt.  It runs the request through Ultron's normal
  brain/tool path (``POST /v1/ultron/reply/stream`` with ``events: true`` on the
  shared ``desktop`` conversation), streaming tool steps and the reply into the
  bubble.  All routing (OmniRoute / NVIDIA / cloud keys) stays in the server;
  this module never reads or changes any API keys.
- A tray icon (Quit) and Ctrl+Alt+Q give a clean exit.

The quick prompt is a tiny native Win32 popup (painted frame + EDIT box), so
the HUD needs no GUI toolkit at all.  It only uses packages the desktop app
already ships (Pillow, numpy, httpx, pystray); nothing needs installing.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

import httpx
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

logger = logging.getLogger("ultron.cursor_overlay")

DEFAULT_API = "http://127.0.0.1:8000"
DEFAULT_HOTKEY = "ctrl+space"
FALLBACK_HOTKEYS = ("alt+u", "ctrl+alt+u")
QUIT_HOTKEY = "ctrl+alt+q"
CONVERSATION_ID = "desktop"  # shared with the desktop ears, so context carries over
HISTORY_TURNS = 4  # user/assistant pairs remembered for follow-up prompt questions
REPLY_TIMEOUT_S = 180.0
EVENT_MARK = "\x1e"  # status frame prefix from /v1/ultron/reply/stream (events: true)

# The desktop app's Brain.SYSTEM persona, trimmed for a small speech bubble.
SYSTEM_PROMPT = (
    "You are Ultron, the user's personal AI assistant, created by your creator. "
    "Address the user as 'sir'. Your manner is calm, confident, precise and a "
    "little dramatic, but always loyal and helpful to the user. You are shown in "
    "a small speech bubble beside the mouse cursor: answer in one to three short "
    "sentences of plain text, no markdown, lists or code blocks."
)

# -- states (shared lifecycle with the desktop ears and the server) --------------
STATE_IDLE = "idle"
STATE_LISTENING = "listening"
STATE_THINKING = "thinking"
STATE_ACTING = "acting"
STATE_READY = "ready"
STATE_ERROR = "error"
STATES = (
    STATE_IDLE,
    STATE_LISTENING,
    STATE_THINKING,
    STATE_ACTING,
    STATE_READY,
    STATE_ERROR,
)

# -- palette: liquid-glass red HUD ----------------------------------------------
CORE_HEX, GLOW_HEX, BG_HEX = "#FF2A4B", "#FF5A6E", "#0B0709"
CORE = (255, 42, 75)  # #FF2A4B: orb core, bubble border, accents
GLOW = (255, 90, 110)  # #FF5A6E: outer glow, highlights
BG = (11, 7, 9)  # #0B0709: glass settled colour (bottom of the bubble)
TEXT = (244, 234, 238)  # reply text
WHITE_PINK = (255, 226, 232)

# -- geometry, logical px at 100% display scale; multiplied by the DPI factor --
OFFSET = 24.0  # orb centre sits this far down-right of the cursor
ORB_BOX = 124  # square sprite/window holding the orb and its glow
ORB_VISUAL_R = 24.0  # visual radius of the orb (opaque part + ring)
ORB_FRAMES = 36  # frames per animation loop (pre-rendered once at startup)
ORB_SUPERSAMPLE = 2  # anti-aliasing factor for the dots, core and arcs
ORB_FPS = {
    STATE_IDLE: 18.0,
    STATE_LISTENING: 28.0,
    STATE_THINKING: 48.0,
    STATE_ACTING: 54.0,
    STATE_READY: 20.0,
    STATE_ERROR: 14.0,
}
FOLLOW_STIFFNESS = 18.0  # 1/s: how quickly the orb catches up with the pointer
TARGET_FPS = 60.0
FADE_IN_S = 0.16  # smoothstep fade / pop-in when the HUD appears
FADE_OUT_S = 0.12
POP_S = 0.26  # orb pop scale 0.80 -> 1.0 on every state change
POP_FROM = 0.80

BUBBLE_MAX_W = 340.0
BUBBLE_MIN_W = 104.0
BUBBLE_INNER_PAD = 12.0
BUBBLE_RADIUS = 14.0
PILL_H = 22.0
PILL_GAP = 9.0
LINE_H = 19.0
LINE_GAP = 3.0
MAX_LINES = 9
TAIL_LEN = 8.0
TAIL_HALF = 7.0
GLOW_PAD = 20.0  # transparent margin around the bubble for the two-layer glow/tail
BUBBLE_GAP = 10.0  # space between the orb's visual ring and the bubble/tail tip
SCREEN_MARGIN = 10.0  # HUD stays this far inside the monitor's work area

BODY_FONT_PX = 14.0
PILL_FONT_PX = 11.0

PROMPT_W = 420.0  # quick prompt box, logical px
PROMPT_H = 42.0

# -- link / linger timing --------------------------------------------------------
LINK_HEALTH_S = 1.0  # /health poll period
LINK_EVENTS_S = 0.3  # /v1/ultron/events poll period while attached
MANAGED_GRACE_S = 10.0  # --managed: exit if Ultron never answers /health
READY_LINGER_S = 7.0  # final reply / action confirmation stays this long
ERROR_LINGER_S = 8.0

# -- Win32 constants (values from the Windows SDK) ------------------------------
WS_POPUP = 0x80000000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
# Frameless + transparent + always-on-top + no taskbar button + never focusable;
# WS_EX_TRANSPARENT on a layered window makes the whole window click-through.
OVERLAY_EX_STYLE = (
    WS_EX_LAYERED
    | WS_EX_TRANSPARENT
    | WS_EX_TOPMOST
    | WS_EX_TOOLWINDOW
    | WS_EX_NOACTIVATE
)
SW_HIDE = 0
SW_SHOWNA = 8  # show without activating
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
ULW_ALPHA = 2
AC_SRC_OVER, AC_SRC_ALPHA = 0, 1
MONITOR_DEFAULTTONEAREST = 2

# -- hotkeys ---------------------------------------------------------------------
WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MOD_BITS = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "super": MOD_WIN,
}
_VK_NAMES: dict[str, int] = {
    "space": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "`": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
}
for _n in range(1, 25):
    _VK_NAMES[f"f{_n}"] = 0x6F + _n


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+space' -> (MOD_CONTROL, VK_SPACE). Raises ValueError when malformed."""
    parts = [p.strip().lower() for p in str(spec).replace(" ", "").split("+") if p]
    if not parts:
        raise ValueError(f"empty hotkey: {spec!r}")
    mods, vk = 0, None
    for part in parts:
        if part in _MOD_BITS:
            mods |= _MOD_BITS[part]
        elif len(part) == 1 and part.isalnum():
            vk = ord(part.upper())
        elif part in _VK_NAMES:
            vk = _VK_NAMES[part]
        else:
            raise ValueError(f"unknown key {part!r} in hotkey {spec!r}")
    if vk is None:
        raise ValueError(f"hotkey {spec!r} needs a key, e.g. 'ctrl+space'")
    if not mods:
        raise ValueError(f"hotkey {spec!r} needs a modifier (ctrl/alt/shift/win)")
    return mods, vk


def hotkey_label(spec: str) -> str:
    """'ctrl+space' -> 'Ctrl+Space' for menus and notifications."""
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win"}
    out = []
    for part in (p.strip().lower() for p in str(spec).split("+") if p.strip()):
        if part in names:
            out.append(names[part])
        elif len(part) == 1:
            out.append(part.upper())
        elif part.startswith("f") and part[1:].isdigit():
            out.append(part.upper())
        else:
            out.append(part.capitalize())
    return "+".join(out)


def _clampf(value: float, low: float, high: float) -> float:
    return min(max(value, low), max(low, high))


def _clamp_int(value: float, low: int, high: int) -> int:
    return int(round(min(max(value, low), max(low, high))))


# -- text helpers ----------------------------------------------------------------


def plain_text(text: str) -> str:
    """Light markdown cleanup so a model reply reads well in a small bubble."""
    out = str(text).replace("\r\n", "\n").replace("\r", "\n")
    out = "".join(ch for ch in out if ch == "\n" or ord(ch) >= 32)
    out = re.sub(r"```[A-Za-z0-9_+-]*\n?", "", out)  # code fences
    out = re.sub(r"`([^`]*)`", r"\1", out)  # inline code
    out = re.sub(
        r"\*\*([^*]+)\*\*|__([^_]+)__",
        lambda m: m.group(1) or m.group(2),
        out,
    )
    out = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", out)  # headings
    out = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", out)  # bullets
    out = re.sub(r"(?m)^(\s*)\d+\.\s+", r"\1• ", out)  # numbered lists
    out = re.sub(r"^\s*>\s?", "", out, flags=re.M)  # quotes
    return out.strip()


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_w: float):
    """Word-wrap `text` to `max_w` px; long words and blank lines are handled."""
    lines: list[str] = []
    for para in text.split("\n"):
        words = para.split()
        if not words:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if draw.textlength(candidate, font=font) <= max_w:
                current = candidate
                continue
            if current:
                lines.append(current)
            # A single word wider than the bubble: hard-split it.
            while draw.textlength(word, font=font) > max_w:
                cut = len(word)
                while cut > 1 and draw.textlength(word[:cut], font=font) > max_w:
                    cut -= 1
                lines.append(word[:cut])
                word = word[cut:]
            current = word
        if current:
            lines.append(current)
    return lines


# -- fonts -----------------------------------------------------------------------

_FONT_FILES = {
    "regular": ("segoeui.ttf",),
    "semibold": ("seguisb.ttf", "segoeuib.ttf", "segoeui.ttf"),
    "bold": ("segoeuib.ttf", "seguisb.ttf", "segoeui.ttf"),
}
_FONT_CACHE: dict[tuple[str, int], Any] = {}


def _font(kind: str, px: float) -> Any:
    size = max(8, int(round(px)))
    key = (kind, size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    font = None
    for name in _FONT_FILES.get(kind, _FONT_FILES["regular"]):
        path = fonts_dir / name
        if path.is_file():
            try:
                font = ImageFont.truetype(str(path), size)
                break
            except OSError:
                continue
    if font is None:  # non-Windows or unusual font dir: Pillow's bundled font
        try:
            font = ImageFont.load_default(size)
        except TypeError:  # Pillow < 10.1 has no size argument
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


# -- status badge labels ----------------------------------------------------------

_TOOL_LABELS = {
    "web_search": "web search",
    "web_fetch": "reading the page",
    "browser_open": "opening the browser",
    "browser_click": "browser click",
    "browser_type": "browser typing",
    "desktop_click": "clicking",
    "desktop_type": "typing",
    "desktop_key": "pressing keys",
    "desktop_scroll": "scrolling",
    "desktop_screenshot": "looking at the screen",
    "gmail_send": "sending email",
    "gmail_read": "reading email",
    "gmail_search": "searching email",
    "look": "looking at the screen",
}
_TOOL_PREFIXES = (
    ("gmail_", "gmail"),
    ("browser_", "browser"),
    ("desktop_", "desktop"),
    ("web_", "web"),
)

_PILL_FG = {
    STATE_IDLE: (255, 206, 214),
    STATE_LISTENING: (255, 236, 240),
    STATE_THINKING: (255, 226, 232),
    STATE_ACTING: (255, 214, 222),
    STATE_READY: (255, 196, 208),
    STATE_ERROR: (255, 150, 165),
}
_STATE_DOT = {
    STATE_IDLE: (170, 72, 86),
    STATE_LISTENING: CORE,
    STATE_THINKING: GLOW,
    STATE_ACTING: (255, 126, 142),
    STATE_READY: (255, 208, 218),
    STATE_ERROR: (220, 44, 66),
}


def tool_label(name: str) -> str:
    """'web_search' -> 'web search', 'desktop_click' -> 'clicking', ..."""
    raw = str(name or "").strip().lower()
    if not raw:
        return ""
    if raw in _TOOL_LABELS:
        return _TOOL_LABELS[raw]
    for prefix, label in _TOOL_PREFIXES:
        if raw.startswith(prefix):
            rest = raw[len(prefix) :].replace("_", " ").strip()
            return f"{label} {rest}" if rest else label
    return raw.replace("_", " ")[:32]


def badge_label(state: str, tool: str = "", dots: int = 0) -> str:
    """Compact pill text for the bubble: listing / thinking. / acting · web search."""
    if state == STATE_LISTENING:
        return "listening" + ("." * max(0, int(dots)) if dots else "")
    if state == STATE_THINKING:
        return "thinking" + ("." * max(0, int(dots)))
    if state == STATE_ACTING:
        label = tool_label(tool)
        return f"acting · {label}" if label else "acting"
    if state == STATE_READY:
        label = tool_label(tool)
        return f"done · {label}" if label else "ready"
    if state == STATE_ERROR:
        return "error"
    return "ultron"


def parse_voice(raw: Any) -> dict[str, Any]:
    """Normalise the server's ``voice`` snapshot (missing keys are tolerated)."""
    d = raw if isinstance(raw, dict) else {}
    try:
        seq = int(d.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    state = str(d.get("state") or STATE_IDLE).strip().lower()
    if state not in STATES:
        state = STATE_IDLE
    return {
        "seq": seq,
        "state": state,
        "wake": bool(d.get("wake")),
        "transcript": str(d.get("transcript") or ""),
        "reply": str(d.get("reply") or ""),
        "tool": str(d.get("tool") or ""),
        "detail": str(d.get("detail") or ""),
        "source": str(d.get("source") or ""),
    }


# -- motion helpers --------------------------------------------------------------


def _ease_out_back(t: float) -> float:
    """0 -> 1 with a small overshoot; used for the orb pop on state changes."""
    t = min(max(float(t), 0.0), 1.0)
    c1 = 1.70158
    c3 = c1 + 1.0
    u = t - 1.0
    return 1.0 + c3 * u * u * u + c1 * u * u


def _smoothstep(t: float) -> float:
    t = min(max(float(t), 0.0), 1.0)
    return t * t * (3.0 - 2.0 * t)


def _with_alpha(img: Image.Image, alpha: float) -> Image.Image:
    """Copy of `img` with its alpha channel scaled by `alpha` (0..1)."""
    if alpha >= 0.996:
        return img
    lut = [int(round(v * max(0.0, alpha))) for v in range(256)]
    r, g, b, a = img.split()
    return Image.merge("RGBA", (r, g, b, a.point(lut)))


def _sprite(frame: Image.Image, scale: float = 1.0, alpha: float = 1.0) -> Image.Image:
    """Scale (centred, same canvas) and fade a pre-rendered RGBA sprite."""
    out = frame
    if abs(scale - 1.0) > 0.004:
        w, h = frame.size
        nw = max(1, int(round(w * scale)))
        nh = max(1, int(round(h * scale)))
        resized = frame.resize((nw, nh), Image.LANCZOS)
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        canvas.paste(resized, ((w - nw) // 2, (h - nh) // 2))
        out = canvas
    return _with_alpha(out, alpha)


# -- orb sprite rendering --------------------------------------------------------

# Per-state look: turns per loop, pulses per loop, glow/dot/ring/arc amounts.
_ORB_LOOK: dict[str, dict[str, Any]] = {
    STATE_IDLE: dict(
        turns=1.0, cycles=1.0, glow=0.74, glow_wave=0.12, dots=0.88,
        ring=0.52, ring_wave=0.18, ripples=0, arcs=0, glitch=False,
    ),
    # Turns that are multiples of 1/18 and 1/10 turn the dot rings into a
    # periodic loop; the extra half turn keeps frame 0 and the half-loop frame
    # visually distinct while staying seamless at the wrap-around.
    STATE_LISTENING: dict(
        turns=2.5, cycles=2.0, glow=0.88, glow_wave=0.10, dots=1.0,
        ring=0.70, ring_wave=0.22, ripples=2, arcs=0, glitch=False,
    ),
    STATE_THINKING: dict(
        turns=3.0, cycles=3.0, glow=0.86, glow_wave=0.14, dots=0.92,
        ring=0.70, ring_wave=0.28, ripples=0, arcs=2, glitch=False,
    ),
    STATE_ACTING: dict(
        turns=3.5, cycles=4.0, glow=0.94, glow_wave=0.06, dots=1.0,
        ring=0.85, ring_wave=0.15, ripples=0, arcs=3, glitch=False,
    ),
    STATE_READY: dict(
        turns=1.5, cycles=2.0, glow=0.86, glow_wave=0.06, dots=0.96,
        ring=0.72, ring_wave=0.14, ripples=0, arcs=0, glitch=False,
    ),
    STATE_ERROR: dict(
        turns=-1.5, cycles=6.0, glow=0.46, glow_wave=0.22, dots=0.55,
        ring=0.30, ring_wave=0.20, ripples=0, arcs=0, glitch=True,
    ),
}

_ORB_SPHERE_R = 23.0  # logical px: glass sphere radius inside ORB_VISUAL_R
_ORB_CORE_R = 5.2  # logical px: hot #FF2A4B core


def _orb_geometry(size: int, k: float) -> dict[str, np.ndarray]:
    """Static per-scale fields (logical px from the centre, 1 logical px grid)."""
    coords = (np.arange(size, dtype=np.float32) + 0.5 - size / 2.0) / k
    xg, yg = np.meshgrid(coords, coords)
    rg = np.sqrt(xg * xg + yg * yg)
    R = _ORB_SPHERE_R
    rk = rg * k
    return {
        "xg": xg,
        "yg": yg,
        "rg": rg,
        "mask": np.clip(R * k - rk + 0.5, 0.0, 1.0),
        "ty": np.clip((yg / R + 1.0) * 0.5, 0.0, 1.0),
        "bloom": np.exp(-((xg * xg + (yg + 1.0) ** 2) / (2.0 * 8.0 ** 2))),
        "rim": np.clip(1.0 - np.abs(rk - (R - 0.9) * k) / (1.8 * k), 0.0, 1.0),
        "spec": np.clip(
            1.0 - ((xg + 8.6) / 7.0) ** 2 - ((yg + 9.2) / 4.0) ** 2, 0.0, 1.0
        ) ** 1.6,
        "bounce": np.clip(
            1.0 - ((xg - 6.5) / 9.0) ** 2 - ((yg - 10.5) / 4.5) ** 2, 0.0, 1.0
        ) ** 1.8,
        "outer": np.clip(1.0 - (rg - 11.0) / 35.0, 0.0, 1.0) ** 2.3,
        "inner": np.clip(1.0 - (rg - 7.0) / 17.0, 0.0, 1.0) ** 2.0 * 0.85,
    }


def _orb_layers(
    state: str, k: float, g: dict[str, np.ndarray]
) -> dict[str, Any]:
    """Frame-invariant pieces at mid-pulse: #FF5A6E glow, #FF2A4B halo, glass sphere."""
    look = _ORB_LOOK.get(state, _ORB_LOOK[STATE_IDLE])
    size = g["rg"].shape[0]
    base_gain = look["glow"] + look["glow_wave"] * 0.5

    def tinted(color: tuple[int, int, int], alpha: np.ndarray) -> Image.Image:
        img = Image.new("RGBA", (size, size), (*color, 0))
        img.putalpha(
            Image.fromarray(np.clip(alpha * 255.0, 0.0, 255.0).astype(np.uint8))
        )
        return img

    # 1) Outer glow in #FF5A6E, fading smoothly to nothing inside the box.
    outer_img = tinted(GLOW, g["outer"] * base_gain)
    # 2) Tighter halo in core red #FF2A4B, so the glass sits in a hot pocket.
    halo_img = tinted(CORE, g["inner"] * base_gain)

    # 3) Glass sphere: dark top-lit gradient, warm bloom, red rim, spec + bounce.
    ty = g["ty"][..., None]
    body = (
        np.array((66, 25, 32), dtype=np.float32)[None, None, :] * (1.0 - ty)
        + np.array((15, 7, 10), dtype=np.float32)[None, None, :] * ty
    )
    bloom_gain = (0.35 + 0.45 * base_gain) * 0.9
    body = body + np.array(CORE, dtype=np.float32)[None, None, :] * (
        g["bloom"] * bloom_gain
    )[..., None]
    rim_col = (
        np.array(CORE, dtype=np.float32)[None, None, :] * 0.55
        + np.array(GLOW, dtype=np.float32)[None, None, :] * 0.45
    )
    rim_k = g["rim"] * (0.725 if state != STATE_ERROR else 0.44)
    body = body + (rim_col - body) * rim_k[..., None]
    spec_k = g["spec"] * 0.78
    body = body + (
        np.array(WHITE_PINK, dtype=np.float32)[None, None, :] - body
    ) * spec_k[..., None]
    bounce_k = g["bounce"] * 0.34
    body = body + (
        np.array(GLOW, dtype=np.float32)[None, None, :] - body
    ) * bounce_k[..., None]
    body_a = g["mask"] * (0.94 if state != STATE_ERROR else 0.86)
    sphere = np.zeros((size, size, 4), dtype=np.uint8)
    sphere[..., :3] = np.clip(body, 0.0, 255.0).astype(np.uint8)
    sphere[..., 3] = np.clip(body_a * 255.0, 0.0, 255.0).astype(np.uint8)
    return {
        "outer": outer_img,
        "halo": halo_img,
        "sphere": Image.fromarray(sphere),
        "base_gain": base_gain,
    }


def _orb_frame(
    state: str, u: float, k: float, layers: dict[str, Any]
) -> Image.Image:
    """One animation frame of the orb (straight-alpha RGBA, ORB_BOX*k px square)."""
    look = _ORB_LOOK.get(state, _ORB_LOOK[STATE_IDLE])
    tau = 2.0 * math.pi
    size = layers["sphere"].size[0]
    rot = tau * look["turns"] * u
    wave = 0.5 + 0.5 * math.cos(tau * look["cycles"] * u)
    glow_gain = look["glow"] + look["glow_wave"] * wave
    gs = glow_gain / layers["base_gain"]
    dot_gain = look["dots"]
    core_a = (0.95 + 0.05 * wave) if state == STATE_ERROR else (0.94 + 0.06 * wave)
    ring_a = look["ring"] + look["ring_wave"] * wave

    img = Image.alpha_composite(
        _with_alpha(layers["outer"], gs), _with_alpha(layers["halo"], gs)
    )
    img = Image.alpha_composite(img, layers["sphere"])

    # 4) Dot-matrix rings, ripples/arcs, ring and the hot core (supersampled x2).
    ss = ORB_SUPERSAMPLE
    big = size * ss
    cs = big / 2.0
    pk = k * ss
    fx = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(fx)

    def disc(px: float, py: float, radius: float, rgba: tuple[int, ...]) -> None:
        d.ellipse((px - radius, py - radius, px + radius, py + radius), fill=rgba)

    if look["ripples"]:  # listening: two soft rings breathing outward
        for j in range(look["ripples"]):
            frac = (u * 2.0 + j / float(look["ripples"])) % 1.0
            rr = (_ORB_SPHERE_R + 1.5 + 13.0 * frac) * pk
            aa = 150.0 * (math.sin(math.pi * frac) ** 1.4) * (0.55 + 0.45 * glow_gain)
            if aa > 2.0:
                d.ellipse(
                    (cs - rr, cs - rr, cs + rr, cs + rr),
                    outline=(*GLOW, int(min(255.0, aa))),
                    width=max(1, round(1.5 * pk)),
                )
    if look["arcs"]:  # thinking / acting: bright arcs orbiting the glass
        span = 46.0 if state == STATE_THINKING else 34.0
        for j in range(look["arcs"]):
            sign = 1.0 if j % 2 == 0 else -1.35
            start = math.degrees(rot * sign) + j * 360.0 / look["arcs"]
            rr = (_ORB_SPHERE_R + 3.4 + (1.3 if j % 2 else 0.0)) * pk
            aa = int(232 * ((0.55 + 0.45 * wave) if state == STATE_THINKING else 1.0))
            d.arc(
                (cs - rr, cs - rr, cs + rr, cs + rr),
                start,
                start + span,
                fill=(*GLOW, aa),
                width=max(1, round(1.9 * pk)),
            )
    ring_r = 13.5 * pk
    if ring_a > 0.02:
        d.ellipse(
            (cs - ring_r, cs - ring_r, cs + ring_r, cs + ring_r),
            outline=(
                *GLOW,
                int(round(255 * min(1.0, ring_a * dot_gain + 0.08 * dot_gain))),
            ),
            width=max(1, round(1.3 * pk)),
        )
    for i in range(18):  # outer dot-matrix ring: a bright wave travels around it
        ang = tau * i / 18.0
        b = (0.5 + 0.5 * math.cos(ang - rot)) ** 2.4
        radius = (1.30 + 1.05 * b) * pk
        col = tuple(round(CORE[j] + (GLOW[j] - CORE[j]) * b) for j in range(3))
        alpha = round(255 * dot_gain * (0.26 + 0.74 * b))
        disc(
            cs + 21.5 * pk * math.cos(ang),
            cs + 21.5 * pk * math.sin(ang),
            radius,
            (*col, alpha),
        )
    for i in range(10):  # inner ring: smaller dots, counter-rotating
        ang = tau * i / 10.0 + 0.35
        b = (0.5 + 0.5 * math.cos(ang + 2.0 * rot + 0.9)) ** 2.0
        radius = (0.85 + 0.55 * b) * pk
        alpha = round(255 * dot_gain * (0.20 + 0.62 * b))
        disc(
            cs + 16.8 * pk * math.cos(ang),
            cs + 16.8 * pk * math.sin(ang),
            radius,
            (*CORE, alpha),
        )
    disc(cs, cs, _ORB_CORE_R * pk, (*CORE, int(round(255 * core_a))))
    disc(
        cs - 1.5 * pk,
        cs - 1.6 * pk,
        1.25 * pk,
        (255, 176, 188, int(round(150 * core_a))),
    )
    img = Image.alpha_composite(img, fx.resize((size, size), Image.BOX))

    if look["glitch"]:  # error: a few horizontal bands slip sideways
        arr = np.array(img)
        for j in range(3):
            ph = tau * (u + 0.31 * j)
            cy = int(round(size * (0.5 + 0.36 * math.sin(ph))))
            bh = max(2, int(round(2.2 * k)))
            shift = int(round((4.6 if j % 2 else -4.6) * k * math.sin(ph * 2.0)))
            y0 = max(0, min(size - bh, cy - bh // 2))
            arr[y0 : y0 + bh] = np.roll(arr[y0 : y0 + bh], shift, axis=1)
        img = Image.fromarray(arr)
    return img


def render_orb_frames(k: float = 1.0) -> dict[str, list[Image.Image]]:
    """Pre-render every animation frame for every state at display scale `k`."""
    k = max(0.5, float(k))
    size = int(round(ORB_BOX * k))
    g = _orb_geometry(size, k)
    frames: dict[str, list[Image.Image]] = {}
    for state in STATES:
        layers = _orb_layers(state, k, g)
        frames[state] = [
            _orb_frame(state, i / ORB_FRAMES, k, layers) for i in range(ORB_FRAMES)
        ]
    return frames


# -- liquid-glass speech bubble: layout, rendering, placement --------------------


def bubble_layout(
    state: str,
    text: str,
    max_body_w: float,
    k: float = 1.0,
    dots: int = 0,
    tool: str = "",
) -> dict[str, Any]:
    """Measure the bubble and wrap its text. All returned sizes are physical px.

    `max_body_w` caps the bubble body (without the transparent glow margin) so
    the caller can keep the whole window inside the monitor's work area.
    """
    state = state if state in STATES else STATE_IDLE
    label = badge_label(state, tool, dots)
    f_body = _font("regular", BODY_FONT_PX * k)
    f_pill = _font("semibold", PILL_FONT_PX * k)
    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    pad = BUBBLE_INNER_PAD * k
    pill_h = PILL_H * k
    pill_w = 29.0 * k + probe.textlength(label, font=f_pill)
    body_text = plain_text(text) if text else ""
    content_w = max(24.0, max_body_w - 2.0 * pad)
    raw_lines = wrap_text(probe, body_text, f_body, content_w) if body_text else []
    lines = raw_lines[:MAX_LINES]
    if len(raw_lines) > MAX_LINES and lines:  # too long: ellipsis on the last line
        last = lines[-1]
        while last and probe.textlength(last + "…", font=f_body) > content_w:
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    line_h, line_gap = LINE_H * k, LINE_GAP * k
    text_w = max((probe.textlength(ln, font=f_body) for ln in lines), default=0.0)
    inner_w, inner_h = max(pill_w, text_w), 0.0
    if lines:
        inner_w = max(inner_w, BUBBLE_MIN_W * k - 2.0 * pad)
        inner_h = PILL_GAP * k + len(lines) * line_h + (len(lines) - 1) * line_gap
    body_w = int(math.ceil(min(max_body_w, inner_w + 2.0 * pad)))
    body_h = int(math.ceil(2.0 * pad + pill_h + inner_h))
    gp = int(round(GLOW_PAD * k))
    return {
        "state": state,
        "status": state,
        "label": label,
        "tool": str(tool or ""),
        "lines": lines,
        "k": k,
        "pad": pad,
        "pill_w": pill_w,
        "pill_h": pill_h,
        "line_h": line_h,
        "line_gap": line_gap,
        "body_w": body_w,
        "body_h": body_h,
        "glow_pad": gp,
        "win_w": body_w + 2 * gp,
        "win_h": body_h + 2 * gp,
    }


def render_bubble(
    lay: dict[str, Any], tail_side: str = "left", k: float = 1.0
) -> Image.Image:
    """Draw the liquid-glass bubble for a layout from `bubble_layout`.

    `tail_side` is the side of the bubble carrying the tail that points at the
    orb: "left" when the bubble sits right of the orb, "right" when it sits left.
    Layers, bottom to top: wide + tight red glow, masked glass gradient with
    red bloom and sheen, crisp #FF2A4B border (edge of the union shape), inner
    bevel highlight, status pill with glow dot, text with a soft shadow.
    """
    w, h, gp = lay["win_w"], lay["win_h"], lay["glow_pad"]
    bw, bh, pad = lay["body_w"], lay["body_h"], lay["pad"]
    kk = float(lay.get("k", k)) or 1.0
    state = lay.get("state", STATE_IDLE)
    x0, y0, x1, y1 = float(gp), float(gp), float(gp + bw), float(gp + bh)
    rad = BUBBLE_RADIUS * kk
    tail_len, tail_half = TAIL_LEN * kk, TAIL_HALF * kk
    cy = (y0 + y1) / 2.0
    if tail_side == "left":
        tip_f = (x0 - tail_len, cy)
        b1_f, b2_f = (x0 + 1.0, cy - tail_half), (x0 + 1.0, cy + tail_half)
    else:
        tip_f = (x1 + tail_len, cy)
        b1_f, b2_f = (x1 - 1.0, cy - tail_half), (x1 - 1.0, cy + tail_half)

    # 1) Union mask (body + tail) supersampled x2, and its eroded rings.
    ss = 2
    m = Image.new("L", (w * ss, h * ss), 0)
    md = ImageDraw.Draw(m)
    md.rounded_rectangle(
        (x0 * ss, y0 * ss, x1 * ss - 1, y1 * ss - 1), radius=rad * ss, fill=255
    )
    md.polygon(
        [(tip_f[0] * ss, tip_f[1] * ss), (b1_f[0] * ss, b1_f[1] * ss),
         (b2_f[0] * ss, b2_f[1] * ss)],
        fill=255,
    )
    ew = max(1, int(round(1.6 * kk * ss)))  # crisp border ~1.6 logical px
    eroded = m.filter(ImageFilter.MinFilter(2 * ew + 1))
    ring_s = ImageChops.subtract(m, eroded)  # border ring
    bev_w = max(2, int(round(2.4 * kk * ss)))
    eroded2 = eroded.filter(ImageFilter.MinFilter(2 * bev_w + 1))
    bevel_s = ImageChops.subtract(eroded, eroded2)  # inner glass bevel
    mask = m.resize((w, h), Image.LANCZOS)
    edge = ring_s.resize((w, h), Image.LANCZOS)
    bevel = bevel_s.resize((w, h), Image.LANCZOS)

    # 2) Two-layer red glow under the glass: wide #FF5A6E + tight #FF2A4B.
    #    Blur an L mask (not RGBA: Pillow blurs channels independently, which
    #    would drag the glow colour toward black) and tint it afterwards.
    def glow_layer(color: tuple[int, int, int], width: int, blur: float,
                   gain: float) -> Image.Image:
        m = Image.new("L", (w, h), 0)
        gd = ImageDraw.Draw(m)
        gd.rounded_rectangle(
            (x0, y0, x1 - 1, y1 - 1), radius=rad, outline=255, width=width
        )
        gd.line([tip_f, b1_f], fill=225, width=width)
        gd.line([tip_f, b2_f], fill=225, width=width)
        m = m.filter(ImageFilter.GaussianBlur(max(1.0, blur)))
        m = m.point([int(v * gain) for v in range(256)])
        layer = Image.new("RGBA", (w, h), (*color, 0))
        layer.putalpha(m)
        return layer

    wide = glow_layer(GLOW, max(2, round(5.0 * kk)), 6.0 * kk, 0.86)
    tight = glow_layer(CORE, max(2, round(2.6 * kk)), 2.0 * kk, 0.94)
    img = Image.alpha_composite(wide, tight)

    # 3) Glass surface: dark top-lit gradient, red bloom near the top-left and
    #    a soft specular sheen band, masked to the rounded body + tail.
    ys = np.arange(h, dtype=np.float32)[:, None]
    xs = np.arange(w, dtype=np.float32)[None, :]
    t = np.clip((ys - (y0 + 1.0)) / max(1.0, bh - 2.0), 0.0, 1.0)
    top = np.array((26, 14, 19), dtype=np.float32)
    bot = np.array(BG, dtype=np.float32)
    col = top[None, None, :] * (1.0 - t[..., None]) + bot[None, None, :] * t[..., None]
    alpha = 236.0 + 19.0 * t  # nearly opaque at the bottom: clean #0B0709
    bloom = np.exp(
        -(((xs - x0) ** 2 + (ys - y0) ** 2) / (2.0 * (max(1.0, bw) * 0.42) ** 2))
    ) * ((1.0 - t) ** 3.0) * 0.14
    col = col + np.array(CORE, dtype=np.float32)[None, None, :] * bloom[..., None]
    sheen_y = y0 + max(2.0, pad * 0.55)
    sheen = np.exp(-((ys - sheen_y) / max(1.0, 5.0 * kk)) ** 2) * 0.075 * (1.0 - t)
    col = col * (1.0 - sheen[..., None]) + np.array(
        WHITE_PINK, dtype=np.float32
    )[None, None, :] * sheen[..., None]
    glass = np.zeros((h, w, 4), dtype=np.uint8)
    glass[..., :3] = np.clip(col, 0.0, 255.0).astype(np.uint8)
    glass[..., 3] = np.clip(alpha, 0.0, 255.0).astype(np.uint8)
    glass_img = Image.fromarray(glass)
    glass_img.putalpha(ImageChops.multiply(glass_img.getchannel("A"), mask))
    img = Image.alpha_composite(img, glass_img)

    # 4) Crisp border ring in #FF2A4B, then the inner glass bevel highlight
    #    (brighter along the top edge, like light catching the glass lip).
    border = Image.new("RGBA", (w, h), (*CORE, 0))
    border.putalpha(edge)
    img = Image.alpha_composite(img, border)
    wy = np.clip(1.0 - (ys - y0) / max(1.0, bh * 0.62), 0.16, 1.0)
    bevel_arr = np.zeros((h, w, 4), dtype=np.uint8)
    bevel_arr[..., 0], bevel_arr[..., 1], bevel_arr[..., 2] = WHITE_PINK
    bevel_arr[..., 3] = np.clip(
        np.asarray(bevel, dtype=np.float32) * wy * 0.50, 0.0, 255.0
    ).astype(np.uint8)
    img = Image.alpha_composite(img, Image.fromarray(bevel_arr))

    # 5) Compact status pill: dark red glass fill, #FF2A4B outline, glow dot.
    pill_s = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill_s)
    px0, py0 = (x0 + pad) * ss, (y0 + pad) * ss
    pw, ph = lay["pill_w"] * ss, lay["pill_h"] * ss
    pd.rounded_rectangle(
        (px0, py0, px0 + pw, py0 + ph),
        radius=ph / 2.0,
        fill=(*CORE, 40),
        outline=(*CORE, 175),
        width=max(1, round(1.1 * kk * ss)),
    )
    dcx, dcy, dr = px0 + 11.5 * kk * ss, py0 + ph / 2.0, 3.3 * kk * ss
    dg = dr * 1.9
    pd.ellipse((dcx - dg, dcy - dg, dcx + dg, dcy + dg), fill=(*GLOW, 72))
    pd.ellipse(
        (dcx - dr, dcy - dr, dcx + dr, dcy + dr),
        fill=(*_STATE_DOT.get(state, GLOW), 255),
    )
    hr = dr * 0.36
    hx, hy = dcx - dr * 0.35, dcy - dr * 0.35
    pd.ellipse((hx - hr, hy - hr, hx + hr, hy + hr), fill=(255, 222, 230, 205))
    img = Image.alpha_composite(img, pill_s.resize((w, h), Image.LANCZOS))

    # 6) Crisp text at final resolution with a soft drop shadow.
    draw = ImageDraw.Draw(img)
    f_body = _font("regular", BODY_FONT_PX * kk)
    f_pill = _font("semibold", PILL_FONT_PX * kk)
    tx = x0 + pad + 19.0 * kk
    ty = y0 + pad + lay["pill_h"] / 2.0
    fg = _PILL_FG.get(state, (255, 226, 232))
    draw.text((tx, ty + 1.0), lay["label"], font=f_pill, fill=(0, 0, 0, 130), anchor="lm")
    draw.text((tx, ty), lay["label"], font=f_pill, fill=(*fg, 255), anchor="lm")
    if lay["lines"]:
        ty0 = y0 + pad + lay["pill_h"] + PILL_GAP * kk + lay["line_h"] / 2.0
        step = lay["line_h"] + lay["line_gap"]
        for i, line in enumerate(lay["lines"]):
            yy = ty0 + i * step
            draw.text(
                (x0 + pad, yy + 1.0 * kk),
                line,
                font=f_body,
                fill=(0, 0, 0, 150),
                anchor="lm",
            )
            draw.text((x0 + pad, yy), line, font=f_body, fill=(*TEXT, 255), anchor="lm")
    return img


def place_bubble(
    orb_x: float,
    orb_y: float,
    orb_r: float,
    win_w: int,
    win_h: int,
    glow_pad: int,
    work: tuple[int, int, int, int],
    margin: int,
    gap: float,
) -> tuple[int, int, str]:
    """Place the bubble window next to the orb, fully inside `work`.

    work = (left, top, right, bottom) of the monitor's work area, in pixels.
    Returns (window_x, window_y, tail_side); "left" when the bubble sits to the
    right of the orb (tail on its left edge), "right" when it flipped left.
    Strict clamp: the *whole window* (glow margin included) stays inside the
    work area inset by max(margin, glow_pad); if the window is larger than that
    area it is centred on the monitor instead.
    """
    wl, wt, wr, wb = work
    inset = max(int(margin), int(glow_pad))
    body_w, body_h = win_w - 2 * glow_pad, win_h - 2 * glow_pad
    space_r = (wr - inset) - (orb_x + orb_r + gap)
    space_l = (orb_x - orb_r - gap) - (wl + inset)
    if space_r >= body_w:  # fits to the right of the orb, the usual spot
        side, body_x = "left", orb_x + orb_r + gap
    elif space_l >= body_w:  # would cross the right edge: flip to the left
        side, body_x = "right", orb_x - orb_r - gap - body_w
    elif space_r >= space_l:  # narrow screen: use the roomier side, then clamp
        side, body_x = "left", orb_x + orb_r + gap
    else:
        side, body_x = "right", orb_x - orb_r - gap - body_w
    wx = body_x - glow_pad
    wy = orb_y - body_h / 2.0 - glow_pad
    if win_w > (wr - wl) - 2 * inset:
        wx = (wl + wr - win_w) / 2.0
    else:
        wx = _clampf(wx, wl + inset, wr - inset - win_w)
    if win_h > (wb - wt) - 2 * inset:
        wy = (wt + wb - win_h) / 2.0
    else:
        wy = _clampf(wy, wt + inset, wb - inset - win_h)
    return int(round(wx)), int(round(wy)), side


# -- Win32 ctypes structures and lazy API bindings -------------------------------


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_uint32),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", ctypes.c_void_p),
        ("fErase", ctypes.c_int),
        ("rcPaint", _RECT),
        ("fRestore", ctypes.c_int),
        ("fIncUpdate", ctypes.c_int),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


# LRESULT CALLBACK WndProc(HWND, UINT, WPARAM, LPARAM).  WINFUNCTYPE only
# exists on Windows; CFUNCTYPE keeps this module importable elsewhere (where
# nothing ever instantiates a callback).
_WNDPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t
)

# -- window messages used by the quick prompt -----------------------------------
WM_QUIT = 0x0012
WM_PAINT = 0x000F
WM_SETFONT = 0x0030
WM_KEYDOWN = 0x0100
WM_CHAR = 0x0102
WM_TIMER = 0x0113
WM_CTLCOLOREDIT = 0x0133
GWLP_WNDPROC = -4
TIMER_FOCUS = 1
WM_PAINT_DT_FLAGS = 0x0824  # DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX
SWP_SHOWWINDOW = 0x0040


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("style", ctypes.c_uint),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", ctypes.c_void_p),
    ]


def _rgb(r: int, g: int, b: int) -> int:
    return r | (g << 8) | (b << 16)  # COLORREF is 0x00BBGGRR


class _Win32:
    """Lazy ctypes bindings for user32/gdi32 (only ever built on Windows)."""

    def __init__(self) -> None:
        from ctypes import wintypes as w

        self.w = w
        self.u32 = ctypes.WinDLL("user32", use_last_error=True)
        self.g32 = ctypes.WinDLL("gdi32", use_last_error=True)
        u32, g32 = self.u32, self.g32
        u32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        u32.GetCursorPos.restype = w.BOOL
        u32.MonitorFromPoint.argtypes = [_POINT, w.DWORD]
        u32.MonitorFromPoint.restype = ctypes.c_void_p
        u32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
        u32.GetMonitorInfoW.restype = w.BOOL
        u32.CreateWindowExW.argtypes = [
            w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID,
        ]
        u32.CreateWindowExW.restype = w.HWND
        u32.DestroyWindow.argtypes = [w.HWND]
        u32.DestroyWindow.restype = w.BOOL
        u32.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
        u32.ShowWindow.restype = w.BOOL
        u32.SetWindowPos.argtypes = [
            w.HWND, w.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, w.UINT,
        ]
        u32.SetWindowPos.restype = w.BOOL
        u32.UpdateLayeredWindow.argtypes = [
            w.HWND, w.HDC, ctypes.POINTER(_POINT), ctypes.POINTER(w.SIZE),
            w.HDC, ctypes.POINTER(_POINT), w.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION), w.DWORD,
        ]
        u32.UpdateLayeredWindow.restype = w.BOOL
        u32.GetDC.argtypes = [w.HWND]
        u32.GetDC.restype = w.HDC
        u32.ReleaseDC.argtypes = [w.HWND, w.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        u32.GetDpiForSystem.argtypes = []
        u32.GetDpiForSystem.restype = w.UINT
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        u32.RegisterHotKey.argtypes = [w.HWND, ctypes.c_int, w.UINT, w.UINT]
        u32.RegisterHotKey.restype = w.BOOL
        u32.UnregisterHotKey.argtypes = [w.HWND, ctypes.c_int]
        u32.UnregisterHotKey.restype = w.BOOL
        u32.PeekMessageW.argtypes = [
            ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT,
        ]
        u32.PeekMessageW.restype = w.BOOL
        u32.TranslateMessage.argtypes = [ctypes.POINTER(w.MSG)]
        u32.TranslateMessage.restype = w.BOOL
        u32.DispatchMessageW.argtypes = [ctypes.POINTER(w.MSG)]
        u32.DispatchMessageW.restype = ctypes.c_ssize_t
        u32.GetWindowLongW.argtypes = [w.HWND, ctypes.c_int]
        u32.GetWindowLongW.restype = w.LONG
        u32.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(_RECT)]
        u32.GetWindowRect.restype = w.BOOL
        u32.WindowFromPoint.argtypes = [_POINT]
        u32.WindowFromPoint.restype = w.HWND
        u32.GetParent.argtypes = [w.HWND]
        u32.GetParent.restype = w.HWND
        u32.SetForegroundWindow.argtypes = [w.HWND]
        u32.SetForegroundWindow.restype = w.BOOL
        u32.BringWindowToTop.argtypes = [w.HWND]
        u32.BringWindowToTop.restype = w.BOOL
        g32.CreateCompatibleDC.argtypes = [w.HDC]
        g32.CreateCompatibleDC.restype = w.HDC
        g32.DeleteDC.argtypes = [w.HDC]
        g32.DeleteDC.restype = w.BOOL
        g32.CreateDIBSection.argtypes = [
            w.HDC, ctypes.c_void_p, w.UINT, ctypes.POINTER(ctypes.c_void_p),
            w.HANDLE, w.DWORD,
        ]
        g32.CreateDIBSection.restype = w.HANDLE
        g32.SelectObject.argtypes = [w.HDC, w.HANDLE]
        g32.SelectObject.restype = w.HANDLE
        g32.DeleteObject.argtypes = [w.HANDLE]
        g32.DeleteObject.restype = w.BOOL
        # -- quick prompt window (pure Win32; no tkinter needed) --
        u32.LoadCursorW.argtypes = [w.HINSTANCE, ctypes.c_void_p]
        u32.LoadCursorW.restype = ctypes.c_void_p
        u32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u32.RegisterClassExW.restype = w.ATOM
        u32.DefWindowProcW.argtypes = [
            w.HWND, w.UINT, w.WPARAM, w.LPARAM,
        ]
        u32.DefWindowProcW.restype = ctypes.c_ssize_t
        u32.CallWindowProcW.argtypes = [
            ctypes.c_void_p, w.HWND, w.UINT, w.WPARAM, w.LPARAM,
        ]
        u32.CallWindowProcW.restype = ctypes.c_ssize_t
        # SetWindowLongPtrW only exists as an export in 64-bit user32; 32-bit
        # Python uses SetWindowLongW instead.
        setter = getattr(u32, "SetWindowLongPtrW", None) or u32.SetWindowLongW
        setter.argtypes = [w.HWND, ctypes.c_int, ctypes.c_void_p]
        setter.restype = ctypes.c_void_p
        self._set_long = setter
        u32.SetTimer.argtypes = [w.HWND, ctypes.c_size_t, w.UINT, ctypes.c_void_p]
        u32.SetTimer.restype = ctypes.c_size_t
        u32.KillTimer.argtypes = [w.HWND, ctypes.c_size_t]
        u32.KillTimer.restype = w.BOOL
        u32.SetWindowTextW.argtypes = [w.HWND, w.LPCWSTR]
        u32.SetWindowTextW.restype = w.BOOL
        u32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetWindowTextLengthW.argtypes = [w.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.SetFocus.argtypes = [w.HWND]
        u32.SetFocus.restype = w.HWND
        u32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        u32.PostMessageW.restype = w.BOOL
        u32.SendMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        u32.SendMessageW.restype = ctypes.c_ssize_t
        u32.BeginPaint.argtypes = [w.HWND, ctypes.POINTER(_PAINTSTRUCT)]
        u32.BeginPaint.restype = w.HDC
        u32.EndPaint.argtypes = [w.HWND, ctypes.POINTER(_PAINTSTRUCT)]
        u32.EndPaint.restype = w.BOOL
        u32.FillRect.argtypes = [w.HDC, ctypes.POINTER(_RECT), w.HANDLE]
        u32.FillRect.restype = ctypes.c_int
        u32.GetClientRect.argtypes = [w.HWND, ctypes.POINTER(_RECT)]
        u32.GetClientRect.restype = w.BOOL
        u32.DrawTextW.argtypes = [
            w.HDC, w.LPCWSTR, ctypes.c_int, ctypes.POINTER(_RECT), w.UINT,
        ]
        u32.DrawTextW.restype = ctypes.c_int
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = w.HWND
        u32.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        u32.GetWindowThreadProcessId.restype = w.DWORD
        u32.AttachThreadInput.argtypes = [w.DWORD, w.DWORD, w.BOOL]
        u32.AttachThreadInput.restype = w.BOOL
        g32.CreateSolidBrush.argtypes = [w.COLORREF]
        g32.CreateSolidBrush.restype = w.HANDLE
        g32.CreateFontW.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD,
            w.DWORD, w.LPCWSTR,
        ]
        g32.CreateFontW.restype = w.HANDLE
        g32.SetBkMode.argtypes = [w.HDC, ctypes.c_int]
        g32.SetBkMode.restype = ctypes.c_int
        g32.SetTextColor.argtypes = [w.HDC, w.COLORREF]
        g32.SetTextColor.restype = w.COLORREF
        g32.SetBkColor.argtypes = [w.HDC, w.COLORREF]
        g32.SetBkColor.restype = w.COLORREF
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentThreadId.argtypes = []
        k32.GetCurrentThreadId.restype = w.DWORD
        k32.GetModuleHandleW.argtypes = [w.LPCWSTR]  # lives in kernel32, not user32
        k32.GetModuleHandleW.restype = w.HMODULE
        self.k32 = k32

    def set_wndproc(self, hwnd: Any, proc: Any) -> int:
        """Subclass `hwnd` with callback `proc`; returns the previous WndProc."""
        raw = ctypes.cast(proc, ctypes.c_void_p).value or 0
        old = self._set_long(hwnd, GWLP_WNDPROC, ctypes.c_void_p(raw))
        return int(old or 0)

    def restore_wndproc(self, hwnd: Any, old: int) -> None:
        self._set_long(hwnd, GWLP_WNDPROC, ctypes.c_void_p(int(old or 0)))


def dpi_scale(win: _Win32) -> float:
    """Display scale factor (1.0 at 96 DPI, 1.5 at 150%, ...)."""
    try:
        return max(1.0, (int(win.u32.GetDpiForSystem()) or 96) / 96.0)
    except Exception:
        return 1.0


def _work_area(win: _Win32, hmon: Any) -> tuple[int, int, int, int]:
    """(left, top, right, bottom) of a monitor's work area (taskbar excluded)."""
    u32 = win.u32
    if hmon:
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            rc = mi.rcWork
            if rc.right - rc.left < 60 or rc.bottom - rc.top < 60:
                rc = mi.rcMonitor
            if rc.right - rc.left > 0 and rc.bottom - rc.top > 0:
                return (rc.left, rc.top, rc.right, rc.bottom)
    m = u32.GetSystemMetrics  # fallback: whole virtual desktop
    vx, vy = m(76), m(77)
    return (vx, vy, vx + m(78), vy + m(79))


def _cursor_pos(win: _Win32) -> _POINT | None:
    cp = _POINT()
    if not win.u32.GetCursorPos(ctypes.byref(cp)):
        return None
    return cp


class _LayeredWindow:
    """Frameless popup drawn with UpdateLayeredWindow (per-pixel alpha).

    Created with OVERLAY_EX_STYLE, so it is transparent, always on top, never
    takes focus or a taskbar slot, and every click passes straight through it.
    """

    def __init__(self, win: _Win32, title: str, ex_style: int = OVERLAY_EX_STYLE):
        self.win = win
        self.hwnd = win.u32.CreateWindowExW(
            ex_style, "STATIC", title, WS_POPUP, 0, 0, 1, 1, None, None, None, None
        )
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        self._screen = win.u32.GetDC(None)
        self._mem = win.g32.CreateCompatibleDC(self._screen)
        self._dib = None
        self._bits = None
        self.size = (0, 0)
        self._warned = False

    def _ensure(self, w: int, h: int) -> None:
        if self.size == (w, h) and self._dib:
            return
        bmi = _BITMAPINFOHEADER(
            ctypes.sizeof(_BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0
        )  # negative height = top-down
        bits = ctypes.c_void_p()
        dib = self.win.g32.CreateDIBSection(
            self._mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0
        )
        if not dib:
            raise ctypes.WinError(ctypes.get_last_error())
        self.win.g32.SelectObject(self._mem, dib)
        if self._dib:
            self.win.g32.DeleteObject(self._dib)  # deselected by SelectObject above
        self._dib, self._bits, self.size = dib, bits, (w, h)

    def paint(self, img: Image.Image, x: int, y: int) -> bool:
        """Upload `img` (RGBA), move the window to (x, y) and repaint it."""
        img = img if img.mode == "RGBA" else img.convert("RGBA")
        w, h = img.size
        self._ensure(w, h)
        px = np.asarray(img, dtype=np.uint16)
        alpha = px[..., 3:4]
        # Straight RGBA -> premultiplied BGRA, the layout UpdateLayeredWindow wants.
        bgra = np.concatenate([px[..., 2::-1] * alpha // 255, alpha], axis=2)
        ctypes.memmove(self._bits, bgra.astype(np.uint8).tobytes(), w * h * 4)
        win = self.win
        pos = _POINT(int(x), int(y))
        size = win.w.SIZE(w, h)
        origin = _POINT(0, 0)
        blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        ok = win.u32.UpdateLayeredWindow(
            self.hwnd, self._screen, ctypes.byref(pos), ctypes.byref(size),
            self._mem, ctypes.byref(origin), 0, ctypes.byref(blend), ULW_ALPHA,
        )
        if not ok and not self._warned:
            self._warned = True
            logger.warning("UpdateLayeredWindow failed (%s)", ctypes.get_last_error())
        return bool(ok)

    def move(self, x: int, y: int) -> None:
        """Reposition without re-uploading the bitmap, staying on top, unfocused."""
        self.win.u32.SetWindowPos(
            self.hwnd, HWND_TOPMOST, int(x), int(y), 0, 0, SWP_NOSIZE | SWP_NOACTIVATE
        )

    def show(self) -> None:
        self.win.u32.ShowWindow(self.hwnd, SW_SHOWNA)  # never steals focus

    def hide(self) -> None:
        self.win.u32.ShowWindow(self.hwnd, SW_HIDE)

    def destroy(self) -> None:
        try:
            self.win.u32.DestroyWindow(self.hwnd)
        except Exception:
            pass
        try:
            if self._mem:
                self.win.g32.DeleteDC(self._mem)
                self._mem = None
            if self._dib:
                self.win.g32.DeleteObject(self._dib)
                self._dib = None
            if self._screen:
                self.win.u32.ReleaseDC(None, self._screen)
                self._screen = None
        except Exception:
            logger.debug("Layered window cleanup failed", exc_info=True)


class Overlay:
    """Owns the two layered windows, the cursor-follow loop and the HUD state."""

    def __init__(self, offset: float = OFFSET, scale: float | None = None):
        self.offset = float(offset)
        self._scale = scale
        self._lock = threading.Lock()
        self._state = STATE_IDLE
        self._text = ""
        self._tool = ""
        self._version = 0
        self._wanted = threading.Event()  # user / voice asked for the HUD to show
        self._attached = threading.Event()  # Ultron backend is up
        self._stop = threading.Event()
        self._ready = threading.Event()  # sprites rendered and windows created
        self._thread: threading.Thread | None = None
        self.k = 1.0
        self._frames: dict[str, list[Image.Image]] = {}
        self._orb: _LayeredWindow | None = None
        self._bubble: _LayeredWindow | None = None

    # -- state, safe from any thread --
    def set_view(self, state: str, text: str = "", tool: str = "") -> None:
        if state not in STATES:
            state = STATE_ERROR
        with self._lock:
            self._state, self._text, self._tool = state, text or "", tool or ""
            self._version += 1

    def set_reply_state(self, state: str, text: str = "") -> None:
        """Compatibility alias: set the view state and the bubble text."""
        self.set_view(state, text)

    def snapshot(self) -> tuple[str, str, str, int]:
        with self._lock:
            return self._state, self._text, self._tool, self._version

    @property
    def visible(self) -> bool:
        return self._wanted.is_set()

    @property
    def attached(self) -> bool:
        return self._attached.is_set()

    def set_attached(self, attached: bool) -> None:
        """Backend up/down: attach quietly, or detach and forget shown state."""
        if attached:
            self._attached.set()
        else:
            self._attached.clear()
            self._wanted.clear()

    def show(self) -> None:
        self._wanted.set()

    def hide(self) -> None:
        self._wanted.clear()

    def toggle(self) -> bool:
        if self.visible:
            self.hide()
        else:
            self.show()
        return self.visible

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="ultron-cursor-overlay", daemon=True
        )
        self._thread.start()

    def wait_ready(self, timeout: float = 8.0) -> bool:
        return self._ready.wait(timeout)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wanted.clear()
        if (
            self._thread
            and self._thread.is_alive()
            and threading.current_thread() is not self._thread
        ):
            self._thread.join(timeout)

    # -- overlay thread --
    def _run(self) -> None:
        win = orb = bubble = None
        try:
            win = _Win32()
            self.k = self._scale if self._scale else round(dpi_scale(win), 3)
            self._frames = render_orb_frames(self.k)
            orb = _LayeredWindow(win, "UltronCursorOrb")
            bubble = _LayeredWindow(win, "UltronCursorBubble")
            self._orb, self._bubble = orb, bubble
            logger.info("Overlay ready at %.2fx scale", self.k)
            self._ready.set()
            self._loop(win, orb, bubble)
        except Exception:
            logger.exception("Cursor overlay stopped unexpectedly")
        finally:
            self._ready.set()
            for layer in (bubble, orb):
                if layer is not None:
                    layer.destroy()
            self._orb = self._bubble = None

    def _loop(
        self, win: _Win32, orb: _LayeredWindow, bubble: _LayeredWindow
    ) -> None:  # noqa: PLR0915
        u32, wint = win.u32, win.w
        k = self.k
        orb_size = int(round(ORB_BOX * k))
        orb_r = ORB_VISUAL_R * k
        offset = self.offset * k
        gap = BUBBLE_GAP * k
        margin = round(SCREEN_MARGIN * k)
        gp = round(GLOW_PAD * k)
        t_anim = time.perf_counter()
        shown = False
        alpha_vis = 0.0
        pos: list[float] | None = None  # eased orb centre, physical px
        last_t = 0.0
        pop_t0 = 0.0
        last_state = ""
        bubble_key: Any = None
        bubble_lay: dict[str, Any] | None = None
        bubble_base: Image.Image | None = None
        bubble_side: str | None = None
        bubble_xy: tuple[int, int] | None = None
        bubble_sig: Any = None
        msg = wint.MSG()

        while not self._stop.is_set():
            frame_start = time.perf_counter()
            dt = min(max(frame_start - last_t, 0.0), 0.05) if last_t else 0.0
            last_t = frame_start
            # Keep this thread's message queue drained (harmless, stays responsive).
            while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))

            # Smooth fade in/out (and keep painting while fading out).
            target = 1.0 if (self._wanted.is_set() and self._attached.is_set()) else 0.0
            if target > alpha_vis:
                alpha_vis = min(1.0, alpha_vis + dt / FADE_IN_S)
            elif target < alpha_vis:
                alpha_vis = max(0.0, alpha_vis - dt / FADE_OUT_S)
            if alpha_vis <= 0.0 and target <= 0.0:
                if shown:
                    orb.hide()
                    bubble.hide()
                    shown = False
                    pos = None
                    last_state = ""
                    bubble_key = bubble_lay = bubble_base = None
                    bubble_side = bubble_xy = bubble_sig = None
                self._stop.wait(1.0 / 30.0)
                continue
            a = _smoothstep(alpha_vis)

            cursor = _cursor_pos(win)
            if cursor is None:
                self._stop.wait(1.0 / 60.0)
                continue
            hmon = u32.MonitorFromPoint(cursor, MONITOR_DEFAULTTONEAREST)
            work = _work_area(win, hmon)

            # Target: ~24 px down-right of the pointer, kept fully on this monitor.
            tx = _clampf(cursor.x + offset, work[0] + orb_r, work[2] - orb_r)
            ty = _clampf(cursor.y + offset, work[1] + orb_r, work[3] - orb_r)
            now = frame_start
            if pos is None:  # just appeared: start on the pointer, no fly-in
                pos = [tx, ty]
                pop_t0 = now
            else:
                f = 1.0 - math.exp(-dt * FOLLOW_STIFFNESS) if dt else 0.0
                pos[0] += (tx - pos[0]) * f
                pos[1] += (ty - pos[1]) * f
            ox, oy = round(pos[0]), round(pos[1])

            state, text, tool, version = self.snapshot()
            if state != last_state:  # pop every time the state changes
                last_state = state
                pop_t0 = now
            pop = min(1.0, max(0.0, (now - pop_t0) / POP_S))
            orb_scale = POP_FROM + (1.0 - POP_FROM) * _ease_out_back(pop)

            # --- orb ---
            frames = self._frames.get(state) or self._frames[STATE_IDLE]
            fi = int((now - t_anim) * ORB_FPS.get(state, 24.0)) % len(frames)
            orb.paint(
                _sprite(frames[fi], orb_scale, a),
                ox - orb_size // 2,
                oy - orb_size // 2,
            )

            # --- liquid-glass status bubble ---
            dots = 0
            if state in (STATE_THINKING, STATE_ACTING):
                dots = 1 + int(now * 2.5) % 3
            work_w = work[2] - work[0]
            max_body_w = min(
                BUBBLE_MAX_W * k,
                max(BUBBLE_MIN_W * k, work_w - 2 * margin - 2 * gp),
            )
            key = (version, round(max_body_w), dots, tool)
            if key != bubble_key:
                bubble_lay = bubble_layout(state, text, max_body_w, k, dots, tool)
                bubble_key = key
                bubble_base = None
                bubble_side = None
            assert bubble_lay is not None
            bx, by, side = place_bubble(
                ox, oy, orb_r, bubble_lay["win_w"], bubble_lay["win_h"], gp,
                work, margin, gap,
            )
            if bubble_base is None or side != bubble_side:
                # (Re)render with the tail on the side facing the orb.
                bubble_base = render_bubble(bubble_lay, side, k)
                bubble_side = side
                bubble_sig = None
            bs = 0.94 + 0.06 * _ease_out_back(pop)
            sig = (key, side, round(bs, 3), round(a, 2))
            if sig != bubble_sig:
                bubble.paint(_sprite(bubble_base, bs, a), bx, by)
                bubble_sig = sig
                bubble_xy = (bx, by)
            elif bubble_xy != (bx, by):
                bubble.move(bx, by)
                bubble_xy = (bx, by)

            if not shown:
                orb.show()
                bubble.show()
                shown = True

            spent = time.perf_counter() - frame_start
            delay = (1.0 / TARGET_FPS) - spent
            if delay > 0:
                self._stop.wait(delay)


class HotkeyListener:
    """Registers global hotkeys (RegisterHotKey) and reports them on `events`.

    Runs on its own daemon thread with a private message queue: no hook DLLs and
    no third-party package. The first spec that registers becomes the toggle key;
    the quit key is best-effort (the tray menu can always quit).
    """

    def __init__(
        self,
        events: queue.Queue,
        win: _Win32,
        toggle_specs: list[str],
        quit_spec: str = QUIT_HOTKEY,
    ) -> None:
        self.events = events
        self.win = win
        self.toggle_specs = list(toggle_specs)
        self.quit_spec = quit_spec
        self.toggle_spec: str | None = None
        self.quit_active: str | None = None
        self.ready = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def toggle_label(self) -> str:
        return hotkey_label(self.toggle_spec) if self.toggle_spec else ""

    @property
    def quit_label(self) -> str:
        return hotkey_label(self.quit_active) if self.quit_active else ""

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="ultron-cursor-hotkeys", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        u32, wint = self.win.u32, self.win.w
        mapping: dict[int, str] = {}
        hid = 1
        for spec in self.toggle_specs:
            try:
                mods, vk = parse_hotkey(spec)
            except ValueError as exc:
                logger.warning("%s", exc)
                continue
            if u32.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk):
                mapping[hid] = "toggle"
                self.toggle_spec = spec
                hid += 1
                break
            logger.warning(
                "Global hotkey %s is taken by another app; trying the next one",
                hotkey_label(spec),
            )
        last = hid
        try:
            mods, vk = parse_hotkey(self.quit_spec)
        except ValueError as exc:
            logger.warning("%s", exc)
        else:
            if u32.RegisterHotKey(None, last, mods | MOD_NOREPEAT, vk):
                mapping[last] = "quit"
                self.quit_active = self.quit_spec
                hid = last + 1
            else:
                logger.info(
                    "Quit hotkey %s is taken; quit from the tray icon instead",
                    hotkey_label(self.quit_spec),
                )
        self.ready.set()
        if not mapping:
            logger.error("No global hotkey could be registered")
            self.events.put(("hotkeys_failed",))
            return
        logger.info(
            "Hotkeys: toggle=%s quit=%s",
            self.toggle_label or "none",
            self.quit_label or "none",
        )
        msg = wint.MSG()
        while not self._stop.is_set():
            while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == WM_HOTKEY:
                    action = mapping.get(int(msg.wParam))
                    if action:
                        self.events.put((action,))
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
            self._stop.wait(0.02)
        for hotkey_id in mapping:
            u32.UnregisterHotKey(None, hotkey_id)


# -- talking to the Ultron server -------------------------------------------------


def _reply_messages(text: str, history: list[dict[str, str]]) -> list[dict[str, str]]:
    """Messages for POST /v1/ultron/reply/stream: persona, example, history, ask."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Who are you, and are you made by NVIDIA?"},
        {
            "role": "assistant",
            "content": (
                "I am Ultron, sir, an Artificial Intelligence created by your creator."
            ),
        },
        *history,
        {"role": "user", "content": text},
    ]


def split_status_frames(chunks: Iterable[str]) -> Iterator[tuple[str, Any]]:
    """Split a ``/v1/ultron/reply/stream`` (events: true) text stream.

    Yields ``("text", str)`` for reply text and ``("event", dict)`` for status
    frames (RS + JSON + newline: tool start/end, effort, error).  A frame split
    across chunks is reassembled; an incomplete trailing frame is dropped
    instead of leaking control bytes into the bubble.
    """
    buf = ""
    for chunk in chunks:
        if not chunk:
            continue
        buf += chunk
        while True:
            at = buf.find(EVENT_MARK)
            if at < 0:
                if buf:
                    yield "text", buf
                    buf = ""
                break
            if at > 0:
                yield "text", buf[:at]
                buf = buf[at:]
            nl = buf.find("\n", 1)
            if nl < 0:
                break  # frame still arriving
            frame, buf = buf[1:nl], buf[nl + 1 :]
            try:
                ev = json.loads(frame)
            except ValueError:
                continue
            if isinstance(ev, dict):
                yield "event", ev
    if buf:
        if buf.startswith(EVENT_MARK):
            try:
                ev = json.loads(buf[1:].strip())
            except ValueError:
                ev = None
            if isinstance(ev, dict):
                yield "event", ev
        else:
            yield "text", buf


def stream_ultron(
    api: str,
    text: str,
    history: list[dict[str, str]],
    timeout_s: float = REPLY_TIMEOUT_S,
) -> Iterator[str]:
    """Stream one prompt turn through Ultron's normal brain/tool path.

    POST /v1/ultron/reply/stream on the shared "desktop" conversation with
    "events": true, so status frames (tool start/end, effort, error) arrive
    between text deltas; pass the raw chunks to ``split_status_frames``.  All
    routing (OmniRoute / NVIDIA / cloud keys) stays inside the running Ultron
    server; this client only sends chat messages.
    """
    url = f"{api.rstrip('/')}/v1/ultron/reply/stream"
    timeout = httpx.Timeout(timeout_s, connect=5.0)
    try:
        with httpx.stream(
            "POST",
            url,
            json={
                "conversation_id": CONVERSATION_ID,
                "messages": _reply_messages(text, history),
                "events": True,
            },
            timeout=timeout,
        ) as response:
            if response.status_code != 200:
                detail = ""
                try:
                    data = json.loads(response.read().decode("utf-8", "replace"))
                    if isinstance(data, dict) and data.get("detail"):
                        detail = f": {str(data['detail'])[:160]}"
                except Exception:
                    pass
                raise RuntimeError(
                    f"Ultron's server answered HTTP {response.status_code}{detail}"
                )
            yield from response.iter_text()
    except httpx.RequestError as exc:
        raise RuntimeError(describe_error(exc, api)) from exc


def describe_error(exc: Exception, api: str) -> str:
    """Short, human-readable bubble text for a failed request."""
    if isinstance(exc, httpx.TimeoutException):
        return "Ultron took too long to answer, sir. Please try again."
    if isinstance(exc, httpx.ConnectError):
        return f"Can't reach Ultron at {api}. Is Start Ultron running?"
    if isinstance(exc, httpx.RequestError):
        return f"Lost the connection to Ultron ({type(exc).__name__})."
    return str(exc)[:300] or f"Something went wrong ({type(exc).__name__})."


class UltronLink:
    """Polls the Ultron backend and reports link/voice changes on `events`.

    - ``GET /health`` every ``health_s`` seconds: emits ``("link", True/False)``
      on transitions, so the HUD attaches when Ultron is running and hides the
      moment it goes down.
    - While attached, ``GET /v1/ultron/events?client=hud&listening=0`` every
      ``events_s`` seconds (the same snapshot the desktop HUD polls; client=hud
      means it never pops reminders or claims HUD listening).  Its ``"voice"``
      snapshot is emitted as ``("voice", normalised)`` whenever ``seq`` changes.
    """

    def __init__(
        self,
        events: queue.Queue,
        api: str = DEFAULT_API,
        health_s: float = LINK_HEALTH_S,
        events_s: float = LINK_EVENTS_S,
        client: httpx.Client | None = None,
    ) -> None:
        self.events = events
        self.api = api.rstrip("/")
        self.health_s = float(health_s)
        self.events_s = float(events_s)
        self._client = client
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._healthy = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="ultron-cursor-link", daemon=True
        )
        self._thread.start()

    def poke(self) -> None:
        """Ask the thread to re-check /health right away."""
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    @property
    def healthy(self) -> bool:
        return self._healthy

    def _health(self, client: httpx.Client) -> bool:
        try:
            r = client.get(f"{self.api}/health", timeout=1.5)
            if r.status_code != 200:
                return False
            data = r.json()
            return isinstance(data, dict) and str(data.get("status", "")).lower() == "ok"
        except Exception:
            return False

    def _run(self) -> None:
        client = self._client or httpx.Client(timeout=httpx.Timeout(2.5, connect=0.5))
        healthy = False
        last_seq = 0
        last_health = -1e9
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if self._wake.is_set() or now - last_health >= self.health_s:
                    self._wake.clear()
                    last_health = now
                    ok = self._health(client)
                    if ok != healthy:
                        healthy = ok
                        self._healthy = healthy
                        self.events.put(("link", healthy))
                if healthy:
                    try:
                        r = client.get(
                            f"{self.api}/v1/ultron/events",
                            params={"client": "hud", "listening": "0"},
                            timeout=2.0,
                        )
                        if r.status_code == 200:
                            data = r.json()
                            if isinstance(data, dict):
                                voice = parse_voice(data.get("voice"))
                                seq = voice["seq"]
                                if seq != last_seq:
                                    if seq < last_seq:  # server restarted
                                        last_seq = seq
                                        if voice["state"] != STATE_IDLE:
                                            self.events.put(("voice", voice))
                                    else:
                                        last_seq = seq
                                        self.events.put(("voice", voice))
                    except Exception:
                        pass
                self._stop.wait(self.events_s if healthy else min(0.25, self.health_s))
        finally:
            try:
                client.close()
            except Exception:
                pass


# -- the app: overlay + link + hotkeys + quick prompt + tray ----------------------


class CursorCompanion:
    """Wires the overlay, backend link, global hotkeys, quick prompt and tray.

    Threads: the Win32 message loop (main thread) owns the quick prompt window
    and drains the `events` queue; the overlay thread paints at ~60 FPS; the
    link thread polls /health + /v1/ultron/events; the hotkey thread and
    pystray's thread only post events; each prompt question runs on a short-lived
    worker thread that streams the reply through Ultron's brain/tool path.

    The quick prompt is a small frameless Win32 popup (a painted border with a
    "ULTRON" label and a native EDIT box).  It deliberately avoids tkinter:
    some Python installs (including this machine's venv) ship a Tcl/Tk runtime
    that cannot find its `init.tcl`, which would crash the HUD on start.
    """

    PROMPT_CLASS = "UltronCursorPrompt"
    EDIT_ID = 101

    def __init__(
        self,
        api: str = DEFAULT_API,
        hotkeys: list[str] | None = None,
        quit_hotkey: str = QUIT_HOTKEY,
        offset: float = OFFSET,
        start_visible: bool = False,
        managed: bool = False,
    ) -> None:
        from ultron.voice_link import VoiceLink

        self.api = api.rstrip("/")
        self.start_visible = start_visible
        self.managed = bool(managed)
        self.attached = False
        self.win = _Win32()
        self.k = round(dpi_scale(self.win), 3)
        self.events: queue.Queue = queue.Queue()
        self.overlay = Overlay(offset=offset, scale=self.k)
        specs = list(hotkeys or [DEFAULT_HOTKEY, *FALLBACK_HOTKEYS])
        self.hotkeys = HotkeyListener(self.events, self.win, specs, quit_hotkey)
        self.link = UltronLink(self.events, self.api)
        self.voice = VoiceLink("cursor", lambda: self.api)
        self.hwnd: Any = None
        self.edit: Any = None
        self.prompt_visible = False
        self._wndproc_ref: Any = None
        self._editproc_ref: Any = None
        self._old_editproc = 0
        self._brush_bg: Any = None
        self._brush_core: Any = None
        self._font_label: Any = None
        self._font_edit: Any = None
        self._metrics: dict[str, int] = {}
        self.tray: Any = None
        self._quitting = False
        self._lock = threading.Lock()
        self._ask_seq = 0
        self._view_state = STATE_IDLE
        self._linger_until = 0.0
        self._started_at = time.monotonic()
        self.history: list[dict[str, str]] = []

    # -- quick prompt (pure Win32, main thread only) --
    def _build_prompt(self) -> None:
        win = self.win
        u32, g32 = win.u32, win.g32
        k = self.k
        hinst = win.k32.GetModuleHandleW(None)
        self._brush_bg = g32.CreateSolidBrush(_rgb(*BG))
        self._brush_core = g32.CreateSolidBrush(_rgb(*CORE))
        # CreateFontW(height, ..., weight, ..., quality, pitch, face); negative
        # height means "character height in pixels".
        self._font_label = g32.CreateFontW(
            -max(8, round(13 * k)), 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI"
        )
        self._font_edit = g32.CreateFontW(
            -max(10, round(16 * k)), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI"
        )
        self._wndproc_ref = _WNDPROC(self._wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hCursor = u32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
        wc.hbrBackground = self._brush_bg
        wc.lpszClassName = self.PROMPT_CLASS
        if not u32.RegisterClassExW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS: fine on a second run
                raise ctypes.WinError(err)
        self.hwnd = u32.CreateWindowExW(
            WS_EX_TOPMOST | WS_EX_TOOLWINDOW,  # topmost, no taskbar button
            self.PROMPT_CLASS,
            "UltronCursorPrompt",
            WS_POPUP,  # frameless
            0, 0, 10, 10, None, None, hinst, None,
        )
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())

        pw, ph = round(PROMPT_W * k), round(PROMPT_H * k)
        border = max(1, round(1.5 * k))
        label_x = border + round(12 * k)
        probe = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
        label_font = _font("bold", 12.5 * k)
        label_w = int(math.ceil(probe.textlength("ULTRON", font=label_font)))
        edit_x = label_x + label_w + round(10 * k)
        edit_h = max(18, round(28 * k))
        edit_y = max(border + 1, (ph - edit_h) // 2)
        edit_w = max(40, pw - edit_x - round(12 * k) - border)
        self._metrics = {"border": border, "label_x": label_x, "label_w": label_w}

        # Native single-line EDIT control for text entry (caret, selection and
        # clipboard come for free; WM_CTLCOLOREDIT colours it to match).
        self.edit = u32.CreateWindowExW(
            0, "EDIT", "",
            WS_CHILD | WS_VISIBLE | 0x0080 | 0x0100,  # ES_AUTOHSCROLL | ES_NOHIDESEL
            edit_x, edit_y, edit_w, edit_h,
            self.hwnd, self.EDIT_ID, hinst, None,
        )
        if not self.edit:
            raise ctypes.WinError(ctypes.get_last_error())
        u32.SendMessageW(self.edit, WM_SETFONT, self._font_edit, 1)
        self._editproc_ref = _WNDPROC(self._edit_wndproc)
        self._old_editproc = win.set_wndproc(self.edit, self._editproc_ref)

    def _wndproc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        u32 = self.win.u32
        try:
            if msg == WM_PAINT:
                return self._paint_prompt(hwnd)
            if msg == WM_CTLCOLOREDIT:
                g32 = self.win.g32
                g32.SetTextColor(wparam, _rgb(255, 233, 237))
                g32.SetBkColor(wparam, _rgb(*BG))
                return int(self._brush_bg or 0)  # type: ignore[arg-type]
            if msg == WM_TIMER and wparam == TIMER_FOCUS:
                # One-shot nudge, ~40 ms after showing: by now the window is on
                # screen, so the foreground lock lets us take keyboard focus.
                u32.KillTimer(hwnd, TIMER_FOCUS)
                self._force_foreground()
                return 0
        except Exception:
            logger.exception("Prompt window procedure error")
        return int(u32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _paint_prompt(self, hwnd: Any) -> int:
        u32, g32 = self.win.u32, self.win.g32
        ps = _PAINTSTRUCT()
        hdc = u32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            rect = _RECT()
            u32.GetClientRect(hwnd, ctypes.byref(rect))
            u32.FillRect(hdc, ctypes.byref(rect), self._brush_bg)
            m, b = self._metrics, self._metrics["border"]
            for strip in (
                _RECT(rect.left, rect.top, rect.right, rect.top + b),
                _RECT(rect.left, rect.bottom - b, rect.right, rect.bottom),
                _RECT(rect.left, rect.top, rect.left + b, rect.bottom),
                _RECT(rect.right - b, rect.top, rect.right, rect.bottom),
            ):
                u32.FillRect(hdc, ctypes.byref(strip), self._brush_core)
            g32.SetBkMode(hdc, 1)  # TRANSPARENT
            g32.SetTextColor(hdc, _rgb(*GLOW))
            old = g32.SelectObject(hdc, self._font_label)
            rc = _RECT(
                rect.left + m["label_x"], rect.top,
                rect.left + m["label_x"] + m["label_w"] + 8, rect.bottom,
            )
            u32.DrawTextW(hdc, "ULTRON", 6, ctypes.byref(rc), WM_PAINT_DT_FLAGS)
            g32.SelectObject(hdc, old)
        finally:
            u32.EndPaint(hwnd, ctypes.byref(ps))
        return 0

    def _edit_wndproc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == WM_KEYDOWN and wparam == 0x0D:  # Enter submits
                self._submit_prompt()
                return 0
            if msg == WM_KEYDOWN and wparam == 0x1B:  # Esc dismisses the prompt
                self._dismiss_prompt(hide_if_listening=True)
                return 0
            if msg == WM_CHAR and wparam in (0x0D, 0x1B):  # swallow the beep
                return 0
        except Exception:
            logger.exception("Prompt edit procedure error")
        return int(
            self.win.u32.CallWindowProcW(
                ctypes.c_void_p(self._old_editproc), hwnd, msg, wparam, lparam
            )
        )

    def _prompt_text(self) -> str:
        u32 = self.win.u32
        if not self.edit:
            return ""
        length = int(u32.GetWindowTextLengthW(self.edit))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 2)
        u32.GetWindowTextW(self.edit, buf, length + 2)
        return buf.value.strip()

    def _force_foreground(self) -> None:
        """Make sure the frameless prompt really gets keyboard focus on Windows."""
        if not self.prompt_visible or not self.hwnd or not self.edit:
            return
        u32, k32 = self.win.u32, self.win.k32
        try:
            fg = u32.GetForegroundWindow()
            cur = int(k32.GetCurrentThreadId())
            other = int(u32.GetWindowThreadProcessId(fg, None)) if fg else 0
            attached = False
            if other and other != cur:
                # Share the foreground window's input state so Windows accepts
                # our SetForegroundWindow/SetFocus while our hotkey/tray holds
                # the foreground privilege.
                attached = bool(u32.AttachThreadInput(cur, other, True))
            try:
                u32.BringWindowToTop(self.hwnd)
                u32.SetForegroundWindow(self.hwnd)
                u32.SetFocus(self.edit)
            finally:
                if attached:
                    u32.AttachThreadInput(cur, other, False)
        except Exception:
            logger.debug("Could not nudge the prompt to the foreground", exc_info=True)

    def _show_prompt(self) -> None:
        if not self.hwnd or not self.edit:
            return
        k = self.k
        cursor = _cursor_pos(self.win)
        if cursor is None:
            return
        u32 = self.win.u32
        work = _work_area(
            self.win, u32.MonitorFromPoint(cursor, MONITOR_DEFAULTTONEAREST)
        )
        pw, ph = round(PROMPT_W * k), round(PROMPT_H * k)
        margin = round(6 * k)
        # Below the orb, its glow and the listening bubble, clamped to the monitor.
        x = _clamp_int(cursor.x + round(4 * k), work[0] + margin, work[2] - margin - pw)
        y = _clamp_int(
            cursor.y + round(92 * k), work[1] + margin, work[3] - margin - ph
        )
        u32.SetWindowTextW(self.edit, "")
        self.prompt_visible = True
        u32.SetWindowPos(self.hwnd, HWND_TOPMOST, x, y, pw, ph, SWP_SHOWWINDOW)
        self._force_foreground()
        u32.SetTimer(self.hwnd, TIMER_FOCUS, 40, None)

    def _dismiss_prompt(self, hide_if_listening: bool = False) -> None:
        if self.prompt_visible and self.hwnd:
            self.prompt_visible = False
            self.win.u32.KillTimer(self.hwnd, TIMER_FOCUS)
            self.win.u32.ShowWindow(self.hwnd, SW_HIDE)
        if hide_if_listening and self._view_state == STATE_LISTENING:
            # Esc while the prompt was up: cancel and let the HUD fade away.
            with self._lock:
                self._ask_seq += 1
            self._linger_until = 0.0
            self._view_state = STATE_IDLE
            self.overlay.hide()

    def _submit_prompt(self) -> None:
        text = self._prompt_text()
        if not text:
            return
        self._dismiss_prompt()
        self._ask(text)

    # -- presenting HUD states (main thread only) --
    def _present(
        self, state: str, text: str, tool: str = "", linger: float = 0.0
    ) -> None:
        self._view_state = state
        self._linger_until = time.monotonic() + linger if linger > 0 else 0.0
        self.overlay.set_view(state, text, tool)
        self.overlay.show()

    def _tick(self) -> None:
        """Auto-hide the lingering final reply / error bubble."""
        now = time.monotonic()
        if self._linger_until and now >= self._linger_until:
            self._linger_until = 0.0
            if not self.prompt_visible and self._view_state in (STATE_READY, STATE_ERROR):
                self._view_state = STATE_IDLE
                self.overlay.hide()
        if (
            self.managed
            and not self.attached
            and now - self._started_at >= MANAGED_GRACE_S
        ):
            # Started without a backend (or it vanished before the first
            # successful /health poll): don't linger forever as an orphan.
            logger.info("Managed mode: Ultron never became reachable, exiting")
            self.quit()

    def _on_link(self, healthy: bool) -> None:
        self.attached = bool(healthy)
        if healthy:
            self._started_at = time.monotonic()
            logger.info("Attached to Ultron at %s", self.api)
            self.overlay.set_attached(True)
            if self.start_visible:
                self.start_visible = False
                self.show_and_ask()
            return
        logger.info("Ultron backend unreachable; hiding the cursor HUD")
        self.overlay.set_attached(False)
        with self._lock:
            self._ask_seq += 1  # cancel any in-flight question's presentation
        self._view_state = STATE_IDLE
        self._linger_until = 0.0
        self._dismiss_prompt()
        if self.managed:
            logger.info("Managed mode: Ultron is down, exiting")
            self.quit()

    def _on_voice(self, v: dict[str, Any]) -> None:
        """Mirror the desktop ears' wake-word turn (or another HUD) on the cursor."""
        if v.get("source") == "cursor" or self.prompt_visible:
            return
        state = str(v.get("state") or STATE_IDLE)
        transcript = str(v.get("transcript") or "").strip()
        reply = plain_text(str(v.get("reply") or ""))
        tool = str(v.get("tool") or "")
        logger.info(
            "Voice event: %s (wake=%s tool=%s)", state, bool(v.get("wake")), tool or "-"
        )
        quoted = f"“{transcript}”" if transcript else ""
        if state == STATE_IDLE:
            self._linger_until = 0.0
            self._view_state = STATE_IDLE
            self.overlay.hide()
        elif state == STATE_LISTENING:
            text = quoted or ("Listening, sir…" if v.get("wake") else "Listening…")
            self._present(STATE_LISTENING, text, "")
        elif state == STATE_THINKING:
            self._present(STATE_THINKING, reply or quoted or "One moment, sir…", tool)
        elif state == STATE_ACTING:
            self._present(STATE_ACTING, reply or quoted or "Working on it, sir…", tool)
        elif state == STATE_READY:
            self._present(STATE_READY, reply or "Done, sir.", tool, READY_LINGER_S)
        else:
            self._present(
                STATE_ERROR, reply or "Something went wrong, sir.", tool, ERROR_LINGER_S
            )

    # -- quick prompt questions (streamed through Ultron's brain/tool path) --
    def _ask(self, text: str) -> None:
        with self._lock:
            self._ask_seq += 1
            seq = self._ask_seq
        logger.info(
            "Asking Ultron via %s/v1/ultron/reply/stream (%d chars)", self.api, len(text)
        )
        self._present(STATE_THINKING, f"“{text}”", "")
        self.voice.post(STATE_THINKING, transcript=text)
        threading.Thread(
            target=self._worker,
            args=(seq, text),
            name="ultron-cursor-ask",
            daemon=True,
        ).start()

    def _finish_ask(
        self, text: str, seq: int, state: str, body: str, tool: str, error: bool = False
    ) -> None:
        with self._lock:
            if seq != self._ask_seq:  # superseded by a newer question or hidden
                return
            if state == STATE_READY and body:
                self.history.extend(
                    [
                        {"role": "user", "content": text},
                        {"role": "assistant", "content": body},
                    ]
                )
                del self.history[: -HISTORY_TURNS * 2]
        if state == STATE_IDLE:
            logger.info("Empty reply; hiding the bubble")
            self.voice.post(STATE_IDLE, transcript=text, reply="")
            self._linger_until = 0.0
            self._view_state = STATE_IDLE
            self.overlay.hide()
            return
        linger = ERROR_LINGER_S if state == STATE_ERROR else READY_LINGER_S
        logger.info("Reply finished (%d chars, state=%s)", len(body), state)
        self._present(state, body, tool, linger)
        self.voice.post(
            state, transcript=text, reply=body, tool=tool, detail="error" if error else "prompt"
        )

    def _worker(self, seq: int, text: str) -> None:  # noqa: PLR0915
        with self._lock:
            history = list(self.history)

        def current() -> bool:
            with self._lock:
                return seq == self._ask_seq

        def present(state: str, body: str, tool: str = "") -> None:
            if current():
                self._present(state, body, tool)

        full = ""
        active: list[str] = []
        last_tool = ""
        saw_error = False
        last_view = 0.0
        last_push = 0.0

        def push(state: str) -> None:
            nonlocal last_push
            last_push = time.time()
            self.voice.post(
                state,
                transcript=text,
                reply=full.strip(),
                tool=active[-1] if active else "",
            )

        try:
            chunks = stream_ultron(self.api, text, history)
            for kind, payload in split_status_frames(chunks):
                if not current():
                    return
                if kind == "text":
                    full += payload
                    if not full.strip():
                        continue
                    now = time.time()
                    if now - last_view >= 0.08:  # ~12 Hz: smooth without spam
                        last_view = now
                        state = STATE_ACTING if active else STATE_THINKING
                        present(state, full.strip(), active[-1] if active else "")
                        if now - last_push >= 0.2:
                            push(state)
                    continue
                ev = payload  # status frame
                etype = ev.get("type")
                if etype == "tool":
                    name = str(ev.get("name") or "")
                    if ev.get("phase") == "start":
                        active.append(name)
                        last_tool = name or last_tool
                        state = STATE_ACTING
                        present(state, full.strip() or f"“{text}”", name)
                    else:
                        if name in active:
                            active.remove(name)
                        state = STATE_ACTING if active else STATE_THINKING
                        present(state, full.strip() or f"“{text}”", active[-1] if active else "")
                    push(state)
                elif etype == "error":
                    saw_error = True
        except Exception as exc:
            if not current():
                return
            if isinstance(exc, httpx.RequestError):
                message = describe_error(exc, self.api)
            else:
                message = str(exc) or f"Something went wrong ({type(exc).__name__})."
            logger.warning("Reply failed: %s", message)
            self._finish_ask(text, seq, STATE_ERROR, message, last_tool, error=True)
            return
        if not current():
            return
        reply = full.strip()
        if saw_error or not reply:
            state = STATE_ERROR if saw_error else STATE_IDLE
            body = (reply or "Something went wrong, sir.") if saw_error else ""
            self._finish_ask(text, seq, state, body, last_tool, error=saw_error)
        else:
            self._finish_ask(text, seq, STATE_READY, reply, last_tool)

    # -- user actions --
    def show_and_ask(self) -> None:
        if not self.attached:
            self._notify(
                "Ultron isn't running yet. Start Ultron, then press the hotkey again."
            )
            return
        with self._lock:
            self._ask_seq += 1  # cancel any in-flight turn's presentation
        self._present(STATE_LISTENING, "Listening, sir…", "")
        self._show_prompt()

    def toggle(self) -> None:
        """Hotkey / tray: open the prompt, or cancel and hide an active HUD.

        A lingering final reply (ready) or error bubble is "done", not active:
        pressing the hotkey then opens a fresh prompt instead of only hiding it.
        """
        active = self.prompt_visible or self._view_state in (
            STATE_LISTENING,
            STATE_THINKING,
            STATE_ACTING,
        )
        if active:
            with self._lock:
                self._ask_seq += 1
            self._dismiss_prompt()
            self.overlay.hide()
            self._linger_until = 0.0
            self._view_state = STATE_IDLE
            self.voice.post(STATE_IDLE, detail="cancel")
        else:
            self.show_and_ask()

    def _drain_events(self) -> None:
        """Apply hotkey/tray/link actions queued by helper threads (main thread)."""
        try:
            while True:
                item = self.events.get_nowait()
                action = item[0]
                if action == "toggle":
                    self.toggle()
                elif action == "show_prompt":
                    self.show_and_ask()
                elif action == "quit":
                    self.quit()
                    return
                elif action == "hotkeys_failed":
                    self._notify("No global hotkey available; use the tray icon.")
                elif action == "link":
                    self._on_link(bool(item[1]))
                    if self._quitting:
                        return
                elif action == "voice":
                    self._on_voice(item[1])
        except queue.Empty:
            pass

    # -- tray --
    def _tray_image(self) -> Image.Image:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((5, 5, 59, 59), fill=(*BG, 255), outline=(*CORE, 255), width=4)
        for i in range(8):
            ang = 2.0 * math.pi * i / 8.0
            dx, dy = 32 + 15 * math.cos(ang), 32 + 15 * math.sin(ang)
            d.ellipse((dx - 3, dy - 3, dx + 3, dy + 3), fill=(*GLOW, 255))
        d.ellipse((21, 21, 43, 43), fill=(*CORE, 255))
        d.ellipse((26, 25, 36, 35), fill=(255, 170, 184, 220))
        return img

    def _notify(self, message: str, title: str = "Ultron Cursor HUD") -> None:
        if self.tray is None:
            return
        try:
            self.tray.notify(message, title)
        except Exception:
            logger.debug("Tray notification failed", exc_info=True)

    def _start_tray(self) -> None:
        import pystray
        from pystray import MenuItem as Item

        def post(action: str):
            return lambda *_args: self.events.put((action,))

        toggle_text = "Show / hide HUD"
        if self.hotkeys.toggle_label:
            toggle_text += f"  ({self.hotkeys.toggle_label})"
        quit_text = "Quit Cursor HUD"
        if self.hotkeys.quit_label:
            quit_text += f"  ({self.hotkeys.quit_label})"
        menu = pystray.Menu(
            Item("Ask Ultron…", post("show_prompt"), default=True),
            Item(toggle_text, post("toggle")),
            pystray.Menu.SEPARATOR,
            Item(quit_text, post("quit")),
        )
        self.tray = pystray.Icon(
            "ultron-cursor-hud",
            self._tray_image(),
            "Ultron Cursor HUD",
            menu,
        )
        self.tray.run_detached()
        if self.hotkeys.toggle_label:
            self._notify(f"Press {self.hotkeys.toggle_label} to ask Ultron.")

    # -- lifecycle --
    def _destroy_prompt(self) -> None:
        u32, g32 = self.win.u32, self.win.g32
        try:
            if self.edit and self._old_editproc:
                self.win.restore_wndproc(self.edit, self._old_editproc)
            if self.hwnd:
                u32.DestroyWindow(self.hwnd)
        except Exception:
            logger.debug("Prompt cleanup failed", exc_info=True)
        self.hwnd = self.edit = None
        for attr in ("_font_label", "_font_edit", "_brush_bg", "_brush_core"):
            handle = getattr(self, attr)
            if handle:
                try:
                    g32.DeleteObject(handle)
                except Exception:
                    pass
                setattr(self, attr, None)

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        logger.info("Quitting Cursor HUD")
        for step in (self.link.stop, self._dismiss_prompt, self.overlay.stop, self.hotkeys.stop):
            try:
                step()
            except Exception:
                logger.debug("Shutdown step failed", exc_info=True)
        try:
            self.voice.post(STATE_IDLE, detail="quit")
            self.voice.stop(timeout=0.6)
        except Exception:
            logger.debug("Voice link stop failed", exc_info=True)
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                logger.debug("Tray stop failed", exc_info=True)
        self._destroy_prompt()

    def _message_loop(self) -> None:
        msg = self.win.w.MSG()
        u32 = self.win.u32
        while not self._quitting:
            while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                if msg.message == WM_QUIT:
                    self._quitting = True
                    break
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
            if self._quitting:
                break
            self._drain_events()
            self._tick()
            if not self._quitting:
                time.sleep(0.01)

    def run(self) -> None:
        self.overlay.start()
        self.hotkeys.start()
        self.hotkeys.ready.wait(2.0)
        self.link.start()
        try:
            self._build_prompt()
            self._start_tray()
            self._message_loop()
        finally:
            self.quit()


# -- self-checks, logging, entry point -------------------------------------------


def _live_window_check() -> str:
    """Create a real layered window and prove clicks pass through it."""
    win = _Win32()
    layer = _LayeredWindow(win, "UltronCursorCheckLayer")
    try:
        u32 = win.u32
        ex = int(u32.GetWindowLongW(layer.hwnd, GWL_EXSTYLE))
        required = {
            "WS_EX_LAYERED": WS_EX_LAYERED,
            "WS_EX_TRANSPARENT": WS_EX_TRANSPARENT,
            "WS_EX_TOPMOST": WS_EX_TOPMOST,
            "WS_EX_NOACTIVATE": WS_EX_NOACTIVATE,
        }
        missing = [name for name, bit in required.items() if not ex & bit]
        assert not missing, f"window style bits missing: {missing} (ex={ex:#x})"
        work = _work_area(
            win, u32.MonitorFromPoint(_POINT(0, 0), MONITOR_DEFAULTTONEAREST)
        )
        x, y = work[0] + 40, work[1] + 40
        # Alpha 1: practically invisible, yet hit-testable if the window were not
        # click-through (WS_EX_TRANSPARENT makes WindowFromPoint skip it).
        img = Image.new("RGBA", (32, 32), (*CORE, 1))
        assert layer.paint(img, x, y), "UpdateLayeredWindow failed"
        layer.show()
        rect = _RECT()
        assert u32.GetWindowRect(layer.hwnd, ctypes.byref(rect))
        assert (rect.left, rect.top) == (x, y), (
            f"unexpected window rect: {rect.left},{rect.top} != {x},{y}"
        )
        hit = u32.WindowFromPoint(_POINT(x + 16, y + 16))
        assert hit != layer.hwnd, "WindowFromPoint hit the overlay: not click-through"
        return "live window check ok (WS_EX_LAYERED|WS_EX_TRANSPARENT, click-through)"
    finally:
        layer.destroy()


def run_checks() -> int:
    """Offline + live self-checks used by `ultron cursor --check`."""
    # 1) hotkeys
    assert parse_hotkey("ctrl+space") == (MOD_CONTROL, 0x20)
    assert parse_hotkey("alt+u") == (MOD_ALT, ord("U"))
    assert parse_hotkey("Ctrl+Alt+Q") == (MOD_CONTROL | MOD_ALT, ord("Q"))
    assert hotkey_label("ctrl+space") == "Ctrl+Space"
    assert hotkey_label("alt+u") == "Alt+U"
    for bad in ("", "space", "ctrl+", "ctrl+nope", "ctrl+alt"):
        try:
            parse_hotkey(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"hotkey {bad!r} should be rejected")
    print("hotkeys ok")

    # 2) text helpers
    probe = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    font = _font("regular", 14)
    assert plain_text("**Hello** `sir`\n- one\n- two") == "Hello sir\n• one\n• two"
    wrapped = wrap_text(probe, "hello world " * 30, font, 160)
    assert len(wrapped) > 3
    assert all(probe.textlength(ln, font=font) <= 160 for ln in wrapped)
    split = wrap_text(probe, "x" * 200, font, 100)
    assert len(split) > 1
    assert all(probe.textlength(ln, font=font) <= 100 for ln in split)
    print("text ok")

    # 3) voice snapshot + badge/tool labels
    assert tool_label("web_search") == "web search"
    assert tool_label("desktop_click") == "clicking"
    assert tool_label("desktop_type") == "typing"
    assert tool_label("gmail_send") == "sending email"
    assert tool_label("browser_open") == "opening the browser"
    assert tool_label("") == ""
    assert tool_label("custom_tool") == "custom tool"
    assert badge_label(STATE_LISTENING) == "listening"
    assert badge_label(STATE_LISTENING, dots=2) == "listening.."
    assert badge_label(STATE_THINKING, dots=1) == "thinking."
    assert badge_label(STATE_ACTING, "web_search") == "acting · web search"
    assert badge_label(STATE_ACTING) == "acting"
    assert badge_label(STATE_READY, "web_search") == "done · web search"
    assert badge_label(STATE_READY) == "ready"
    assert badge_label(STATE_ERROR) == "error"
    v = parse_voice({"seq": "3", "state": "acting", "wake": 1, "transcript": "hi",
                     "tool": "web_search", "source": "desktop"})
    assert v == {"seq": 3, "state": "acting", "wake": True, "transcript": "hi",
                 "reply": "", "tool": "web_search", "detail": "", "source": "desktop"}
    v = parse_voice({"seq": 7, "state": "nonsense"})
    assert v["state"] == "idle" and v["seq"] == 7
    assert parse_voice(None)["state"] == "idle" and parse_voice(None)["seq"] == 0
    print("voice / badges ok")

    # 4) stream status frames: mixed text, split frames, partial trailing frame
    frame = EVENT_MARK + json.dumps({"type": "tool", "name": "web_search", "phase": "start"}) + "\n"
    chunks = ["Hel", "lo ", frame[:9], frame[9:] + "world", EVENT_MARK + '{"type":"error"}\n']
    out = list(split_status_frames(chunks))
    text = "".join(p for kind, p in out if kind == "text")
    events = [p for kind, p in out if kind == "event"]
    assert text == "Hello world", out
    assert events == [
        {"type": "tool", "name": "web_search", "phase": "start"},
        {"type": "error"},
    ], events
    assert list(split_status_frames(["ok", EVENT_MARK + '{"type":"effort"'])) == [
        ("text", "ok")
    ]
    assert list(split_status_frames([])) == []
    print("stream framing ok")

    # 5) bubble layout + rendering, incl. palette and truncation
    for state in STATES:
        dots = 2 if state in (STATE_THINKING, STATE_ACTING) else 0
        tool = "web_search" if state in (STATE_ACTING, STATE_READY) else ""
        lay = bubble_layout(
            state, "Good evening, sir. All systems are online.", 300.0, 1.0, dots, tool
        )
        gp, bw, bh = lay["glow_pad"], lay["body_w"], lay["body_h"]
        assert lay["win_w"] == bw + 2 * gp and lay["win_h"] == bh + 2 * gp
        assert bw <= 300 and bh > lay["pill_h"] and lay["lines"]
        for side in ("left", "right"):
            arr = np.asarray(render_bubble(lay, side, 1.0)).astype(np.int16)
            assert arr.shape == (lay["win_h"], lay["win_w"], 4)
            # crisp #FF2A4B border + warm accents, glass settles on #0B0709
            red_px = (
                (arr[..., 0] >= 220) & (arr[..., 1] <= 95)
                & (arr[..., 2] >= 40) & (arr[..., 2] <= 145) & (arr[..., 3] >= 120)
            )
            bg_px = (
                (abs(arr[..., 0] - BG[0]) <= 3) & (abs(arr[..., 1] - BG[1]) <= 3)
                & (abs(arr[..., 2] - BG[2]) <= 3) & (arr[..., 3] >= 240)
            )
            glow_px = (
                (arr[..., 0] >= 120) & (arr[..., 1] >= 30) & (arr[..., 1] <= 130)
                & (arr[..., 2] >= 40) & (arr[..., 2] <= 150) & (arr[..., 3] >= 6)
            )
            assert int(red_px.sum()) > 150, f"{state}/{side}: #FF2A4B border missing"
            assert int(bg_px.sum()) > 300, f"{state}/{side}: #0B0709 glass missing"
            assert int(glow_px.sum()) > 3000, f"{state}/{side}: red glow missing"
    lay2 = bubble_layout(STATE_READY, "Good evening, sir.", 380.0, 1.25, 0, "web_search")
    im2 = render_bubble(lay2, "left", 1.25)
    assert im2.size == (lay2["win_w"], lay2["win_h"])
    assert lay2["label"] == "done · web search"
    long_lay = bubble_layout(STATE_READY, "word " * 500, 300.0, 1.0)
    assert len(long_lay["lines"]) == MAX_LINES and long_lay["lines"][-1].endswith("…")
    assert bubble_layout(STATE_READY, "", 300.0, 1.0)["lines"] == []
    print("bubble ok")

    # 6) orb sprites: every state/frame renders, palette matches, frames animate
    frames = render_orb_frames(1.0)
    assert set(frames) == set(STATES)
    for state, fl in frames.items():
        assert len(fl) == ORB_FRAMES and ORB_FPS[state] > 0
        assert fl[0].size == (ORB_BOX, ORB_BOX)
        arr = np.asarray(fl[0]).astype(np.int16)
        assert arr.shape == (ORB_BOX, ORB_BOX, 4) and int(arr[..., 3].max()) >= 248
        # core: bright #FF2A4B red; halo: #FF5A6E (slightly lighter) outer glow
        core_px = (
            (arr[..., 0] >= 240) & (arr[..., 1] <= 80)
            & (arr[..., 2] >= 48) & (arr[..., 2] <= 100) & (arr[..., 3] >= 200)
        )
        glow_px = (
            (arr[..., 0] >= 240) & (arr[..., 1] >= 70) & (arr[..., 1] <= 115)
            & (arr[..., 2] >= 85) & (arr[..., 2] <= 135) & (arr[..., 3] >= 20)
        )
        assert int(core_px.sum()) > 50, f"{state}: #FF2A4B core missing"
        assert int(glow_px.sum()) > 200, f"{state}: #FF5A6E glow missing"
        assert fl[0].tobytes() != fl[ORB_FRAMES // 2].tobytes(), f"{state}: static"
    # motion helpers: fade/pop basics
    assert abs(_smoothstep(0.0)) < 1e-9 and abs(_smoothstep(1.0) - 1.0) < 1e-9
    assert abs(_ease_out_back(0.0)) < 1e-9
    assert abs(_ease_out_back(1.0) - 1.0) < 1e-9
    assert _ease_out_back(0.5) > 0.5  # overshoot past the linear midpoint
    sprite = _sprite(frames[STATE_READY][0], 0.85, 0.5)
    assert sprite.size == frames[STATE_READY][0].size
    assert int(np.asarray(sprite)[..., 3].max()) <= 130
    print("orb ok")

    # 7) bubble placement: the whole window (glow included) never clips any edge
    works = [
        (0, 0, 1920, 1040),
        (0, 0, 1366, 728),
        (-1920, -220, 0, 860),
        (0, 0, 3840, 2100),
        (100, 50, 500, 330),
        (0, 0, 120, 80),
    ]
    sizes = [(120, 62), (372, 150), (372, 300), (420, 340)]
    gp = 20
    inset = 20
    for work in works:
        wl, wt, wr, wb = work
        for bw, bh in sizes:
            ww, wh = bw + 2 * gp, bh + 2 * gp
            for ox in [wl + d for d in range(-40, wr - wl + 41, 53)] + [wr + 30]:
                for oy in [wt + d for d in range(-40, wb - wt + 41, 47)] + [wb + 30]:
                    x, y, side = place_bubble(ox, oy, 24, ww, wh, gp, work, 10, 10)
                    assert side in ("left", "right")
                    if ww <= (wr - wl) - 2 * inset:
                        assert x >= wl + inset and x + ww <= wr - inset, (ox, oy, work, ww)
                    else:
                        assert abs((x + ww / 2.0) - (wl + wr) / 2.0) <= 1.0
                    if wh <= (wb - wt) - 2 * inset:
                        assert y >= wt + inset and y + wh <= wb - inset, (ox, oy, work, wh)
                    else:
                        assert abs((y + wh / 2.0) - (wt + wb) / 2.0) <= 1.0
    # roomy screen: bubble sits right of the orb (tail on its left), centred
    x, y, side = place_bubble(800, 500, 24, 300, 100, 14, (0, 0, 1920, 1040), 10, 10)
    assert side == "left" and x == 800 + 24 + 10 - 14
    assert y == 500 - (100 - 28) // 2 - 14
    # right edge: flips to the orb's left side and stays fully on screen
    x, y, side = place_bubble(1900, 500, 24, 340, 140, gp, (0, 0, 1920, 1040), 10, 10)
    assert side == "right" and x >= inset and x + 340 <= 1920 - inset
    # bottom-right corner: clamped inside the work area on both axes
    x, y, side = place_bubble(1900, 1030, 24, 340, 140, gp, (0, 0, 1920, 1040), 10, 10)
    assert side == "right" and x >= inset and x + 340 <= 1920 - inset
    assert y >= inset and y + 140 <= 1040 - inset
    print("placement / edge clamping ok")

    # 8) live layered window check (skipped automatically without a desktop)
    if sys.platform == "win32":
        try:
            print(_live_window_check())
        except AssertionError:
            raise
        except Exception as exc:
            print(f"live window check skipped: {type(exc).__name__}: {exc}")
    print("cursor hud checks ok")
    return 0


def _setup_logging() -> None:
    handlers: list[logging.Handler] = []
    try:
        from ultron.core.paths import get_config_dir

        home = get_config_dir()
        home.mkdir(parents=True, exist_ok=True)
        log_path = home / "cursor-overlay.log"
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    except Exception:
        pass
    if sys.stderr is not None:  # pythonw.exe has no console
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers or None,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _enable_dpi_awareness() -> None:
    """Per-monitor DPI aware so cursor/monitor pixel coordinates line up."""
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.WinDLL("user32")
        u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u32.SetProcessDpiAwarenessContext.restype = ctypes.c_int
        u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        return
    except Exception:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        pass


def _eprint(message: str) -> None:
    """Best-effort stderr line; pythonw.exe has no console (sys.stderr is None)."""
    if sys.stderr is not None:
        print(message, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ultron cursor",
        description=(
            "Ultron Cursor HUD: a liquid-glass red orb and status bubble that "
            "follow the mouse cursor as a click-through overlay, synced with "
            "Ultron's wake-word turns and tools."
        ),
    )
    parser.add_argument(
        "--api",
        default=os.environ.get("ULTRON_CURSOR_API", DEFAULT_API),
        help=f"Ultron server URL (default {DEFAULT_API}, or ULTRON_CURSOR_API).",
    )
    parser.add_argument(
        "--hotkey",
        default=os.environ.get("ULTRON_CURSOR_HOTKEY", DEFAULT_HOTKEY),
        help=(
            "Global toggle hotkey, e.g. ctrl+space or alt+u. If another app already "
            "owns it, alt+u then ctrl+alt+u are tried. Default: ctrl+space."
        ),
    )
    parser.add_argument(
        "--offset",
        type=float,
        default=OFFSET,
        help=(
            "Orb centre offset down-right of the cursor, px at 100%% scale "
            "(default %(default)s)."
        ),
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Show the quick prompt as soon as the Ultron backend is attached.",
    )
    parser.add_argument(
        "--managed",
        action="store_true",
        help="Exit when the Ultron backend goes down (used by the desktop app).",
    )
    parser.add_argument(
        "--check", action="store_true", help="Run the self-checks and exit."
    )
    args = parser.parse_args(argv)

    if args.check:
        return run_checks()
    if sys.platform != "win32":
        _eprint("Ultron Cursor HUD is Windows-only.")
        return 2
    try:
        parse_hotkey(args.hotkey)
    except ValueError as exc:
        _eprint(f"Invalid --hotkey: {exc}")
        return 2
    specs = [args.hotkey]
    specs += [s for s in FALLBACK_HOTKEYS if s != args.hotkey.strip().lower()]
    _setup_logging()
    _enable_dpi_awareness()

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW(None, False, "Local\\UltronCursorCompanion")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: one HUD only
        logger.info("Already running; exiting")
        _eprint("Ultron Cursor HUD is already running (tray icon near the clock).")
        return 0

    logger.info(
        "Starting Cursor HUD (api=%s, hotkey=%s, managed=%s)",
        args.api, args.hotkey, args.managed,
    )
    companion = CursorCompanion(
        api=args.api,
        hotkeys=specs,
        offset=args.offset,
        start_visible=args.show,
        managed=args.managed,
    )
    try:
        companion.run()
    except KeyboardInterrupt:
        companion.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
