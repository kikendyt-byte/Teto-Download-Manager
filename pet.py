"""Teto desktop pet.  (build v5: real transparency, no grey rectangle)

When the app window is minimized or closed, Teto leaves it and lives on the Windows desktop:
she walks along the top edge of the taskbar, sits on the taskbar edge or on the top edge of other program
windows (legs dangling, she follows the window when you move it), sometimes floats up into the air, and you can
grab her with the mouse and carry / throw her around.

How it works
  * pet.html (built from ui/index.html + ui/pet_ctl.js) is shown in a second small window that is frameless,
    always on top, hidden from the taskbar and made see-through with a Win32 colour key (KEY below).
  * This file moves that window (ctypes / SetWindowPos) from a background thread. All the decisions
    (walk, float, drag, fall) are made here; the page only animates the character.
"""
import json, math, os, random, re, struct, sys, threading, time

IS_WIN = sys.platform == "win32"

PET_TITLE = "TetoPetWindow"
PET_SCALE = 1.55                 # how big she is on the screen (1.0 = the old, small size). Change this one number.
PET_H = int(round(280 * PET_SCALE))      # window size in CSS pixels (pywebview scales it with the Windows DPI)
PET_W = int(round(PET_H * 1.36))         # wide on purpose: her long tail sticks out sideways while she walks
PET_BUILD = "v7-fast+heal"
VIS_MODES = ("dwm+frame", "dwm", "key", "region")   # ways to make the window see-through; the first one that passes the self-test wins
KEY = (61, 15, 51)                 # colour key: pixels with exactly this colour are see-through
KEY_HEX = "#3d0f33"              # page / window background (only seen for a pixel at the edge of her outline)
MAIN_TITLE = "T Download Manager"

WALK_CSS = 0.85 * PET_H / (2 * 0.72)     # walking speed in CSS px/s (the page sends the exact value)
FOOT = 0.045                             # her feet are this far above the bottom edge of the window (fraction)


# ======================================================================== Windows layer
class _Win32:
    """Thin ctypes wrapper. Every function is safe to call from any thread."""
    GWL_EXSTYLE = -20
    WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x00080000, 0x00000080, 0x08000000
    SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_NOOWNERZORDER, SWP_ASYNC = 0x1, 0x4, 0x10, 0x200, 0x4000
    SW_HIDE, SW_SHOWNOACTIVATE = 0, 4

    zoomed = frozenset()                 # hwnds of maximized windows seen by the last windows() call

    def __init__(self):
        import ctypes
        from ctypes import c_long, c_int, c_uint, c_ulong, c_void_p, c_ubyte, c_short, POINTER, Structure
        self.ct = ctypes
        u, s = ctypes.windll.user32, ctypes.windll.shell32
        g = ctypes.windll.gdi32
        self.g = g

        class RECT(Structure):
            _fields_ = [("left", c_long), ("top", c_long), ("right", c_long), ("bottom", c_long)]

        class POINT(Structure):
            _fields_ = [("x", c_long), ("y", c_long)]

        class MONITORINFO(Structure):
            _fields_ = [("cbSize", c_ulong), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", c_ulong)]

        class WINDOWPLACEMENT(Structure):
            _fields_ = [("length", c_uint), ("flags", c_uint), ("showCmd", c_uint), ("ptMin", POINT),
                        ("ptMax", POINT), ("rcNormal", RECT)]

        self.RECT, self.POINT, self.MONITORINFO, self.WINDOWPLACEMENT = RECT, POINT, MONITORINFO, WINDOWPLACEMENT
        self.u, self.s = u, s
        u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]; u.FindWindowW.restype = c_void_p
        u.EnumWindows.argtypes = [c_void_p, c_void_p]
        u.GetWindowThreadProcessId.argtypes = [c_void_p, POINTER(c_ulong)]; u.GetWindowThreadProcessId.restype = c_ulong
        u.GetWindowTextW.argtypes = [c_void_p, ctypes.c_wchar_p, c_int]
        u.GetWindowRect.argtypes = [c_void_p, POINTER(RECT)]
        u.SetWindowPos.argtypes = [c_void_p, c_void_p, c_int, c_int, c_int, c_int, c_uint]
        u.ShowWindow.argtypes = [c_void_p, c_int]
        u.GetCursorPos.argtypes = [POINTER(POINT)]
        u.GetAsyncKeyState.argtypes = [c_int]; u.GetAsyncKeyState.restype = c_short
        u.GetSystemMetrics.argtypes = [c_int]
        u.MonitorFromPoint.argtypes = [POINT, c_uint]; u.MonitorFromPoint.restype = c_void_p
        u.GetMonitorInfoW.argtypes = [c_void_p, POINTER(MONITORINFO)]
        u.SetLayeredWindowAttributes.argtypes = [c_void_p, c_uint, c_ubyte, c_uint]
        u.GetWindowPlacement.argtypes = [c_void_p, POINTER(WINDOWPLACEMENT)]
        u.SetWindowRgn.argtypes = [c_void_p, c_void_p, c_int]; u.SetWindowRgn.restype = c_int
        g.ExtCreateRegion.argtypes = [c_void_p, c_uint, ctypes.c_char_p]; g.ExtCreateRegion.restype = c_void_p
        g.DeleteObject.argtypes = [c_void_p]
        self._get = getattr(u, "GetWindowLongPtrW", None) or u.GetWindowLongW
        self._set = getattr(u, "SetWindowLongPtrW", None) or u.SetWindowLongW
        self._get.argtypes = [c_void_p, c_int]; self._get.restype = ctypes.c_ssize_t
        self._set.argtypes = [c_void_p, c_int, ctypes.c_ssize_t]; self._set.restype = ctypes.c_ssize_t
        s.SHQueryUserNotificationState.argtypes = [POINTER(c_int)]
        # Per-monitor DPI (keeps Teto the same physical size on different-resolution / different-DPI screens)
        self._dpi_ok = False
        try:
            sh = ctypes.windll.shcore
            sh.GetDpiForMonitor.argtypes = [c_void_p, c_int, POINTER(c_uint), POINTER(c_uint)]
            sh.GetDpiForMonitor.restype = ctypes.HRESULT
            self._shcore = sh
            self._dpi_ok = True
        except Exception:
            self._shcore = None

        class BLURBEHIND(Structure):
            _fields_ = [("dwFlags", c_ulong), ("fEnable", c_int), ("hRgnBlur", c_void_p), ("fTransitionOnMaximized", c_int)]

        class MARGINS(Structure):
            _fields_ = [("l", c_int), ("r", c_int), ("t", c_int), ("b", c_int)]

        self.BLURBEHIND, self.MARGINS = BLURBEHIND, MARGINS
        self.dw = ctypes.windll.dwmapi
        g.CreateRectRgn.argtypes = [c_int, c_int, c_int, c_int]; g.CreateRectRgn.restype = c_void_p
        u.GetDC.argtypes = [c_void_p]; u.GetDC.restype = c_void_p
        u.ReleaseDC.argtypes = [c_void_p, c_void_p]
        g.CreateCompatibleDC.argtypes = [c_void_p]; g.CreateCompatibleDC.restype = c_void_p
        g.CreateCompatibleBitmap.argtypes = [c_void_p, c_int, c_int]; g.CreateCompatibleBitmap.restype = c_void_p
        g.SelectObject.argtypes = [c_void_p, c_void_p]; g.SelectObject.restype = c_void_p
        g.BitBlt.argtypes = [c_void_p, c_int, c_int, c_int, c_int, c_void_p, c_int, c_int, c_ulong]
        g.GetPixel.argtypes = [c_void_p, c_int, c_int]; g.GetPixel.restype = c_ulong
        g.DeleteDC.argtypes = [c_void_p]
        for fn in (u.IsWindow, u.IsWindowVisible, u.IsIconic, u.IsZoomed):
            fn.argtypes = [c_void_p]; fn.restype = c_int
        u.GetClassNameW.argtypes = [c_void_p, ctypes.c_wchar_p, c_int]
        self._topmost = c_void_p(-1)
        self._rgn_key = {}                        # last shape given to each window: an identical shape is not applied twice
        self.rgn_resets = 0                       # counts the times the shape was reset (the page then sends its silhouette again)
        try: ctypes.windll.winmm.timeBeginPeriod(1)       # 1 ms timer resolution -> smooth 60 fps movement
        except Exception: pass

    def _enum(self):
        """[(hwnd, pid, title)] of every top-level window (also hidden ones)."""
        ct = self.ct
        out = []
        proto = ct.WINFUNCTYPE(ct.c_int, ct.c_void_p, ct.c_void_p)

        def cb(h, _):
            pid = ct.c_ulong(0)
            self.u.GetWindowThreadProcessId(h, ct.byref(pid))
            buf = ct.create_unicode_buffer(256)
            self.u.GetWindowTextW(h, buf, 256)
            out.append((int(h or 0), int(pid.value), buf.value))
            return 1
        self.u.EnumWindows(proto(cb), 0)
        return out

    def find(self, title):
        """Window of THIS process with that title. (FindWindow could return the window of an older Teto
        that is still running in the background, and then the old pet would be shown instead of this one.)"""
        me = os.getpid()
        for h, pid, t in self._enum():
            if pid == me and t == title: return h
        return 0

    def other_pids(self, titles):
        me = os.getpid()
        return sorted({pid for h, pid, t in self._enum() if pid != me and t in titles})

    def prepare(self, hwnd, layered=False):
        """Tool window (no taskbar button / Alt-Tab entry) that never takes focus.
        `layered` is only True in the colour-key mode; in the other modes WS_EX_LAYERED would make WebView2 draw black."""
        ex = self._get(hwnd, self.GWL_EXSTYLE)
        new = ex | self.WS_EX_TOOLWINDOW | self.WS_EX_NOACTIVATE
        new = (new | self.WS_EX_LAYERED) if layered else (new & ~self.WS_EX_LAYERED)
        if new != ex: self._set(hwnd, self.GWL_EXSTYLE, new)

    def set_key(self, hwnd, rgb):
        """Colour-key transparency: every pixel of exactly this colour is see-through and click-through. None = off."""
        ex = self._get(hwnd, self.GWL_EXSTYLE)
        if rgb is None:
            if ex & self.WS_EX_LAYERED: self._set(hwnd, self.GWL_EXSTYLE, ex & ~self.WS_EX_LAYERED)
            return
        if not ex & self.WS_EX_LAYERED: self._set(hwnd, self.GWL_EXSTYLE, ex | self.WS_EX_LAYERED)
        self.u.SetLayeredWindowAttributes(hwnd, rgb[0] | (rgb[1] << 8) | (rgb[2] << 16), 255, 0x1)     # LWA_COLORKEY

    def glass(self, hwnd, on, frame=False):
        """Per-pixel alpha, the way Unity / Tauri / winit make transparent windows on Windows:
        DWM blur-behind with an empty region (the window surface's alpha channel then decides what is see-through),
        optionally plus DwmExtendFrameIntoClientArea(-1). WebView2 with a transparent background fills the alpha channel."""
        bb = self.BLURBEHIND()
        bb.dwFlags = 0x3 if on else 0x1                    # DWM_BB_ENABLE | DWM_BB_BLURREGION
        bb.fEnable = 1 if on else 0
        rgn = self.g.CreateRectRgn(0, 0, -1, -1) if on else None
        bb.hRgnBlur = rgn
        h = self.ct.c_void_p(hwnd)
        self.dw.DwmEnableBlurBehindWindow(h, self.ct.byref(bb))
        if rgn: self.g.DeleteObject(rgn)
        if on: self.no_backdrop(hwnd)
        v = -1 if (on and frame) else 0
        m = (self.ct.c_int * 4)(v, v, v, v)                 # MARGINS {left, right, top, bottom}
        self.dw.DwmExtendFrameIntoClientArea(h, self.ct.byref(m))

    def no_backdrop(self, hwnd):
        """Windows 11 + dark mode: pywebview paints a Mica backdrop (DWMWA_SYSTEMBACKDROP_TYPE = 2) behind the window.
        THAT is the grey #202020 rectangle. Setting it to 1 (DWMSBT_NONE) removes it. Harmless (ignored) on Windows 10."""
        h = self.ct.c_void_p(hwnd)
        for attr, val in ((38, 1), (33, 1), (34, 0xFFFFFFFE)):      # backdrop none, no rounded corners, no border colour
            v = self.ct.c_uint(val)
            try: self.dw.DwmSetWindowAttribute(h, attr, self.ct.byref(v), 4)
            except Exception: pass

    def pixel(self, x, y):
        """Colour of one pixel of the composed desktop (what the user sees), (r, g, b) or None."""
        hdc = self.u.GetDC(None)
        mem = self.g.CreateCompatibleDC(hdc)
        bmp = self.g.CreateCompatibleBitmap(hdc, 1, 1)
        old = self.g.SelectObject(mem, bmp)
        self.g.BitBlt(mem, 0, 0, 1, 1, hdc, int(x), int(y), 0x00CC0020 | 0x40000000)     # SRCCOPY | CAPTUREBLT
        c = self.g.GetPixel(mem, 0, 0)
        self.g.SelectObject(mem, old); self.g.DeleteObject(bmp); self.g.DeleteDC(mem); self.u.ReleaseDC(None, hdc)
        return None if c == 0xFFFFFFFF else (c & 255, (c >> 8) & 255, (c >> 16) & 255)

    def set_region(self, hwnd, rects):
        """Cut the window to a shape made of rectangles [(l, t, r, b), ...] in window pixels.
        Everything outside the shape is not part of the window: it is see-through AND clicks go through it.
        The same shape twice in a row is skipped: SetWindowRgn makes the window manager repaint the window."""
        if not rects: self.rgn_resets += 1
        rects = [q for q in rects if q[2] > q[0] and q[3] > q[1]] or [(0, 0, 1, 1)]
        key = tuple(map(tuple, rects))
        old = self._rgn_key.get(hwnd)
        if old and old[0] == key and time.monotonic() - old[1] < 2.0: return      # (re-applied every 2 s anyway, in case Windows dropped it)
        n = len(rects)
        bound = (min(q[0] for q in rects), min(q[1] for q in rects), max(q[2] for q in rects), max(q[3] for q in rects))
        buf = struct.pack("<IIII4i", 32, 1, n, n * 16, *bound) + b"".join(struct.pack("<4i", *q) for q in rects)
        rgn = self.g.ExtCreateRegion(None, len(buf), buf)
        if rgn and not self.u.SetWindowRgn(hwnd, rgn, True):
            self.g.DeleteObject(rgn)
        elif rgn:
            self._rgn_key[hwnd] = (key, time.monotonic())
        else:
            self._rgn_key.pop(hwnd, None)

    def clear_region(self, hwnd):
        self._rgn_key.pop(hwnd, None); self.rgn_resets += 1
        self.u.SetWindowRgn(hwnd, None, True)

    def click_through(self, hwnd, on):
        """WS_EX_TRANSPARENT: mouse clicks fall through the window to whatever is underneath."""
        ex = self._get(hwnd, self.GWL_EXSTYLE)
        new = (ex | 0x20) if on else (ex & ~0x20)
        if new != ex: self._set(hwnd, self.GWL_EXSTYLE, new)

    # ---- other programs' windows (the pet sits on their top edge)
    SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow",
                    "XamlExplorerHostIslandWindow", "TopLevelWindowForOverflowXamlIsland", "NotifyIconOverflowWindow"}

    def _cloaked(self, h):
        v = self.ct.c_int(0)
        try: self.dw.DwmGetWindowAttribute(self.ct.c_void_p(h), 14, self.ct.byref(v), 4)       # DWMWA_CLOAKED
        except Exception: return False
        return bool(v.value)

    def frame_rect(self, h):
        """The visible frame of a window (without the invisible resize borders), (l, t, r, b) or None."""
        rc = self.RECT()
        try:
            if self.dw.DwmGetWindowAttribute(self.ct.c_void_p(h), 9, self.ct.byref(rc), self.ct.sizeof(rc)) == 0:   # EXTENDED_FRAME_BOUNDS
                return rc.left, rc.top, rc.right, rc.bottom
        except Exception: pass
        return self.rect(h)

    def visible(self, h):
        """Is this still a normal, visible, not minimized / maximized window?"""
        u = self.u
        try:
            if not h or not u.IsWindow(h) or not u.IsWindowVisible(h) or u.IsIconic(h) or u.IsZoomed(h): return False
            return not self._cloaked(h)
        except Exception:
            return False

    def raw_visible(self, h):
        """Is the window shown on screen at all (no other checks)?"""
        try: return bool(h and self.u.IsWindow(h) and self.u.IsWindowVisible(h))
        except Exception: return False

    def windows(self):
        """[(hwnd, (l, t, r, b))] of the normal windows of OTHER programs, top of the z-order first."""
        ct, u = self.ct, self.u
        me, out = os.getpid(), []
        proto = ct.WINFUNCTYPE(ct.c_int, ct.c_void_p, ct.c_void_p)

        def cb(h, _):
            try:
                h = int(h or 0)
                if not h or not u.IsWindowVisible(h) or u.IsIconic(h): return 1
                # maximized / full-screen windows are NOT skipped: they cover everything behind them, so a window hidden
                # behind one must not count as visible (otherwise she sits "in the air" on a window nobody can see).
                # They can never be sat on themselves (see `zoomed` below).
                if self._get(h, self.GWL_EXSTYLE) & (self.WS_EX_TOOLWINDOW | 0x20): return 1      # tool windows, click-through overlays
                if self._cloaked(h): return 1
                pid = ct.c_ulong(0); u.GetWindowThreadProcessId(h, ct.byref(pid))
                if pid.value == me: return 1
                cls = ct.create_unicode_buffer(128); u.GetClassNameW(h, cls, 128)
                if cls.value in self.SKIP_CLASSES: return 1
                tb = ct.create_unicode_buffer(8)
                if not u.GetWindowTextW(h, tb, 8): return 1                                        # no title: not a real program window
                r = self.frame_rect(h)
                if r and r[2] - r[0] >= 160 and r[3] - r[1] >= 60:
                    out.append((h, r))
                    if u.IsZoomed(h): self.zoomed.add(h)
            except Exception:
                pass
            return 1
        self.zoomed = set()
        u.EnumWindows(proto(cb), 0)
        return out

    def rect(self, hwnd):
        r = self.RECT()
        if not self.u.GetWindowRect(hwnd, self.ct.byref(r)): return None
        return r.left, r.top, r.right, r.bottom

    def normal_rect(self, hwnd):
        """Position the window has (or had before it was minimized / hidden)."""
        wp = self.WINDOWPLACEMENT(); wp.length = self.ct.sizeof(wp)
        if not self.u.GetWindowPlacement(hwnd, self.ct.byref(wp)): return None
        r = wp.rcNormal
        return r.left, r.top, r.right, r.bottom

    def move(self, hwnd, x, y):
        self.u.SetWindowPos(hwnd, self._topmost, int(x), int(y), 0, 0,
                            self.SWP_NOSIZE | self.SWP_NOACTIVATE | self.SWP_NOOWNERZORDER | self.SWP_ASYNC)

    def show(self, hwnd, on):
        self.u.ShowWindow(hwnd, self.SW_SHOWNOACTIVATE if on else self.SW_HIDE)

    def monitor(self, x, y):
        """((monitor rect), (work area rect)) of the monitor that contains (x, y)."""
        h = self.u.MonitorFromPoint(self.POINT(int(x), int(y)), 2)       # MONITOR_DEFAULTTONEAREST
        mi = self.MONITORINFO(); mi.cbSize = self.ct.sizeof(mi)
        self.u.GetMonitorInfoW(h, self.ct.byref(mi))
        m, w = mi.rcMonitor, mi.rcWork
        return (m.left, m.top, m.right, m.bottom), (w.left, w.top, w.right, w.bottom)

    def dpi_for_point(self, x, y):
        """Effective DPI of the monitor that contains (x, y). 96 = 100% scaling."""
        if not self._dpi_ok:
            return 96
        try:
            mon = self.u.MonitorFromPoint(self.POINT(int(x), int(y)), 2)
            dx = self.ct.c_uint(0); dy = self.ct.c_uint(0)
            # MDT_EFFECTIVE_DPI = 0
            if self._shcore.GetDpiForMonitor(mon, 0, self.ct.byref(dx), self.ct.byref(dy)) == 0:
                return int(dx.value or 96)
        except Exception:
            pass
        return 96

    def move_size(self, hwnd, x, y, w, h):
        """Move and resize the window (physical pixels)."""
        self.u.SetWindowPos(hwnd, self._topmost, int(x), int(y), int(w), int(h),
                            self.SWP_NOACTIVATE | self.SWP_NOOWNERZORDER | self.SWP_ASYNC)

    def cursor(self):
        p = self.POINT(); self.u.GetCursorPos(self.ct.byref(p))
        return p.x, p.y

    def any_button_down(self):
        return any(self.u.GetAsyncKeyState(vk) & 0x8000 for vk in (0x01, 0x02, 0x04))

    def primary_down(self):
        vk = 0x02 if self.u.GetSystemMetrics(23) else 0x01             # SM_SWAPBUTTON
        return bool(self.u.GetAsyncKeyState(vk) & 0x8000)

    def fullscreen_busy(self):
        """True while a full-screen game / video / presentation is in front (she hides then)."""
        st = self.ct.c_int(0)
        try:
            if self.s.SHQueryUserNotificationState(self.ct.byref(st)) == 0:
                return st.value in (2, 3, 4)            # BUSY, RUNNING_D3D_FULL_SCREEN, PRESENTATION_MODE
        except Exception: pass
        return False

    def shutting_down(self):
        return bool(self.u.GetSystemMetrics(0x2000))     # SM_SHUTTINGDOWN


_ENV = None


def get_env():
    """The shared Windows layer (None on other systems)."""
    global _ENV
    if _ENV is None and IS_WIN:
        _ENV = _Win32()
    return _ENV


def window_rect(title):
    """(x, y, w, h) of a top-level window (also when it is minimized or hidden), or None."""
    if not IS_WIN: return None
    try:
        e = get_env()
        h = e.find(title)
        r = e.normal_rect(h) if h else None
        return (r[0], r[1], r[2] - r[0], r[3] - r[1]) if r else None
    except Exception:
        return None


def other_instances():
    """PIDs of other running T DM processes (for example an old version that is still in the tray)."""
    if not IS_WIN: return []
    try: return get_env().other_pids((PET_TITLE, MAIN_TITLE))
    except Exception: return []


def shutting_down():
    if not IS_WIN: return False
    try: return get_env().shutting_down()
    except Exception: return False


# ======================================================================== the pet
class Pet:
    """Owns the behaviour. `env` is the Windows layer (a fake one is used by the tests)."""

    def __init__(self, on_open, on_quit, env=None, rng=None):
        self.env = env if env is not None else get_env()
        self.rng = rng or random.Random()
        self._on_open, self._on_quit = on_open, on_quit
        self.lock = threading.RLock()
        self.hwnd = 0
        self.w = self.h = 0                      # window size in screen pixels
        self.css_w = float(PET_W)
        self.css_h = float(PET_H)
        self.scale = 1.0                         # screen px per CSS px
        self.ref_dpi = None                      # DPI of the monitor where she first appeared (keeps physical size constant)
        self.ref_css_w = float(PET_W)            # logical size we want at ref_dpi
        self.ref_css_h = float(PET_H)
        self._last_dpi = None
        self.walk_css = WALK_CSS
        self.foot = FOOT
        self.x = self.y = 0.0
        self.vx = self.vy = 0.0
        self.mode = "idle"                       # idle | walk | float | drag | fall | hold
        self.dir = 1
        self.timer = 2.0
        self.want = False                        # should she be on the screen?
        self.shown = False
        self.fs_hidden = False
        self.clicks = self.lands = 0
        self.events = []                         # voice events for the page ("done", "error" ...), handed over by _state
        self.voice = None                        # VoiceStore (clip folder + settings), set by main.py
        self._pending = None                     # command for the loop thread: ("emerge", origin) / ("home", None)
        self._hold_req = None
        self._grab_req = False
        self._hold_left = 0.0
        self._menu = None
        self._stop = False
        self._thread = None
        self._pts, self._pt_i, self._hover = [], 0, 0.0
        self._descend = False
        self._prev_mode = "idle"
        self._off = (0, 0)
        self._moved = 0.0
        self._start_cur = (0, 0)
        self._last_click = -9.0
        self._t_slow = 0.0
        self._t_fs = 0.0
        self._last_xy = None
        self._mask = None                        # newest silhouette from the page (applied on the loop thread)
        self._mask_seen = 0                      # how many silhouettes arrived
        self._rgn_init = False
        self._shown_at = 0.0
        self._rgn_off = False
        self.vis = "dwm"                         # see-through method in use (VIS_MODES)
        self.clip = True                         # cut the window to her shape (input shaping), see _state
        self._layered = False
        self._probe_todo = True
        self._window = None                      # pywebview window (to make WebView2 transparent)
        self._wv_done = False
        self._heal_t = 0.0                       # last time the see-through setup was re-applied
        self._heal_n = 0
        self._mon_sig = None                     # monitor layout: a change (resolution / game / sleep) resets DWM
        self.seat = 0.30                         # her bottom, as a fraction of the window height from its bottom edge, when she sits (page sends the real value)
        self.sit_hwnd = 0                        # window she sits on (0 = the taskbar edge)
        self.sit_off = 0.0                       # her centre, in px from the left edge of that window
        self.sit_left = 0.0                      # seconds until she gets up
        self._chk = 0.0
        self._cover = 0
        self._force_sit = False
        self.jump = None                         # the jump up to a window: {h, off, t, d, x0, y0, arc}
        self._wins, self._wins_t = [], -9.0
        self._no_land = (0, 0.0)                 # (window, until when): the window she just got up from, so she does not land on it again

    def attach(self, window):
        self._window = window

    # ------------------------------------------------------------ control (any thread)
    def start(self):
        if self.env is None or self._thread: return
        print("Teto pet: window %dx%d (scale %.2f) build %s" % (PET_W, PET_H, PET_SCALE, PET_BUILD))
        self._thread = threading.Thread(target=self._run, name="TetoPet", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        try:
            if self.hwnd: self.env.show(self.hwnd, False)
        except Exception: pass

    def emerge(self, origin=None):
        """Teto leaves the app window (origin = (x, y, w, h) of it) and drops onto the taskbar."""
        self._pending = ("emerge", origin)

    def go_home(self):
        """The app window is back: she goes in."""
        self._pending = ("home", None)

    # ------------------------------------------------------------ called by the page (PetApi)
    def _ready(self, info):
        try:
            self.css_w = float(info.get("w") or PET_W)
            self.foot = float(info.get("foot") or FOOT)
            st = float(info.get("seat") or 0)
            if self.foot < st < 0.9: self.seat = st
            sp = float(info.get("speed") or 0)
            if 40 < sp < 600: self.walk_css = sp
        except Exception: pass

    def push_event(self, kind):
        with self.lock:
            self.events.append(str(kind))
            del self.events[:-8]

    def _state(self):
        with self.lock:
            ev, self.events = self.events, []
        cx = cy = 0.0
        try:
            if self.env and self.w:
                px, py = self.env.cursor()
                cx = (px - (self.x + self.w / 2)) / (self.w / 2)
                cy = (py - (self.y + self.h * 0.3)) / (self.h / 2)
        except Exception: pass
        s = self.scale or 1.0
        moved = self.mode == "drag" and self._moved / max(s, 0.1) > 6
        j = self.jump if self.mode == "jump" else None
        sit_soon = bool(j and j["t"] > j["d"] * 0.72)          # she starts bending her legs just before she lands
        vb = 0.0
        try:                                     # how much of the window is really on the screen (CSS px from its top): the menu must stay inside
            if self.env and self.h:
                mon, _w = self.env.monitor(self.x + self.w / 2, self.y + self.h / 2)
                vb = max(0.0, min(self.h, mon[3] - self.y)) / s
        except Exception: vb = 0.0
        gp = getattr(self, "_gpos", (0, 0))
        return {"gc": getattr(self, "_gc", 0), "gx": (gp[0] - self.x) / s, "gy": (gp[1] - self.y) / s, "vb": vb, "mode": self.mode, "sit": sit_soon, "dir": self.dir, "vx": self.vx / s, "vy": self.vy / s,
                "ev": ev, "cx": cx, "cy": cy, "clicks": self.clicks, "lands": self.lands, "moved": moved,
                "bg": "transparent" if self.vis.startswith("dwm") else KEY_HEX,
                "on": bool(self.shown and not self.fs_hidden),
                "mseq": self.env.rgn_resets if self.env else 0,
                "clip": self.clip, "ms": 0.125 if self.vis.startswith("dwm") else 1.0,
                "thr": 2 if self.vis.startswith("dwm") else 60}

    def _set_mask(self, data):
        self._mask = data

    def _grab(self):
        self._grab_req = True            # handled by the loop thread (no races with the behaviour code)

    def _do_grab(self):
        if not self.shown or self.mode == "drag": return
        px, py = self.env.cursor()
        self._prev_mode = self.mode if self.mode != "hold" else "idle"
        self._off = (px - self.x, py - self.y)
        self._start_cur = (px, py)
        self._moved = 0.0
        self.vx = self.vy = 0.0
        self.mode = "drag"

    def _hold(self, on):
        self._hold_req = bool(on)
        self._menu_open = bool(on)

    def _menu_action(self, name):
        self._menu = name

    # ------------------------------------------------------------ the loop thread
    def _run(self):
        last = time.perf_counter()
        while not self._stop:
            now = time.perf_counter()
            dt = max(1e-3, min(0.05, now - last)); last = now
            try:
                self._tick(dt)
            except Exception as e:          # never let the pet thread die
                if not getattr(self, "_err", False):
                    self._err = True
                    print("pet error:", repr(e))
            busy = self.shown and not self.fs_hidden
            time.sleep(max(0.0, (1 / 60 if busy else 0.1) - (time.perf_counter() - now)))

    def _tick(self, dt):
        env = self.env
        if not self.hwnd:
            self.hwnd = env.find(PET_TITLE)
            if not self.hwnd: return
            env.prepare(self.hwnd, self._layered)
            if not self.shown: env.show(self.hwnd, False)
            try: env.no_backdrop(self.hwnd)
            except Exception: pass
            self._webview_transparent()
        if not self.shown and not self.fs_hidden and getattr(env, "raw_visible", None) and env.raw_visible(self.hwnd):
            env.show(self.hwnd, False)           # something (WebView2 start-up) showed the pet window: she must stay inside the app until the window is minimized / closed
        if not self._rgn_init:                   # invisible until the first silhouette arrives (no flash of a square)
            self._rgn_init = True
            env.set_region(self.hwnd, [])
        m, self._mask = self._mask, None
        if m:
            self._apply_mask(m)
        cmd, self._pending = self._pending, None
        if cmd:
            if cmd[0] == "emerge": self._emerge(cmd[1])
            elif cmd[0] == "home": self._home()
        menu, self._menu = self._menu, None
        if menu: self._do_menu(menu)
        if self._grab_req:
            self._grab_req = False
            self._do_grab()
        if self._hold_req is not None:
            on, self._hold_req = self._hold_req, None
            if on and self.mode in ("idle", "walk", "float"):
                self._prev_mode, self.mode, self._hold_left = self.mode, "hold", 12.0
            elif not on and self.mode == "hold":
                self.mode = "idle" if self._prev_mode in ("walk", "hold") else self._prev_mode
                if self.mode == "idle": self.timer = 1.0
        if not self.want or not self.shown: return
        if self._probe_todo and time.perf_counter() - self._shown_at > 0.5:
            self._probe_todo = False
            self._choose_vis()
        if self.clip and not self._mask_seen and not self._rgn_off and time.perf_counter() - self._shown_at > 4.0:
            self._rgn_off = True                 # the page never sent a silhouette: better a square than nothing
            print("pet: no silhouette received, showing the whole window")
            env.clear_region(self.hwnd)

        # once in a while: full-screen check, re-assert the see-through style, re-measure, DPI size lock
        self._t_slow += dt
        if self._t_slow >= 1.0:
            self._t_slow = 0.0
            env.prepare(self.hwnd, self._layered)
            self._heal(force=False)
            r = env.rect(self.hwnd)
            if r and r[2] - r[0] > 20:
                self.w, self.h = r[2] - r[0], r[3] - r[1]
                self.scale = self.w / max(self.css_w, 1.0)
            busy = env.fullscreen_busy()
            if busy and not self.fs_hidden: self.fs_hidden = True; env.show(self.hwnd, False)
            elif not busy and self.fs_hidden: self.fs_hidden = False; env.show(self.hwnd, True); self._heal(force=True)
            self._sync_size_for_dpi()          # keep physical size the same across monitors
        if self.fs_hidden: return

        # a click anywhere on the screen while the right-click menu is open: the page closes the menu (clicks outside her window never reach it)
        try:
            dn = env.any_button_down()
            if dn and not getattr(self, "_bd", False) and getattr(self, "_menu_open", False):
                self._gc = getattr(self, "_gc", 0) + 1
                self._gpos = env.cursor()
            self._bd = dn
        except Exception: pass

        mon, work, ground, minx, maxx, miny = self._geom()
        getattr(self, "_m_" + self.mode)(dt, mon, work, ground, minx, maxx, miny)
        xy = (round(self.x), round(self.y))
        if xy != self._last_xy or self._t_slow == 0.0:      # no Win32 call while she stands still (re-asserted once a second, to stay on top)
            self._last_xy = xy
            env.move(self.hwnd, xy[0], xy[1])

    def _apply_mask(self, m):
        """m = {"runs": [y, x0, x1, h, ...], "rects": [l, t, r, b, ...]} in CSS px -> window region in screen px."""
        try:
            k = self.scale or 1.0
            out = []
            r = m.get("runs") or []
            for i in range(0, len(r) - 3, 4):
                out.append((int(r[i + 1] * k), int(r[i] * k), int(math.ceil(r[i + 2] * k)), int(math.ceil((r[i] + r[i + 3]) * k))))
            e = m.get("rects") or []
            for i in range(0, len(e) - 3, 4):
                out.append((int(e[i] * k), int(e[i + 1] * k), int(math.ceil(e[i + 2] * k)), int(math.ceil(e[i + 3] * k))))
            if not out or not self.clip or self._probe_todo: return
            self._mask_seen += 1
            if not self._rgn_off: self.env.set_region(self.hwnd, out)
        except Exception as ex:
            if not getattr(self, "_merr", False):
                self._merr = True
                print("pet mask error:", repr(ex))

    # ------------------------------------------------------------ transparency
    def _log(self, *a):
        msg = "[pet %s] %s" % (PET_BUILD, " ".join(str(x) for x in a))
        print(msg)
        try:
            d = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "TetoDM")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "pet.log"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + msg + "\n")
        except Exception: pass

    def _heal(self, force=False):
        """Self-repair of the see-through window (v7+heal).
        Symptom: after many programs were opened / closed (full-screen apps, resolution or GPU resets, sleep, the
        WebView2 process being recycled) the window loses its per-pixel alpha and the chunky cut-out around her is
        filled with white. Windows does not tell us when that happens, so the setup is simply re-applied every 2 s
        (it is idempotent and cheap) and at once after the window is shown again or the monitors changed."""
        env, h = self.env, self.hwnd
        if not h or self._probe_todo: return
        now = time.perf_counter()
        try:
            mon, _w = env.monitor(self.x + self.w / 2, self.y + self.h / 2)
            sig = (mon, env.u.GetSystemMetrics(80))              # SM_CMONITORS
        except Exception:
            sig = None
        if sig != self._mon_sig:
            self._mon_sig = sig
            if self._heal_t:
                force = True                                      # layout changed after startup
                try: self._sync_size_for_dpi()                    # different monitor -> re-scale for constant physical size
                except Exception: pass
        if not force and now - self._heal_t < 2.0: return
        self._heal_t = now
        try:
            if self.vis.startswith("dwm"):
                env.glass(h, True, frame=(self.vis == "dwm+frame"))
                env.no_backdrop(h)
            elif self.vis == "key":
                env.set_key(h, KEY)
            self._webview_transparent(force=True)
            self._heal_n += 1
            if force and self._heal_n > 1: self._log("heal: see-through setup re-applied (%d)" % self._heal_n)
        except Exception as e:
            if not getattr(self, "_herr", False):
                self._herr = True
                self._log("heal failed:", repr(e))

    def _webview_transparent(self, force=False):
        """Tell the WebView2 control of the pet window to paint a transparent background (pywebview does not expose this).
        WebView2 forgets this setting when its controller is re-created, so _heal() calls it again with force=True."""
        if self._wv_done and not force: return
        first = not self._wv_done
        self._wv_done = True
        try:
            from System import Action
            from System.Drawing import Color
            form = getattr(self._window, "native", None)
            if form is None:
                self._log("webview: window.native not available (relying on WEBVIEW2_DEFAULT_BACKGROUND_COLOR)")
                return
            def work():
                n = 0
                stack = [form]
                while stack:
                    c = stack.pop()
                    try:
                        if hasattr(c, "DefaultBackgroundColor"):
                            c.DefaultBackgroundColor = Color.Transparent
                            n += 1
                        stack.extend(list(c.Controls))
                    except Exception: pass
                if first or n != getattr(self, "_wv_n", n): self._log("webview: transparent background set on %d control(s)" % n)
                self._wv_n = n
            form.BeginInvoke(Action(work))          # BeginInvoke: never blocks this thread (Invoke could deadlock with the GUI thread)
        except Exception as e:
            self._log("webview: could not set transparent background:", repr(e))

    def _apply_vis(self, mode):
        env, h = self.env, self.hwnd
        self.vis = mode
        self._layered = mode == "key"
        env.glass(h, mode.startswith("dwm"), frame=(mode == "dwm+frame"))
        env.prepare(h, self._layered)
        env.set_key(h, KEY if mode == "key" else None)
        self.clip = mode != "key"
        env.clear_region(h)

    def _choose_vis(self):
        """Self-test: try each see-through method and keep the first one where the desktop is visible through the
        window (a pixel in the corner of the window must look the same with the window shown and hidden)."""
        env = self.env
        try:
            self._measure()
            x, y = round(self.x), round(self.y)
            pts = [(8, 8), (self.w - 8, 8), (8, self.h // 2), (self.w - 8, self.h // 2)]
            env.show(self.hwnd, False); time.sleep(0.25)
            ref = [env.pixel(x + a, y + b) for a, b in pts]
            env.show(self.hwnd, True)
            chosen = None
            for mode in VIS_MODES:
                if mode == "region": break
                try: self._apply_vis(mode)
                except Exception as e:
                    self._log("mode", mode, "failed:", repr(e)); continue
                time.sleep(0.7)
                got = [env.pixel(x + a, y + b) for a, b in pts]
                ok = all(r and g and all(abs(i - j) <= 12 for i, j in zip(r, g)) for r, g in zip(ref, got))
                self._log("test", mode, "->", "TRANSPARENT" if ok else "visible rectangle", "ref=%s got=%s" % (ref[:2], got[:2]))
                if ok: chosen = mode; break
            self._apply_vis(chosen or "region")
            self._log("using mode:", self.vis)
        except Exception as e:
            self._log("self-test failed:", repr(e))
            try: self._apply_vis("region")
            except Exception: pass
        self._shown_at = time.perf_counter()
        if self.clip: env.set_region(self.hwnd, [])        # nothing visible until the first silhouette arrives
        else: env.clear_region(self.hwnd)

    # ------------------------------------------------------------ show / hide
    def _measure(self):
        r = self.env.rect(self.hwnd)
        if r and r[2] - r[0] > 20:
            self.w, self.h = r[2] - r[0], r[3] - r[1]
            self.scale = self.w / max(self.css_w, 1.0)
        else:
            self.w, self.h = int(self.css_w * self.scale), int(self.css_h * self.scale)

    def _sync_size_for_dpi(self):
        """Keep Teto the same physical size when she moves between monitors that have different
        resolutions or DPI scaling. We lock the logical (CSS) size against the DPI of the monitor
        where she first appeared: on a higher-DPI screen the CSS size is reduced so physical cm stay equal."""
        if not self.hwnd or not self.shown or self.fs_hidden:
            return
        env = self.env
        try:
            cx = self.x + self.w / 2
            cy = self.y + self.h / 2
            dpi = env.dpi_for_point(cx, cy)
        except Exception:
            return
        if self.ref_dpi is None:
            # First time we know where she is: this becomes the reference size
            self.ref_dpi = dpi
            self.ref_css_w = float(PET_W)
            self.ref_css_h = float(PET_H)
            self._last_dpi = dpi
            self._log("dpi lock: ref_dpi=%d (monitor of first appear)" % dpi)
            return
        if dpi == self._last_dpi:
            return
        # target CSS so that physical size = ref_css * (ref_dpi/96) stays constant:
        # new_css * (dpi/96) == ref_css * (ref_dpi/96)  =>  new_css = ref_css * ref_dpi / dpi
        tw = max(80, int(round(self.ref_css_w * self.ref_dpi / dpi)))
        th = max(60, int(round(self.ref_css_h * self.ref_dpi / dpi)))
        if abs(tw - self.css_w) < 2 and abs(th - getattr(self, "css_h", PET_H)) < 2:
            self._last_dpi = dpi
            return
        self._log("dpi lock: monitor DPI %d -> %d, CSS %dx%d -> %dx%d (physical size kept)" % (
            self._last_dpi or 0, dpi, int(self.css_w), int(getattr(self, "css_h", PET_H)), tw, th))
        self.css_w = float(tw)
        self.css_h = float(th)
        self._last_dpi = dpi
        # Resize via pywebview (preferred) or SetWindowPos with physical size
        resized = False
        try:
            if self._window is not None and hasattr(self._window, "resize"):
                self._window.resize(tw, th)
                resized = True
        except Exception as e:
            self._log("dpi lock: window.resize failed:", repr(e))
        if not resized:
            # Fallback: physical size that matches the original physical size
            phys_w = int(round(self.ref_css_w * (self.ref_dpi / 96.0)))
            phys_h = int(round(self.ref_css_h * (self.ref_dpi / 96.0)))
            try:
                env.move_size(self.hwnd, round(self.x), round(self.y), phys_w, phys_h)
            except Exception as e:
                self._log("dpi lock: move_size failed:", repr(e))
        # Re-measure after resize
        time.sleep(0.05)
        self._measure()
        # Keep her feet on the same relative place after the size change
        mon, work, ground, minx, maxx, miny = self._geom()
        self.x = min(max(self.x, minx), maxx)
        if self.mode in ("idle", "walk", "sit"):
            self.y = ground
        try:
            env.move(self.hwnd, round(self.x), round(self.y))
        except Exception:
            pass

    def _emerge(self, origin):
        self._measure()
        env = self.env
        if origin:
            ox, oy, ow, oh = origin
            cx, cy = ox + ow / 2, oy + oh * 0.6
        else:
            m, wk = env.monitor(0, 0)
            cx, cy = (m[0] + m[2]) / 2, wk[3] - self.h
        self.x, self.y = cx - self.w / 2, cy - self.h / 2
        mon, work, ground, minx, maxx, miny = self._geom()
        self.x = min(max(self.x, minx), maxx)
        s = self.scale
        self.vx = self.rng.choice((-1, 1)) * self.rng.uniform(120, 260) * s
        self.vy = -self.rng.uniform(780, 960) * s              # she jumps out of the window
        self.mode, self.want, self.timer = "fall", True, 2.0
        self.sit_hwnd, self.jump, self._force_sit = 0, None, False
        self.dir = 1 if self.vx > 0 else -1
        env.move(self.hwnd, round(self.x), round(self.y))
        env.prepare(self.hwnd, self._layered)
        if not (self.fs_hidden or env.fullscreen_busy()):
            env.show(self.hwnd, True)
            self._heal(force=True)
        else:
            self.fs_hidden = True
        self.shown = True
        self._shown_at = time.perf_counter()
        self._sync_size_for_dpi()               # lock physical size against this monitor's DPI

    def _home(self):
        self.want = False
        if self.shown and self.hwnd: self.env.show(self.hwnd, False)
        self.shown = False
        self.fs_hidden = False
        self.mode = "idle"
        self.sit_hwnd, self.jump, self._force_sit = 0, None, False

    def _do_menu(self, name):
        if name == "open":
            self._on_open()
        elif name == "quit":
            self._on_quit()
        elif name == "sitwin":
            if not self._go_sit_window():
                self._menu_action("sittask")
        elif name == "sittask":
            self._force_sit = True
            self.mode, self._pts, self._descend = "float", [], True
        elif name == "fly":
            self._begin_float(); self._descend = False
        elif name == "land":
            if self.mode in ("float", "hold", "idle", "walk"):
                self.mode, self._pts, self._descend = "float", [], True

    # ------------------------------------------------------------ geometry
    def _geom(self):
        mon, work = self.env.monitor(self.x + self.w / 2, self.y + self.h / 2)
        ground = work[3] + self.h * self.foot - self.h          # window top when her feet touch the taskbar edge
        minx, maxx = mon[0] - self.w * 0.33, mon[2] - self.w * 0.67     # her body (window centre) can reach the screen edges
        miny = mon[1] - self.h * 0.1
        return mon, work, ground, minx, maxx, miny

    # ------------------------------------------------------------ behaviours (one method per mode)
    def _m_idle(self, dt, mon, work, ground, minx, maxx, miny):
        self.vx += (0 - self.vx) * (1 - math.exp(-9 * dt))
        self.x = min(max(self.x + self.vx * dt, minx), maxx)
        self.y, self.vy = self.y + (ground - self.y) * (1 - math.exp(-18 * dt)), 0.0
        self.timer -= dt
        if self.timer <= 0: self._next_action(minx, maxx)

    def _m_hold(self, dt, *a):
        self.vx = self.vy = 0.0
        self._hold_left -= dt
        if self._hold_left <= 0:
            self.mode = "idle" if self._prev_mode in ("walk", "hold") else self._prev_mode
            self.timer = 1.0

    def _next_action(self, minx, maxx):
        r = self.rng.random()
        room = (maxx - self.x) / max(1.0, maxx - minx)
        if r < 0.28:                                   # float in the air
            self._begin_float()
        elif r < 0.58 and self._go_sit_window():       # jump up and sit on the edge of a program window
            return
        elif r < 0.74:                                 # sit on the taskbar edge
            self._start_sit(0, 0.0)
        elif r < 0.92:                                 # a short walk
            self.mode = "walk"
            self.dir = 1 if self.rng.random() < room else -1
            self.timer = self.rng.uniform(2, 5)
        else:
            self.timer = self.rng.uniform(1, 2.5)

    # ------------------------------------------------------------ sitting (taskbar edge / window edges)
    def _top_limit(self, mon):
        """Highest window edge she can sit on (her head must stay on the screen; a little of the hair may go over the edge)."""
        return mon[1] + self.h * (1 - self.seat) * 0.85

    def _seat_y(self, edge):
        """Window top (screen px) that puts her bottom on the horizontal line y = edge."""
        return edge + self.seat * self.h - self.h

    @staticmethod
    def _edge_ok(wins, hwnd, x, edge):
        """Is the top edge of window `hwnd` at screen x really visible there (no window in front of it)?"""
        for h, (l, t, r, b) in wins:
            if h == hwnd: return l <= x < r
            if l <= x < r and t <= edge + 3 < b: return False
        return False

    def _pick_window(self):
        """A random visible window top edge she can reach: (hwnd, centre offset from its left edge) or None."""
        wins = self.env.windows()
        self._wins, self._wins_t = wins, time.perf_counter()
        mon, work, ground, minx, maxx, miny = self._geom()
        cand = []
        zoomed = getattr(self.env, "zoomed", ())
        for h, (l, t, r, b) in wins:
            if h in zoomed: continue                                               # maximized windows only cover others, never a seat
            if t < self._top_limit(mon) or t > work[3] - self.h * 0.3: continue    # too high (she would leave the screen) / too low
            if not (mon[0] <= (l + r) / 2 < mon[2]) or r - l < self.w * 0.5: continue
            m = min(self.w * 0.22, (r - l) * 0.25)
            lo, hi = max(l, mon[0]) + m, min(r, mon[2]) - m
            if hi <= lo: continue
            for _ in range(4):
                x = self.rng.uniform(lo, hi)
                if self._edge_ok(wins, h, x, t):
                    cand.append((h, x - l)); break
        return self.rng.choice(cand) if cand else None

    def _go_sit_window(self):
        """Start the jump to a window edge. False if there is no window to sit on."""
        if self.mode in ("drag", "jump"): return False
        tgt = self._pick_window()
        if not tgt: return False
        h, off = tgt
        r = self.env.frame_rect(h)
        if not r: return False
        tx, ty = r[0] + off - self.w / 2, self._seat_y(r[1])
        d = math.hypot(tx - self.x, ty - self.y)
        dur = min(1.6, max(0.55, 0.45 + d / (1500 * self.scale)))
        self.jump = {"h": h, "off": off, "t": 0.0, "d": dur, "x0": self.x, "y0": self.y,
                     "arc": self.h * 0.30 + abs(ty - self.y) * 0.15}
        self.mode, self.vx, self.vy = "jump", 0.0, 0.0
        self.dir = 1 if tx >= self.x else -1
        return True

    def _start_sit(self, hwnd, off):
        self.mode, self.sit_hwnd, self.sit_off = "sit", hwnd, off
        self.sit_left = self.rng.uniform(10, 28)
        self.vx = self.vy = 0.0
        self._chk, self._cover, self.jump = 0.0, 0, None

    def _settle(self, lo=1.5, hi=3.0):
        """Her feet touched the taskbar line: stand for a moment, or sit down on the edge."""
        if self._force_sit or self.rng.random() < 0.4:
            self._force_sit = False
            self._start_sit(0, 0.0)
        else:
            self.mode, self.timer = "idle", self.rng.uniform(lo, hi)

    def _leave_seat(self, hop=True):
        had_window = bool(self.sit_hwnd)
        self._no_land = (self.sit_hwnd, time.perf_counter() + 2.5)
        self.sit_hwnd = 0
        if had_window:                                  # hop off a window and fall down
            s = self.scale
            self.mode = "fall"
            self.vx = self.rng.choice((-1, 1)) * self.rng.uniform(60, 160) * s if hop else 0.0
            self.vy = -self.rng.uniform(150, 320) * s if hop else 0.0
            self.dir = 1 if self.vx >= 0 else -1
        else:                                           # stand up on the taskbar
            self.mode, self.timer = "idle", self.rng.uniform(1.0, 2.5)

    def _m_sit(self, dt, mon, work, ground, minx, maxx, miny):
        env = self.env
        self.vx = self.vy = 0.0
        h = self.sit_hwnd
        if h:
            r = env.frame_rect(h) if env.visible(h) else None
            if not r:                                   # the window was closed / minimized / maximized
                return self._leave_seat(hop=False)
            self._chk += dt
            if self._chk >= 0.4:                        # another window came in front of this edge?
                self._chk = 0.0
                if self._edge_ok(env.windows(), h, r[0] + self.sit_off, r[1]): self._cover = 0
                else: self._cover += 1
                if self._cover >= 2: return self._leave_seat(hop=False)
            if r[1] < self._top_limit(mon) - 12 or r[1] > work[3]:     # the window was dragged out of reach
                return self._leave_seat(hop=False)
            self.sit_off = min(max(self.sit_off, 10.0), max(10.0, (r[2] - r[0]) - 10.0))    # window got narrower: stay on it
            tx, ty = r[0] + self.sit_off - self.w / 2, self._seat_y(r[1])
            k = 1 - math.exp(-35 * dt)                  # follows the window when you drag it
            self.x += (tx - self.x) * k
            self.y += (ty - self.y) * k
        else:
            self.y += (self._seat_y(work[3]) - self.y) * (1 - math.exp(-14 * dt))
        self.sit_left -= dt
        if self.sit_left <= 0: self._leave_seat()

    def _m_jump(self, dt, mon, work, ground, minx, maxx, miny):
        j, env = self.jump, self.env
        r = env.frame_rect(j["h"]) if (j and env.visible(j["h"])) else None
        if not r:
            self.jump, self.mode, self.vx, self.vy = None, "fall", 0.0, 0.0
            return
        j["t"] += dt
        u = min(1.0, j["t"] / j["d"])
        tx, ty = r[0] + j["off"] - self.w / 2, self._seat_y(r[1])
        nx = j["x0"] + (tx - j["x0"]) * u
        ny = j["y0"] + (ty - j["y0"]) * u - 4 * j["arc"] * u * (1 - u)
        self.vx, self.vy = (nx - self.x) / dt, (ny - self.y) / dt
        self.x, self.y = nx, ny
        if u >= 1.0:
            self._start_sit(j["h"], j["off"])

    def _m_walk(self, dt, mon, work, ground, minx, maxx, miny):
        sp = self.walk_css * self.scale
        self.vx += (self.dir * sp - self.vx) * (1 - math.exp(-7 * dt))
        self.x += self.vx * dt
        self.y, self.vy = self.y + (ground - self.y) * (1 - math.exp(-18 * dt)), 0.0
        if self.x <= minx: self.x, self.dir = minx, 1
        elif self.x >= maxx: self.x, self.dir = maxx, -1
        self.timer -= dt
        if self.timer <= 0:
            self.mode, self.timer = "idle", self.rng.uniform(2, 5)

    def _begin_float(self):
        """Take off and fly to 1-3 random points in the air, then come back down."""
        self._descend = False
        self.mode, self._pt_i, self._hover = "float", 0, 0.0
        self._pts = None                   # filled on the first tick (needs the geometry)

    def _m_float(self, dt, mon, work, ground, minx, maxx, miny):
        if self._pts is None:
            top = mon[1] + (mon[3] - mon[1]) * 0.10
            hi = max(top + 1, ground - self.h * 0.7)
            self._pts = [(self.rng.uniform(minx, maxx), self.rng.uniform(top, hi))
                         for _ in range(self.rng.randint(2, 4))]
        s = self.scale
        if self._descend or self._pt_i >= len(self._pts):
            tx, ty = self.x, ground
            self._descend = True
        else:
            tx, ty = self._pts[self._pt_i]
        k = 1.8
        nx = self.x + (tx - self.x) * (1 - math.exp(-k * dt))
        ny = self.y + (ty - self.y) * (1 - math.exp(-k * dt))
        vx, vy = (nx - self.x) / dt, (ny - self.y) / dt
        vmax = 340 * s
        sp = math.hypot(vx, vy)
        if sp > vmax: vx, vy = vx * vmax / sp, vy * vmax / sp
        self.vx += (vx - self.vx) * (1 - math.exp(-10 * dt))
        self.vy += (vy - self.vy) * (1 - math.exp(-10 * dt))
        self.x = min(max(self.x + self.vx * dt, minx), maxx)
        self.y = min(self.y + self.vy * dt, ground)
        if math.hypot(tx - self.x, ty - self.y) < 8 * s:
            if self._descend:
                self.vx = self.vy = 0.0
                self.y = ground
                self._settle(0.3, 1.2)
            else:
                self._hover += dt
                if self._hover > self.rng.uniform(1.4, 3.2): self._pt_i += 1; self._hover = 0.0

    def _m_drag(self, dt, mon, work, ground, minx, maxx, miny):
        env = self.env
        if not env.primary_down():                      # let go
            moved = self._moved / max(self.scale, 0.1)
            if moved < 6:                                # just a click
                self.clicks += 1
                now = time.perf_counter()
                if now - self._last_click < 0.45:
                    self._last_click = -9.0
                    self._on_open()
                else:
                    self._last_click = now
                self.mode = self._prev_mode if self._prev_mode != "walk" else "idle"
                self.timer = 1.5
                self.vx = self.vy = 0.0
                if self.mode == "float": self._begin_float()
            else:                                        # thrown
                lim = 1600 * self.scale
                self.vx = max(-lim, min(lim, self.vx * 0.9))
                self.vy = max(-lim, min(lim, self.vy * 0.9))
                self.mode = "fall"
            return
        px, py = env.cursor()
        nx, ny = px - self._off[0], py - self._off[1]
        self._moved = max(self._moved, math.hypot(px - self._start_cur[0], py - self._start_cur[1]))
        a = 1 - math.exp(-18 * dt)
        self.vx += ((nx - self.x) / dt - self.vx) * a
        self.vy += ((ny - self.y) / dt - self.vy) * a
        self.x, self.y = nx, ny

    def _m_fall(self, dt, mon, work, ground, minx, maxx, miny):
        s = self.scale
        self.vy += 2400 * s * dt
        self.vx -= self.vx * 0.8 * dt
        self.x += self.vx * dt
        self.y += self.vy * dt
        if self.x < minx: self.x, self.vx = minx, abs(self.vx) * 0.5
        elif self.x > maxx: self.x, self.vx = maxx, -abs(self.vx) * 0.5
        if self.y < miny: self.y, self.vy = miny, abs(self.vy) * 0.3
        if self.vy > 0:                                  # coming down onto the top edge of a window?
            now = time.perf_counter()
            if now - self._wins_t > 0.2: self._wins, self._wins_t = self.env.windows(), now
            cx = self.x + self.w / 2
            b1 = self.y + self.h * (1 - self.seat)       # her bottom now / one frame ago
            b0 = b1 - self.vy * dt
            for hw, (l, t, r, b) in self._wins:
                if hw == self._no_land[0] and now < self._no_land[1]: continue
                if hw in getattr(self.env, "zoomed", ()): continue
                if l + 16 <= cx < r - 16 and b0 <= t + 3 and b1 >= t and t < work[3] - self.h * 0.2 and self._edge_ok(self._wins, hw, cx, t):
                    self.lands += 1
                    self._start_sit(hw, cx - l)
                    return
        if self.y >= ground:
            self.y = ground
            if self.vy > 700 * s:
                self.vy = -self.vy * 0.25                # little bounce
            else:                                        # landed
                self.vy, self.vx = 0.0, self.vx * 0.3
                self.lands += 1
                self._settle()


class PetApi:
    """What the pet page can call (pywebview.api.<name>). Everything private so pywebview exposes only these."""

    def __init__(self, pet):
        self._p = pet

    def pet_ready(self, info): self._p._ready(info or {})
    def pet_state(self): return self._p._state()
    def pet_grab(self, x=0, y=0): self._p._grab()
    def pet_hold(self, on): self._p._hold(on)
    def pet_menu(self, name): self._p._menu_action(str(name))
    def pet_mask(self, data): self._p._set_mask(data)
    def voice_base(self):
        v = self._p.voice
        return v.base() if v else ""
    def voice_get(self):
        v = self._p.voice
        return v.get() if v else {}
    def voice_set(self, d):
        v = self._p.voice
        if v: v.set(d)
    def voice_native(self, clip, reason="", vol=85):
        v = self._p.voice
        return v.native(clip, reason, vol) if v else 0
    def voice_native_stop(self):
        v = self._p.voice
        if v: v.stop_native()


# ======================================================================== the page + the window
def build_pet_page(index_html, ctl_js, out_path, voice_js=None):
    """pet.html = index.html without the launcher UI / splash + see-through background + pet_ctl.js."""
    stamp = "v8:%d:%d:%d:%d" % (os.path.getsize(index_html), os.stat(index_html).st_mtime_ns,
                                 os.path.getsize(ctl_js), os.stat(ctl_js).st_mtime_ns)
    if voice_js and os.path.exists(voice_js):
        stamp += ":%d:%d" % (os.path.getsize(voice_js), os.stat(voice_js).st_mtime_ns)
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            if stamp in f.read(600): return str(out_path)
    except OSError:
        pass
    html = open(index_html, encoding="utf-8").read()
    html = html.replace("<title>T Download Manager</title>", "<title>%s</title>" % PET_TITLE, 1)

    def keep(m):                       # keep only the model data and the character script
        attrs, body = m.group(1), m.group(2)
        return m.group(0) if ('id="glbdata"' in attrs or "getContext('webgl2'" in body) else ""
    html = re.sub(r"<script\b([^>]*)>(.*?)</script>", keep, html, flags=re.S)
    html = re.sub(r'<canvas id="splash"[^>]*></canvas>', "", html)
    html = html.replace('<div id="ui"><div id="app"></div></div>', "")
    head = ('<!-- %s -->\n<script>window.__PET=true;window.__tetoPaused=true;window.__petCtl={walk:0,yaw:0,fly:0,dx:0,sit:0,clasp:0,wave:false};</script>\n'
            '<style>html,body{margin:0;height:100%%;overflow:hidden;background:var(--petbg,transparent)!important;background-image:none!important;'
            'cursor:grab;user-select:none;-webkit-user-select:none;touch-action:none}'
            'body:active{cursor:grabbing}'
            '#c{position:fixed;inset:0;width:100%%;height:100%%;display:block;background:transparent}'
            '#msg,#ui,#splash{display:none!important}</style>\n') % stamp
    html = html.replace("<head>", "<head>\n" + head, 1)
    ctl = open(ctl_js, encoding="utf-8").read()
    voice = open(voice_js, encoding="utf-8").read() if voice_js and os.path.exists(voice_js) else ""
    html = html.replace("</body>", "<script>\n" + voice + "\n</script>\n<script>\n" + ctl + "\n</script>\n</body>", 1)
    os.makedirs(os.path.dirname(str(out_path)), exist_ok=True)
    tmp = str(out_path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: f.write(html)
    os.replace(tmp, out_path)
    return str(out_path)


def create_window(webview, page, api):
    """The hidden, frameless, always-on-top pet window. Older pywebview versions may not know every argument."""
    kw = dict(js_api=api, width=PET_W, height=PET_H, frameless=True, easy_drag=False, on_top=True, hidden=True,
              focus=False, text_select=False, min_size=(100, 100), background_color="#000000", transparent=True,
              x=-32000, y=-32000)               # created far off-screen: never visible while it starts; _emerge moves it
    while True:
        try:
            return webview.create_window(PET_TITLE, page, **kw)
        except TypeError as e:
            m = re.search(r"'(\w+)'", str(e))
            if m and m.group(1) in kw and m.group(1) not in ("js_api", "frameless"):
                kw.pop(m.group(1)); continue
            raise
