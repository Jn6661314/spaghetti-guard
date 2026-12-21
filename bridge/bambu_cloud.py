#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拓竹 Bambu 云账号客户端（对接官方 Bambu Handy 云接口）

静态证据（APK 字符串 / 官方页面）：
  base    https://api.bambulab.com/v1/          （中国区 https://api.bambulab.cn/）
  登录    POST {base}/user-service/user/login   body {"account","password"}
  刷新    POST {base}/user-service/user/refreshtoken
  设备    GET  {base}/iot-service/api/user/bind  → devices[]（含 dev_id / dev_access_code）
  MQTT    ssl://us.mqtl.bambulab.com:8883 / ssl://cn.mqtt.bambulab.com:8883
          用户名 u_<uid>，密码 = accessToken，订阅 device/<sn>/report，发布 device/<sn>/request
  摄像头  局域网 rtsps://bblp:<access_code>@<ip>:322/streaming/live/1（App 内由 libvlc 播放）
          云端远程画面走 Agora RTC / TUTK P2P（浏览器无法直接复刻，需走局域网）

真机实测状态：登录接口连通性已实测（错误账号返回 {"code":1,"error":"Incorrect account or password."}），
成功链路与 MQTT 需你自己的拓竹账号验证。
"""
from __future__ import annotations

import base64
import json
import os
import random
import socket
import ssl
import string
import struct
import threading
import time
from ftplib import FTP_TLS
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

BASES = {
    "global": "https://api.bambulab.com/v1",
    "cn": "https://api.bambulab.cn/v1",
}
MQTT_HOSTS = {
    "global": "us.mqtt.bambulab.com",
    "cn": "cn.mqtt.bambulab.com",
}
UA = "BambuHandy/4.6.1 (Android 14)"
STATE_CN = {
    "IDLE": "idle", "PREPARE": "printing", "RUNNING": "printing",
    "PAUSE": "paused", "FINISH": "finished", "FAILED": "error", "SLICING": "printing",
}


class BambuError(RuntimeError):
    pass


def _jwt_payload(token: str) -> Dict[str, Any]:
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return {}


# 系列 → 取画面通道：X1/P2S/H2 系走 rtsps:322；P1P/P1S/A1/A1 mini/A2L 走 6000 端口私有 JPEG 协议
RTSP_FAMILIES = ("X1", "X2", "P2S", "H2", "P2P")


def camera_mode(model: str = "", sn: str = "") -> str:
    m = (model or "").upper()
    if any(m.startswith(f) for f in RTSP_FAMILIES):
        return "rtsp"
    if not m and sn:                       # 没有型号时靠序列号前缀兜底
        pre = sn[:3].upper()
        if pre in ("01P", "01S", "030", "039", "26A"):
            return "jpeg6000"
    return "jpeg6000"


class BambuCloud:
    def __init__(self, region: str = "auto"):
        self.region = region if region in BASES else "global"
        self.base = BASES[self.region]
        self.session = requests.Session()
        self.access_token = ""
        self.refresh_token = ""
        self.uid = ""
        self.account = ""
        self._mqtt: Optional[Any] = None
        self._mqtt_sn: Optional[str] = None
        self._report: Dict[str, Any] = {}
        self._lock = threading.Lock()

    # ---------------- 基础设施 ---------------- #
    def _headers(self, with_token: bool = True) -> Dict[str, str]:
        h = {
            "User-Agent": UA,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-BBL-Client-Name": "Bambu Handy",
            "X-BBL-Client-Type": "handy",
            "X-BBL-Client-Version": "04.06.01.00",
            "X-BBL-Language": "zh-CN",
            "X-BBL-OS-Type": "android",
        }
        if with_token:
            h["Authorization"] = f"Bearer {self.access_token}"
        return h

    def _request(self, method: str, path: str, _tries: int = 3, **kw) -> Any:
        url = path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"
        kw.setdefault("timeout", 30)
        kw.setdefault("headers", self._headers())
        last: Optional[Exception] = None
        for i in range(_tries):
            try:
                r = self.session.request(method, url, **kw)
                break
            except Exception as exc:                 # 拓竹网关偶发 503/断连，重试
                last = exc
                time.sleep(1.2 * (i + 1))
        else:
            raise BambuError(f"网络失败: {last}")
        try:
            body = r.json()
        except Exception:
            body = {"_text": r.text[:400]}
        if r.status_code >= 500 and _tries > 1:
            time.sleep(1.2)
            return self._request(method, path, _tries=_tries - 1, **kw)
        if r.status_code >= 400:
            msg = body.get("error") or body.get("message") or body.get("_text") or ""
            raise BambuError(f"HTTP {r.status_code}: {msg}")
        return body

    # ---------------- 登录 ---------------- #
    # ---------------- 登录态落盘（验证码是一次性的，登录成功必须立刻记住） ---------------- #
    STATE = os.path.join(os.path.expanduser("~"), ".spaghetti-guard", "bambu_session.json")

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.STATE), exist_ok=True)
            with open(self.STATE, "w", encoding="utf-8") as fh:
                json.dump({"region": self.region, "access_token": self.access_token,
                           "refresh_token": self.refresh_token, "uid": self.uid,
                           "account": self.account, "ts": time.time()}, fh)
            os.chmod(self.STATE, 0o600)
        except Exception:
            pass

    def load_state(self) -> bool:
        try:
            with open(self.STATE, encoding="utf-8") as fh:
                st = json.load(fh)
        except Exception:
            return False
        if not st.get("access_token"):
            return False
        self.region = st.get("region") or self.region
        self.base = BASES[self.region]
        self.access_token = st["access_token"]
        self.refresh_token = st.get("refresh_token") or ""
        self.uid = st.get("uid") or ""
        self.account = st.get("account") or ""
        return True

    def login(self, account: str, password: str, region: str = "auto") -> Dict[str, Any]:
        regions = [region] if region in BASES else ["global", "cn"]
        last: Optional[Exception] = None
        for reg in regions:
            self.region, self.base = reg, BASES[reg]
            try:
                body = self._request("POST", "user-service/user/login",
                                     json={"account": account, "password": password},
                                     headers=self._headers(with_token=False))
            except BambuError as exc:
                last = exc
                continue
            token = body.get("accessToken") or body.get("token") or ""
            if not token:
                last = BambuError(f"登录响应里没有 accessToken: {str(body)[:200]}")
                continue
            self.access_token = token
            self.refresh_token = body.get("refreshToken") or ""
            self.account = account
            claims = _jwt_payload(token)
            self.uid = str(claims.get("uid") or claims.get("user_id") or claims.get("sub")
                           or body.get("uid") or "")
            self._save_state()
            return {"region": reg, "uid": self.uid,
                    "expires_in": body.get("expiresIn") or body.get("expires_in")}
        raise last or BambuError("登录失败")

    def login_sms(self, account: str, code: str, region: str = "auto") -> Dict[str, Any]:
        """手机号 / 邮箱 + 验证码登录（Bambu Handy 的 signuporlogin）。
        验证码要在官方 App 里点「获取验证码」自己拿——直接调 sendsmscode 会被风控拦（400/503）。"""
        regions = [region] if region in BASES else ["cn", "global"]  # auto: 先国内区（与界面描述一致）
        last: Optional[Exception] = None
        for reg in regions:
            self.region, self.base = reg, BASES[reg]
            try:
                body = self._request("POST", "user-service/user/signuporlogin",
                                     json={"account": account, "code": code},
                                     headers=self._headers(with_token=False))
            except BambuError as exc:
                last = exc
                # 验证码与申请它的区服绑定：在 A 区申请却发到 B 区，
                # 服务端同样回「验证码不存在或已过期」。必须继续尝试另一个区，
                # 不能因错误文案含“验证码”就提前中止（否则永远到不了正确的区）。
                continue
            token = body.get("accessToken") or body.get("token") or ""
            if not token:
                last = BambuError(f"验证码登录响应没有 accessToken: {str(body)[:200]}")
                continue
            self.access_token = token
            self.refresh_token = body.get("refreshToken") or ""
            self.account = account
            claims = _jwt_payload(token)
            self.uid = str(claims.get("uid") or claims.get("user_id") or claims.get("sub")
                           or body.get("uid") or "")
            self._save_state()
            return {"region": reg, "uid": self.uid, "mode": "sms"}
        raise BambuError(
            f"{last}。请确认验证码是在对应区域的 Bambu Handy 里申请的"
            f"（已尝试区域：{'/'.join(regions)}），或改用「账号 + 密码」登录"
        )

    def refresh(self) -> bool:
        if not self.refresh_token:
            return False
        try:
            body = self._request("POST", "user-service/user/refreshtoken",
                                 json={"refreshToken": self.refresh_token},
                                 headers=self._headers(with_token=False))
        except Exception:
            return False
        token = body.get("accessToken") or ""
        if not token:
            return False
        self.access_token = token
        self.refresh_token = body.get("refreshToken") or self.refresh_token
        return True

    # ---------------- 设备 ---------------- #
    def list_devices(self) -> List[Dict[str, Any]]:
        body = self._request("GET", "iot-service/api/user/bind")
        devs = body.get("devices") if isinstance(body, dict) else None
        return devs or []

    @staticmethod
    def normalize_device(d: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "sn": d.get("dev_id") or d.get("devId") or "",
            "name": d.get("name") or d.get("dev_name") or "",
            "model": d.get("dev_product_name") or d.get("dev_model_name") or "",
            "model_code": d.get("dev_model_name") or "",
            "online": bool(d.get("dev_online") or d.get("online")),
            "ip": d.get("dev_ip") or d.get("devIp") or "",
            "access_code": d.get("dev_access_code") or d.get("devAccessCode") or "",
            "print_status": d.get("print_status") or "",
            "camera_mode": camera_mode(
                d.get("dev_product_name") or d.get("dev_model_name") or "",
                d.get("dev_id") or d.get("devId") or ""),
            "firmware": d.get("firmware_version") or "",
            "raw": d,
        }

    def find_device(self, sn: str) -> Optional[Dict[str, Any]]:
        for d in self.list_devices():
            nd = self.normalize_device(d)
            if nd["sn"] == sn:
                return nd
        return None

    # ---------------- 云端 MQTT（状态） ---------------- #
    def _connect(self, host: str, port: int, username: str, password: str) -> Any:
        import paho.mqtt.client as mqtt

        cli = mqtt.Client(
            client_id="spg" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8)),
            protocol=mqtt.MQTTv311,
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        )
        cli.username_pw_set(username, password)
        cli.tls_set()
        cli.on_connect = lambda c, u, f, rc, p=None: c.subscribe(topic=self._sub_topic, qos=0)
        cli.on_message = self._on_message
        cli.connect(host, port, keepalive=30)
        cli.loop_start()
        return cli

    def _on_message(self, client, userdata, msg):
        # 只接收当前正在查询的设备的 report，避免切换设备时串台（A1 显示了 P1S 数据）
        expect = getattr(self, "_sub_topic", "")
        if expect and msg.topic != expect:
            return
        try:
            body = json.loads(msg.payload.decode("utf-8", "replace"))
        except Exception:
            return
        if isinstance(body.get("print"), dict):
            with self._lock:
                merged = dict(self._report)
                merged.update({k: v for k, v in body["print"].items() if v is not None})
                self._report = merged

    def mqtt_status(self, sn: str, wait: float = 8.0) -> Dict[str, Any]:
        if not self._mqtt or self._mqtt_sn != sn:
            if self._mqtt:
                try:
                    self._mqtt.loop_stop(); self._mqtt.disconnect()
                except Exception:
                    pass
            # 关键：切换设备必须清空上一台的报告，否则离线设备会读到前一台的残留数据
            with self._lock:
                self._report = {}
            self._sub_topic = f"device/{sn}/report"
            self._req_topic = f"device/{sn}/request"
            self._mqtt = self._connect(MQTT_HOSTS[self.region], 8883,
                                       "u_" + (self.uid or "0"), self.access_token)
            self._mqtt_sn = sn
        # 先主动要一次全量（旧逻辑先空等再 pushall，首次常 8 秒才有数据）
        try:
            self._mqtt.publish(self._req_topic, json.dumps({
                "pushing": {"sequence_id": "1", "command": "pushall"}}), qos=1)
        except Exception:
            pass
        deadline = time.time() + wait
        while time.time() < deadline and not self._report:
            time.sleep(0.3)
        with self._lock:
            return dict(self._report)

    # ---------------- 状态归一 ---------------- #
    def _ensure_uid(self) -> None:
        """token 可能是 opaque（JWT 解不出 uid）；MQTT 用户名需要 u_<uid>，缺 uid 会认证失败。
        用已登录 token 拉一次 profile 补齐，并落盘，避免每次状态查询都拉。"""
        if self.uid or not self.access_token:
            return
        try:
            prof = self._request("GET", "user-service/my/profile")
            uid = prof.get("uidStr") or prof.get("uid")
            if uid:
                self.uid = str(uid)
                if self.account and not prof.get("account"):
                    pass
                self._save_state()
        except Exception as exc:
            print(f"[bambu] 补取 uid 失败（MQTT 状态可能不可用）: {str(exc)[:120]}", flush=True)

    @staticmethod
    def _lan_ip_from_report(print_obj: Dict[str, Any]) -> str:
        """从 MQTT net.info[].ip（小端序 uint32）解析局域网 IP，供画面自动取流用。
        拓竹云 API 不返回 IP，但 printer 会通过 MQTT 主动上报——无需用户手填。"""
        try:
            for info in (print_obj.get("net") or {}).get("info") or []:
                v = int(info.get("ip") or 0)
                if not v:
                    continue
                ip = socket.inet_ntoa(struct.pack("<I", v))
                if ip.startswith(("192.", "10.", "172.")):
                    return ip
        except Exception:
            pass
        return ""

    def status(self, sn: str) -> Dict[str, Any]:
        dev = self.find_device(sn) or {"sn": sn, "name": sn, "online": False, "ip": "", "access_code": ""}
        self._ensure_uid()          # 关键：确保 MQTT 用户名是 u_<真实uid> 而非 u_0
        p: Dict[str, Any] = {}
        try:
            p = self.mqtt_status(sn)
        except Exception as exc:
            print(f"[bambu] MQTT 取状态失败({sn}): {str(exc)[:150]}", flush=True)
            p = {}
        print_obj = p if isinstance(p, dict) else {}
        gstate = print_obj.get("gcode_state") or ""
        # 自动发现局域网 IP：MQTT 上报优先，补进 dev 供画面取流
        auto_ip = self._lan_ip_from_report(print_obj)
        if auto_ip and not dev.get("ip"):
            dev = dict(dev)
            dev["ip"] = auto_ip
        return {
            "sn": sn,
            "device_id": sn,
            "name": dev.get("name") or sn,
            "model": dev.get("model") or "",
            "online": bool(dev.get("online")) or bool(print_obj),
            "ip": dev.get("ip") or "",
            "state": STATE_CN.get(gstate, gstate.lower() or "unknown"),
            "progress": print_obj.get("mc_percent") or 0,
            "file": print_obj.get("subtask_name") or print_obj.get("gcode_file") or "",
            "layer": print_obj.get("layer_num"),
            "layers": print_obj.get("total_layer_num"),
            "nozzle_temp": print_obj.get("nozzle_temper"),
            "nozzle_target": print_obj.get("nozzle_target_temper"),
            "bed_temp": print_obj.get("bed_temper"),
            "bed_target": print_obj.get("bed_target_temper"),
            "chamber_temp": print_obj.get("chamber_temper"),
            "remain_min": print_obj.get("mc_remaining_time"),
            "light": (print_obj.get("lights_report") or [{}])[0].get("mode") if print_obj.get("lights_report") else None,
            "error_code": print_obj.get("print_error") or print_obj.get("hms") or None,
            "camera": self.rtsp_url(dev) if (dev.get("ip") and dev.get("access_code")
                                             and camera_mode(dev.get("model") or "", sn) == "rtsp") else "",
            "camera_mode": camera_mode(dev.get("model") or "", sn),
            "live": bool(print_obj),
        }

    # ---------------- 摄像头（局域网 RTSP） ---------------- #
    @staticmethod
    def rtsp_url(dev: Dict[str, Any]) -> str:
        ip, code = dev.get("ip"), dev.get("access_code")
        if not (ip and code):
            return ""
        if camera_mode(dev.get("model") or "", dev.get("sn") or "") != "rtsp":
            return ""                      # P1/A1 系没有 RTSP，别给出一个必挂的地址
        return f"rtsps://bblp:{code}@{ip}:322/streaming/live/1"

    # ---------------- 局域网画面：6000 端口私有 JPEG 协议 ----------------
    @staticmethod
    def lan_snapshot(ip: str, access_code: str, timeout: float = 10.0,
                     skip_stale: bool = True) -> bytes:
        """连 ip:6000 (TLS1.2)，发 80 字节认证包，回读 16 字节包头 + JPEG。
        打印机重连后会先把缓存里的最后一帧重放一遍，所以默认跳过第一帧取第二帧。"""
        if not (ip and access_code):
            raise BambuError("缺少局域网 IP 或访问码")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        except Exception:
            pass
        raw = socket.create_connection((ip, 6000), timeout=timeout)
        sock = ctx.wrap_socket(raw, server_hostname=ip)
        sock.settimeout(timeout)
        # 80 字节：剩余长度 64 + 类型 0x3000 + 两个 0（各 4 字节小端），再 bblp / 访问码各 32 字节补零
        auth = (struct.pack("<IIII", 64, 0x3000, 0, 0)
                + b"bblp".ljust(32, b"\x00")
                + str(access_code).encode().ljust(32, b"\x00"))
        sock.sendall(auth)

        def read_exact(n: int) -> bytes:
            buf = b""
            while len(buf) < n:
                chunk = sock.recv(n - len(buf))
                if not chunk:
                    raise BambuError("打印机断开了连接（访问码不对，或 6000 端口被防火墙拦了）")
                buf += chunk
            return buf

        frames: List[bytes] = []
        try:
            for _ in range(2 if skip_stale else 1):
                hdr = read_exact(16)
                size = struct.unpack("<I", hdr[:4])[0]
                if not (100 <= size <= 8_000_000):
                    raise BambuError(f"帧长度异常 {size}，可能认证失败或固件协议已变")
                frames.append(read_exact(size))
        finally:
            try:
                sock.close()
            except Exception:
                pass
        jpg = frames[-1]
        if jpg[:2] != b"\xff\xd8":
            raise BambuError("拿到的不是 JPEG（认证可能未通过）")
        return jpg

    # ---------------- 局域网发现（SSDP 1990 / 广播 2021） ----------------
    @staticmethod
    def discover(timeout: float = 4.0) -> List[Dict[str, Any]]:
        msearch = ("M-SEARCH * HTTP/1.1\r\n"
                   "HOST: 239.255.255.250:1990\r\n"
                   'MAN: "ssdp:discover"\r\n'
                   "MX: 2\r\n"
                   "ST: urn:bambulab-com:device:3dprinter:1\r\n\r\n").encode()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except Exception:
            pass
        sock.settimeout(0.8)
        found: Dict[str, Dict[str, Any]] = {}
        try:
            for dst in (("239.255.255.250", 1990), ("255.255.255.255", 2021)):
                try:
                    sock.sendto(msearch, dst)
                except Exception:
                    pass
            end = time.time() + timeout
            while time.time() < end:
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except Exception:
                    break
                text = data.decode("utf-8", "ignore")
                hdr: Dict[str, str] = {}
                for line in text.split("\r\n")[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        hdr[k.strip().lower()] = v.strip()
                sn = hdr.get("usn") or ""
                found[sn or addr[0]] = {
                    "sn": sn,
                    "ip": addr[0],
                    "model": hdr.get("devmodel.bambu.com", ""),
                    "name": hdr.get("devname.bambu.com", ""),
                    "signal": hdr.get("devsignal.bambu.com", ""),
                }
        finally:
            sock.close()
        return list(found.values())

    # ---------------- 局域网控制 ---------------- #
    def lan_mqtt(self, dev: Dict[str, Any]) -> Any:
        ip, code = dev.get("ip"), dev.get("access_code")
        if not (ip and code):
            raise BambuError("缺少局域网 IP 或访问码：请在设备卡片里补填（云账号里能拿到 access code）")
        self._sub_topic = f"device/{dev['sn']}/report"
        self._req_topic = f"device/{dev['sn']}/request"
        cli = self._connect(ip, 8883, "bblp", code)
        time.sleep(1.5)
        return cli

    def ctl(self, sn: str, action: str) -> Dict[str, Any]:
        """action: pause / resume / stop"""
        dev = self.find_device(sn) or {}
        ip, code = dev.get("ip"), dev.get("access_code")
        cmd = {"pause": "pause", "resume": "resume", "stop": "stop"}.get(action)
        if not cmd:
            raise BambuError(f"不支持的动作 {action}")
        cli = self.lan_mqtt({**dev, "sn": sn}) if (ip and code) else self._mqtt
        if not cli:
            raise BambuError("既没有局域网 IP 也没有云端 MQTT 通道")
        topic = f"device/{sn}/request"
        cli.publish(topic, json.dumps({"print": {"sequence_id": str(int(time.time())),
                                                 "command": cmd}}), qos=1)
        time.sleep(0.5)
        return {"ok": True, "action": action}

    def set_light(self, sn: str, on: bool) -> Dict[str, Any]:
        dev = self.find_device(sn) or {}
        topic = f"device/{sn}/request"
        cli = self.lan_mqtt({**dev, "sn": sn})
        cli.publish(topic, json.dumps({"system": {"sequence_id": str(int(time.time())),
                                                  "command": "ledctrl",
                                                  "led_node": "chamber_light",
                                                  "led_mode": "on" if on else "off"}}), qos=1)
        return {"ok": True, "light": on}

    # ---------------- 局域网 FTPS 上传 + 一键打印 ---------------- #
    @staticmethod
    def _ftps_upload(ip: str, code: str, local: Path) -> str:
        class ImplicitFTP_TLS(FTP_TLS):
            def connect(self, host="", port=990, timeout=-999, source_address=None):
                self.host, self.port = host, port
                self.sock = socket.create_connection((self.host, self.port),
                                                     timeout if timeout > 0 else 30, source_address)
                self.af = self.sock.family
                self.sock = self.context.wrap_socket(self.sock, server_hostname=self.host)
                self.file = self.sock.makefile("r", encoding=self.encoding)
                self.welcome = self.getresp()
                return self.welcome

        ftp = ImplicitFTP_TLS()
        ftp.connect(ip, 990)
        ftp.login("bblp", code)
        ftp.prot_p()
        remote = "/" + local.name
        with open(local, "rb") as fh:
            ftp.storbinary(f"STOR {remote}", fh, blocksize=1 << 20)
        try:
            ftp.quit()
        except Exception:
            ftp.close()
        return remote

    def print_file(self, sn: str, local_path: str, use_ams: bool = False) -> Dict[str, Any]:
        dev = self.find_device(sn)
        if not dev:
            raise BambuError("云账号里找不到这台设备")
        if not (dev.get("ip") and dev.get("access_code")):
            raise BambuError("这台拓竹还没填局域网 IP / 访问码（云端远程打印需要厂商中继，本工具走局域网直连）")
        local = Path(local_path)
        if not local.exists():
            raise BambuError(f"文件不存在: {local}")
        remote = self._ftps_upload(dev["ip"], dev["access_code"], local)
        cli = self.lan_mqtt(dev)
        topic = f"device/{sn}/request"
        seq = str(int(time.time()))
        if local.suffix.lower() == ".gcode":
            body = {"print": {"sequence_id": seq, "command": "gcode_file",
                              "param": remote, "subtask_name": local.stem}}
        else:
            body = {"print": {"sequence_id": seq, "command": "project_file",
                              "param": "Metadata/plate_1.gcode",
                              "subtask_name": local.stem,
                              "url": f"ftp://{dev['ip']}{remote}",
                              "timelapse": False, "bed_leveling": False,
                              "flow_cali": False, "vibration_cali": False,
                              "layer_inspect": False, "use_ams": bool(use_ams)}}
        cli.publish(topic, json.dumps(body), qos=1)
        return {"ok": True, "file": local.name, "remote": remote, "command": body["print"]["command"]}
