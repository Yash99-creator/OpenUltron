"""Cursor Companion Overlay for OpenUltron (Windows).

A lightweight, transparent, frameless, always-on-top, click-through HUD that
follows the mouse cursor at ~60 FPS with smooth exponential motion:

- Glowing red dot-matrix / ring orb (#FF2A4B core, #FF5A6E outer glow) offset
  ~24 px down-right from the cursor so it never obstructs clicks.
- Sleek dark (#0B0709), red-bordered (#FF2A4B) speech bubble beside the orb for
  status pills ("thinking...", "ultron", "draft pending", "error") and replies
  from ``POST http://127.0.0.1:8000/v1/ultron/reply``.
- Automatic monitor work-area clamping so the orb and speech bubble never clip
  off any edge of the screen (including multi-monitor setups).
- Global hotkeys:
    * Alt+U        : Show / Hide the Cursor Companion overlay
    * Ctrl+Space   : Open Quick Prompt bar (Alt+Shift+U also bound as fallback)
    * Ctrl+Alt+Q   : Cleanly exit the Cursor Companion

Run alongside Ultron / ``Start Ultron.cmd``:
    .venv\\Scripts\\pythonw.exe -m ultron.cursor_overlay
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as w
import logging
import math
import os
import queue
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ultron.core.paths import get_config_dir

log = logging.getLogger("ultron.cursor_overlay")

# Palette
HEX_CORE = (255, 42, 75)       # #FF2A4B
HEX_GLOW = (255, 90, 110)      # #FF5A6E
HEX_BUBBLE_BG = (11, 7, 9)     # #0B0709
HEX_TEXT = (245, 236, 239)     # #F5ECEF
HEX_MUTED = (165, 134, 142)    # #A5868E
HEX_AMBER = (255, 176, 32)     # #FFB020
HEX_ERROR = (255, 69, 58)      # #FF453A

# Layout / timing constants (logical px at 96 DPI)
CURSOR_OFFSET_X = 24.0
CURSOR_OFFSET_Y = 24.0
ORB_RADIUS = 16.0
ORB_CANVAS_HALF = 32.0  # includes outer glow margin
BUBBLE_GAP = 10.0
SCREEN_MARGIN = 12.0
MAX_BUBBLE_W = 320.0
TARGET_FPS = 60.0
FOLLOW_SPEED = 18.0  # exponential smoothing rate (1/s)
REPLY_LINGER_S = 14.0

# Win32 constants
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
SW_SHOWNA = 8
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
HWND_TOPMOST = -1

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_REMOVE = 0x0001

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

VK_SPACE = 0x20
VK_U = 0x55
VK_Q = 0x51

HOTKEY_TOGGLE = 1
HOTKEY_PROMPT_PRIMARY = 2
HOTKEY_PROMPT_FALLBACK = 3
HOTKEY_EXIT = 4

MONITOR_DEFAULTTONEAREST = 2

_FONTS = {
    "ui": [
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ],
    "ui_bold": [
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ],
    "mono": [
        "C:/Windows/Fonts/consolab.ttf",
        "C:/Windows/Fonts/consola.ttf",
    ],
}
_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font(kind: str, px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    px = max(8, int(px))
    key = (kind, px)
    if key not in _FONT_CACHE:
        path = next((p for p in _FONTS[kind] if os.path.exists(p)), None)
        _FONT_CACHE[key] = (
            ImageFont.truetype(path, px) if path else ImageFont.load_default(px)
        )
    return _FONT_CACHE[key]


# -- Win32 structures -------------------------------------------------------------


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", w.DWORD),
        ("biWidth", w.LONG),
        ("biHeight", w.LONG),
        ("biPlanes", w.WORD),
        ("biBitCount", w.WORD),
        ("biCompression", w.DWORD),
        ("biSizeImage", w.DWORD),
        ("biXPelsPerMeter", w.LONG),
        ("biYPelsPerMeter", w.LONG),
        ("biClrUsed", w.DWORD),
        ("biClrImportant", w.DWORD),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte),
        ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_byte),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("rcMonitor", w.RECT),
        ("rcWork", w.RECT),
        ("dwFlags", w.DWORD),
    ]


# -- API / Environment helpers ----------------------------------------------------


def _load_creator_env() -> None:
    """Read ULTRON_CREATOR from ~/.openjarvis/cloud-keys.env if present (never logs secrets)."""
    if os.environ.get("ULTRON_CREATOR"):
        return
    keys_path = get_config_dir() / "cloud-keys.env"
    try:
        for line in keys_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "ULTRON_CREATOR" and v.strip():
                os.environ["ULTRON_CREATOR"] = v.strip()
                break
    except OSError:
        pass


def _apply_persona(text: str) -> str:
    creator = os.environ.get("ULTRON_CREATOR", "").strip()
    if creator:
        text = re.sub(
            r"\bcreated by (my|your) creator\b",
            f"created by {creator}",
            text,
            flags=re.I,
        )
    return text.strip()


def _owner_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    owner_key = get_config_dir() / "owner.key"
    try:
        if owner_key.is_file():
            token = owner_key.read_text(encoding="utf-8").strip()
            if token:
                headers["X-Ultron-Owner"] = token
    except OSError:
        pass
    return headers


def _port_open(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), 0.35).close()
        return True
    except OSError:
        return False


def discover_api_base(explicit_url: str | None = None) -> str:
    """Resolve the Ultron API base URL without interfering with OmniRoute/cloud settings."""
    if explicit_url:
        return explicit_url.rstrip("/")
    env_port = os.environ.get("ULTRON_API_PORT", "").strip()
    if env_port.isdigit():
        return f"http://127.0.0.1:{env_port}"
    for port in range(8000, 8010):
        if _port_open(port):
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/v1/speech/health", timeout=1.0)
                if r.is_success and "available" in r.json():
                    return f"http://127.0.0.1:{port}"
            except (httpx.HTTPError, ValueError, TypeError):
                pass
    return "http://127.0.0.1:8000"


def query_ultron_reply(
    api_base: str,
    prompt: str,
    history: list[dict[str, str]],
    conversation_id: str = "cursor-overlay",
    timeout: float = 120.0,
) -> tuple[str, bool]:
    """Send a prompt to ``POST /v1/ultron/reply`` and return ``(reply_text, draft_pending)``."""
    messages = [*history[-10:], {"role": "user", "content": prompt}]
    resp = httpx.post(
        f"{api_base.rstrip('/')}/v1/ultron/reply",
        headers=_owner_headers(),
        json={"conversation_id": conversation_id, "messages": messages},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    text = _apply_persona(str(data.get("text") or ""))
    pending = bool(data.get("draft_pending", False))
    return text or "(empty reply)", pending


# -- Screen geometry & clamping ---------------------------------------------------


def get_monitor_work_rect(x: int, y: int) -> tuple[int, int, int, int]:
    """Return ``(left, top, right, bottom)`` work area for the monitor containing ``(x, y)``."""
    u32 = ctypes.windll.user32
    pt = w.POINT(int(x), int(y))
    hmon = u32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
    if hmon:
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            rc = mi.rcWork
            return (rc.left, rc.top, rc.right, rc.bottom)
    return (0, 0, u32.GetSystemMetrics(0), u32.GetSystemMetrics(1))


def clamp_overlay_layout(
    orb_cx: float,
    orb_cy: float,
    orb_half: float,
    bubble_w: float,
    bubble_h: float,
    monitor_rect: tuple[int, int, int, int],
    scale: float,
) -> tuple[float, float, float, float, int, int, int, int]:
    """Clamp the orb and speech bubble inside ``monitor_rect``.

    Returns ``(clamped_orb_cx, clamped_orb_cy, bubble_x, bubble_y, win_x, win_y, win_w, win_h)``.
    When ``bubble_w <= 0``, ``bubble_x`` and ``bubble_y`` are 0 and ``win_*`` tightly wraps the orb.
    """
    ml, mt, mr, mb = monitor_rect
    margin = SCREEN_MARGIN * scale
    gap = BUBBLE_GAP * scale

    min_cx = ml + orb_half + margin
    max_cx = max(min_cx, mr - orb_half - margin)
    min_cy = mt + orb_half + margin
    max_cy = max(min_cy, mb - orb_half - margin)

    cx = min(max(orb_cx, min_cx), max_cx)
    cy = min(max(orb_cy, min_cy), max_cy)

    if bubble_w <= 0 or bubble_h <= 0:
        wx = math.floor(cx - orb_half)
        wy = math.floor(cy - orb_half)
        ww = math.ceil(orb_half * 2)
        wh = math.ceil(orb_half * 2)
        return (cx, cy, 0.0, 0.0, wx, wy, ww, wh)

    # Prefer placing the bubble to the right of the orb; flip left if near right edge.
    bx = cx + ORB_RADIUS * scale + gap
    if bx + bubble_w > mr - margin:
        bx_left = cx - ORB_RADIUS * scale - gap - bubble_w
        if bx_left >= ml + margin:
            bx = bx_left
        else:
            bx = max(ml + margin, mr - margin - bubble_w)

    by = cy - 18.0 * scale
    by = min(max(by, mt + margin), max(mt + margin, mb - margin - bubble_h))

    glow_pad = 6.0 * scale
    left = min(cx - orb_half, bx - glow_pad)
    top = min(cy - orb_half, by - glow_pad)
    right = max(cx + orb_half, bx + bubble_w + glow_pad)
    bottom = max(cy + orb_half, by + bubble_h + glow_pad)

    wx = math.floor(left)
    wy = math.floor(top)
    ww = max(1, math.ceil(right - wx))
    wh = max(1, math.ceil(bottom - wy))
    return (cx, cy, bx, by, wx, wy, ww, wh)


# -- Rendering --------------------------------------------------------------------


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
    max_lines: int = 10,
) -> list[str]:
    """Word-wrap ``text`` to fit inside ``max_width`` pixels."""
    lines: list[str] = []
    for raw_para in text.splitlines() or [""]:
        words = raw_para.split()
        if not words:
            if lines:
                lines.append("")
            continue
        cur = words[0]
        for word in words[1:]:
            candidate = f"{cur} {word}"
            if draw.textlength(candidate, font=font) <= max_width:
                cur = candidate
            else:
                lines.append(cur)
                cur = word
                if len(lines) >= max_lines:
                    break
        if len(lines) >= max_lines:
            break
        # Break an ultra-long single token if needed
        while draw.textlength(cur, font=font) > max_width and len(cur) > 4:
            cut = len(cur) - 1
            while cut > 1 and draw.textlength(cur[:cut] + "…", font=font) > max_width:
                cut -= 1
            lines.append(cur[:cut])
            cur = cur[cut:]
            if len(lines) >= max_lines:
                cur = ""
                break
        if cur:
            lines.append(cur)
        if len(lines) >= max_lines:
            break

    if len(lines) > max_lines:
        lines = lines[:max_lines]
    if len(lines) == max_lines and lines[-1] and not lines[-1].endswith("…"):
        last = lines[-1]
        while len(last) > 1 and draw.textlength(last + "…", font=font) > max_width:
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    return lines or [""]


def draw_orb(img: Image.Image, cx: float, cy: float, scale: float, state: str, t: float) -> None:
    """Draw the glowing red dot-matrix / ring orb onto ``img`` centered at ``(cx, cy)``."""
    busy = state == "thinking"
    active = state in ("thinking", "reply", "draft")
    pulse_spd = 5.5 if busy else (2.6 if active else 1.8)
    pulse = 0.5 + 0.5 * math.sin(t * pulse_spd)
    r_outer = ORB_RADIUS * scale

    glow_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)

    # Outer #FF5A6E halo
    halo_r = r_outer * (1.28 + 0.14 * pulse)
    halo_alpha = int((155 if busy else 115) + 45 * pulse)
    gd.ellipse(
        (cx - halo_r, cy - halo_r, cx + halo_r, cy + halo_r),
        fill=(*HEX_GLOW, halo_alpha),
    )
    # Inner #FF2A4B hot glow
    inner_r = r_outer * 0.72
    gd.ellipse(
        (cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r),
        fill=(*HEX_CORE, 200),
    )
    blurred = glow_layer.filter(ImageFilter.GaussianBlur(5.5 * scale))
    img.alpha_composite(blurred)

    d = ImageDraw.Draw(img)

    # Dark inner disc for crisp dot-matrix contrast
    disc_r = r_outer * 0.86
    d.ellipse(
        (cx - disc_r, cy - disc_r, cx + disc_r, cy + disc_r),
        fill=(14, 6, 9, 225),
    )

    # Rotating segmented outer ring
    spin = (t * (160.0 if busy else 45.0)) % 360.0
    ring_w = max(1, round(1.8 * scale))
    for idx in range(3):
        a0 = spin + idx * 120.0 + 10.0
        span = 76.0 if busy else 86.0
        col = HEX_CORE if idx % 2 == 0 else HEX_GLOW
        d.arc(
            (cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer),
            a0,
            a0 + span,
            fill=(*col, 235),
            width=ring_w,
        )

    # Dot-matrix circular lattice
    step = 4.2 * scale
    dot_r = max(1.0, 1.15 * scale)
    matrix_lim = (r_outer * 0.64) ** 2
    for gx in range(-2, 3):
        for gy in range(-2, 3):
            dx, dy = gx * step, gy * step
            dist2 = dx * dx + dy * dy
            if dist2 > matrix_lim:
                continue
            dist = math.sqrt(dist2)
            wave = 0.5 + 0.5 * math.sin(t * (6.0 if busy else 2.5) - dist / (3.2 * scale))
            if gx == 0 and gy == 0:
                col = HEX_CORE
                alpha = 255
                r_dot = dot_r * 1.45
            else:
                col = HEX_CORE if wave > 0.48 else HEX_GLOW
                alpha = int(120 + 135 * wave)
                r_dot = dot_r * (0.85 + 0.25 * wave)
            px, py = cx + dx, cy + dy
            d.ellipse((px - r_dot, py - r_dot, px + r_dot, py + r_dot), fill=(*col, alpha))

    # Hot specular center dot
    core_r = max(1.0, 1.1 * scale)
    d.ellipse(
        (cx - core_r, cy - core_r, cx + core_r, cy + core_r),
        fill=(255, 228, 232, 235),
    )


def measure_bubble(
    status_pill: str,
    body_text: str,
    scale: float,
) -> tuple[float, float, list[str]]:
    """Compute ``(bubble_w, bubble_h, wrapped_lines)`` for the speech bubble."""
    if not status_pill and not body_text:
        return (0.0, 0.0, [])
    dummy = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    d = ImageDraw.Draw(dummy)
    f_pill = _font("mono", round(11 * scale))
    f_body = _font("ui", round(13 * scale))

    pad_x = 13.0 * scale
    pad_y = 10.0 * scale
    max_w = MAX_BUBBLE_W * scale
    inner_max_w = max_w - pad_x * 2

    pill_w = d.textlength(status_pill, font=f_pill) + 26.0 * scale if status_pill else 0.0
    pill_h = 20.0 * scale if status_pill else 0.0

    lines = _wrap_text(d, body_text, f_body, inner_max_w) if body_text else []
    line_h = 18.0 * scale
    text_w = max((d.textlength(ln, font=f_body) for ln in lines), default=0.0)

    content_w = max(pill_w + 18.0 * scale, text_w)
    bw = min(max_w, max(120.0 * scale, content_w + pad_x * 2))
    gap_y = (7.0 * scale) if (status_pill and lines) else 0.0
    bh = pad_y * 2 + pill_h + gap_y + len(lines) * line_h
    return (bw, bh, lines)


def draw_bubble(
    img: Image.Image,
    bx: float,
    by: float,
    bw: float,
    bh: float,
    status_pill: str,
    lines: list[str],
    state: str,
    scale: float,
    t: float,
) -> None:
    """Draw the #0B0709 / #FF2A4B-bordered speech bubble with status pill and reply lines."""
    if bw <= 0 or bh <= 0:
        return

    radius = 11.0 * scale
    accent = HEX_AMBER if state == "draft" else (HEX_ERROR if state == "error" else HEX_CORE)

    # Subtle outer border glow
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.rounded_rectangle(
        (bx, by, bx + bw, by + bh),
        radius=radius,
        outline=(*HEX_GLOW, 110),
        width=max(2, round(3.0 * scale)),
    )
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(3.5 * scale)))

    d = ImageDraw.Draw(img)
    # Bubble body (#0B0709) + crisp #FF2A4B border
    d.rounded_rectangle(
        (bx, by, bx + bw, by + bh),
        radius=radius,
        fill=(*HEX_BUBBLE_BG, 238),
        outline=(*accent, 245),
        width=max(1, round(1.5 * scale)),
    )

    pad_x = 13.0 * scale
    cur_y = by + 10.0 * scale

    if status_pill:
        f_pill = _font("mono", round(11 * scale))
        pill_h = 20.0 * scale
        pill_w = d.textlength(status_pill, font=f_pill) + 26.0 * scale
        pill_fill = (38, 24, 6, 230) if state == "draft" else (34, 10, 16, 235)
        d.rounded_rectangle(
            (bx + pad_x, cur_y, bx + pad_x + pill_w, cur_y + pill_h),
            radius=pill_h / 2,
            fill=pill_fill,
            outline=(*accent, 190),
            width=max(1, round(1.0 * scale)),
        )
        # Pulsing status indicator dot inside pill
        dot_alpha = int(160 + 95 * (0.5 + 0.5 * math.sin(t * 6.0))) if state == "thinking" else 245
        dot_cx = bx + pad_x + 10.0 * scale
        dot_cy = cur_y + pill_h / 2
        dot_r = 2.8 * scale
        d.ellipse(
            (dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r),
            fill=(*accent, dot_alpha),
        )
        d.text(
            (bx + pad_x + 17.0 * scale, cur_y + pill_h / 2),
            status_pill,
            font=f_pill,
            fill=(*HEX_TEXT, 250),
            anchor="lm",
        )
        cur_y += pill_h + 7.0 * scale

    if lines:
        f_body = _font("ui", round(13 * scale))
        line_h = 18.0 * scale
        for ln in lines:
            if ln:
                d.text(
                    (bx + pad_x, cur_y + line_h / 2),
                    ln,
                    font=f_body,
                    fill=(*HEX_TEXT, 248),
                    anchor="lm",
                )
            cur_y += line_h


# -- Shared overlay state & Win32 layered window loop -----------------------------


@dataclass
class OverlayState:
    visible: bool = True
    status: str = "idle"  # idle | thinking | reply | draft | error
    pill: str = ""
    reply_text: str = ""
    reply_until: float = 0.0
    history: list[dict[str, str]] | None = None

    def __post_init__(self) -> None:
        if self.history is None:
            self.history = []


class CursorOverlayApp:
    """Coordinates the 60 FPS Win32 click-through overlay, hotkeys, tray icon, and prompt dialog."""

    def __init__(self, api_base: str, start_hidden: bool = False, use_tray: bool = True) -> None:
        self.api_base = api_base
        self.use_tray = use_tray
        self.lock = threading.Lock()
        self.state = OverlayState(visible=not start_hidden)
        self.ui_queue: queue.Queue[str] = queue.Queue()
        self.stop_event = threading.Event()
        self.tray_icon: Any = None
        self.root: Any = None
        self.prompt_win: Any = None
        self.scale = 1.0

    def set_thinking(self, prompt: str) -> None:
        with self.lock:
            self.state.visible = True
            self.state.status = "thinking"
            snippet = prompt if len(prompt) <= 38 else prompt[:35].rstrip() + "…"
            self.state.pill = "thinking..."
            self.state.reply_text = snippet
            self.state.reply_until = 0.0

    def set_reply(self, text: str, draft_pending: bool = False, error: bool = False) -> None:
        with self.lock:
            self.state.visible = True
            if error:
                self.state.status = "error"
                self.state.pill = "error"
            elif draft_pending:
                self.state.status = "draft"
                self.state.pill = "draft pending"
            else:
                self.state.status = "reply"
                self.state.pill = "ultron"
            self.state.reply_text = text
            self.state.reply_until = time.monotonic() + REPLY_LINGER_S

    def clear_reply(self) -> None:
        with self.lock:
            self.state.status = "idle"
            self.state.pill = ""
            self.state.reply_text = ""
            self.state.reply_until = 0.0

    def toggle_visible(self) -> None:
        with self.lock:
            self.state.visible = not self.state.visible

    def request_prompt(self) -> None:
        with self.lock:
            self.state.visible = True
        self.ui_queue.put("prompt")

    def request_exit(self) -> None:
        self.stop_event.set()
        self.ui_queue.put("exit")

    def submit_prompt(self, prompt: str) -> None:
        prompt = prompt.strip()
        if not prompt:
            return
        self.set_thinking(prompt)

        def worker() -> None:
            with self.lock:
                hist = list(self.state.history or [])
            try:
                reply_text, pending = query_ultron_reply(self.api_base, prompt, hist)
                with self.lock:
                    assert self.state.history is not None
                    self.state.history.append({"role": "user", "content": prompt})
                    self.state.history.append({"role": "assistant", "content": reply_text})
                self.set_reply(reply_text, draft_pending=pending)
            except httpx.ConnectError:
                self.set_reply(
                    f"Cannot reach Ultron at {self.api_base}. Start Ultron first.",
                    error=True,
                )
            except Exception as exc:
                log.warning("Ultron reply request failed: %s", exc)
                self.set_reply(f"Reply failed: {exc}", error=True)

        threading.Thread(target=worker, daemon=True, name="cursor-overlay-reply").start()

    # -- Win32 60 FPS layered overlay thread -------------------------------------

    def _overlay_loop(self) -> None:  # noqa: PLR0915
        u32, g32 = ctypes.windll.user32, ctypes.windll.gdi32
        try:
            u32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass

        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        u32.CreateWindowExW.restype = w.HWND
        hwnd = u32.CreateWindowExW(
            ex_style, "STATIC", "UltronCursorOverlay", WS_POPUP, 0, 0, 1, 1, None, None, None, None
        )
        scale = (u32.GetDpiForWindow(hwnd) or 96) / 96.0
        self.scale = scale

        # Register global hotkeys on this window's message queue
        registered: list[int] = []
        hotkeys = [
            (HOTKEY_TOGGLE, MOD_ALT | MOD_NOREPEAT, VK_U, "Alt+U"),
            (HOTKEY_PROMPT_PRIMARY, MOD_CONTROL | MOD_NOREPEAT, VK_SPACE, "Ctrl+Space"),
            (HOTKEY_PROMPT_FALLBACK, MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_U, "Alt+Shift+U"),
            (HOTKEY_EXIT, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_Q, "Ctrl+Alt+Q"),
        ]
        for hk_id, mod, vk, label in hotkeys:
            if u32.RegisterHotKey(hwnd, hk_id, mod, vk):
                registered.append(hk_id)
            else:
                log.warning("Could not register global hotkey %s (already in use)", label)

        screen_dc = u32.GetDC(None)
        mem_dc = g32.CreateCompatibleDC(screen_dc)
        g32.CreateDIBSection.restype = w.HBITMAP
        blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        origin = w.POINT(0, 0)

        dib_w = dib_h = 0
        dib = None
        old_obj = None
        bits = ctypes.c_void_p()

        def ensure_dib(bw: int, bh: int) -> None:
            nonlocal dib_w, dib_h, dib, old_obj, bits
            if dib is not None and bw == dib_w and bh == dib_h:
                return
            if old_obj is not None:
                g32.SelectObject(mem_dc, old_obj)
            if dib is not None:
                g32.DeleteObject(dib)
            bmi = _BITMAPINFOHEADER(
                ctypes.sizeof(_BITMAPINFOHEADER), bw, -bh, 1, 32, 0, 0, 0, 0, 0, 0
            )
            dib = g32.CreateDIBSection(
                mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0
            )
            old_obj = g32.SelectObject(mem_dc, dib)
            dib_w, dib_h = bw, bh

        pt = w.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        smooth_cx = pt.x + CURSOR_OFFSET_X * scale
        smooth_cy = pt.y + CURSOR_OFFSET_Y * scale
        shown = False
        last_t = time.monotonic()
        topmost_tick = 0
        msg = w.MSG()

        # Cache bubble bitmap when text/state is static
        cached_bubble_key: tuple[str, str, str, float] | None = None
        cached_bubble_dim: tuple[float, float, list[str]] = (0.0, 0.0, [])

        try:
            while not self.stop_event.is_set():
                frame_start = time.monotonic()
                dt = max(0.001, min(0.1, frame_start - last_t))
                last_t = frame_start

                while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message == WM_HOTKEY:
                        hk = msg.wParam
                        if hk == HOTKEY_TOGGLE:
                            self.toggle_visible()
                        elif hk in (HOTKEY_PROMPT_PRIMARY, HOTKEY_PROMPT_FALLBACK):
                            self.request_prompt()
                        elif hk == HOTKEY_EXIT:
                            self.request_exit()
                    elif msg.message == WM_QUIT:
                        self.stop_event.set()
                    u32.TranslateMessage(ctypes.byref(msg))
                    u32.DispatchMessageW(ctypes.byref(msg))

                with self.lock:
                    if (
                        self.state.reply_until
                        and frame_start > self.state.reply_until
                        and self.state.status in ("reply", "draft", "error")
                    ):
                        self.state.status = "idle"
                        self.state.pill = ""
                        self.state.reply_text = ""
                        self.state.reply_until = 0.0
                    visible = self.state.visible
                    status = self.state.status
                    pill = self.state.pill
                    reply_text = self.state.reply_text

                if not visible:
                    if shown:
                        u32.ShowWindow(hwnd, SW_HIDE)
                        shown = False
                    time.sleep(1.0 / 30.0)
                    continue

                u32.GetCursorPos(ctypes.byref(pt))
                target_cx = pt.x + CURSOR_OFFSET_X * scale
                target_cy = pt.y + CURSOR_OFFSET_Y * scale
                alpha_lerp = 1.0 - math.exp(-FOLLOW_SPEED * dt)
                smooth_cx += (target_cx - smooth_cx) * alpha_lerp
                smooth_cy += (target_cy - smooth_cy) * alpha_lerp
                if abs(target_cx - smooth_cx) < 0.35:
                    smooth_cx = target_cx
                if abs(target_cy - smooth_cy) < 0.35:
                    smooth_cy = target_cy

                b_key = (status, pill, reply_text, scale)
                if b_key != cached_bubble_key:
                    cached_bubble_dim = measure_bubble(pill, reply_text, scale)
                    cached_bubble_key = b_key
                bw_f, bh_f, lines = cached_bubble_dim

                mon_rect = get_monitor_work_rect(pt.x, pt.y)
                orb_half = ORB_CANVAS_HALF * scale
                cx, cy, bx, by, wx, wy, ww, wh = clamp_overlay_layout(
                    smooth_cx, smooth_cy, orb_half, bw_f, bh_f, mon_rect, scale
                )

                ensure_dib(ww, wh)
                img = Image.new("RGBA", (ww, wh), (0, 0, 0, 0))
                if bw_f > 0 and bh_f > 0:
                    draw_bubble(
                        img,
                        bx - wx,
                        by - wy,
                        bw_f,
                        bh_f,
                        pill,
                        lines,
                        status,
                        scale,
                        frame_start,
                    )
                draw_orb(img, cx - wx, cy - wy, scale, status, frame_start)

                arr = np.asarray(img, dtype=np.uint16)
                alpha_ch = arr[..., 3:4]
                bgra = np.concatenate(
                    [arr[..., 2::-1] * alpha_ch // 255, alpha_ch], axis=2
                ).astype(np.uint8)
                ctypes.memmove(bits, bgra.tobytes(), ww * wh * 4)

                pos = w.POINT(wx, wy)
                sz = w.SIZE(ww, wh)
                u32.UpdateLayeredWindow(
                    hwnd,
                    screen_dc,
                    ctypes.byref(pos),
                    ctypes.byref(sz),
                    mem_dc,
                    ctypes.byref(origin),
                    0,
                    ctypes.byref(blend),
                    ULW_ALPHA,
                )
                if not shown:
                    u32.ShowWindow(hwnd, SW_SHOWNA)
                    shown = True

                topmost_tick += 1
                if topmost_tick >= 120:
                    topmost_tick = 0
                    u32.SetWindowPos(
                        hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                    )

                elapsed = time.monotonic() - frame_start
                sleep_s = (1.0 / TARGET_FPS) - elapsed
                if sleep_s > 0.001:
                    time.sleep(sleep_s)
        finally:
            for hk_id in registered:
                u32.UnregisterHotKey(hwnd, hk_id)
            if old_obj is not None:
                g32.SelectObject(mem_dc, old_obj)
            if dib is not None:
                g32.DeleteObject(dib)
            g32.DeleteDC(mem_dc)
            u32.ReleaseDC(None, screen_dc)
            u32.DestroyWindow(hwnd)

    # -- System tray icon ---------------------------------------------------------

    def _start_tray(self) -> None:
        if not self.use_tray:
            return
        try:
            import pystray
            from pystray import MenuItem as Item
        except ImportError:
            log.info("pystray not available; running without tray icon")
            return

        icon_img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(icon_img)
        d.ellipse((6, 6, 58, 58), fill=(11, 7, 9, 255), outline=(*HEX_CORE, 255), width=5)
        d.ellipse((23, 23, 41, 41), fill=(*HEX_GLOW, 255))

        menu = pystray.Menu(
            Item("Ask Ultron (Ctrl+Space)", lambda *_: self.request_prompt(), default=True),
            Item(
                "Show Cursor Orb (Alt+U)",
                lambda *_: self.toggle_visible(),
                checked=lambda _i: self.state.visible,
            ),
            Item("Clear Bubble", lambda *_: self.clear_reply()),
            pystray.Menu.SEPARATOR,
            Item("Exit (Ctrl+Alt+Q)", lambda *_: self.request_exit()),
        )
        self.tray_icon = pystray.Icon(
            "ultron-cursor-overlay", icon_img, "Ultron Cursor Companion", menu
        )
        self.tray_icon.run_detached()

    # -- Tkinter Quick Prompt bar -------------------------------------------------

    def _open_prompt_dialog(self) -> None:
        import tkinter as tk

        if self.prompt_win is not None and self.prompt_win.winfo_exists():
            self.prompt_win.destroy()

        u32 = ctypes.windll.user32
        pt = w.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        ml, mt, mr, mb = get_monitor_work_rect(pt.x, pt.y)

        scale = self.scale or 1.0
        win_w = round(360 * scale)
        margin = round(12 * scale)

        win = tk.Toplevel(self.root)
        self.prompt_win = win
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#FF2A4B")

        inner = tk.Frame(win, bg="#0B0709", padx=round(10 * scale), pady=round(8 * scale))
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        header = tk.Frame(inner, bg="#0B0709")
        header.pack(fill="x", pady=(0, round(4 * scale)))
        tk.Label(
            header,
            text="ULTRON // QUICK PROMPT",
            fg="#FF5A6E",
            bg="#0B0709",
            font=("Consolas", 9, "bold"),
        ).pack(side="left")
        tk.Label(
            header,
            text="Enter send · Esc cancel",
            fg="#8A6A72",
            bg="#0B0709",
            font=("Segoe UI", 8),
        ).pack(side="right")

        entry = tk.Entry(
            inner,
            bg="#150D11",
            fg="#F5ECEF",
            insertbackground="#FF2A4B",
            relief="flat",
            font=("Segoe UI", 11),
            highlightthickness=1,
            highlightbackground="#3E121B",
            highlightcolor="#FF2A4B",
        )
        entry.pack(fill="x", ipady=round(4 * scale))

        def close(_e=None) -> None:
            if win.winfo_exists():
                win.destroy()

        def submit(_e=None) -> None:
            text = entry.get().strip()
            close()
            if text:
                self.submit_prompt(text)

        entry.bind("<Return>", submit)
        entry.bind("<Escape>", close)
        win.bind("<Escape>", close)

        win.update_idletasks()
        win_h = max(round(72 * scale), win.winfo_reqheight())
        px = min(max(ml + margin, pt.x + round(16 * scale)), max(ml + margin, mr - margin - win_w))
        py = min(max(mt + margin, pt.y + round(16 * scale)), max(mt + margin, mb - margin - win_h))
        win.geometry(f"{win_w}x{win_h}+{px}+{py}")
        win.update_idletasks()
        # Allow a background process to focus the prompt bar cleanly on Windows
        u32.keybd_event(0x12, 0, 0, 0)
        u32.keybd_event(0x12, 0, 2, 0)
        win.lift()
        win.focus_force()
        entry.focus_set()

    def _poll_ui_queue(self) -> None:
        if self.stop_event.is_set():
            self._shutdown()
            return
        try:
            while True:
                cmd = self.ui_queue.get_nowait()
                if cmd == "prompt":
                    self._open_prompt_dialog()
                elif cmd == "exit":
                    self._shutdown()
                    return
        except queue.Empty:
            pass
        self.root.after(30, self._poll_ui_queue)

    def _shutdown(self) -> None:
        self.stop_event.set()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        if self.root is not None:
            try:
                self.root.quit()
                self.root.destroy()
            except Exception:
                pass

    def run(self) -> None:
        import tkinter as tk

        _load_creator_env()
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass

        self.root = tk.Tk()
        self.root.withdraw()

        self._start_tray()
        overlay_thread = threading.Thread(
            target=self._overlay_loop, daemon=True, name="cursor-overlay-win32"
        )
        overlay_thread.start()

        self.root.after(30, self._poll_ui_queue)
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            self._shutdown()
        overlay_thread.join(timeout=1.5)


def _self_check() -> None:
    """Verify rendering, screen-edge clamping, and reply payload handling without GUI."""
    mon = (0, 0, 1920, 1080)
    scale = 1.0
    bw, bh, lines = measure_bubble(
        "thinking...", "Checking status near the bottom-right edge of the screen", scale
    )
    assert bw > 0 and bh > 0 and lines
    cx, cy, bx, by, wx, wy, ww, wh = clamp_overlay_layout(
        1910.0, 1070.0, ORB_CANVAS_HALF, bw, bh, mon, scale
    )
    assert bx >= mon[0] and bx + bw <= mon[2], f"Bubble clipped horizontally: {bx} + {bw}"
    assert by >= mon[1] and by + bh <= mon[3], f"Bubble clipped vertically: {by} + {bh}"
    assert wx >= mon[0] and wx + ww <= mon[2]
    assert wy >= mon[1] and wy + wh <= mon[3]

    frame = Image.new("RGBA", (ww, wh), (0, 0, 0, 0))
    draw_bubble(frame, bx - wx, by - wy, bw, bh, "ultron", lines, "reply", scale, 1.25)
    draw_orb(frame, cx - wx, cy - wy, scale, "thinking", 1.25)
    arr = np.asarray(frame)
    assert int(arr[..., 3].max()) > 200, "Expected visible rendered pixels"
    print("cursor_overlay checks ok", f"canvas={ww}x{wh}", f"bubble={bw:.0f}x{bh:.0f}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="OpenUltron Cursor Companion Overlay")
    parser.add_argument("--api-url", help="Ultron API base URL (default: auto-detect 8000)")
    parser.add_argument("--hidden", action="store_true", help="Start with overlay hidden")
    parser.add_argument("--no-tray", action="store_true", help="Disable system tray icon")
    parser.add_argument("--check", action="store_true", help="Run self-checks and exit")
    args = parser.parse_args(argv)

    if args.check:
        _self_check()
        return

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    api_base = discover_api_base(args.api_url)
    log.info("Starting Cursor Companion Overlay (API: %s)", api_base)
    CursorOverlayApp(api_base=api_base, start_hidden=args.hidden, use_tray=not args.no_tray).run()


if __name__ == "__main__":
    main()
