"""X11 visual Cloudflare Turnstile detection and native pointer interaction.

Pure-Python stdlib + optional in-process libX11/libXtst (ctypes), with
automatic fallbacks to xdotool/scrot. No extra pip dependencies.
"""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("solver.visual")

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 900

_ALLOC_LOCK = asyncio.Lock()
_ALLOCATED_DISPLAYS: set[int] = set()
_SHARED_X11_LOCK = asyncio.Lock()


def host_camoufox_os() -> str:
    """Return the Camoufox fingerprint OS matching the real host platform.

    Running headed under Xvfb on Linux with a spoofed macOS/Windows UA causes
    font/window mismatches and Juggler page.evaluate stalls on Cloudflare pages.
    Override via CAMOUFOX_OS (linux/macos/windows) if explicitly desired.
    """
    override = (os.environ.get("CAMOUFOX_OS") or "").strip().lower()
    if override in ("linux", "macos", "windows"):
        return override
    plat = sys.platform.lower()
    if plat.startswith("darwin"):
        return "macos"
    if plat.startswith("win") or plat.startswith("cygwin"):
        return "windows"
    return "linux"


# ---------- Optional in-process X11 / XTest via ctypes ----------

class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.POINTER(ctypes.c_ubyte)),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
    ]


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


_X11 = None
_XTST = None
_X11_CHECKED = False
_X11_LOCK = threading.Lock()


def _load_x11():
    global _X11, _XTST, _X11_CHECKED
    if _X11_CHECKED:
        return _X11, _XTST
    with _X11_LOCK:
        if _X11_CHECKED:
            return _X11, _XTST
        try:
            x11 = ctypes.CDLL("libX11.so.6")
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
            x11.XDefaultScreen.restype = ctypes.c_int
            x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XRootWindow.restype = ctypes.c_ulong
            x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XDisplayWidth.restype = ctypes.c_int
            x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XDisplayHeight.restype = ctypes.c_int
            x11.XGetImage.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int,
            ]
            x11.XGetImage.restype = ctypes.POINTER(_XImage)
            x11.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
            x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XMoveResizeWindow.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                ctypes.c_uint, ctypes.c_uint,
            ]
            x11.XMoveResizeWindow.restype = ctypes.c_int
            x11.XRaiseWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XRaiseWindow.restype = ctypes.c_int
            x11.XGetWindowAttributes.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XWindowAttributes)
            ]
            x11.XGetWindowAttributes.restype = ctypes.c_int
            _X11 = x11
        except Exception:
            _X11 = None
        try:
            xtst = ctypes.CDLL("libXtst.so.6")
            xtst.XTestFakeMotionEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong
            ]
            xtst.XTestFakeMotionEvent.restype = ctypes.c_int
            xtst.XTestFakeButtonEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong
            ]
            xtst.XTestFakeButtonEvent.restype = ctypes.c_int
            _XTST = xtst
        except Exception:
            _XTST = None
        _X11_CHECKED = True
        return _X11, _XTST


def is_display_alive(display_str: str) -> bool:
    if not display_str:
        return False
    x11, _ = _load_x11()
    if x11 is not None:
        dpy = x11.XOpenDisplay(display_str.encode())
        if dpy:
            x11.XCloseDisplay(dpy)
            return True
        return False
    if shutil.which("xdpyinfo"):
        env = dict(os.environ, DISPLAY=display_str)
        try:
            r = subprocess.run(
                ["xdpyinfo", "-display", display_str],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=2,
            )
            return r.returncode == 0
        except Exception:
            return False
    return bool(os.path.exists(f"/tmp/.X11-unix/X{display_str.lstrip(':').split('.')[0]}"))


def _shift_of(mask: int) -> int:
    s = 0
    while mask and (mask & 1) == 0:
        mask >>= 1
        s += 1
    return s // 8


def display_dimensions(display_str: str) -> tuple[int, int]:
    x11, _ = _load_x11()
    if x11 is not None:
        dpy = x11.XOpenDisplay(display_str.encode())
        if dpy:
            try:
                scr = x11.XDefaultScreen(dpy)
                return int(x11.XDisplayWidth(dpy, scr)), int(x11.XDisplayHeight(dpy, scr))
            finally:
                x11.XCloseDisplay(dpy)
    if shutil.which("xdpyinfo"):
        env = dict(os.environ, DISPLAY=display_str)
        try:
            out = subprocess.run(["xdpyinfo"], env=env, capture_output=True, text=True, timeout=2).stdout
            for line in out.splitlines():
                if "dimensions:" in line:
                    part = line.split("dimensions:", 1)[1].strip().split()[0]
                    w_s, h_s = part.split("x", 1)
                    return int(w_s), int(h_s)
        except Exception:
            pass
    return DEFAULT_WIDTH, DEFAULT_HEIGHT


# ---------- Ephemeral Xvfb display manager ----------

@dataclass
class DisplayContext:
    display: Optional[str]
    width: int
    height: int
    owns_xvfb: bool
    uses_shared_display: bool


def _primary_display_num() -> Optional[int]:
    for val in (os.environ.get("DISPLAY", ""), f":{os.environ.get('XVFB_DISPLAY', '99')}"):
        s = val.strip().lstrip(":")
        if s.isdigit():
            return int(s.split(".")[0])
    return 99


async def _start_xvfb_on(num: int, width: int, height: int) -> Optional[subprocess.Popen]:
    disp = f":{num}"
    sock = f"/tmp/.X11-unix/X{num}"
    lockf = f"/tmp/.X{num}-lock"
    # Do not hijack a display that is already alive.
    if is_display_alive(disp):
        return None
    for p in (lockf, sock):
        try:
            os.unlink(p)
        except OSError:
            pass
    os.makedirs("/tmp/.X11-unix", exist_ok=True)
    proc = None
    try:
        proc = subprocess.Popen(
            [
                "Xvfb", disp,
                "-screen", "0", f"{width}x{height}x24",
                "-nolisten", "tcp", "-ac",
                "+extension", "RANDR", "+extension", "GLX", "+extension", "RENDER",
                "-noreset",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None

    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return None
        if os.path.exists(sock) and is_display_alive(disp):
            return proc
        await asyncio.sleep(0.05)

    try:
        proc.terminate()
        await asyncio.to_thread(proc.wait, 1.5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    for p in (lockf, sock):
        try:
            os.unlink(p)
        except OSError:
            pass
    return None


def _cleanup_xvfb_files(num: int) -> None:
    for p in (f"/tmp/.X{num}-lock", f"/tmp/.X11-unix/X{num}"):
        try:
            os.unlink(p)
        except OSError:
            pass


class EphemeralDisplay:
    """Allocate an isolated Xvfb screen for a single challenge solve.

    Isolating each headed challenge browser on its own Xvfb display prevents
    concurrent /solve-challenge requests (and /solve's warm browser on :99)
    from overlapping windows or stealing each other's X11 pointer clicks.
    """

    def __init__(self, headless: bool = False, width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT):
        self.headless = headless
        self.width = width
        self.height = height
        self._proc: Optional[subprocess.Popen] = None
        self._num: Optional[int] = None

    async def __aenter__(self) -> DisplayContext:
        if self.headless:
            return DisplayContext(None, self.width, self.height, False, False)

        if shutil.which("Xvfb"):
            primary = _primary_display_num()
            async with _ALLOC_LOCK:
                for num in range(100, 220):
                    if num == primary or num in _ALLOCATED_DISPLAYS:
                        continue
                    _ALLOCATED_DISPLAYS.add(num)
                    proc = await _start_xvfb_on(num, self.width, self.height)
                    if proc is not None:
                        self._proc = proc
                        self._num = num
                        return DisplayContext(f":{num}", self.width, self.height, True, False)
                    _ALLOCATED_DISPLAYS.discard(num)

        existing = (os.environ.get("DISPLAY") or "").strip() or None
        if existing and is_display_alive(existing):
            w, h = display_dimensions(existing)
            return DisplayContext(existing, w, h, False, True)
        return DisplayContext(None, self.width, self.height, False, False)

    async def __aexit__(self, exc_type, exc, tb) -> None:
        proc, num = self._proc, self._num
        self._proc = None
        self._num = None
        try:
            if proc is not None:
                try:
                    proc.terminate()
                    await asyncio.to_thread(proc.wait, 2.0)
                except Exception:
                    try:
                        proc.kill()
                        await asyncio.to_thread(proc.wait, 1.0)
                    except Exception:
                        pass
            if num is not None:
                _cleanup_xvfb_files(num)
        finally:
            if num is not None:
                async with _ALLOC_LOCK:
                    _ALLOCATED_DISPLAYS.discard(num)


# ---------- Browser window positioning on X11 ----------

def position_browser_window(
    display_str: str,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> Optional[tuple[int, int, int, int]]:
    """Ensure the visible Camoufox window sits at (0, 0, width, height)."""
    if not display_str:
        return None
    env = dict(os.environ, DISPLAY=display_str)
    wids: list[int] = []

    if shutil.which("xdotool"):
        for cls in ("camoufox", "Camoufox", "firefox", "Firefox"):
            try:
                out = subprocess.run(
                    ["xdotool", "search", "--onlyvisible", "--class", cls],
                    env=env, capture_output=True, text=True, timeout=1.5,
                )
                for line in out.stdout.splitlines():
                    s = line.strip()
                    if s.isdigit():
                        wid = int(s)
                        if wid not in wids:
                            wids.append(wid)
                if wids:
                    break
            except Exception:
                pass

    if not wids and shutil.which("xwininfo"):
        try:
            out = subprocess.run(
                ["xwininfo", "-root", "-tree"],
                env=env, capture_output=True, text=True, timeout=1.5,
            )
            for line in out.stdout.splitlines():
                low = line.lower()
                if "camoufox" in low and "navigator" in low:
                    tok = line.strip().split()[0]
                    if tok.startswith("0x"):
                        wids.append(int(tok, 16))
        except Exception:
            pass

    if not wids:
        return None

    # Pick the largest visible window (ignore 10x10 helper windows).
    x11, _ = _load_x11()
    best_rect: Optional[tuple[int, int, int, int]] = None
    best_wid: Optional[int] = None
    if x11 is not None:
        dpy = x11.XOpenDisplay(display_str.encode())
        if dpy:
            try:
                for wid in wids:
                    attr = _XWindowAttributes()
                    if x11.XGetWindowAttributes(dpy, wid, ctypes.byref(attr)):
                        if attr.width >= 200 and attr.height >= 200:
                            if best_rect is None or (attr.width * attr.height) > (best_rect[2] * best_rect[3]):
                                best_rect = (int(attr.x), int(attr.y), int(attr.width), int(attr.height))
                                best_wid = wid
            finally:
                x11.XCloseDisplay(dpy)
    if best_wid is None:
        best_wid = wids[0]

    needs_fix = (
        best_rect is None
        or best_rect[0] != 0
        or best_rect[1] != 0
        or best_rect[2] != width
        or best_rect[3] != height
    )
    if needs_fix:
        if shutil.which("xdotool"):
            try:
                subprocess.run(["xdotool", "windowmove", str(best_wid), "0", "0"], env=env, capture_output=True, timeout=1.5)
                subprocess.run(["xdotool", "windowsize", str(best_wid), str(width), str(height)], env=env, capture_output=True, timeout=1.5)
                subprocess.run(["xdotool", "windowraise", str(best_wid)], env=env, capture_output=True, timeout=1.5)
            except Exception:
                pass
        elif x11 is not None:
            dpy = x11.XOpenDisplay(display_str.encode())
            if dpy:
                try:
                    x11.XMoveResizeWindow(dpy, best_wid, 0, 0, width, height)
                    x11.XRaiseWindow(dpy, best_wid)
                    x11.XSync(dpy, 0)
                finally:
                    x11.XCloseDisplay(dpy)
        return (0, 0, width, height)

    return best_rect


# ---------- Screen capture (in-process XGetImage + scrot PNG fallback) ----------

def _grab_patch_x11(dpy, root, x: int, y: int, w: int, h: int):
    x11, _ = _load_x11()
    if x11 is None:
        return None
    img_p = x11.XGetImage(dpy, root, x, y, w, h, 0xFFFFFFFF, 2)  # ZPixmap = 2
    if not img_p:
        return None
    try:
        im = img_p.contents
        raw = ctypes.string_at(im.data, im.bytes_per_line * im.height)
        return (
            raw,
            int(im.width),
            int(im.height),
            int(im.bits_per_pixel) // 8,
            int(im.bytes_per_line),
            _shift_of(int(im.red_mask)),
            _shift_of(int(im.green_mask)),
            _shift_of(int(im.blue_mask)),
        )
    finally:
        x11.XDestroyImage(img_p)


def _decode_png_rgb(path: str):
    """Minimal pure-Python RGB/RGBA 8-bit PNG decoder (zero external deps)."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos = 8
    idat = bytearray()
    width = height = bit_depth = color_type = 0
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk[:10])
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or color_type not in (2, 6):
        raise ValueError(f"unsupported PNG format depth={bit_depth} ct={color_type}")
    bpp = 3 if color_type == 2 else 4
    raw = zlib.decompress(bytes(idat))
    stride = width * bpp
    out = bytearray(height * stride)
    prev = bytearray(stride)
    idx = 0
    for y in range(height):
        flt = raw[idx]
        idx += 1
        row = bytearray(raw[idx:idx + stride])
        idx += stride
        if flt == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif flt == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif flt == 3:  # Average
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif flt == 4:  # Paeth
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        out[y * stride:(y + 1) * stride] = row
        prev = row
    return bytes(out), width, height, bpp, stride, 0, 1, 2


def _grab_full_screen_fallback(display_str: str):
    if not shutil.which("scrot"):
        return None
    fd, path = tempfile.mkstemp(prefix="ts_cap_", suffix=".png")
    os.close(fd)
    try:
        env = dict(os.environ, DISPLAY=display_str)
        r = subprocess.run(["scrot", "-o", path], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        if r.returncode != 0 or not os.path.exists(path):
            return None
        return _decode_png_rgb(path)
    except Exception:
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------- Pure-Python visual Turnstile detector ----------

def _connected_hollow_square(
    pbuf: bytes,
    pw: int,
    ph: int,
    bpp: int,
    stride: int,
    ro: int,
    go: int,
    bo: int,
    x_off: int,
    y_off: int,
    dark_theme: bool = False,
) -> Optional[tuple[int, int, str]]:
    """Find the leftmost hollow checkbox square [ ] in an RGB patch."""
    thresh = 380 if not dark_theme else 390
    fg = bytearray(pw * ph)
    bg_sum = 0
    bg_cnt = 0
    for yy in range(ph):
        roff = yy * stride
        doff = yy * pw
        for xx in range(pw):
            idx = roff + xx * bpp
            s = pbuf[idx + ro] + pbuf[idx + go] + pbuf[idx + bo]
            bg_sum += s
            bg_cnt += 1
            if not dark_theme:
                if s < thresh:
                    fg[doff + xx] = 1
            else:
                if s > 330:
                    fg[doff + xx] = 1

    # For dark mode, require genuinely dark background.
    if dark_theme and bg_cnt > 0 and (bg_sum / (3 * bg_cnt)) > 110:
        return None

    vis = bytearray(pw * ph)
    best = None
    for yy in range(ph):
        row_d = yy * pw
        for xx in range(pw):
            p = row_d + xx
            if not fg[p] or vis[p]:
                continue
            stack = [(xx, yy)]
            vis[p] = 1
            minx = maxx = xx
            miny = maxy = yy
            cnt = 0
            while stack:
                cx, cy = stack.pop()
                cnt += 1
                if cx < minx: minx = cx
                if cx > maxx: maxx = cx
                if cy < miny: miny = cy
                if cy > maxy: maxy = cy
                if cx > 0:
                    np_ = cy * pw + (cx - 1)
                    if fg[np_] and not vis[np_]:
                        vis[np_] = 1; stack.append((cx - 1, cy))
                if cx + 1 < pw:
                    np_ = cy * pw + (cx + 1)
                    if fg[np_] and not vis[np_]:
                        vis[np_] = 1; stack.append((cx + 1, cy))
                if cy > 0:
                    np_ = (cy - 1) * pw + cx
                    if fg[np_] and not vis[np_]:
                        vis[np_] = 1; stack.append((cx, cy - 1))
                if cy + 1 < ph:
                    np_ = (cy + 1) * pw + cx
                    if fg[np_] and not vis[np_]:
                        vis[np_] = 1; stack.append((cx, cy + 1))

            bw = maxx - minx + 1
            bh = maxy - miny + 1
            if not (14 <= bw <= 36 and 14 <= bh <= 36 and 0.72 <= (bw / bh) <= 1.38 and cnt >= 25):
                continue
            ix0, ix1 = minx + 3, maxx - 3
            iy0, iy1 = miny + 3, maxy - 3
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            csum = 0
            ccnt = 0
            for iy in range(iy0, iy1 + 1):
                roff = iy * stride
                for ix in range(ix0, ix1 + 1):
                    idx = roff + ix * bpp
                    csum += pbuf[idx + ro] + pbuf[idx + go] + pbuf[idx + bo]
                    ccnt += 1
            cval = csum / (3 * max(1, ccnt))

            top_d = sum(fg[miny * pw + x] for x in range(minx, maxx + 1)) / bw
            bot_d = sum(fg[maxy * pw + x] for x in range(minx, maxx + 1)) / bw
            lft_d = sum(fg[y * pw + minx] for y in range(miny, maxy + 1)) / bh
            rgt_d = sum(fg[y * pw + maxx] for y in range(miny, maxy + 1)) / bh

            if not dark_theme:
                ok_center = cval > 195
            else:
                ok_center = cval < 110
            if ok_center and top_d > 0.45 and bot_d > 0.45 and lft_d > 0.45 and rgt_d > 0.45:
                cx = x_off + (minx + maxx) // 2
                cy = y_off + (miny + maxy) // 2
                detail = (
                    f"SQ bbox=({x_off + minx}..{x_off + maxx},{y_off + miny}..{y_off + maxy}) "
                    f"{bw}x{bh} cval={cval:.0f}"
                )
                if best is None or cx < best[0]:
                    best = (cx, cy, detail)
    return best


def _cluster_orange_logos(
    buf: bytes, rw: int, rh: int, bpp: int, stride: int, ro: int, go: int, bo: int,
    x_off: int, y_off: int,
) -> list[tuple[int, int, int, int]]:
    """Return clusters of Cloudflare orange cloud logo pixels as (ox_min, ox_max, oy_mid, count)."""
    tiles: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for yy in range(0, rh, 2):
        roff = yy * stride
        py = yy + y_off
        for xx in range(0, rw, 2):
            idx = roff + xx * bpp
            r = buf[idx + ro]
            g = buf[idx + go]
            b = buf[idx + bo]
            if r > 180 and 90 < g < 185 and b < 80:
                px = xx + x_off
                # Ignore browser chrome top-right icons.
                if py < 140 and px > (x_off + rw - 110):
                    continue
                tiles.setdefault((xx // 120, yy // 40), []).append((px, py))

    visited: set[tuple[int, int]] = set()
    clusters: list[tuple[int, int, int, int]] = []
    for tile in tiles:
        if tile in visited:
            continue
        stack = [tile]
        visited.add(tile)
        pts: list[tuple[int, int]] = []
        while stack:
            tx, ty = stack.pop()
            pts.extend(tiles.get((tx, ty), ()))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nt = (tx + dx, ty + dy)
                    if nt in tiles and nt not in visited:
                        visited.add(nt)
                        stack.append(nt)
        if len(pts) >= 18:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            ys.sort()
            oy_mid = ys[len(ys) // 2]
            clusters.append((min(xs), max(xs), oy_mid, len(pts)))
    clusters.sort(key=lambda c: c[3], reverse=True)
    return clusters


def find_turnstile_in_rgb_buffer(
    buf: bytes,
    width: int,
    height: int,
    bpp: int,
    stride: int,
    ro: int,
    go: int,
    bo: int,
    x_off: int = 0,
    y_off: int = 0,
    *,
    dark_mode_fallback: bool = False,
) -> tuple[str, Optional[tuple[int, int]], str]:
    """Pure-Python Turnstile state & checkbox locator over a raw RGB buffer."""
    clusters = _cluster_orange_logos(buf, width, height, bpp, stride, ro, go, bo, x_off, y_off)
    last_detail = f"no-orange(clusters={len(clusters)})"

    for ox_min, ox_max, oy_mid, cnt in clusters:
        lx0 = max(x_off, ox_min - 300)
        lx1 = max(lx0, ox_min - 85)
        ly0 = max(y_off, oy_mid - 42)
        ly1 = min(y_off + height, oy_mid + 42)
        if lx1 <= lx0 + 20 or ly1 <= ly0 + 20:
            continue
        pw = lx1 - lx0
        ph = ly1 - ly0
        pbuf = bytearray(pw * ph * bpp)
        for yy in range(ph):
            src_off = (ly0 - y_off + yy) * stride + (lx0 - x_off) * bpp
            dst_off = yy * pw * bpp
            pbuf[dst_off:dst_off + pw * bpp] = buf[src_off:src_off + pw * bpp]

        # Check green spinner / green checkmark in the left side of the Turnstile box.
        # Restrict to near widget vertical band and left of logo.
        gx0 = max(0, (ox_min - 270) - lx0)
        gx1 = min(pw, max(0, (ox_min - 120) - lx0))
        green = 0
        for yy in range(max(0, (oy_mid - 30) - ly0), min(ph, (oy_mid + 30) - ly0)):
            roff = yy * pw * bpp
            for xx in range(gx0, gx1):
                idx = roff + xx * bpp
                r = pbuf[idx + ro]
                g = pbuf[idx + go]
                b = pbuf[idx + bo]
                if (g - r) > 25 and (g - b) > 15:
                    green += 1
        if green > 10:
            return "verifying", None, f"verifying(green={green} logo=({ox_min}..{ox_max},{oy_mid}))"

        sq = _connected_hollow_square(
            bytes(pbuf), pw, ph, bpp, pw * bpp, ro, go, bo, lx0, ly0, dark_theme=False
        )
        if sq is not None:
            return "ready", (sq[0], sq[1]), f"READY {sq[2]} logo=({ox_min}..{ox_max},{oy_mid})"
        last_detail = f"orange-no-sq(logo=({ox_min}..{ox_max},{oy_mid}),cnt={cnt})"

    if dark_mode_fallback:
        # Dark-mode Turnstile widget: scan in horizontal strips for dark widget with light hollow square.
        step_y = 60
        for sy in range(0, max(1, height - 60), step_y):
            sh = min(100, height - sy)
            sub_stride = width * bpp
            sub = bytearray(sh * sub_stride)
            for yy in range(sh):
                src_off = (sy + yy) * stride
                sub[yy * sub_stride:(yy + 1) * sub_stride] = buf[src_off:src_off + sub_stride]
            sq = _connected_hollow_square(
                bytes(sub), width, sh, bpp, sub_stride, ro, go, bo, x_off, y_off + sy, dark_theme=True
            )
            if sq is not None:
                return "ready", (sq[0], sq[1]), f"READY_DARK {sq[2]}"

    return "none", None, last_detail


def detect_turnstile_checkbox(
    display_str: str,
    window_rect: Optional[tuple[int, int, int, int]] = None,
    *,
    dark_mode_fallback: bool = False,
) -> tuple[str, Optional[tuple[int, int]], str]:
    """Capture the X11 screen (optionally within window_rect) and locate Turnstile."""
    if not display_str:
        return "none", None, "no-display"

    if window_rect:
        wx, wy, ww, wh = window_rect
        # Skip top browser chrome (~80px) unless window starts above screen.
        x0 = max(0, wx)
        y0 = max(0, wy + 80)
        sw, sh = display_dimensions(display_str)
        x1 = min(sw, wx + ww)
        y1 = min(sh, wy + wh)
        cw = max(0, x1 - x0)
        ch = max(0, y1 - y0)
    else:
        sw, sh = display_dimensions(display_str)
        x0, y0 = 0, min(85, max(0, sh - 100))
        cw = sw
        ch = max(0, sh - y0)

    if cw < 100 or ch < 60:
        return "none", None, "tiny-region"

    x11, _ = _load_x11()
    if x11 is not None:
        dpy = x11.XOpenDisplay(display_str.encode())
        if not dpy:
            return "none", None, "xopen-failed"
        try:
            scr = x11.XDefaultScreen(dpy)
            root = x11.XRootWindow(dpy, scr)
            patch = _grab_patch_x11(dpy, root, x0, y0, cw, ch)
            if patch is None:
                return "none", None, "xgetimage-failed"
            buf, rw, rh, bpp, stride, ro, go, bo = patch
            return find_turnstile_in_rgb_buffer(
                buf, rw, rh, bpp, stride, ro, go, bo, x_off=x0, y_off=y0,
                dark_mode_fallback=dark_mode_fallback,
            )
        finally:
            x11.XCloseDisplay(dpy)

    # Fallback: scrot PNG capture.
    full = _grab_full_screen_fallback(display_str)
    if full is None:
        return "none", None, "no-capture-backend"
    buf, fw, fh, bpp, stride, ro, go, bo = full
    x0 = max(0, min(x0, fw - 1))
    y0 = max(0, min(y0, fh - 1))
    cw = min(cw, fw - x0)
    ch = min(ch, fh - y0)
    sub = bytearray(ch * cw * bpp)
    for yy in range(ch):
        src_off = (y0 + yy) * stride + x0 * bpp
        dst_off = yy * cw * bpp
        sub[dst_off:dst_off + cw * bpp] = buf[src_off:src_off + cw * bpp]
    return find_turnstile_in_rgb_buffer(
        bytes(sub), cw, ch, bpp, cw * bpp, ro, go, bo, x_off=x0, y_off=y0,
        dark_mode_fallback=dark_mode_fallback,
    )


# ---------- Native X11 pointer click ----------

def _click_x11_sync(display_str: str, cx: int, cy: int) -> None:
    x11, xtst = _load_x11()
    if x11 is not None and xtst is not None:
        dpy = x11.XOpenDisplay(display_str.encode())
        if dpy:
            try:
                # Smooth human-like cursor approach from slightly up-left.
                steps = 4
                sx = max(0, cx - 92)
                sy = max(0, cy - 26)
                xtst.XTestFakeMotionEvent(dpy, -1, sx, sy, 0)
                x11.XSync(dpy, 0)
                time.sleep(0.18)
                for i in range(1, steps + 1):
                    mx = int(sx + (cx - sx) * i / steps)
                    my = int(sy + (cy - sy) * i / steps)
                    xtst.XTestFakeMotionEvent(dpy, -1, mx, my, 0)
                    x11.XSync(dpy, 0)
                    time.sleep(0.035)
                xtst.XTestFakeMotionEvent(dpy, -1, cx, cy, 0)
                x11.XSync(dpy, 0)
                time.sleep(0.18)
                xtst.XTestFakeButtonEvent(dpy, 1, 1, 0)
                x11.XSync(dpy, 0)
                time.sleep(0.05)
                xtst.XTestFakeButtonEvent(dpy, 1, 0, 0)
                x11.XSync(dpy, 0)
                return
            finally:
                x11.XCloseDisplay(dpy)

    if shutil.which("xdotool"):
        env = dict(os.environ, DISPLAY=display_str)
        subprocess.run(["xdotool", "mousemove", "--sync", str(max(0, cx - 92)), str(max(0, cy - 26))], env=env, capture_output=True, timeout=2)
        time.sleep(0.15)
        subprocess.run(["xdotool", "mousemove", "--sync", str(cx), str(cy)], env=env, capture_output=True, timeout=2)
        time.sleep(0.15)
        subprocess.run(["xdotool", "click", "1"], env=env, capture_output=True, timeout=2)
        return

    raise RuntimeError("No X11 click backend available (libXtst/xdotool missing)")


async def click_x11(display_str: str, cx: int, cy: int) -> None:
    await asyncio.to_thread(_click_x11_sync, display_str, cx, cy)
