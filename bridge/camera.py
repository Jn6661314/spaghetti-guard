#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 RTSP / HLS 流抽成 JPEG 帧，供浏览器 <img> 预览（MJPEG）与 AI 检测（单帧快照）。
依赖系统 ffmpeg；不需要 OpenCV。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Generator, Optional


class CameraError(RuntimeError):
    pass


def ffmpeg_path() -> str:
    # 打包版：优先用 exe 同目录自带的 ffmpeg.exe
    if getattr(sys, "frozen", False):
        bundled = Path(sys.executable).resolve().parent / "ffmpeg.exe"
        if bundled.exists():
            return str(bundled)
        bundled = Path(sys.executable).resolve().parent / "ffmpeg"
        if bundled.exists():
            return str(bundled)
    p = shutil.which("ffmpeg")
    if not p:
        # 源码运行：找 bridge 目录及项目 dist 目录自带的 ffmpeg.exe
        here = Path(__file__).resolve().parent
        for cand in (here / "ffmpeg.exe", here.parent / "dist" / "炒面守望者" / "ffmpeg.exe"):
            if cand.exists():
                return str(cand)
    if not p:
        raise CameraError("没找到 ffmpeg：请把 ffmpeg.exe 放在本程序同一文件夹，或安装后加入 PATH（Windows: winget install ffmpeg）")
    return p


class FrameSource:
    """单路摄像头的后台抽帧器，保留最新一帧"""

    def __init__(self, url: str, fps: float = 2.0, width: int = 1280):
        self.url = url
        self.fps = fps
        self.width = width
        self._frame: Optional[bytes] = None
        self._ts: float = 0.0
        self._cond = threading.Condition()
        self._proc: Optional[subprocess.Popen] = None
        self._stop = threading.Event()
        self.last_error = ""
        self._start()

    def _cmd(self) -> list:
        args = [ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin",
                "-fflags", "nobuffer", "-flags", "low_delay",
                "-allowed_extensions", "ALL"]
        if self.url.lower().startswith(("rtsp://", "rtsps://")):
            args += ["-rtsp_transport", "tcp"]
        args += ["-i", self.url, "-an",
                 "-vf", f"fps={self.fps},scale='min({self.width},iw)':-2",
                 "-q:v", "5", "-f", "mjpeg", "pipe:1"]
        return args

    def _start(self) -> None:
        try:
            self._proc = subprocess.Popen(self._cmd(), stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, bufsize=0)
        except Exception as exc:
            raise CameraError(f"启动 ffmpeg 失败: {exc}") from exc
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain_err, daemon=True).start()

    def _drain_err(self) -> None:
        assert self._proc and self._proc.stderr
        for line in self._proc.stderr:
            self.last_error = line.decode("utf-8", "replace").strip()[:300]

    def _read(self) -> None:
        assert self._proc and self._proc.stdout
        buf = b""
        while not self._stop.is_set():
            chunk = self._proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            while True:
                start = buf.find(b"\xff\xd8")
                end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                if start < 0:
                    buf = buf[-1:] if buf.endswith(b"\xff") else b""   # 只留可能是 SOI 首字节的 0xFF
                    break
                if end < 0:
                    buf = buf[start:]                                  # 帧还没收完，从 SOI 起全部保留
                    break
                frame = buf[start:end + 2]
                buf = buf[end + 2:]
                with self._cond:
                    self._frame = frame
                    self._ts = time.time()
                    self._cond.notify_all()

    def frame(self, timeout: float = 10.0, max_age: float = 5.0) -> bytes:
        deadline = time.time() + timeout
        with self._cond:
            while time.time() < deadline:
                if self._frame and (time.time() - self._ts) <= max_age:
                    return self._frame
                self._cond.wait(0.3)
        if self._frame:
            return self._frame
        raise CameraError(self.last_error or "摄像头没有出帧（检查地址、访问码或舱灯是否关闭）")

    def mjpeg(self) -> Generator[bytes, None, None]:
        last = 0.0
        while not self._stop.is_set():
            try:
                jpg = self.frame(timeout=6)
            except CameraError:
                time.sleep(1)
                continue
            if time.time() - last < 1.0 / max(self.fps, 1):
                time.sleep(0.05)
                continue
            last = time.time()
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass


class JpegProtoSource:
    """轮询式帧源：外部 grab() 每次返回一帧 JPEG（拓竹 A1/P1 的 6000 端口私有协议）"""

    def __init__(self, grab, fps: float = 1.0):
        self.grab = grab
        self.fps = fps
        self._frame: Optional[bytes] = None
        self._ts: float = 0.0
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self.last_error = ""
        self._proc = None                     # 兼容 CameraHub.get 的存活判断
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        interval = max(0.4, 1.0 / max(self.fps, 0.1))
        while not self._stop.is_set():
            try:
                jpg = self.grab()
                if jpg and jpg[:2] == b"\xff\xd8":
                    with self._cond:
                        self._frame = jpg
                        self._ts = time.time()
                        self.last_error = ""
                        self._cond.notify_all()
            except Exception as exc:                       # 网络抖动不终止轮询
                with self._cond:
                    self.last_error = str(exc)[:200]
                    self._cond.notify_all()
            self._stop.wait(interval)

    def frame(self, timeout: float = 15.0, max_age: float = 8.0) -> bytes:
        deadline = time.time() + timeout
        with self._cond:
            while time.time() < deadline:
                if self._frame and (time.time() - self._ts) <= max_age:
                    return self._frame
                self._cond.wait(0.3)
        if self._frame:
            return self._frame
        raise CameraError(self.last_error or
                          "没拿到画面：拓竹 A1/P1 走局域网 6000 端口，需同网段 + 正确访问码，且打印机未关摄像头")

    def mjpeg(self) -> Generator[bytes, None, None]:
        last = 0.0
        while not self._stop.is_set():
            try:
                jpg = self.frame(timeout=8)
            except CameraError:
                time.sleep(1)
                continue
            if time.time() - last < 1.0 / max(self.fps, 1):
                time.sleep(0.05)
                continue
            last = time.time()
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()


class H264PipeFrameSource:
    """管道式帧源：producer 命令输出裸 H.264 Annex-B 到 stdout，
    经 ffmpeg(-f h264 -i pipe:0) 转 MJPEG。用于拓竹 TUTK 直连取流。"""

    def __init__(self, cmd: list, fps: float = 2.0, width: int = 1280):
        self.cmd = cmd
        self.fps = fps
        self.width = width
        self._frame: Optional[bytes] = None
        self._ts: float = 0.0
        self._cond = threading.Condition()
        self._procs: list = []
        self._stop = threading.Event()
        self.last_error = ""
        self._start()

    def _start(self) -> None:
        try:
            producer = subprocess.Popen(self.cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, bufsize=0)
        except Exception as exc:
            raise CameraError(f"启动 TUTK 取流进程失败: {exc}") from exc
        ff = subprocess.Popen(
            [ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin",
             "-fflags", "nobuffer", "-flags", "low_delay",
             "-f", "h264", "-i", "pipe:0", "-an",
             "-vf", f"fps={self.fps},scale='min({self.width},iw)':-2",
             "-q:v", "5", "-f", "mjpeg", "pipe:1"],
            stdin=producer.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        self._procs = [producer, ff]
        threading.Thread(target=self._read, args=(ff,), daemon=True).start()
        threading.Thread(target=self._drain_err, args=(producer, ff), daemon=True).start()

    def _drain_err(self, producer, ff) -> None:
        for p, tag in ((producer, "tutk"), (ff, "ffmpeg")):
            if p.stderr:
                for line in p.stderr:
                    s = line.decode("utf-8", "replace").strip()
                    if s:
                        self.last_error = f"[{tag}] {s}"[:300]

    def _read(self, ff) -> None:
        assert ff.stdout
        buf = b""
        while not self._stop.is_set():
            chunk = ff.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            while True:
                start = buf.find(b"\xff\xd8")
                end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                if start < 0:
                    buf = buf[-1:] if buf.endswith(b"\xff") else b""
                    break
                if end < 0:
                    buf = buf[start:]
                    break
                frame = buf[start:end + 2]
                buf = buf[end + 2:]
                with self._cond:
                    self._frame = frame
                    self._ts = time.time()
                    self.last_error = ""
                    self._cond.notify_all()

    def frame(self, timeout: float = 12.0, max_age: float = 6.0) -> bytes:
        deadline = time.time() + timeout
        with self._cond:
            while time.time() < deadline:
                if self._frame and (time.time() - self._ts) <= max_age:
                    return self._frame
                self._cond.wait(0.3)
        if self._frame:
            return self._frame
        raise CameraError(self.last_error or "TUTK 取流未出帧（检查 ttcode/凭证/摄像头是否开启）")

    def mjpeg(self) -> Generator[bytes, None, None]:
        last = 0.0
        while not self._stop.is_set():
            try:
                jpg = self.frame(timeout=8)
            except CameraError:
                time.sleep(1)
                continue
            if time.time() - last < 1.0 / max(self.fps, 1):
                time.sleep(0.05)
                continue
            last = time.time()
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        for p in self._procs:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=4)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass


class CameraHub:
    """按 URL 复用抽帧进程（同一路摄像头只跑一个 ffmpeg）"""

    def __init__(self, idle_seconds: float = 180.0):
        self._sources: Dict[str, FrameSource] = {}
        self._used: Dict[str, float] = {}
        self._lock = threading.Lock()
        self.idle = idle_seconds

    def get(self, url: str, fps: float = 2.0, jpeg_grab=None, h264_cmd=None):
        """jpeg_grab 给定时走轮询式 JPEG（拓竹 6000 端口）；
        h264_cmd 给定时走 producer→ffmpeg 管道（拓竹 TUTK）；否则起 ffmpeg 抽网络流。"""
        if not url and not h264_cmd:
            raise CameraError("没有可用的摄像头地址")
        with self._lock:
            self._gc()
            src = self._sources.get(url)
            dead = False
            if isinstance(src, FrameSource):
                dead = src._proc and src._proc.poll() is not None
            elif isinstance(src, H264PipeFrameSource):
                dead = any(p.poll() is not None for p in src._procs)
            if not src or dead:
                if src:
                    src.close()
                if h264_cmd:
                    src = H264PipeFrameSource(h264_cmd, fps=fps)
                elif jpeg_grab:
                    src = JpegProtoSource(jpeg_grab, fps=fps)
                else:
                    src = FrameSource(url, fps=fps)
                self._sources[url] = src
            self._used[url] = time.time()
            return src

    def _gc(self) -> None:
        now = time.time()
        for url, ts in list(self._used.items()):
            if now - ts > self.idle:
                src = self._sources.pop(url, None)
                self._used.pop(url, None)
                if src:
                    src.close()

    def close_all(self) -> None:
        with self._lock:
            for src in self._sources.values():
                src.close()
            self._sources.clear()
            self._used.clear()
