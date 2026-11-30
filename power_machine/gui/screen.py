"""Window placement that survives monitor changes.

A geometry saved on a second monitor ("1200x760+2100+80") puts the window
off-screen when that monitor is gone. ``safe_geometry`` keeps the saved size
and position only if the title bar area is visible on a current monitor;
otherwise it centres the window on the primary screen.
"""
import re
import sys

_GEOMETRY = re.compile(r'^(\d+)x(\d+)(?:([+-]-?\d+)([+-]-?\d+))?$')
MIN_VISIBLE_W, MIN_VISIBLE_H = 160, 40


def parse_geometry(spec):
    match = _GEOMETRY.match(str(spec or '').strip())
    if not match:
        return None
    width, height = int(match.group(1)), int(match.group(2))
    if match.group(3) is None:
        return width, height, None, None
    return width, height, _offset(match.group(3)), _offset(match.group(4))


def _offset(text):
    # Tk writes negative offsets as "+-1500". A bare "-N" (X11: from the right edge) is treated as off-screen.
    if text.startswith('+'):
        return int(text[1:])
    return -10**6


def monitor_rects(widget=None):
    """Work-area rectangles (left, top, right, bottom) of the current monitors."""
    if sys.platform == 'win32':
        try:
            import ctypes
            from ctypes import wintypes
            rects = []

            class MONITORINFO(ctypes.Structure):
                _fields_ = [('cbSize', wintypes.DWORD), ('rcMonitor', wintypes.RECT),
                            ('rcWork', wintypes.RECT), ('dwFlags', wintypes.DWORD)]

            user32 = ctypes.windll.user32
            proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                      ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
            enumerate_monitors = user32.EnumDisplayMonitors
            enumerate_monitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                           proc, wintypes.LPARAM]
            enumerate_monitors.restype = wintypes.BOOL
            get_monitor_info = user32.GetMonitorInfoW
            get_monitor_info.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
            get_monitor_info.restype = wintypes.BOOL

            def callback(handle, _dc, _rect, _data):
                info = MONITORINFO()
                info.cbSize = ctypes.sizeof(MONITORINFO)
                if get_monitor_info(handle, ctypes.byref(info)):
                    r = info.rcWork
                    rects.append((r.left, r.top, r.right, r.bottom))
                return 1

            # Use the thread's DPI awareness context, as Tk does for geometry.
            if enumerate_monitors(None, None, proc(callback), 0) and rects:
                return rects
        except Exception:
            pass
    if widget is not None:
        try:
            return [(0, 0, int(widget.winfo_screenwidth()), int(widget.winfo_screenheight()))]
        except Exception:
            pass
    return [(0, 0, 1920, 1080)]


def is_visible(x, y, width, monitors):
    """True when a usable part of the title bar lies on some monitor."""
    left, right, top = x, x + width, y
    for m_left, m_top, m_right, m_bottom in monitors:
        overlap_w = min(right, m_right) - max(left, m_left)
        if overlap_w >= MIN_VISIBLE_W and m_top <= top <= m_bottom - MIN_VISIBLE_H:
            return True
    return False


def safe_geometry(spec, default='1200x760', widget=None, monitors=None):
    """Return a geometry string that is guaranteed to be on a current monitor."""
    monitors = monitors or monitor_rects(widget)
    parsed = parse_geometry(spec) or parse_geometry(default) or (1200, 760, None, None)
    width, height, x, y = parsed
    primary = monitors[0]
    for rect in monitors:
        if rect[0] <= 0 < rect[2] and rect[1] <= 0 < rect[3]:
            primary = rect
            break
    p_left, p_top, p_right, p_bottom = primary
    if x is not None:
        for left, top, right, bottom in monitors:
            fitted_width = min(max(400, width), right - left)
            if is_visible(x, y, fitted_width, [(left, top, right, bottom)]):
                fitted_height = min(max(300, height), bottom - top)
                return f'{fitted_width}x{fitted_height}+{x}+{y}'
    width = min(max(400, width), p_right - p_left)
    height = min(max(300, height), p_bottom - p_top)
    cx = p_left + max(0, (p_right - p_left - width) // 2)
    cy = p_top + max(0, (p_bottom - p_top - height) // 2)
    return f'{width}x{height}+{cx}+{cy}'
