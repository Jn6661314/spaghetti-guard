#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
官方客户端画面通道：通过官方客户端的「设备 → 摄像机」界面读取实时 JPEG。
这是官方客户端提供的画面能力，无需打印机与本机同网段，外网可用。
仅 Windows 可用；依赖 pywin32（win32gui/win32ui）或纯 ctypes 兜底。
"""
from __future__ import annotations

import ctypes
import io
import os
import time
from typing import Optional, Tuple

# 摄像机区域在官方客户端窗口中的相对比例
# 实测视频区像素 x=237..1304, y=120..659  =>  比例
CAM_REGION_RATIO = (0.122, 0.115, 0.674, 0.618)  # left, top, right, bottom

# 打印进度面板控制按钮，相对官方客户端窗口的比例坐标：
#   暂停/继续「||」≈ (0.528, 0.915)   停止「■」≈ (0.545, 0.915)
# 用比例而非像素，窗口缩放后仍大致有效；可用配置文件 control_ratio 微调。
PAUSE_BTN_RATIO = (0.528, 0.915)
STOP_BTN_RATIO = (0.545, 0.915)

# 配置文件：允许用户按实际窗口布局微调
CFG_PATH = os.path.join(os.path.expanduser("~"), ".spaghetti-guard", "screencap.json")


def _load_cfg() -> dict:
    try:
        import json
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cfg(cfg: dict) -> None:
    try:
        import json
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


class WindowCapture:
    """抓取指定标题窗口的指定区域，输出 JPEG bytes。"""

    # 两次续播点击的最小间隔（秒）。点击会短暂抢焦点，太频繁反而打断播放；
    # 点一次后给足 8 秒让流加载稳定，期间不再点击。
    RESUME_COOLDOWN = 8.0

    def __init__(self, title_keyword: str = "BambuStudio", region_ratio=None):
        self.title_keyword = title_keyword or "BambuStudio"
        cfg = _load_cfg()
        self.region_ratio = region_ratio or cfg.get("region_ratio") or CAM_REGION_RATIO
        self._hwnd = None
        self._last_error = ""
        # 自动续播：官方客户端视频闲置会自动暂停并显示播放按钮，检测后自动点击恢复
        self.auto_resume = bool(cfg.get("auto_resume", True))
        self._last_resume_ts = 0.0
        self._paused = False
        self._resume_count = 0
        # 最近一帧“无播放按钮”的干净画面：打印完成后流会反复暂停，
        # 暂停帧直接返回给用户就是那个碍眼的播放三角。缓存干净帧用于兜底。
        self._last_good = None
        self._init_api()

    def _init_api(self) -> None:
        self.u32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        try:
            self.u32.SetProcessDPIAware()
        except Exception:
            pass
        from ctypes import wintypes
        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]
        self.BIH = BITMAPINFOHEADER

    def find_window(self):
        from ctypes import wintypes
        found = []
        EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(hwnd, lparam):
            if self.u32.IsWindowVisible(hwnd):
                n = self.u32.GetWindowTextLengthW(hwnd)
                if n > 0:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    self.u32.GetWindowTextW(hwnd, buf, n + 1)
                    title = buf.value
                    if self.title_keyword.lower() in title.lower():
                        # 排除「设置」等次级窗口：它们常被最大化后与主窗口同尺寸，
                        # 按面积排序会被误选，导致截到白屏的配置页而非设备画面。
                        low = title.lower()
                        if "设置" in title or "setting" in low or "preference" in low:
                            return True
                        r = wintypes.RECT()
                        self.u32.GetWindowRect(hwnd, ctypes.byref(r))
                        if r.right - r.left > 200:  # 排除托盘/隐藏窗
                            found.append((hwnd, title, (r.left, r.top, r.right, r.bottom)))
            return True
        self.u32.EnumWindows(EnumProc(cb), 0)
        if found:
            # 取面积最大的
            found.sort(key=lambda x: (x[2][2] - x[2][0]) * (x[2][3] - x[2][1]), reverse=True)
            return found[0]
        return None

    def available(self) -> bool:
        return self.find_window() is not None

    @staticmethod
    def _playing_label(img) -> bool:
        """检测画面左上角“● 实时播放中”绿色标签。这是播放态的强证据，
        优先级高于白三角判据——播放中的清晰画面有大片白色机身，旧的纯白
        计数判据会把它们误判成播放按钮，导致疯狂点击反而打断播放。"""
        try:
            import numpy as np
            a = np.asarray(img.convert("RGB")).astype(int)
            top = a[0:45, 0:200]
            green = ((top[:, :, 1] > top[:, :, 0] + 25)
                     & (top[:, :, 1] > top[:, :, 2] + 10)
                     & (top[:, :, 1] > 85))
            return int(green.sum()) >= 30
        except Exception:
            return False

    @staticmethod
    def _play_button_center(img) -> Optional[Tuple[int, int]]:
        """检测摄像机画面中央的白色播放三角按钮，返回其在裁剪图中的 (x, y)。
        暂停时画面中央有白色三角形且左上角无绿色“实时播放中”标签。"""
        try:
            import numpy as np
            # 播放态强证据：左上角绿点标签 → 一律判为播放，绝不点击
            if WindowCapture._playing_label(img):
                return None
            a = np.asarray(img.convert("RGB")).astype(int)
            lum = a.mean(axis=2)
            h, cw = lum.shape
            # 只看中央区域（按钮约在 41% 宽 / 68% 高附近，给足范围）
            x0, x1 = int(cw * 0.25), int(cw * 0.60)
            y0, y1 = int(h * 0.45), int(h * 0.95)
            mask = lum[y0:y1, x0:x1] > 205
            n = int(mask.sum())
            # 暂停帧此区域约 270+ 白像素；播放实景已由绿标签排除，此处阈值可放宽
            if n < 150:
                return None
            ys, xs = np.where(mask)
            return (int(xs.mean()) + x0, int(ys.mean()) + y0)
        except Exception:
            return None

    def _click_at_screen(self, sx: int, sy: int) -> bool:
        """短暂激活官方客户端窗口并点击屏幕绝对坐标 (sx,sy)，随后恢复原前台窗口。"""
        hwnd = self.find_window()[0]
        u32 = self.u32
        try:
            fg = u32.GetForegroundWindow()
            k32 = ctypes.windll.kernel32
            ct = k32.GetCurrentThreadId()
            ft = u32.GetWindowThreadProcessId(fg, None) if fg else 0
            attached = bool(ft and ft != ct)
            if attached:
                u32.AttachThreadInput(ct, ft, True)
            # 不要 ShowWindow(SW_RESTORE)：会把最大化的官方客户端还原，导致裁剪区域错位
            if u32.IsIconic(hwnd):           # 仅最小化时才还原
                u32.ShowWindow(hwnd, 9)
            u32.SetForegroundWindow(hwnd)
            time.sleep(0.35)
            u32.SetCursorPos(sx, sy)
            time.sleep(0.12)
            u32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
            u32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
            time.sleep(0.25)
            if fg and fg != hwnd:
                u32.SetForegroundWindow(fg)
            if attached:
                u32.AttachThreadInput(ct, ft, False)
            return True
        except Exception:
            return False

    def _click_resume(self, center: Tuple[int, int], rect: Tuple[int, int, int, int],
                      ww: int, hh: int) -> bool:
        """点击视频播放按钮，随后恢复原前台窗口。返回是否点击。"""
        l, t, _r, _b = rect
        cx, cy = center
        cw, ch = (int(ww * (self.region_ratio[2] - self.region_ratio[0])),
                  int(hh * (self.region_ratio[3] - self.region_ratio[1])))
        if cw <= 0 or ch <= 0:
            return False
        rx = self.region_ratio[0] + (cx / cw) * (self.region_ratio[2] - self.region_ratio[0])
        ry = self.region_ratio[1] + (cy / ch) * (self.region_ratio[3] - self.region_ratio[1])
        sx, sy = int(l + ww * rx), int(t + hh * ry)
        if not self._click_at_screen(sx, sy):
            return False
        self._last_resume_ts = time.time()
        self._resume_count += 1
        return True

    def control_click(self, action: str) -> dict:
        """通过官方客户端界面按钮控制打印机。
        action: pause / resume / stop。返回 {"ok":bool,"action":...,"msg":...}。"""
        action = (action or "").lower()
        cfg = _load_cfg()
        ratios = cfg.get("control_ratio") or {}
        if action in ("pause", "resume"):
            rx, ry = ratios.get("pause", list(PAUSE_BTN_RATIO))
        elif action == "stop":
            rx, ry = ratios.get("stop", list(STOP_BTN_RATIO))
        else:
            return {"ok": False, "action": action, "msg": "不支持的动作（仅 pause/resume/stop）"}
        w = self.find_window()
        if not w:
            return {"ok": False, "action": action, "msg": "未检测到官方客户端窗口，请先打开并连接打印机"}
        l, t, r, b = w[2]
        ww, hh = r - l, b - t
        sx, sy = int(l + ww * float(rx)), int(t + hh * float(ry))
        ok = self._click_at_screen(sx, sy)
        label = {"pause": "暂停", "resume": "继续", "stop": "停止"}.get(action, action)
        return {"ok": ok, "action": action, "msg": ("已点击「%s」按钮" % label) if ok else "点击失败"}

    def grab(self, jpeg_quality: int = 85) -> bytes:
        """抓一帧摄像机区域 JPEG。若检测到暂停自动续播并重抓。失败抛 RuntimeError。"""
        from PIL import Image
        w = self.find_window()
        if not w:
            raise RuntimeError(f"未检测到官方客户端窗口（请先打开并进入设备页）")
        hwnd, title, (l, t, r, b) = w
        ww, hh = r - l, b - t
        if ww < 100 or hh < 100:
            raise RuntimeError("官方客户端窗口太小或最小化")
        # 读取完整窗口画面
        hdc = self.gdi32.CreateCompatibleDC(0)
        screen_dc = self.u32.GetDC(0)
        bmp = self.gdi32.CreateCompatibleBitmap(screen_dc, ww, hh)
        self.gdi32.SelectObject(hdc, bmp)
        ok = self.u32.PrintWindow(hwnd, hdc, 2)
        if not ok:
            self.gdi32.DeleteObject(bmp); self.gdi32.DeleteDC(hdc)
            raise RuntimeError("读取官方客户端画面失败")
        bi = self.BIH()
        bi.biSize = ctypes.sizeof(bi); bi.biWidth = ww; bi.biHeight = -hh
        bi.biPlanes = 1; bi.biBitCount = 32; bi.biCompression = 0
        buf = ctypes.create_string_buffer(ww * hh * 4)
        self.gdi32.GetDIBits(hdc, bmp, 0, hh, buf, ctypes.byref(bi), 0)
        self.gdi32.DeleteObject(bmp); self.gdi32.DeleteDC(hdc)
        self.u32.ReleaseDC(0, screen_dc)
        img = Image.frombuffer("RGB", (ww, hh), buf, "raw", "BGRX", 0, 1)
        # 裁剪摄像机区域
        rl, rt, rr, rb = self.region_ratio
        x0, y0 = int(ww * rl), int(hh * rt)
        x1, y1 = int(ww * rr), int(hh * rb)
        if x1 <= x0 or y1 <= y0:
            raise RuntimeError("摄像机区域比例配置无效")
        cam = img.crop((x0, y0, x1, y1))
        # 自动续播：检测到播放按钮（视频暂停）→ 点击一次并给足加载时间。
        # 关键教训：频繁点击+抢焦点反而会打断播放。点击后进入 8 秒静默期，
        # 期间无论检测结果如何都不再点击，等流稳定。
        center = self._play_button_center(cam)
        self._paused = center is not None
        if (self._paused and self.auto_resume
                and time.time() - self._last_resume_ts > self.RESUME_COOLDOWN):
            if self._click_resume(center, (l, t, r, b), ww, hh):
                time.sleep(3.0)  # 等流加载，不立刻连点
                try:
                    return self.grab(jpeg_quality=jpeg_quality)  # 重抓干净帧
                except RuntimeError:
                    pass  # 重抓失败则继续走下面的兜底
        out = io.BytesIO()
        if self._paused and center:
            # 续播没能立即恢复（打印完成流会停）：绝不让播放按钮流到网页。
            # 优先回最近缓存的干净实景帧，否则就地把按钮从画面抹掉。
            if self._last_good is not None:
                return self._last_good
            self._erase_play_button(cam, center)
        cam.save(out, format="JPEG", quality=jpeg_quality)
        data = out.getvalue()
        if len(data) < 500:
            raise RuntimeError("官方客户端画面为空（可能未在设备页）")
        if not self._paused:
            # 播放态：缓存最近一帧干净实景 JPEG（bytes），供暂停时兜底。
            self._last_good = data
        self._last_error = ""
        return data

    def _erase_play_button(self, img, center) -> None:
        """原地抹掉 QML 叠加在视频上的播放按钮：用四角双线性插值填充圆形区域。
        按钮是控件不是画面内容，背景为模糊实景，插值填充可无痕覆盖。"""
        try:
            import numpy as np
            cx, cy = center
            a = np.asarray(img)
            h, w = a.shape[:2]
            r = 34  # 圆形按钮半径约 22px，留余量
            x0, x1 = max(0, cx - r), min(w, cx + r)
            y0, y1 = max(0, cy - r), min(h, cy + r)
            if x1 - x0 < 4 or y1 - y0 < 4:
                return
            ys = np.linspace(0, 1, y1 - y0)[:, None, None]
            xs = np.linspace(0, 1, x1 - x0)[None, :, None]
            tl = a[y0, x0].astype(float); tr = a[y0, x1 - 1].astype(float)
            bl = a[y1 - 1, x0].astype(float); br = a[y1 - 1, x1 - 1].astype(float)
            grid = ((1 - xs) * (1 - ys) * tl + xs * (1 - ys) * tr
                    + (1 - xs) * ys * bl + xs * ys * br)
            a[y0:y1, x0:x1] = grid.astype(a.dtype)
        except Exception:
            pass

    @property
    def last_error(self) -> str:
        return self._last_error

    def set_region(self, left: float, top: float, right: float, bottom: float) -> None:
        """设置摄像机区域比例并持久化。"""
        self.region_ratio = (left, top, right, bottom)
        cfg = _load_cfg()
        cfg["region_ratio"] = self.region_ratio
        _save_cfg(cfg)


# 模块级单例
_capture: Optional[WindowCapture] = None

def get_capture() -> WindowCapture:
    global _capture
    if _capture is None:
        _capture = WindowCapture()
    return _capture

def available() -> bool:
    try:
        return get_capture().available()
    except Exception:
        return False

def grab() -> bytes:
    return get_capture().grab()


def status() -> dict:
    """给画面状态接口用的续播状态。"""
    try:
        c = get_capture()
        return {"auto_resume": c.auto_resume, "paused": c._paused,
                "resume_count": c._resume_count}
    except Exception:
        return {}


def set_auto_resume(enabled: bool) -> None:
    c = get_capture()
    c.auto_resume = bool(enabled)
    cfg = _load_cfg()
    cfg["auto_resume"] = bool(enabled)
    _save_cfg(cfg)


def control_click(action: str) -> dict:
    """模块级入口：通过官方客户端界面控制打印（pause/resume/stop）。"""
    try:
        return get_capture().control_click(action)
    except Exception as e:
        return {"ok": False, "action": action, "msg": "点击控制失败：" + str(e)}


_keepalive_thread = None

def start_keepalive() -> None:
    """后台保活：每 2 秒检测一次视频是否暂停，是则自动点播放。
    不依赖网页取流，网页没打开也保持续播。"""
    global _keepalive_thread
    if _keepalive_thread is not None:
        return
    def loop():
        import io as _io
        c = get_capture()
        while True:
            try:
                if c.auto_resume and c.find_window():
                    old = c.auto_resume
                    c.auto_resume = False           # 避免 grab 内部重复点击
                    try:
                        data = c.grab()
                    finally:
                        c.auto_resume = old
                    from PIL import Image
                    im = Image.open(_io.BytesIO(data)).convert("RGB")
                    center = c._play_button_center(im)
                    if center and time.time() - c._last_resume_ts > c.RESUME_COOLDOWN:
                        w = c.find_window()
                        ww, hh = w[2][2] - w[2][0], w[2][3] - w[2][1]
                        c._click_resume(center, w[2], ww, hh)
            except Exception:
                pass
            time.sleep(2.0)
    import threading
    _keepalive_thread = threading.Thread(target=loop, daemon=True, name="screencap-keepalive")
    _keepalive_thread.start()
