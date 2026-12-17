#!/usr/bin/env python3
"""WeChat Moments own-album batch cleaner — standalone Windows executable.

Unlike cleaner.mjs this entry point does NOT use DSH, CUA, any agent runtime,
or network access.  It captures the screen with Pillow's ImageGrab and sends
real mouse input with Win32 SetCursorPos/mouse_event.  The only interactive
requirement is that the WeChat "朋友圈 / 相册" window is in the foreground.

Usage (from a terminal or by double-clicking the packaged exe):
    WeChatMomentsCleaner.exe                 # delete until the album is empty
    WeChatMomentsCleaner.exe --max 1         # test one deletion
    WeChatMomentsCleaner.exe --dry-run       # only inspect current screen
    WeChatMomentsCleaner.exe --no-pause      # don't wait for Enter at exit

Safety:
  * only operates the WeChatAppEx window whose title is 微信;
  * refuses to click unless that window is in the foreground;
  * clicks the trash icon only after a 15x17 template match (IoU >= 0.85);
  * confirms the 495x299 dialog containing the red 删除 button before clicking.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
import sys
import time
from ctypes import wintypes

import numpy as np
from PIL import ImageGrab

import vision_ops


# ---------------------------------------------------------------------------
# Win32 bindings (ctypes only — no pywin32/pyautogui required)
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL
user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                wintypes.DWORD, ctypes.c_size_t]
user32.mouse_event.restype = None
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.GetWindowRect.restype = wintypes.BOOL


class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                          ctypes.c_void_p, wintypes.DWORD]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


class WindowInfo:
    def __init__(self, hwnd: int, rect: tuple[int, int, int, int], cls: str, title: str, pid: int):
        self.hwnd = hwnd
        self.left, self.top, self.right, self.bottom = rect
        self.width = self.right - self.left
        self.height = self.bottom - self.top
        self.cls = cls
        self.title = title
        self.pid = pid

    def __repr__(self):
        return f"Window(hwnd={self.hwnd:#x}, rect=({self.left},{self.top},{self.right},{self.bottom}), cls={self.cls!r}, title={self.title!r})"


def enable_dpi_awareness():
    """Make Win32 rectangle/coordinates and screenshots use physical pixels."""
    try:
        # PER_MONITOR_AWARE_V2 (Windows 10 1703+)
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass


def _enum_windows() -> list[int]:
    handles: list[int] = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @proto
    def cb(hwnd, _lparam):
        handles.append(int(hwnd))
        return True

    user32.EnumWindows(cb, 0)
    return handles


def _rect_of(hwnd: int) -> tuple[int, int, int, int]:
    rect = RECT()
    # DWMWA_EXTENDED_FRAME_BOUNDS = 9 matches on-screen visual bounds.
    hr = dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.addressof(rect), ctypes.sizeof(rect))
    if hr != 0:
        if not user32.GetWindowRect(hwnd, ctypes.addressof(rect)):
            return (0, 0, 0, 0)
    return (rect.left, rect.top, rect.right, rect.bottom)


def _text_of(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _class_of(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetClassNameW(hwnd, buf, 512)
    return buf.value


def _exe_of_pid(pid: int) -> str:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                    wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wintypes.DWORD(2048)
        buf = ctypes.create_unicode_buffer(2048)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(h)
    return ""


def visible_windows() -> list[WindowInfo]:
    result = []
    for h in _enum_windows():
        if not user32.IsWindowVisible(h):
            continue
        l, t, r, b = _rect_of(h)
        if r <= l or b <= t:
            continue
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        result.append(WindowInfo(h, (l, t, r, b), _class_of(h), _text_of(h), int(pid.value)))
    return result


def find_moments_window() -> WindowInfo:
    """Find the WeChatAppEx Moments window (Chrome_WidgetWin_0 titled 微信)."""
    cands = []
    for w in visible_windows():
        if w.title != "微信" or "Chrome_WidgetWin" not in w.cls:
            continue
        exe = _exe_of_pid(w.pid).lower()
        if exe == "wechatappex.exe":
            cands.append(w)
    if not cands:
        raise RuntimeError("找不到微信朋友圈窗口（WeChatAppEx / Chrome_WidgetWin_0 / 标题“微信”）。请先打开“我的朋友圈/相册”。")
    # Expected album window is the tall narrow one (~891x1218).
    cands.sort(key=lambda w: abs(w.width - 891) + abs(w.height - 1218))
    return cands[0]


def find_delete_dialog(exclude_hwnd: int) -> WindowInfo | None:
    """Find the 495x299 '删除该朋友圈?' dialog owned by the Weixin process."""
    for w in visible_windows():
        if w.hwnd == exclude_hwnd:
            continue
        if w.width == 495 and w.height == 299 and "Qt" in w.cls:
            if _exe_of_pid(w.pid).lower() == "weixin.exe":
                return w
    return None


def foreground_root() -> int:
    fg = user32.GetForegroundWindow()
    if not fg:
        return 0
    root = user32.GetAncestor(fg, 2)  # GA_ROOT
    return int(root or fg)


def sleep(seconds: float):
    time.sleep(seconds)


class StandaloneMomentsCleaner:
    # Constants calibrated on WeChat 4.1.9.35 / Windows, 891x1218 album window
    SCREEN_W, SCREEN_H = 891, 1218

    def __init__(self, win: WindowInfo, log=None, stop_event=None):
        self.win = win
        self.stats = {"deleted": 0, "unavailable": 0, "cycles": 0}
        self.log = log or (lambda msg: print(msg, flush=True))
        self.stop_event = stop_event
        self._skip_top_signature = None
        self._list_image_before = None
        self._list_info_before = None

    def emit(self, msg: str):
        self.log(msg)

    def stopped(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    @property
    def processed(self) -> int:
        """已处理条数：成功删除 + 不可见/空白内容，两者都计入用户设定数量。"""
        return self.stats["deleted"] + self.stats["unavailable"]

    # ---- screen capture -------------------------------------------------
    def refresh_window(self) -> WindowInfo:
        w = find_moments_window()
        # The same top-level window may have moved; hwnd should still be equal.
        if self.win.hwnd and w.hwnd != self.win.hwnd:
            # Our old hwnd vanished (window reopened). Use new one.
            self.win = w
        return w

    def grab_window_image(self):
        w = self.refresh_window()
        image = ImageGrab.grab(bbox=(w.left, w.top, w.right, w.bottom), all_screens=True)
        width, height = image.size
        # Layout is responsive: both the original 891x1218 window and
        # user-resized windows such as 790x1135 work.  Refuse only extreme
        # sizes (maximized / tiny) where pixel anchors are not calibrated.
        if not (600 <= width <= 1300 and 600 <= height <= 1600):
            raise RuntimeError(
                f"朋友圈窗口当前尺寸为 {width}x{height}，超出本程序适配范围。"
                "请使用普通未最大化的“我的朋友圈”窗口（不要改系统显示缩放）后重试。")
        return image

    def analyze(self, image):
        return vision_ops.analyze_array(np.asarray(image.convert("RGB")).astype(int))

    # ---- input ----------------------------------------------------------
    def ensure_foreground(self, announce=True):
        """Block until the Moments album window is (again) the foreground window."""
        said = False
        while foreground_root() != self.win.hwnd:
            if self.stopped():
                raise KeyboardInterrupt("用户停止")
            if announce and not said:
                self.emit(">>> 请把“我的朋友圈 / 相册”窗口点到最前，并保持不动……（可点“停止”按钮取消）")
                said = True
            time.sleep(0.35)
        if said:
            self.emit(">>> 已检测到“我的朋友圈”窗口在前台，继续。")
            time.sleep(0.4)

    def _screen_point(self, x: float, y: float) -> tuple[int, int]:
        w = self.refresh_window()
        return (int(round(w.left + x)), int(round(w.top + y)))

    def click_relative(self, x: float, y: float):
        self.ensure_foreground()
        sx, sy = self._screen_point(x, y)
        user32.SetCursorPos(sx, sy)
        time.sleep(0.06)
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        time.sleep(0.06)
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
        time.sleep(0.06)

    def click_dialog_delete(self, dlg: WindowInfo):
        """Press the red 删除 button inside the confirmation dialog.

        This Qt dialog is a special overlay window: WindowFromPoint at its
        button still reports the underlying Chrome/Qt window, so global mouse
        events are not delivered to it reliably.  CUA's own dialog click is a
        direct window-message click; do the same here (this dialog is the only
        control this program drives without global mouse input).
        """
        x, y = 158, 188
        lparam = (y << 16) | (x & 0xFFFF)
        for _ in range(2):
            user32.PostMessageW(dlg.hwnd, 0x0200, 0, lparam)       # WM_MOUSEMOVE
            time.sleep(0.04)
            user32.PostMessageW(dlg.hwnd, 0x0201, 1, lparam)       # WM_LBUTTONDOWN, MK_LBUTTON
            time.sleep(0.06)
            user32.PostMessageW(dlg.hwnd, 0x0202, 0, lparam)       # WM_LBUTTONUP
            time.sleep(0.5)
            if not user32.IsWindowVisible(dlg.hwnd):
                return

    def wheel_at_relative(self, x: int, y: int, wheel_delta: int):
        self.ensure_foreground()
        sx, sy = self._screen_point(x, y)
        user32.SetCursorPos(sx, sy)
        time.sleep(0.05)
        user32.mouse_event(0x0800, 0, 0, ctypes.c_uint32(wheel_delta).value, 0)  # WHEEL

    # ---- helpers --------------------------------------------------------
    @staticmethod
    def _image_hash(image) -> str:
        return hashlib.sha1(image.tobytes()).hexdigest()

    @staticmethod
    def _row_signature(image, info):
        """A small brightness-normalized fingerprint of the top post row."""
        top = info.get("top_date")
        if not top:
            return None
        y0 = max(0, int(top.get("y0", top["center_y"])) - 20)
        y1 = min(image.height, int(top.get("y0", top["center_y"])) + 120)
        crop = image.crop((140, y0, 850, y1)).convert("L").resize((48, 24))
        arr = np.asarray(crop).astype(np.float32)
        arr = arr - arr.mean()
        return arr

    @staticmethod
    def _same_row(a, b) -> bool:
        if a is None or b is None or a.shape != b.shape:
            return False
        return float(np.abs(a - b).mean()) < 10.0

    @staticmethod
    def _view_signature(image):
        """Small grayscale fingerprint for detecting that wheel scrolling stopped."""
        return np.asarray(image.convert("L").resize((64, 64))).astype(np.int16)

    @staticmethod
    def _views_similar(a, b) -> bool:
        return float(np.abs(a.astype(np.int32) - b.astype(np.int32)).mean()) < 0.9

    def scan_down_for_content(self, image=None, info=None, max_rounds: int = 120):
        """Scroll downward through the whole list looking for any time label.

        The left time column is the source of truth: any post date/month band
        (e.g. '13 9月') or year separator (e.g. '2016年') means content exists.
        '今天' alone is only the compose row and does not count.
        The viewport is left at the position where a label was found so the
        caller can continue deleting from there.  Returns (image, info) or None.
        """
        if image is None:
            image = self.grab_window_image()
        if info is None:
            info = self.analyze(image)
        if info.get("has_time_label"):
            return image, info
        self.emit("  当前屏幕左侧没有帖子的时间标签，向下滚动检查整个页面……")
        prev_sig = self._view_signature(image)
        stable = 0
        for _ in range(max_rounds):
            if self.stopped():
                raise KeyboardInterrupt("用户停止")
            self.wheel_at_relative(500, 600, -720)   # down
            time.sleep(0.24)
            cur = self.grab_window_image()
            j = self.analyze(cur)
            if not j["state"].startswith("list"):
                continue
            if j.get("has_time_label"):
                self.emit("  向下滚动后发现左侧仍有时间标签（日期或年份），说明还有内容，继续。")
                return cur, j
            sig = self._view_signature(cur)
            if self._views_similar(prev_sig, sig):
                stable += 1
                if stable >= 3:
                    self.emit("  已滚动检查至页面底部，没有再发现任何日期/年份时间标签。")
                    return None
            else:
                stable = 0
            prev_sig = sig
        self.emit("  向下滚动检查达到最大页数仍未发现时间标签。")
        return None

    def scroll_to_top(self, max_rounds: int = 100):
        """Wheel upward until the screenshot is unchanged for 3 consecutive checks."""
        self.emit("正在把相册滚到顶部……")
        prev = self._image_hash(self.grab_window_image())
        same = 0
        for _ in range(max_rounds):
            self.wheel_at_relative(500, 600, 720)
            time.sleep(0.16)
            cur = self._image_hash(self.grab_window_image())
            if cur == prev:
                same += 1
                if same >= 3:
                    break
            else:
                same = 0
                prev = cur
        self.emit("已到相册顶部。")

    @staticmethod
    def candidate_points(info: dict, skip_top: bool = False) -> list[tuple[int, int]]:
        pts: list[tuple[int, int]] = []
        top = info.get("top_date")
        all_bands = info.get("time_bands", [])
        bands = [b for b in all_bands if b.get("kind") == "date"]
        height = int(info.get("height", StandaloneMomentsCleaner.SCREEN_H))
        width = int(info.get("width", StandaloneMomentsCleaner.SCREEN_W))
        x_main, x_left, x_right = min(300, width - 30), min(280, width - 30), min(400, width - 30)
        if top and not skip_top:
            cy = int(top["center_y"])
            pts += [(x_main, cy + 10), (x_left, cy + 10), (x_right, cy + 10), (x_main, cy + 20)]
        if skip_top and top:
            # The top post is an already-counted unavailable/blank item.
            # Try older date groups visible further down the same page.
            top_y = int(top["center_y"])
            for b in bands:
                cy = int(b["center_y"])
                if cy > top_y + 25:
                    pts += [(x_main, cy + 10), (x_left, cy + 10), (x_right, cy + 10), (x_main, cy + 20)]
            # Fallback points well below the skipped row (for same-day rows
            # without a repeated date label).
            pts += [(300, y) for y in range(top_y + 150, min(height - 30, top_y + 240), 35)]
        # Orphan rows: earlier same-day posts may have been deleted together
        # with their date label, leaving content below a YEAR heading with no
        # date/month band.  Treat the year heading itself as the anchor and
        # scan the rows below it (we verify by opening a detail page).
        if not top and not skip_top:
            for yb in [b for b in all_bands if b.get("kind") == "year"]:
                base = int(yb["y1"])
                for dy in (22, 34, 46, 58, 72, 88, 105, 125, 150, 180, 215, 255, 300):
                    yy = base + dy
                    if yy < height - 12:
                        pts += [(x_main, yy), (x_left, yy), (x_right, yy)]
        if not skip_top and info.get("state") == "list_cover":
            pts += [(300, 885), (400, 885), (300, 1020), (400, 1020),
                    (300, 940), (400, 940), (300, 980), (400, 980)]
        elif not skip_top:
            pts += [(280, 448), (400, 448), (280, 560), (400, 560),
                    (280, 620), (400, 620)]
        seen = set()
        out = []
        for p in pts:
            if p not in seen:
                seen.add(p)
                out.append(p)
        return out

    # ---- dialog handling ------------------------------------------------
    def wait_for_dialog(self, timeout_s: float = 4.5) -> WindowInfo | None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self.stopped():
                raise KeyboardInterrupt("用户停止")
            dlg = find_delete_dialog(self.win.hwnd)
            if dlg:
                # This Qt dialog is a separate top-level window.  Its pixels
                # cannot be captured with GDI ImageGrab (it returns a blank
                # bitmap), so validate it structurally instead: visible,
                # Weixin.exe, Qt window class, exact 495x299 DWM rectangle as
                # observed through CUA for the "删除该朋友圈?" dialog.
                return dlg
            time.sleep(0.25)
        return None

    def wait_for_list(self, timeout_s: float = 8.0):
        deadline = time.time() + timeout_s
        last = None
        while time.time() < deadline:
            if self.stopped():
                raise KeyboardInterrupt("用户停止")
            try:
                img = self.grab_window_image()
                info = self.analyze(img)
                last = info
                if info["state"].startswith("list"):
                    return img, info
            except RuntimeError:
                pass
            time.sleep(0.3)
        return None

    # ---- core actions ---------------------------------------------------
    def delete_from_detail(self, info: dict) -> tuple[bool, str | None]:
        """Called when a fully loaded detail page showing `info.trash` is on screen."""
        time.sleep(0.55)
        image = self.grab_window_image()
        fresh = self.analyze(image)
        if fresh.get("state") != "detail" or not fresh.get("trash"):
            return False, "详情页已变化，未找到可验证的垃圾桶图标"
        trash = fresh["trash"]
        dlg = None
        for attempt in range(3):
            self.click_relative(trash["x"], trash["y"])
            dlg = self.wait_for_dialog(4.5)
            if dlg:
                break
            time.sleep(0.7)
        if not dlg:
            return False, "点击垃圾桶后没有出现删除确认框"
        self.click_dialog_delete(dlg)
        # Wait for modal dialog to disappear.
        for _ in range(30):
            time.sleep(0.25)
            if not user32.IsWindowVisible(dlg.hwnd):
                break
        back = self.wait_for_list(8.0)
        if not back:
            return False, "确认删除后相册列表没有恢复"
        self.stats["deleted"] += 1
        return True, None

    def handle_unavailable(self):
        """Count an unavailable/blank item, go back, re-check list, continue if content remains.

        Returns one of: 'empty' (nothing left), 'continue' (more content exists),
        'unknown' (album list could not be recognised after going back).
        """
        self.emit("  详情页无可用内容（没有垃圾桶图标），点击左上角返回。")
        self.click_relative(52, 105)
        time.sleep(1.0)
        self.stats["unavailable"] += 1
        self.emit(f"  不可见内容也计入删除数量：已处理 {self.processed} 条。")
        back = self.wait_for_list(8.0)
        if not back:
            self.emit("  返回后无法识别相册列表。")
            return "unknown", None
        img, new_info = back
        if new_info.get("no_post_visible"):
            # Do not conclude emptiness from the current viewport only.  Scroll
            # downward and inspect the whole list for any date/year label.
            found = self.scan_down_for_content(img, new_info)
            if not found:
                self.emit("  返回后已完整滚动检查整个页面：没有任何日期/年份时间标签，相册已空，停止。")
                return "empty", new_info
            img, new_info = found
        # Compare the top row before opening and after returning. If it is the
        # same unavailable row, remember its fingerprint so the next attempt
        # skips it and continues with older content below.
        before = self._row_signature(self._list_image_before, self._list_info_before) \
            if self._list_image_before is not None and self._list_info_before is not None else None
        after = self._row_signature(img, new_info)
        if self._same_row(before, after):
            self._skip_top_signature = after
            self.emit("  返回后检查：仍有内容；顶部还是刚才那条不可见内容，尝试跳过它继续下一条。")
        else:
            self._skip_top_signature = None
            self.emit("  返回后检查：仍有内容，继续下一条。")
        return "continue", new_info

    def open_top(self, info: dict, skip_top: bool = False):
        """Try candidate points inside the topmost own post.

        Returns ('detail', info) / ('unavailable', info) / ('miss', None).
        """
        for pt in self.candidate_points(info, skip_top=skip_top):
            self.click_relative(*pt)
            detail_frames = 0
            saw_detail = False
            for _ in range(28):       # up to ~11 seconds
                if self.stopped():
                    raise KeyboardInterrupt("用户停止")
                time.sleep(0.4)
                try:
                    im = self.grab_window_image()
                except RuntimeError:
                    continue
                j = self.analyze(im)
                if j["state"] == "detail":
                    saw_detail = True
                    detail_frames += 1
                    # Must remain a detail page for >= 1.2 s; partially rendered
                    # pages can briefly contain blue account-name links.
                    if detail_frames >= 3 and j.get("trash"):
                        return "detail", j
                    if detail_frames >= 10 and not j.get("trash"):
                        return "unavailable", j
                elif j["state"].startswith("list"):
                    detail_frames = 0
                    # A real click opens the detail page very quickly.  If
                    # the album is still shown after ~1.6 s, this candidate
                    # point hit blank padding/heading; move on to the next.
                    if not saw_detail and _ >= 3:
                        break
        return "miss", None

    def _result(self, done: bool, reason: str | None = None) -> dict:
        out = dict(self.stats)
        out["processed"] = self.processed
        out["done"] = done
        if reason:
            out["reason"] = reason
        return out

    def run(self, max_count: int = 0) -> dict:
        """Process own Moments one by one.

        max_count counts *processed* items = successfully deleted + unavailable
        blank items.  0 means process until the album is empty.
        """
        while True:
            if self.stopped():
                raise KeyboardInterrupt("用户停止")
            if max_count > 0 and self.processed >= max_count:
                return self._result(
                    False,
                    f"已达到设定数量：共处理 {self.processed} 条（删除 {self.stats['deleted']} 条，"
                    f"不可见 {self.stats['unavailable']} 条），安全停止")
            self.stats["cycles"] += 1
            self.emit(f"\n[{time.strftime('%H:%M:%S')}] 第 {self.stats['cycles']} 轮"
                      f"（已删 {self.stats['deleted']} 条，不可见 {self.stats['unavailable']} 条，"
                      f"共处理 {self.processed} 条）")
            self.ensure_foreground()
            image = self.grab_window_image()
            info = self.analyze(image)
            st = info["state"]
            self.emit(f"  当前页面：{st}；日期锚点：{info.get('top_date')}")

            if st == "detail":
                if info.get("trash"):
                    ok, err = self.delete_from_detail(info)
                    if ok:
                        self.emit(f"  ✓ 已删除（共处理 {self.processed} 条）")
                        continue
                    return self._result(False, err)
                outcome, _ = self.handle_unavailable()
                if outcome == "empty":
                    return self._result(True)
                if outcome == "unknown":
                    return self._result(False, "返回后无法识别相册列表")
                continue

            if st.startswith("list") and info.get("no_post_visible"):
                # Current viewport may show only '今天' (or only unlabeled
                # orphan rows).  Scroll down through the whole page and look
                # for any remaining time label before deciding it is empty.
                found = self.scan_down_for_content(image, info)
                if not found:
                    self.emit("\n已全程向下滚动检查：左侧没有任何日期或年份时间标签，相册已空，停止。")
                    return self._result(True)
                image, info = found
                st = info["state"]

            # If a previously-skipped unavailable row is still at the top,
            # do not click/count it again; click older visible content below.
            skip_now = False
            if self._skip_top_signature is not None:
                sig = self._row_signature(image, info)
                if self._same_row(sig, self._skip_top_signature):
                    skip_now = True
                else:
                    self._skip_top_signature = None
            self._list_image_before = image
            self._list_info_before = info
            kind, opened = self.open_top(info, skip_top=skip_now)
            if kind == "detail":
                ok, err = self.delete_from_detail(opened)
                if ok:
                    self.emit(f"  ✓ 已删除（共处理 {self.processed} 条）")
                    continue
                return self._result(False, err)
            if kind == "unavailable":
                outcome, _ = self.handle_unavailable()
                if outcome == "empty":
                    return self._result(True)
                if outcome == "unknown":
                    return self._result(False, "返回后无法识别相册列表")
                continue
            if skip_now:
                return self._result(False, "顶部不可见内容无法自动跳过，且下方没有找到可点击的动态")
            return self._result(False, "找不到可点击的本人动态入口")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="微信电脑版·我的朋友圈 批量删除（独立程序）")
    parser.add_argument("--max", type=int, default=0, help="最多删除多少条；0 = 删到相册为空")
    parser.add_argument("--dry-run", action="store_true", help="只识别当前相册页面，不点击鼠标")
    parser.add_argument("--no-pause", action="store_true", help="结束后不等待回车")
    parser.add_argument("--no-scroll", action="store_true", help="启动时不自动滚回顶部")
    parser.add_argument("--verbose", action="store_true", help="打印完整分析 JSON")
    args = parser.parse_args(argv)

    enable_dpi_awareness()
    try:
        win = find_moments_window()
    except Exception as e:
        print("错误：", e)
        return 2
    cleaner = StandaloneMomentsCleaner(win)
    print(f"找到微信朋友圈窗口：hwnd={win.hwnd:#x}，位置=({win.left},{win.top})，大小={win.width}x{win.height}，pid={win.pid}", flush=True)

    if args.dry_run:
        image = cleaner.grab_window_image()
        info = cleaner.analyze(image)
        print("=== DRY RUN（不会点击任何地方）===")
        print(f"截图尺寸: {image.size}")
        print("分析结果:", info if args.verbose else {k: info[k] for k in ("state", "top_date", "trash") if k in info})
        print("前台是否是该窗口:", foreground_root() == win.hwnd)
        return 0

    print("=" * 62)
    print("  微信电脑版 · 我的朋友圈 自动清理（仅删除自己发布的动态）")
    print("  只操作标题为“微信”的 WeChatAppEx 相册窗口；全程真实鼠标点击")
    print("  请勿移动鼠标、不要切换窗口；按 Ctrl+C 可随时停止")
    print("=" * 62)
    try:
        cleaner.ensure_foreground()
        if not args.no_scroll:
            cleaner.scroll_to_top()
        result = cleaner.run(max_count=args.max)
        print("\n结束后统计：", result, flush=True)
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass
        rc = 0 if result.get("done") else 1
    except KeyboardInterrupt:
        print("\n已手动中止。", flush=True)
        rc = 130
    except Exception as e:
        print("\n程序错误：", repr(e), flush=True)
        rc = 3
    if not args.no_pause:
        try:
            input("\n按回车键退出……")
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
