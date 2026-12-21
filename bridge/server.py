#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
炒面守望者 · 云账号桥接服务 (Cloud Bridge)

作用：网页是纯静态的，浏览器既不能直连厂家云 API（CORS），也放不了 RTSP/HLS 流。
所以由这个小服务在你自己的电脑/服务器上跑：
    网页  ──HTTP──▶  Bridge  ──▶  闪铸 voxelshare / 拓竹 api.bambulab.com
                       │
                       ├─ MQTT 订阅状态（实时进度、温度）
                       └─ ffmpeg 抽帧（HLS / rtsps → JPEG，给 AI 检测和网页预览）

启动：
    pip install -r bridge/requirements.txt
    python3 bridge/server.py --port 8765
    浏览器打开 http://127.0.0.1:8765/  → 顶部「云账号」标签登录即可

安全：只监听 127.0.0.1。账号密码只在内存里换 token，不落盘（局域网 IP/访问码除外，
      那个存在 ~/.spaghetti-guard/devices.json，方便下次直接连）。
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser
import functools
# Windows 控制台默认 GBK，输出 emoji/中文会抛 UnicodeEncodeError；并强制实时刷新
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # type: ignore[attr-defined]
    except Exception:
        pass
print = functools.partial(print, flush=True)  # type: ignore[assignment]
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
import urllib.request
import urllib.error
from urllib.parse import parse_qs, urlparse

if getattr(sys, "frozen", False):
    # 打包成 exe 后：index.html 等资源随 exe 一起释放到临时目录
    ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from camera import CameraError, CameraHub                     # noqa: E402
from ff_cloud import FFError, FlashForgeCloud                 # noqa: E402
from bambu_cloud import BambuCloud, BambuError, camera_mode   # noqa: E402
try:                                                          # noqa: E402
    import bambu_tutk
except Exception as _bt_exc:                                  # 组件缺失不影响其它品牌
    bambu_tutk = None
    print("[bambu_tutk] 加载失败:", _bt_exc)
try:                                                          # noqa: E402
    import screencap                                          # 官方客户端画面通道
    _SCREENCAPERR = ""
except Exception as _sc_exc:                                  # 非 Windows / 缺依赖不影响其它路径
    screencap = None
    _SCREENCAPERR = str(_sc_exc)
    print("[screencap] 加载失败:", _sc_exc)

STATE_FILE = Path(os.path.expanduser("~")) / ".spaghetti-guard" / "devices.json"
UPLOAD_DIR = Path(tempfile.gettempdir()) / "spaghetti-guard-uploads"
HUB = CameraHub()
SESSIONS: Dict[str, "Session"] = {}   # key = 品牌(flashforge/bambu)，两品牌会话并存互不覆盖
SESSIONS_LOCK = threading.Lock()

# --------------------------------------------------------------------------- #
# 本地视觉模型（Ollama）初筛：CPU 可跑，用于"明确正常则跳过云端"省 token
# --------------------------------------------------------------------------- #
OLLAMA_BASE = os.environ.get("SPG_OLLAMA_BASE", "http://127.0.0.1:11434")
LOCAL_MODEL = os.environ.get("SPG_LOCAL_MODEL", "qwen2.5vl:3b")
# NexusAI 轻量检测器（OpenVINO CPU YOLO，跑在 127.0.0.1:8002），比 3B VLM 轻得多，作为本地首选
NEXUS_BASE = os.environ.get("SPG_NEXUS_BASE", "http://127.0.0.1:8002")
DEFAULT_THRESHOLD = 75  # 本地检测灵敏度：confidence>=该值判为失败（前端可调）

LOCAL_SYSTEM = (
    "你是严格的 3D 打印视觉质检助手，只按 JSON 格式输出，绝不输出多余文字。"
)
LOCAL_PROMPT = (
    "判断这张 3D 打印机画面是否存在打印失败（炒面/乱线团、打印件脱落、层移错位、喷嘴结瘤blob、异物残料）。"
    "画面正常、模型完好贴合热床 → level=ok 且 confidence 给低分(0-30)。"
    "明确看到失败 → level=failed 且 confidence 给高分(70-100)。"
    "轻微可疑但不明确 → level=suspect，confidence 中等。"
    "只输出 JSON：{\"failure\": <true|false>, \"level\": \"<ok|suspect|failed>\", "
    "\"confidence\": <0-100整数>, \"type\": \"<none|spaghetti|detached|layer_shift|blob|debris>\", "
    "\"detail\": \"<一句话中文描述>\"}"
)


def _data_url_to_bytes(data_url: str) -> bytes:
    """data:image/jpeg;base64,XXXX → 原始字节"""
    b64 = data_url
    if "," in b64 and b64.lstrip().startswith("data:"):
        b64 = b64.split(",", 1)[1]
    return base64.b64decode(b64)


def nexus_available() -> bool:
    """NexusAI 轻量检测器是否在线（8002 端口）。"""
    try:
        with urllib.request.urlopen(NEXUS_BASE + "/", timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def nexus_detect(data_url: str, brand: str = "", threshold: int = DEFAULT_THRESHOLD) -> Dict[str, Any]:
    """调 NexusAI OpenVINO 轻量检测器（POST /upload 上传 file1），归一化返回。
    灵敏度 threshold(0-100)：最高 confidence >= threshold 判 failed。"""
    img_bytes = _data_url_to_bytes(data_url)
    boundary = "----spg" + uuid.uuid4().hex
    body = (
        ("--" + boundary + "\r\n"
         'Content-Disposition: form-data; name="file1"; filename="frame.jpg"\r\n'
         "Content-Type: image/jpeg\r\n\r\n").encode("ascii")
        + img_bytes
        + ("\r\n--" + boundary + "--\r\n").encode("ascii")
    )
    req = urllib.request.Request(
        NEXUS_BASE + "/upload",
        data=body,
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        j = json.loads(resp.read().decode("utf-8"))
    results = j.get("result") or []
    conf = max([float(r.get("confidence") or 0) for r in results], default=0.0)  # 0-1
    conf100 = max(0, min(100, int(round(conf * 100))))
    failed = conf100 >= int(threshold)
    return {
        "failure": failed,
        "level": "failed" if failed else ("suspect" if conf100 >= max(5, int(threshold) - 20) else "ok"),
        "confidence": conf100,
        "type": "spaghetti" if failed else "none",
        "detail": ("检测到打印失败特征，置信度 %d%%" % conf100) if failed else ("画面正常，最高失败置信度 %d%%" % conf100),
        "via": "local-nexus",
        "model": "nexus-openvino",
    }


def local_detect(data_url: str, brand: str = "", threshold: int = DEFAULT_THRESHOLD) -> Dict[str, Any]:
    """本地检测统一入口：优先 NexusAI 轻量检测器（快、省内存），不可用则降级 Ollama 3B VLM。"""
    if nexus_available():
        try:
            return nexus_detect(data_url, brand, threshold)
        except Exception as e:
            print("[local_detect] NexusAI 失败，降级 Ollama: %s" % e, flush=True)
    return _ollama_detect(data_url, brand)


def _ollama_detect(data_url: str, brand: str = "") -> Dict[str, Any]:
    """调本机 Ollama 视觉模型做初筛，返回与云端 detectImage 一致的归一化结构。
    失败时抛异常，由路由层降级处理。"""
    # data:image/jpeg;base64,XXXX  →  XXXX
    b64 = data_url
    if "," in b64 and b64.lstrip().startswith("data:"):
        b64 = b64.split(",", 1)[1]
    payload = {
        "model": LOCAL_MODEL,
        "prompt": LOCAL_PROMPT + (f"\n打印机品牌：{brand}。" if brand else ""),
        "images": [b64],
        "stream": False,
        "format": "json",
        # 小主机保护：限制推理线程/上下文/输出长度，避免 N100 4 核被占满导致系统卡死断网
        "options": {
            "temperature": 0.1,
            "num_threads": int(os.environ.get("SPG_NUM_THREADS", "2")),
            "num_ctx": int(os.environ.get("SPG_NUM_CTX", "2048")),
            "num_predict": int(os.environ.get("SPG_NUM_PREDICT", "256")),
        },
    }
    req = urllib.request.Request(
        OLLAMA_BASE + "/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=240) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    out = (body.get("response") or "").strip()
    m = re.search(r"\{[\s\S]*\}", out)
    if not m:
        raise RuntimeError("本地模型未返回有效 JSON: " + out[:160])
    v = json.loads(m.group(0))
    return {
        "failure": bool(v.get("failure")),
        "level": v.get("level") if v.get("level") in ("ok", "suspect", "failed") else "suspect",
        "confidence": max(0, min(100, int(v.get("confidence") or 0))),
        "type": v.get("type") or "none",
        "detail": str(v.get("detail") or "")[:200],
        "via": "local",
        "model": LOCAL_MODEL,
    }


def ollama_available() -> bool:
    try:
        with urllib.request.urlopen(OLLAMA_BASE + "/api/tags", timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


# --------------------------------------------------------------------------- #
def load_overrides() -> Dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text("utf-8"))
    except Exception:
        return {}


def save_override(key: str, data: Dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    all_ = load_overrides()
    all_[key] = {**all_.get(key, {}), **data}
    STATE_FILE.write_text(json.dumps(all_, ensure_ascii=False, indent=2), "utf-8")


# ---- 登录态持久化：bridge 重启 / 换设备后自动恢复会话，免重新输账号密码 ----
# 支持两品牌并存：每个品牌各存一份 {brand, account, region}，各用独立 sid。
LOGIN_KEY = "login"          # 兼容旧格式的单份登录态
FIXED_SID = "persistent"     # 兼容旧前端的默认 sid


def brand_sid(brand: str) -> str:
    """每个品牌一个固定 sid，前端凭它精确取回该品牌会话。"""
    return f"{FIXED_SID}:{brand}"


def save_login(brand: str, account: str, region: str) -> None:
    save_override(f"login:{brand}", {"brand": brand, "account": account,
                                     "region": region, "sid": brand_sid(brand)})


def clear_login(brand: Optional[str] = None) -> None:
    all_ = load_overrides()
    if brand:
        all_.pop(f"login:{brand}", None)
    else:
        for b in ("flashforge", "bambu"):
            all_.pop(f"login:{b}", None)
        all_.pop(LOGIN_KEY, None)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(all_, ensure_ascii=False, indent=2), "utf-8")


def restore_session() -> None:
    """用落盘的 token 重建登录会话。每个品牌各恢复一份；token 由各 client 自己落盘
    （注意：拓竹与闪铸的 token 落在各自独立的 STATE 文件，互不覆盖）。"""
    ov = load_overrides()
    # 双品牌自动恢复：只要任一品牌的 token 文件存在就尝试重建会话，
    # 不依赖 devices.json 里的 login 记录（旧版只有单份，会导致另一品牌丢失）。
    for brand in ("bambu", "flashforge"):
        try:
            if brand == "flashforge":
                c = FlashForgeCloud()
                state_path = getattr(FlashForgeCloud, "STATE", "")
            else:
                c = BambuCloud()
                state_path = getattr(BambuCloud, "STATE", "")
            if not os.path.exists(state_path) or not c.load_state():
                continue
            meta = ov.get(f"login:{brand}") or {}
            s = Session(brand, c.account or meta.get("account") or "")
            s.sid = brand_sid(brand)
            s.client = c
            devs = s.refresh_devices()      # 拉设备 = 顺带验证 token 是否还有效
            if not devs:
                print(f"   ⚠️ 已保存的{brand}登录态无设备返回，可能需要重新登录")
                continue
            with SESSIONS_LOCK:
                SESSIONS[brand] = s
            # 顺手把该品牌登录记录写回 devices.json，供前端/下次启动识别
            save_login(brand, s.account, meta.get("region") or "auto")
            print(f"   ✅ 已恢复{brand}登录态（{len(devs)} 台设备），无需重新登录")
        except Exception as exc:
            print(f"   ⚠️ 恢复{brand}登录态失败（{exc}），请在网页重新登录一次")


class Session:
    """一次网页登录 = 一个会话：一条登录态 + 一份设备清单 + 一份状态缓存"""

    def __init__(self, brand: str, account: str):
        self.sid = uuid.uuid4().hex
        self.brand = brand
        self.account = account
        self.created = time.time()
        self.client: Any = None
        self.devices: Dict[str, Dict[str, Any]] = {}
        self._status_cache: Dict[str, tuple] = {}
        self._lock = threading.Lock()

    # ---------- 设备 ---------- #
    def refresh_devices(self) -> list:
        out = []
        if self.brand == "flashforge":
            for d in self.client.list_devices():
                sn = str(d.get("sn") or d.get("deviceID") or "")
                out.append({
                    "sn": sn, "device_id": str(d.get("deviceID") or ""),
                    "name": d.get("name") or sn,
                    "model": d.get("modelName") or d.get("model") or "",
                    "online": d.get("online") is not False,
                    "ip": d.get("ip") or d.get("localIp") or "",
                    "access_code": "",
                })
        else:
            for d in self.client.list_devices():
                nd = self.client.normalize_device(d)
                ov = load_overrides().get(f"bambu:{nd['sn']}", {})
                nd["ip"] = ov.get("ip") or nd.get("ip") or ""
                nd["access_code"] = ov.get("access_code") or nd.get("access_code") or ""
                nd.pop("raw", None)
                out.append(nd)
        self.devices = {d["sn"]: d for d in out}
        return out

    def device(self, sn: str) -> Dict[str, Any]:
        if sn not in self.devices:
            self.refresh_devices()
        return self.devices.get(sn) or {}

    # ---------- 状态 ---------- #
    def status(self, sn: str, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            ts, data = self._status_cache.get(sn, (0, None))
        if data and not force and time.time() - ts < 4:
            return data
        try:
            if self.brand == "flashforge":
                data = self.client.status(self.device(sn).get("device_id") or sn)
            else:
                data = self.client.status(sn)
        except (FFError, BambuError, Exception) as exc:
            data = {"sn": sn, "state": "unknown", "error": str(exc), "online": False}
        # 拓竹：把 MQTT 自动发现的局域网 IP 落盘 + 合并进设备列表，画面取流不再依赖手填
        if self.brand == "bambu":
            ip = data.get("ip") or ""
            if ip and not (self.devices.get(sn, {}).get("ip") or ""):
                if sn in self.devices:
                    self.devices[sn]["ip"] = ip
                save_override(f"bambu:{sn}", {"ip": ip})
        with self._lock:
            self._status_cache[sn] = (time.time(), data)
        return data

    # ---------- 摄像头地址 ---------- #
    def camera_url(self, sn: str) -> str:
        dev = self.device(sn)
        if self.brand == "flashforge":
            st = self.status(sn)
            if st.get("hls"):
                url = st["hls"]
                try:
                    import requests
                    r = requests.get(url, timeout=6)
                    if r.status_code == 200 and "#EXTM3U" in r.text:
                        return url
                except Exception:
                    pass
            return self.client.camera(dev.get("device_id") or sn, st.get("g_topic") or "")
        url = self.client.rtsp_url(dev)
        if not url:
            raise BambuError("缺局域网 IP / 访问码：拓竹的云账号只给访问码，IP 需要你填一次（同一 WiFi 下）")
        return url

    # ---------- 帧源（统一出口） ---------- #
    # 拓竹优先级：TUTK 直连（复刻 APP 画面通道）> 6000 端口 JPEG > RTSP(X1)
    TUTK_PREFER = True   # 实测对比时可设 False 强制走 6000

    def frame_source(self, sn: str):
        dev = self.device(sn)
        if self.brand == "bambu":
            mode = dev.get("camera_mode") or camera_mode(dev.get("model") or "", sn)
            ip, code = dev.get("ip") or "", dev.get("access_code") or ""
            # 画面源优先级：
            #   ① 官方客户端画面通道（外网可用、无需 IP）
            #   ② 6000 局域网兜底（同网段时更清晰）
            #   ③ TUTK 直连（保留垫底）
            # 官方客户端画面通道取帧函数：
            def client_frame():
                if screencap is not None and screencap.available():
                    return screencap.grab()
                raise BambuError("本机未打开官方客户端的设备页，无法获取画面")

            if screencap is not None and screencap.available():
                return HUB.get("studioscreen://camera", fps=2.0,
                               jpeg_grab=client_frame)
            if mode == "jpeg6000" and ip and code:
                key = f"bambu6000://{ip}:{code[-4:]}"
                return HUB.get(key, fps=1.0,
                               jpeg_grab=lambda: self.client.lan_snapshot(ip, code))
            # TUTK 直连垫底（实测 -19 / 84033543，通常不通）
            if (self.TUTK_PREFER and bambu_tutk is not None and bambu_tutk.available()
                    and ip):
                try:
                    cmd = bambu_tutk.stream_cmd(ip, sn)
                    key = f"bambututk://{sn}@{ip}"
                    return HUB.get(key, fps=2.0, h264_cmd=cmd)
                except Exception as exc:
                    print(f"[bambu_tutk] 取流命令构建失败，降级: {exc}")
            if mode == "jpeg6000":
                raise BambuError(
                    "拓竹画面：本机未打开官方客户端的设备页，且局域网连接均不可用。"
                    "请在电脑打开官方客户端 → 设备后重试。")
        return HUB.get(self.camera_url(sn), fps=2.0)

    # ---------- 指令 ---------- #
    def ctl(self, sn: str, action: str) -> Dict[str, Any]:
        dev = self.device(sn)
        if self.brand == "flashforge":
            st = self.status(sn)
            self.client.job_control(st.get("g_topic") or "", action)
            return {"ok": True, "action": action}
        return self.client.ctl(sn, action)

    def light(self, sn: str, on: bool) -> Dict[str, Any]:
        dev = self.device(sn)
        if self.brand == "flashforge":
            st = self.status(sn)
            self.client.set_light(st.get("g_topic") or "", on)
            return {"ok": True, "light": on}
        return self.client.set_light(sn, on)

    def print_file(self, sn: str, path: str) -> Dict[str, Any]:
        if self.brand == "flashforge":
            return self.client.print_file(self.device(sn).get("device_id") or sn, path)
        return self.client.print_file(sn, path)


def all_devices(refresh: bool = True) -> list:
    """合并所有已登录品牌的设备清单，每台带上 brand 字段，供前端统一列表展示。"""
    out = []
    with SESSIONS_LOCK:
        sessions = list(SESSIONS.values())
    for s in sessions:
        try:
            devs = s.refresh_devices() if refresh else (list(s.devices.values()) or s.refresh_devices())
        except Exception:
            devs = list(s.devices.values())
        for d in devs:
            if isinstance(d, dict):
                dd = dict(d)
                dd["brand"] = s.brand
                out.append(dd)
    return out


# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "SpaghettiGuardBridge/1.0"
    protocol_version = "HTTP/1.1"

    # ---------- 工具 ---------- #
    def log_message(self, fmt, *args):
        if self.server.verbose:                       # type: ignore[attr-defined]
            sys.stderr.write("[bridge] %s\n" % (fmt % args))

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-SG-Session, X-Filename, X-SN")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, payload: Any, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> Any:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {"_raw": raw}

    def _session(self) -> Optional[Session]:
        sid = self.headers.get("X-SG-Session") or ""
        q = parse_qs(urlparse(self.path).query)
        sid = sid or (q.get("sid") or [""])[0]
        with SESSIONS_LOCK:
            sessions = list(SESSIONS.values())
        if sid:
            for s in sessions:
                if s.sid == sid:                      # 精确匹配该品牌会话
                    return s
            if sid == FIXED_SID and len(sessions) == 1:
                return sessions[0]                    # 兼容旧前端的 persistent sid
            return None
        if len(sessions) == 1:                        # 单会话场景：免 token
            return sessions[0]
        return None

    def _session_for_sn(self, sn: str) -> Optional[Session]:
        """按设备 sn 精确定位所属品牌会话，避免闪铸设备误用拓竹画面/控制。
        优先用前端传来的 sid（若有效且确实含此设备），否则遍历所有会话按 sn 找。"""
        with SESSIONS_LOCK:
            sessions = list(SESSIONS.values())
        preferred = self._session()
        if preferred and sn in preferred.devices:
            return preferred
        for s in sessions:
            if sn in s.devices:
                return s
        # 设备列表可能尚未刷新：逐个尝试刷新后命中
        for s in sessions:
            try:
                s.refresh_devices()
                if sn in s.devices:
                    return s
            except Exception:
                continue
        return preferred

    def _session_by_brand(self, brand: str) -> Optional[Session]:
        with SESSIONS_LOCK:
            sessions = list(SESSIONS.values())
        for s in sessions:
            if s.brand == brand:
                return s
        return None

    # ---------- 静态文件 ---------- #
    def _serve_static(self, path: str) -> bool:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (ROOT / rel).resolve()
        if not str(target).startswith(str(ROOT)) or not target.is_file():
            return False
        data = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self._cors()
        self.end_headers()
        self.wfile.write(data)
        return True

    # ---------- 路由 ---------- #
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/api/health":
                with SESSIONS_LOCK:
                    sessions = list(SESSIONS.values())
                logged_brands = [s.brand for s in sessions]
                # 主 sid 取任一登录会话（前端 api() 统一带它；设备级路由另按 sn 精确定位）
                s = sessions[0] if sessions else None
                return self._json({"ok": True, "sessions": len(SESSIONS),
                                   "brands": ["flashforge", "bambu"],
                                   "logged_brands": logged_brands,
                                   "device_count": sum(len(getattr(x, "devices", {}) or {}) for x in sessions),
                                   "local_model": LOCAL_MODEL,
                                   "ollama": ollama_available(),
                                   "logged_in": bool(sessions),
                                   "brand": (s.brand if s else ""),
                                   "sid": (s.sid if s else "")})
            if u.path == "/api/tunnel/status":
                return self._json(dict(TUNNEL_STATE))
            if u.path == "/api/screencap/status":
                avail = bool(screencap is not None and screencap.available())
                cap = screencap.get_capture() if screencap is not None else None
                win = cap.find_window() if cap else None
                rinfo = screencap.status() if screencap is not None else {}
                return self._json({
                    "ok": True,
                    "available": avail,
                    "enabled": avail,
                    "source": "jn_source",
                    "window": ({"title": re.sub(r"Bambu\s*Studio", "官方客户端", win[1], flags=re.I), "rect": list(win[2])} if win else None),
                    "region_ratio": (list(cap.region_ratio) if cap else None),
                    "auto_resume": rinfo.get("auto_resume", True),
                    "paused": rinfo.get("paused", False),
                    "resume_count": rinfo.get("resume_count", 0),
                    "error": _SCREENCAPERR or ("" if avail else "未检测到官方客户端画面源"),
                })
            if u.path == "/api/autoguard/status":
                with AG_LOCK:
                    state = {"running": AG_STATE["running"],
                             "devices": dict(AG_STATE["devices"]),
                             "logs": list(AG_STATE["logs"]),
                             "last_tick": AG_STATE["last_tick"]}
                return self._json({"ok": True, "config": ag_load_cfg(), "state": state})
            if u.path == "/api/detect/status":
                ok = ollama_available()
                model_present = False
                if ok:
                    try:
                        with urllib.request.urlopen(OLLAMA_BASE + "/api/tags", timeout=3) as resp:
                            tags = json.loads(resp.read().decode("utf-8"))
                        names = [m.get("name", "") for m in tags.get("models", [])]
                        model_present = any(LOCAL_MODEL.split(":")[0] in n for n in names)
                    except Exception:
                        pass
                nexus = nexus_available()
                model_name = "nexus-openvino(轻量)" if nexus else LOCAL_MODEL
                return self._json({"ok": ok or nexus, "model": model_name,
                                   "model_present": model_present or nexus,
                                   "nexus": nexus, "threshold": DEFAULT_THRESHOLD,
                                   "ready": ok and model_present or nexus})
            if u.path == "/api/devices":
                with SESSIONS_LOCK:
                    has_any = bool(SESSIONS)
                if not has_any:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                return self._json({"ok": True, "brand": "",
                                   "devices": all_devices(refresh=True)})
            if u.path == "/api/status":
                sn = q.get("sn", "")
                s = self._session_for_sn(sn)
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                return self._json({"ok": True, "status": s.status(sn, force=True)})
            if u.path == "/api/tutk/probe":
                # 调试：返回拓竹 TUTK 取流命令（用于小主机一键验证，打包版无需源码）
                sn = q.get("sn", "")
                s = self._session_for_sn(sn) or self._session_by_brand("bambu")
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                if s.brand != "bambu" or bambu_tutk is None:
                    return self._json({"ok": False, "error": "非拓竹或未装 TUTK 组件"}, 400)
                ip = s.device(sn).get("ip") or ""
                try:
                    cmd = bambu_tutk.stream_cmd(ip, sn)
                    return self._json({"ok": True, "cmd": cmd, "ip": ip,
                                       "exe": bambu_tutk.exe_path("bambu_stream2.exe")})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if u.path == "/api/discover":
                s = self._session_by_brand("bambu") or self._session()
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                if s.brand != "bambu":
                    return self._json({"ok": False, "error": "自动发现只支持拓竹（SSDP 1990/2021）"}, 400)
                found = s.client.discover(timeout=float(q.get("timeout") or 4))
                hit = []
                for f in found:
                    if not f.get("sn"):
                        continue
                    save_override(f"bambu:{f['sn']}", {"ip": f["ip"]})
                    hit.append(f)
                devs = s.refresh_devices()
                return self._json({"ok": True, "found": hit, "devices": devs})
            if u.path == "/api/snapshot":
                sn = q.get("sn", "")
                s = self._session_for_sn(sn)
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                jpg = s.frame_source(sn).frame(timeout=15)
                # thumb=1: 返回缩小压缩的 JPEG，专供前端"探测是否有画面"用。
                # 公网转发大图较慢，缩略图可降到几 KB，避免前端超时误判。
                if q.get("thumb") in ("1", "true", "yes"):
                    try:
                        from PIL import Image
                        import io as _io
                        _im = Image.open(_io.BytesIO(jpg)).convert("RGB")
                        _im.thumbnail((320, 200))
                        _buf = _io.BytesIO()
                        _im.save(_buf, format="JPEG", quality=30, optimize=True)
                        jpg = _buf.getvalue()
                    except Exception:
                        pass
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self._cors()
                self.end_headers()
                self.wfile.write(jpg)
                return
            if u.path == "/api/stream":
                sn = q.get("sn", "")
                s = self._session_for_sn(sn)
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                src = s.frame_source(sn)
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self._cors()
                self.end_headers()
                try:
                    for chunk in src.mjpeg():
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if not self._serve_static(u.path):
                return self._json({"ok": False, "error": "not found"}, 404)
        except (FFError, BambuError, CameraError) as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            traceback.print_exc()
            return self._json({"ok": False, "error": f"内部错误: {exc}"}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/api/autoguard/config":
                b = self._body()
                cfg = ag_save_cfg(b if isinstance(b, dict) else {})
                ag_log("守护配置已更新（%s）" % ("开启" if cfg.get("enabled") else "关闭"))
                return self._json({"ok": True, "config": cfg})
            if u.path == "/api/screencap/region":
                # 校准官方客户端摄像机区域：body {left,top,right,bottom} 为 0-1 比例
                if screencap is None:
                    return self._json({"ok": False, "error": "画面组件不可用：" + _SCREENCAPERR}, 400)
                b = self._body()
                try:
                    region = tuple(float(b[k]) for k in ("left", "top", "right", "bottom"))
                    if not (0 <= region[0] < region[2] <= 1 and 0 <= region[1] < region[3] <= 1):
                        raise ValueError("比例须满足 0<=left<right<=1 且 0<=top<bottom<=1")
                    screencap.get_capture().set_region(*region)
                    return self._json({"ok": True, "region_ratio": list(region)})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 400)
            if u.path == "/api/screencap/auto-resume":
                # 开关：视频暂停时是否自动点击续播
                if screencap is None:
                    return self._json({"ok": False, "error": "画面组件不可用：" + _SCREENCAPERR}, 400)
                b = self._body()
                enabled = bool(b.get("enabled", True)) if isinstance(b, dict) else True
                screencap.set_auto_resume(enabled)
                return self._json({"ok": True, "auto_resume": enabled})
            if u.path == "/api/login":
                return self._login()
            if u.path == "/api/logout":
                _b = self._body()
                b = _b if isinstance(_b, dict) else {}
                want_all = bool(b.get("all")) or (b.get("brand") or "").lower() == "all"
                brand = (b.get("brand") or "").strip().lower()
                if brand == "all":
                    brand = ""
                if not want_all and brand not in ("flashforge", "bambu"):
                    # 未指定品牌：按当前 sid 归属推断；都没有则全退
                    cur = self._session()
                    brand = cur.brand if cur else ""
                if want_all:
                    brand = ""
                if brand in ("flashforge", "bambu"):
                    with SESSIONS_LOCK:
                        SESSIONS.pop(brand, None)
                    clear_login(brand)
                    token_cls = BambuCloud if brand == "bambu" else FlashForgeCloud
                    st = getattr(token_cls, "STATE", None)
                    try:
                        if st and os.path.exists(st):
                            os.remove(st)
                    except Exception:
                        pass
                else:
                    with SESSIONS_LOCK:
                        SESSIONS.clear()
                    clear_login()
                    for st in (getattr(BambuCloud, "STATE", None), getattr(FlashForgeCloud, "STATE", None)):
                        try:
                            if st and os.path.exists(st):
                                os.remove(st)
                        except Exception:
                            pass
                return self._json({"ok": True})
            if u.path == "/api/device":
                b = self._body()
                sn = (b.get("sn") or "").strip()
                s = self._session_for_sn(sn)
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                key = f"{s.brand}:{sn}"
                save_override(key, {"ip": b.get("ip", ""), "access_code": b.get("access_code", "")})
                s.refresh_devices()
                return self._json({"ok": True, "devices": all_devices(refresh=False)})
            if u.path == "/api/ctl":
                b = self._body()
                sn = (b.get("sn") or "").strip()
                s = self._session_for_sn(sn)
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                action = b.get("action")
                # 拓竹暂停/停止通过官方客户端界面按钮完成。
                # 仅 pause/resume/stop 走点击；其它动作仍走原 MQTT 通道。
                if s.brand == "bambu" and action in ("pause", "resume", "stop") and screencap is not None:
                    res = screencap.control_click(action)
                    return self._json({"ok": bool(res.get("ok")),
                                       "result": res,
                                       "error": "" if res.get("ok") else res.get("msg")})
                return self._json({"ok": True, "result": s.ctl(sn, action)})
            if u.path == "/api/light":
                b = self._body()
                sn = (b.get("sn") or "").strip()
                s = self._session_for_sn(sn)
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                return self._json({"ok": True, "result": s.light(sn, bool(b.get("on")))})
            if u.path == "/api/print":
                sn = (q.get("sn") or "").strip()
                s = self._session_for_sn(sn)
                if not s:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                return self._print(s, q)
            if u.path == "/api/detect":
                b = self._body()
                img = b.get("image", "")
                if not img:
                    return self._json({"ok": False, "error": "缺少 image"}, 400)
                # 本地初筛（失败返回 ok:false，前端据此降级到云端）
                # threshold：灵敏度阈值 0-100，前端可调；缺省 75
                try:
                    threshold = int(b.get("threshold", DEFAULT_THRESHOLD))
                except (TypeError, ValueError):
                    threshold = DEFAULT_THRESHOLD
                threshold = max(1, min(99, threshold))
                return self._json({"ok": True, "result": local_detect(img, b.get("brand", ""), threshold)})
            return self._json({"ok": False, "error": "not found"}, 404)
        except (FFError, BambuError, CameraError) as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            traceback.print_exc()
            return self._json({"ok": False, "error": f"内部错误: {exc}"}, 500)

    # ---------- 业务 ---------- #
    def _login(self):
        b = self._body()
        brand = (b.get("brand") or "flashforge").lower()
        account = (b.get("account") or "").strip()
        password = b.get("password") or ""
        region = (b.get("region") or "auto").lower()
        code_in = (b.get("code") or "").strip()
        reuse = brand == "bambu" and not account and not password and not code_in
        if not reuse and (not account or (not password and not (brand == "bambu" and code_in))):
            return self._json({"ok": False, "error": "填「账号 + 密码」；拓竹也可以填「账号 + 短信验证码」"}, 400)
        sess = Session(brand, account)
        if brand == "flashforge":
            c = FlashForgeCloud(env=region if region in ("cn", "global") else "global")
            info = c.login_auto(account, password)
            sess.client = c
        elif brand == "bambu":
            c = BambuCloud(region=region)
            code = (b.get("code") or "").strip()
            if reuse:
                # 验证码是一次性的：上次登录成功后已落盘，直接复用
                if not c.load_state():
                    return self._json({"ok": False, "error": "没有缓存的登录态，请填账号 + 验证码登录一次"}, 400)
                prof = c._request("GET", "user-service/my/profile")   # 顺便验证 token 还有效
                if not c.uid:
                    c.uid = str(prof.get("uid") or "")
                    c._save_state()
                account = c.account or account
                info = {"region": c.region, "uid": c.uid, "mode": "reuse"}
            elif code:
                # 验证码登录：先在官方 App 里点「获取验证码」，把 6 位码带进来
                info = c.login_sms(account, code, region=region)
            else:
                info = c.login(account, password, region=region)
            sess.client = c
        else:
            return self._json({"ok": False, "error": f"不支持的品牌 {brand}"}, 400)
        devs = sess.refresh_devices()
        # 登录态持久化：复用固定 sid + 落盘凭据，bridge 重启/换设备后自动恢复
        sess.sid = brand_sid(brand)
        saved_account = account or getattr(sess.client, "account", "") or ""
        save_login(brand, saved_account, region)
        with SESSIONS_LOCK:
            SESSIONS[brand] = sess                 # 只替换同品牌会话，另一品牌不动
        # 返回合并后的两品牌设备，前端一次拿到完整列表
        merged = all_devices(refresh=False)
        return self._json({"ok": True, "sid": sess.sid, "brand": brand,
                           "region": info, "devices": merged})

    def _print(self, sess: Session, q: Dict[str, str]):
        sn = q.get("sn") or ""
        fname = self.headers.get("X-Filename") or "upload.3mf"
        fname = re.sub(r"[^\w.\-\u4e00-\u9fa5]", "_", fname)
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return self._json({"ok": False, "error": "没有收到文件"}, 400)
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        tmp = UPLOAD_DIR / f"{uuid.uuid4().hex[:8]}-{fname}"
        remain = n
        with open(tmp, "wb") as fh:
            while remain > 0:
                chunk = self.rfile.read(min(1 << 20, remain))
                if not chunk:
                    break
                fh.write(chunk)
                remain -= len(chunk)
        try:
            res = sess.print_file(sn, str(tmp))
            return self._json({"ok": True, "result": res})
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# 公网隧道：用 Windows 自带 ssh 连 localhost.run，把本机 bridge 暴露到公网。
# exe 打开云页面时带 ?reg=<公网URL>，云页面写入注册表 → 任意设备自动连接。
TUNNEL_PROC: "Optional[subprocess.Popen]" = None
# 隧道运行状态（供守护线程与前端读取）
TUNNEL_STATE: Dict[str, Any] = {
    "url": "", "ok": False, "reconnects": 0, "last_check": 0.0, "enabled": False,
    "established_at": 0.0,   # 隧道建立时刻，冷启动宽限期用
    "ssh_started_at": 0.0,   # 当前 SSH 进程启动时刻，识别孤儿进程
    "last_ok": 0.0,          # 最近一次公网探测成功时刻，长期无成功强制重连
    "gen": 0,                # SSH 进程代际，防止旧进程的迟到输出覆盖新状态
}
TUNNEL_STOP = threading.Event()

# localhost.run 免费线路冷启动/高峰可能要 8~15s 才响应，8s 超时会稳定误判为掉线，
# 导致每 60s 就换一次域名（实测刷了 30+ 次）。放宽超时 + 冷启动宽限 + 进程存活优先。
PROBE_TIMEOUT = 25           # 单次探测超时（秒）
ESTABLISH_GRACE = 60         # 隧道建立后多少秒内不因探测失败而重连
FAIL_THRESHOLD = 3           # 连续失败几次才重连
URL_APPLY_TIMEOUT = 120      # SSH 存活但这么久还没拿到 URL → 判定孤儿，强制重连
STALE_TUNNEL_TIMEOUT = 300   # 公网探测超过这么久没成功过 → 强制重连


def _probe_url(url: str, timeout: int = PROBE_TIMEOUT) -> bool:
    """探测公网隧道是否把请求转发到本机 bridge。"""
    if not url:
        return False
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


# 云数据库注册表：服务端直接写，彻底不依赖浏览器/前端轮询。
# 网关路径与鉴权头与 WorkBuddy Cloud SDK 一致（见 index.global.js）：
#   POST {origin}/.cloud/database/rest/bridge_tunnel
#   header: x-wb-webapp-access-key = publishableKey
PUBLISHABLE_KEY = os.environ.get(
    "SPG_PUBLISHABLE_KEY",
    "__PUBLISHABLE_KEY__",
)
REGISTERED_TUNNEL = ""   # 最近一次成功写入注册表的地址，避免重复写


def _register_tunnel_url(url: str, cloud_url: str) -> None:
    """服务端直接把隧道地址 upsert 到云数据库，不再开浏览器。

    此前每次隧道重连都 webbrowser.open 一个新标签 → 堆积上百个 Edge 标签；
    改为靠前端轮询又会在"页面没开着"时无法同步。服务端直写是唯一可靠路径。
    """
    global REGISTERED_TUNNEL
    if not (cloud_url and url):
        return
    url = url.rstrip("/")
    if url == REGISTERED_TUNNEL:
        return
    try:
        origin = f"{urlparse(cloud_url).scheme}://{urlparse(cloud_url).netloc}"
        gw = origin + "/.cloud/database/rest/bridge_tunnel"
        payload = json.dumps([{
            "client_id": "home",
            "tunnel_url": url,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z",
        }]).encode("utf-8")
        req = urllib.request.Request(
            gw, data=payload, method="POST",
            headers={
                "x-wb-webapp-access-key": PUBLISHABLE_KEY,
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status in (200, 201, 204):
                REGISTERED_TUNNEL = url
                print(f"   ✅ 公网地址已写入云端注册表: {url}")
            else:
                print(f"   ⚠ 注册表写入返回 HTTP {resp.status}")
    except Exception as e:
        print(f"   ⚠ 注册表写入失败: {e}")
        print(f"   可手动打开: {cloud_url}{'&' if '?' in cloud_url else '?'}reg={url}")


def start_tunnel(local_port: int, cloud_url: str, announce: bool = True) -> None:
    global TUNNEL_PROC
    TUNNEL_STATE["enabled"] = True
    ssh = shutil.which("ssh")
    if not ssh:
        # Windows 自带 OpenSSH 不一定在 PATH，兜底常见路径
        for _p in (os.path.expandvars(r"%WINDIR%\System32\OpenSSH\ssh.exe"),
                   r"C:\Windows\System32\OpenSSH\ssh.exe"):
            if os.path.isfile(_p):
                ssh = _p
                break
    if not ssh:
        print("   ⚠ 没找到 ssh，跳过公网隧道（仅局域网可用）", flush=True)
        return
    known_hosts = str(Path(tempfile.gettempdir()) / "spg_known_hosts")
    cmd = [ssh, "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={known_hosts}",
           "-o", "ServerAliveInterval=30", "-o", "ExitOnForwardFailure=yes",
           "-R", f"80:127.0.0.1:{local_port}", "nokey@localhost.run"]
    try:
        TUNNEL_PROC = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    except Exception as exc:
        print(f"   ⚠ 启动隧道失败: {exc}")
        return

    # 记录本代 SSH 的启动时刻与代际；旧进程的迟到输出不得覆盖新进程状态。
    TUNNEL_STATE["ssh_started_at"] = time.time()
    TUNNEL_STATE["gen"] = TUNNEL_STATE["gen"] + 1
    gen = TUNNEL_STATE["gen"]
    proc = TUNNEL_PROC  # 锁定本代进程，避免读到后续重连的新进程

    def _watch() -> None:
        import re as _re
        opened = False
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            if TUNNEL_STATE["gen"] != gen:
                return  # 已被新代 SSH 取代，丢弃旧输出
            m = _re.search(r"(https://[a-z0-9.-]+\.lhr\.life)", line)
            if m and not opened:
                opened = True
                tunnel_url = m.group(1)
                TUNNEL_STATE["url"] = tunnel_url
                TUNNEL_STATE["ok"] = True
                TUNNEL_STATE["established_at"] = time.time()
                TUNNEL_STATE["last_ok"] = time.time()
                print(f"   ✅ 公网隧道已建立: {tunnel_url}")
                if announce and cloud_url:
                    print("   正在同步地址到云端注册表…")
                    _register_tunnel_url(tunnel_url, cloud_url)
        if not opened and TUNNEL_STATE["gen"] == gen:
            TUNNEL_STATE["ok"] = False
            print("   ⚠ 隧道未返回公网地址，检查网络后重启本程序")

    threading.Thread(target=_watch, daemon=True).start()


def tunnel_guard(local_port: int, cloud_url: str, interval: int = 30) -> None:
    """守护线程：定期探测隧道，掉线自动重连并重注册。永不退出（除非 TUNNEL_STOP）。"""
    global TUNNEL_PROC
    # 等首条隧道建立（免费线路拥堵时可能要 30~55s，放宽到 120s）
    deadline = time.time() + 120
    while not TUNNEL_STOP.is_set() and not TUNNEL_STATE["url"] and time.time() < deadline:
        time.sleep(1)
    print("   🛡 隧道守护已启动（每 %ds 自检，掉线自动重连）" % interval)

    def _force_reconnect(reason: str) -> None:
        """强制换掉当前 SSH 进程：用于孤儿进程/长期不可达等软卡死场景。"""
        print(f"   🔄 强制重连隧道（{reason}）")
        if TUNNEL_PROC is not None:
            try:
                TUNNEL_PROC.terminate()
            except Exception:
                pass
        TUNNEL_STATE["url"] = ""
        TUNNEL_STATE["established_at"] = 0.0
        TUNNEL_STATE["ssh_started_at"] = 0.0
        TUNNEL_STATE["last_ok"] = 0.0
        TUNNEL_STATE["ok"] = False
        TUNNEL_STATE["reconnects"] += 1

    consecutive_fail = 0
    while not TUNNEL_STOP.is_set():
        TUNNEL_STOP.wait(interval)
        if TUNNEL_STOP.is_set():
            break
        now = time.time()
        TUNNEL_STATE["last_check"] = now
        url = TUNNEL_STATE["url"]

        # 进程是否已退出（真正的掉线信号）
        proc_dead = TUNNEL_PROC is None or TUNNEL_PROC.poll() is not None

        # 硬性兜底（关键）：SSH 进程活着，但 localhost.run 侧已无转发时，
        # 旧逻辑会把「有进程没地址」当成"申请中"永久等待，永不重连。
        # 这里按进程启动时刻/最近成功时刻设上限，超时即强杀重连。
        if not proc_dead and TUNNEL_STATE["ssh_started_at"] > 0:
            if not url and now - TUNNEL_STATE["ssh_started_at"] > URL_APPLY_TIMEOUT:
                _force_reconnect(f"SSH 存活 {int(now - TUNNEL_STATE['ssh_started_at'])}s 仍未拿到地址")
                time.sleep(2)
                start_tunnel(local_port, cloud_url, announce=True)
                consecutive_fail = 0
                continue
            if TUNNEL_STATE["last_ok"] and now - TUNNEL_STATE["last_ok"] > STALE_TUNNEL_TIMEOUT:
                _force_reconnect(f"公网已 {int(now - TUNNEL_STATE['last_ok'])}s 未连通")
                time.sleep(2)
                start_tunnel(local_port, cloud_url, announce=True)
                consecutive_fail = 0
                continue

        if proc_dead:
            # SSH 进程死了，无需探测，直接计入失败
            reachable = False
            reason = "SSH 进程已退出"
        else:
            # 进程还活着但探测超时：多半是 localhost.run 线路慢，先探测（放宽超时）
            reachable = _probe_url(url) if url else False
            reason = "公网探测超时（线路慢或暂时不可达）"

        # 冷启动宽限：隧道刚建立 GRACE 秒内且 SSH 进程仍活着，不因探测失败而重连。
        # localhost.run 首次请求常要 8~15s，旧逻辑每 60s 重连一次会疯狂刷域名。
        in_grace = (TUNNEL_STATE["established_at"] > 0 and
                    time.time() - TUNNEL_STATE["established_at"] < ESTABLISH_GRACE)

        # 隧道申请中：SSH 进程还活着但尚未分配地址（localhost.run 免费线路拥堵时
        # 可能要 30~55s 才给出 URL）。此时绝不能因"探测失败"重连，否则会在地址
        # 快出来时把它掐断，陷入"申请→掐断→再申请"死循环。
        if not proc_dead and not url:
            TUNNEL_STATE["ok"] = False
            consecutive_fail = 0
            print("   ⏳ 隧道地址申请中（免费线路较慢），继续等待，不重连")
            continue

        if proc_dead or not reachable:
            if not proc_dead and in_grace:
                # 宽限期内只标注可疑，不累计失败、不重连
                if TUNNEL_STATE["ok"]:
                    print(f"   ⏳ 隧道冷启动宽限中（{int(ESTABLISH_GRACE - (time.time() - TUNNEL_STATE['established_at']))}s），暂不判定掉线")
                    TUNNEL_STATE["ok"] = False
                continue
            consecutive_fail += 1
            TUNNEL_STATE["ok"] = False
            print(f"   ⚠ 隧道自检失败（第 {consecutive_fail}/{FAIL_THRESHOLD} 次）：{reason}")
            if consecutive_fail >= FAIL_THRESHOLD:
                _force_reconnect(f"连续 {consecutive_fail} 次自检失败")
                time.sleep(2)
                # 重连：重新注册新地址到云端（云页面另有 20s 主动同步做双保险）
                start_tunnel(local_port, cloud_url, announce=True)
                consecutive_fail = 0
        else:
            if consecutive_fail:
                print("   ✅ 隧道恢复正常")
            consecutive_fail = 0
            TUNNEL_STATE["ok"] = True
            TUNNEL_STATE["last_ok"] = now


# --------------------------------------------------------------------------- #
# 桥端自动守护（计划任务）：状态轮询 → 打印中自动 AI 轮巡 → 连续异常告警/暂停
# 配置落盘 ~/.spaghetti-guard/autoguard.json，网页关掉也照常运行
# --------------------------------------------------------------------------- #
AG_CFG_FILE = Path(os.path.expanduser("~")) / ".spaghetti-guard" / "autoguard.json"
AG_DEFAULT: Dict[str, Any] = {
    "enabled": False, "poll": 30, "interval": 30, "threshold": 60,
    "streak": 3, "autoPause": False, "devSens": {}, "devices": [],
}
AG_STATE: Dict[str, Any] = {"running": False, "devices": {}, "logs": [], "last_tick": 0}
AG_LOCK = threading.Lock()


def ag_log(msg: str) -> None:
    with AG_LOCK:
        AG_STATE["logs"].insert(0, {"t": time.time(), "msg": msg})
        del AG_STATE["logs"][60:]


def ag_load_cfg() -> Dict[str, Any]:
    try:
        d = json.loads(AG_CFG_FILE.read_text(encoding="utf-8"))
        out = dict(AG_DEFAULT)
        out.update(d if isinstance(d, dict) else {})
        return out
    except Exception:
        return dict(AG_DEFAULT)


def ag_save_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(AG_DEFAULT)
    for k in AG_DEFAULT:
        if k in cfg:
            out[k] = cfg[k]
    # 画面/状态查询都别太频繁：下限统一 30 秒（兼容旧配置里的小值）
    try:
        out["interval"] = max(30, float(out.get("interval") or 30))
    except (TypeError, ValueError):
        out["interval"] = 30
    try:
        out["poll"] = max(30, float(out.get("poll") or 30))
    except (TypeError, ValueError):
        out["poll"] = 30
    try:
        AG_CFG_FILE.parent.mkdir(parents=True, exist_ok=True)
        AG_CFG_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        ag_log("保存守护配置失败：" + str(e))
    return out


def ag_sens(cfg: Dict[str, Any], sn: str) -> int:
    ov = (cfg.get("devSens") or {}).get(sn) or {}
    return int(ov.get("localSens") or cfg.get("threshold") or 60)


class AutoGuard(threading.Thread):
    """后台守护：打印中自动启停 AI 检测轮巡（网页关闭后依然运行）。"""

    def __init__(self) -> None:
        super().__init__(daemon=True, name="autoguard")
        self.active: Dict[str, Dict[str, Any]] = {}

    def run(self) -> None:
        AG_STATE["running"] = True
        ag_log("桥端自动守护已启动")
        while True:
            cfg = ag_load_cfg()
            if not cfg.get("enabled"):
                if self.active:
                    for sn in list(self.active):
                        self._stop_dev(sn, "守护已关闭")
                time.sleep(2)
                continue
            try:
                self._tick(cfg)
            except Exception as e:
                ag_log("守护轮询异常：" + str(e)[:160])
            time.sleep(max(30, float(cfg.get("poll") or 30)))

    def _tick(self, cfg: Dict[str, Any]) -> None:
        AG_STATE["last_tick"] = time.time()
        with SESSIONS_LOCK:
            sessions = list(SESSIONS.values())
        watch = set(cfg.get("devices") or [])
        seen: set = set()
        for s in sessions:
            try:
                devs = list(s.devices.values()) if getattr(s, "devices", None) else s.refresh_devices()
            except Exception:
                continue
            for d in devs:
                sn = d.get("sn") if isinstance(d, dict) else ""
                if not sn or (watch and sn not in watch):
                    continue
                seen.add(sn)
                try:
                    st = s.status(sn) or {}
                except Exception:
                    continue
                state = st.get("state") or "unknown"
                printing = state == "printing"
                rt = self.active.get(sn)
                if printing and not rt:
                    self.active[sn] = {"brand": s.brand, "last_detect": 0.0, "streak": 0,
                                       "last_result": "", "start": time.time()}
                    ag_log("▶ %s 开始打印，自动启动检测轮巡" % (d.get("name") or sn))
                elif not printing and rt:
                    self._stop_dev(sn, "打印已结束")
                if sn in self.active:
                    rt = self.active[sn]
                    AG_STATE["devices"][sn] = {
                        "name": d.get("name") or sn, "state": state,
                        "progress": st.get("progress"), "monitoring": True,
                        "last_detect": rt["last_detect"], "streak": rt["streak"],
                        "last_result": rt["last_result"],
                    }
                    self._detect_if_due(sn, s, cfg)
        for sn in list(AG_STATE["devices"]):
            if sn not in seen:
                if sn in self.active:
                    self._stop_dev(sn, "设备离线")
                AG_STATE["devices"].pop(sn, None)

    def _stop_dev(self, sn: str, why: str) -> None:
        self.active.pop(sn, None)
        rt = AG_STATE["devices"].get(sn)
        if rt:
            rt["monitoring"] = False
        ag_log("⏹ %s %s，停止检测轮巡" % (sn, why))

    def _detect_if_due(self, sn: str, s: Any, cfg: Dict[str, Any]) -> None:
        rt = self.active.get(sn)
        if not rt:
            return
        now = time.time()
        # 实时画面抓取较慢：AI 检测轮巡下限 30 秒，防止过快空转/重复取流
        if now - rt["last_detect"] < max(30, float(cfg.get("interval") or 30)):
            return
        rt["last_detect"] = now
        try:
            jpg = s.frame_source(sn).frame(timeout=12)
            data_url = "data:image/jpeg;base64," + base64.b64encode(jpg).decode()
            r = local_detect(data_url, s.brand, ag_sens(cfg, sn))
            level, conf = r.get("level"), float(r.get("confidence") or 0)
            bad = level == "failed" or (level == "suspect" and conf >= float(cfg.get("threshold") or 60))
            rt["streak"] = rt["streak"] + 1 if bad else 0
            rt["last_result"] = "%s %.0f%%" % (level, conf)
            if sn in AG_STATE["devices"]:
                AG_STATE["devices"][sn]["last_result"] = rt["last_result"]
                AG_STATE["devices"][sn]["streak"] = rt["streak"]
            need = int(cfg.get("streak") or 3)
            ag_log("%s 检测 %s · 连续异常 %d/%d" % (sn, rt["last_result"], rt["streak"], need))
            if rt["streak"] >= need:
                rt["streak"] = 0
                if cfg.get("autoPause"):
                    try:
                        s.ctl(sn, "pause")
                        ag_log("🛑 %s 已自动暂停打印" % sn)
                    except Exception as e:
                        ag_log("自动暂停失败：" + str(e)[:120])
                else:
                    ag_log("⚠️ %s 连续异常达标，请查看画面（自动暂停未开启）" % sn)
        except Exception as e:
            rt["last_result"] = "失败：" + str(e)[:70]


def _ensure_nexus() -> None:
    """后台自动拉起 NexusAI 轻量检测器（8002）。用外部 python3.exe 执行启动脚本，
    脚本负责启动 NexusAI.exe 并点击 Qt 界面的 Start 按钮。失败不影响 Bridge 主功能（会降级 Ollama）。"""
    import glob
    candidates = [
        os.environ.get("SPG_NEXUS_START", ""),
        os.path.join(os.path.expanduser("~"), "spaghetti-nexus-full", "start_nexus.py"),
        os.path.join(os.path.expanduser("~"), "spaghetti-nexus", "start_nexus.py"),
    ]
    script = next((p for p in candidates if p and os.path.isfile(p)), "")
    if not script:
        print("[nexus] 未找到 start_nexus.py，本地检测将用 Ollama 兜底", flush=True)
        return
    pys = [
        os.path.join(os.path.expanduser("~"), ".workbuddy", "binaries", "python", "versions", "3.13.12", "python3.exe"),
        "python3", "python",
    ]
    py = next((p for p in pys if (os.path.isfile(p) if os.path.sep in p else True)), None)
    if not py:
        print("[nexus] 未找到 python 解释器，跳过自动启动", flush=True)
        return
    try:
        subprocess.Popen([py, script],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("[nexus] 已在后台拉起轻量检测服务", flush=True)
    except Exception as e:
        print("[nexus] 自动启动失败（将用 Ollama 兜底）：%s" % e, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="炒面守望者 云账号桥接服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--cloud-url",
                    default="__CLOUD_PAGE_URL__",
                    help="云页面地址，隧道建立后带 reg 参数打开它完成自动连接")
    ap.add_argument("--no-tunnel", action="store_true", help="不开公网隧道（仅局域网）")
    args = ap.parse_args()

    mimetypes.add_type("application/javascript", ".js")
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    srv.verbose = args.verbose                       # type: ignore[attr-defined]
    url = f"http://127.0.0.1:{args.port}/"
    print(f"🍜 炒面守望者 Bridge 已启动: {url}")
    # 启动时自动拉起 NexusAI 轻量检测服务（本地检测首选，比 3B VLM 省内存）
    if os.environ.get("SPG_NO_NEXUS") != "1":
        threading.Thread(target=_ensure_nexus, daemon=True).start()
    # 启动时恢复上次登录态（token 由各 client 落盘），网页连上即可见设备
    restore_session()

    # 桥端自动守护（计划任务）：打印中自动 AI 轮巡，网页关闭也照常运行
    AutoGuard().start()

    # 画面保活：官方客户端视频暂停时后台自动续播，不依赖网页取流
    if screencap is not None:
        try:
            screencap.start_keepalive()
        except Exception as _ke:
            print("[screencap] 保活线程启动失败:", _ke)

    # 公网隧道 + 云页面自注册（默认开启）
    tunnel_mode = not args.no_tunnel and bool(args.cloud_url)
    if tunnel_mode:
        print("   正在建立公网隧道（首次约需 5-10 秒）…")
        cloud = args.cloud_url.rstrip("/")
        start_tunnel(args.port, cloud)
        # 启动守护线程：掉线自动重连
        threading.Thread(target=tunnel_guard, args=(args.port, cloud, 30), daemon=True).start()
    elif not args.no_browser:
        def _open() -> None:
            time.sleep(1.0)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nshutdown…")
    finally:
        HUB.close_all()
        TUNNEL_STOP.set()
        if TUNNEL_PROC is not None:
            try:
                TUNNEL_PROC.terminate()
            except Exception:
                pass
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
