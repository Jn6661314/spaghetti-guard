#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
闪铸 Flash Studio 云账号客户端（对接官方 Flash Studio 云接口）

只保留网页端需要的能力：登录 / 设备列表 / 设备详情 / MQTT 实时状态 /
摄像头开流 / 一键发送打印 / 暂停继续取消 / 舱灯。

依赖: pip install requests paho-mqtt
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

ENVIRONMENTS: Dict[str, Dict[str, str]] = {
    "cn": {
        "api": "https://api.flash3dcloud.com:32443",
        "auth": "https://test.flash3dcloud.com:32444",
        "update": "https://update.flash3dcloud.com:32445",
    },
    "global": {
        "api": "https://api.voxelshare.com",
        "auth": "https://auth.voxelshare.com",
        "update": "https://update.voxelshare.com",
    },
}
CLIENT_ID = "YOUR_CLIENT_ID"
CLIENT_SECRET = "yWdZ1FzGOsRdvCKt6yS7dGcRBBAXJyNVSqF000Gr"
APP_NAME, APP_VERSION = "FlashStudio", "1.20.0"


class FFError(RuntimeError):
    pass


def jwt_sub(token: str) -> str:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return data.get("sub") or data.get("username") or ""
    except Exception:
        return ""


class FFMqtt:
    """Flash Studio 用 hivemq Mqtt5Client: ws://host:8083/mqtt, MQTT5, keepAlive 15, cleanStart false"""

    def __init__(self, cfg: Dict[str, Any], uuid_: str):
        import paho.mqtt.client as mqtt

        self.cfg = cfg
        self.latest: Dict[str, Any] = {}
        self.events: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self.client = mqtt.Client(
            client_id="android_" + uuid_,
            protocol=mqtt.MQTTv5,
            transport="websockets",
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        )
        self.client.ws_set_options(path="/mqtt")
        self.client.username_pw_set(cfg.get("username") or "", cfg.get("password") or "")
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.connected = False

    def topics(self) -> List[str]:
        out: List[str] = []
        for k in ("uTopic", "gTopic", "pTopic"):
            v = self.cfg.get(k)
            if v:
                out.append(v)
        for t in self.cfg.get("commonTopics") or []:
            if t:
                out.append(t)
        return list(dict.fromkeys(out))

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        self.connected = True
        for t in self.topics():
            client.subscribe(t, qos=0)

    def _on_message(self, client, userdata, msg):
        try:
            body = json.loads(msg.payload.decode("utf-8", "replace"))
        except Exception:
            return
        with self._lock:
            if body.get("eventType") == "device_action":
                p = body.get("payload") or {}
                if p.get("action_type") == "device_status" and isinstance(p.get("data"), dict):
                    self.latest = p["data"]
                    self.latest["_ts"] = time.time()
            self.events.append(body)
            if len(self.events) > 100:
                del self.events[:50]

    def connect(self, timeout: float = 15.0) -> "FFMqtt":
        host = str(self.cfg.get("server") or "")
        port = int(self.cfg.get("port") or 8083)
        host = host.replace("ws://", "").replace("wss://", "").split("/")[0]
        if ":" in host:
            host, _, p = host.partition(":")
            port = int(p or port)
        self.client.connect(host, port, keepalive=15, clean_start=False)
        self.client.loop_start()
        deadline = time.time() + timeout
        while time.time() < deadline and not self.connected:
            time.sleep(0.1)
        if not self.connected:
            self.client.loop_stop()
            raise FFError(f"MQTT 连接失败 ws://{host}:{port}/mqtt")
        return self

    def publish(self, topic: str, payload: Dict[str, Any], qos: int = 1) -> None:
        if not self.connected:
            raise FFError("MQTT 未连接")
        self.client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=qos).wait_for_publish(timeout=10)

    def close(self) -> None:
        try:
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:
            pass


class FlashForgeCloud:
    STATE = str(Path.home() / ".spaghetti-guard" / "flashforge_session.json")

    def _save_state(self) -> None:
        """登录态落盘：重启 bridge / 换设备后可直接复用，无需重新输密码。"""
        try:
            Path(self.STATE).parent.mkdir(parents=True, exist_ok=True)
            with open(self.STATE, "w", encoding="utf-8") as fh:
                json.dump({"env": self.env, "access_token": self.access_token,
                           "refresh_token": self.refresh_token, "uuid": self.uuid,
                           "account": self.account, "ts": time.time()}, fh)
            try:
                os.chmod(self.STATE, 0o600)
            except Exception:
                pass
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
        env = st.get("env") if st.get("env") in ("cn", "global") else self.env
        conf = ENVIRONMENTS[env]
        self.env = env
        self.api, self.auth = conf["api"], conf["auth"]
        self.access_token = st["access_token"]
        self.refresh_token = st.get("refresh_token") or ""
        self.uuid = st.get("uuid") or self.uuid
        self.account = st.get("account") or ""
        return True

    def __init__(self, env: str = "auto"):
        if env not in ("cn", "global"):
            env = "global"     # auto 时先按海外起步，login_auto 会自己切
        self.env = env
        conf = ENVIRONMENTS[env]
        self.api, self.auth = conf["api"], conf["auth"]
        self.session = requests.Session()
        self.access_token = ""
        self.refresh_token = ""
        self.uuid = uuid.uuid4().hex
        self.account = ""
        self._mqtt: Optional[FFMqtt] = None
        self._mqtt_topic: Optional[str] = None

    # ---------------- 基础 ---------------- #
    def _headers(self, with_token: bool = True, content_type: Optional[str] = "application/json;charset=UTF-8") -> Dict[str, str]:
        h = {
            "Accept-Language": "zh-CN",
            "countryCode": "CN",
            "Translate-Language": "zh-CN",
            "Accept": "application/json",
            "clientType": "android",
            "User-Agent": f"{APP_NAME}/{APP_VERSION} (android; android 13; Pixel 7; official)",
            "deviceId": self.uuid,
            "X-Time-Zone": "Asia/Shanghai",
            "clientId": f"android_{self.uuid}",   # 缺这个头会 400 110000
        }
        if content_type:
            h["Content-Type"] = content_type
        if with_token:
            h["Authorization"] = f"Bearer {self.access_token}"
            h["token"] = self.access_token
        return h

    def _request(self, method: str, url: str, _retry: bool = False, **kw) -> Any:
        kw.setdefault("timeout", 30)
        resp = self.session.request(method, url, **kw)
        if resp.status_code == 401 and self.account and not _retry:
            u, p = self._creds
            self.login_auto(u, p)
            kw["headers"] = self._headers()
            return self._request(method, url, _retry=True, **kw)
        if resp.status_code >= 400:
            raise FFError(f"HTTP {resp.status_code} {method} {url} {resp.text[:300]}")
        try:
            body = resp.json()
        except Exception:
            return resp.text
        return self._unwrap(body)

    @staticmethod
    def _unwrap(body: Any) -> Any:
        if isinstance(body, dict) and "code" in body and ("data" in body or "msg" in body):
            if body["code"] not in (0, 200):
                raise FFError(f"业务错误 code={body.get('code')} msg={body.get('msg')}")
            return body.get("data")
        return body

    # ---------------- 登录 ---------------- #
    def _login_once(self, username: str, password: str) -> None:
        params = {
            "client_id": CLIENT_ID,
            "grant_type": "password",
            "password": password,
            "password_type": "password",
            "scope": "*",
            "username": username,
        }
        r = self.session.post(f"{self.auth}/oauth/token", params=params,
                              headers=self._headers(with_token=False, content_type=None), timeout=12)
        try:
            body = r.json()
        except Exception:
            body = {"error": f"HTTP {r.status_code}", "error_description": (r.text or "")[:120]}
        if body.get("error") or "access_token" not in body:
            raise FFError(f"鉴权失败 {body.get('error')}: {body.get('error_description') or r.text[:200]}")
        self.access_token = body["access_token"]
        self.refresh_token = body.get("refresh_token") or ""
        self.uuid = body.get("uuid") or jwt_sub(self.access_token) or self.uuid
        self.account = username

    def login_auto(self, username: str, password: str) -> Dict[str, Any]:
        """账号在哪个区不确定：cn 报 10400 就切 global（实测大多在 voxelshare 海外区）"""
        self._creds = (username, password)
        last: Optional[Exception] = None
        for env in ("cn", "global"):
            conf = ENVIRONMENTS[env]
            self.env, self.api, self.auth = env, conf["api"], conf["auth"]
            try:
                self._login_once(username, password)
                self._save_state()
                return {"env": env, "api": self.api}
            except FFError as exc:
                last = exc
                text = str(exc)
                # 10400=账户不在这个区；其余业务错误（如密码错）直接抛，不再试下一个区
                if "10400" in text or "does not exist" in text.lower():
                    continue
                if "HTTP" in text and ("404" in text or "Non-JSON" in text):
                    continue
                raise
            except Exception as exc:          # 网络超时 / TLS 抖动：换下一个区继续试
                last = exc
                continue
        raise last or FFError("登录失败")

    # ---------------- 设备 ---------------- #
    def list_devices(self) -> List[Dict[str, Any]]:
        data = self._request("GET", f"{self.api}/api/v2/external/truck/device/all",
                             params={"currentPage": 1, "pageSize": 50}, headers=self._headers())
        if isinstance(data, dict):
            return data.get("detail") or data.get("list") or []
        return data or []

    def detail(self, device_id: str) -> Dict[str, Any]:
        return self._request("GET", f"{self.api}/api/v2/external/truck/device/details",
                             params={"id": device_id}, headers=self._headers()) or {}

    def mqtt_config(self) -> Dict[str, Any]:
        return self._request("GET", f"{self.api}/api/v2/external/truck/device/mqtt/config",
                             headers=self._headers()) or {}

    def mqtt(self, g_topic: Optional[str] = None) -> FFMqtt:
        if self._mqtt and self._mqtt.connected and (not g_topic or g_topic == self._mqtt_topic):
            return self._mqtt
        if self._mqtt:
            self._mqtt.close()
        cfg = self.mqtt_config()
        if g_topic:
            cfg["gTopic"] = g_topic     # voxelshare 的 /mqtt/config 里 gTopic 是空串，真正主题在 device/details
        self._mqtt = FFMqtt(cfg, self.uuid).connect()
        self._mqtt_topic = g_topic
        return self._mqtt

    # ---------------- 状态 ---------------- #
    def status(self, device_id: str) -> Dict[str, Any]:
        """HTTP 详情（最稳） + MQTT 推送（更实时） 合并成统一结构"""
        raw = self.detail(device_id)
        d = raw.get("detail") or {}
        g_topic = raw.get("gTopic") or ""
        live: Dict[str, Any] = {}
        try:
            mq = self.mqtt(g_topic)
            deadline = time.time() + 6.0          # 设备空闲时每 ~5s 推一条，首次连接要多等一会儿
            while not mq.latest and time.time() < deadline:
                time.sleep(0.25)
            live = mq.latest or {}
        except Exception:
            pass
        src = {**d, **{k: v for k, v in live.items() if v is not None}} if live else d

        def num(key: str, default: Any = None) -> Any:
            v = src.get(key, default)
            return v

        state_map = {0: "idle", 1: "printing", 2: "paused", 3: "error", 4: "finished",
                     "ready": "idle", "idle": "idle", "printing": "printing", "pausing": "paused",
                     "paused": "paused", "completed": "finished", "finished": "finished",
                     "error": "error", "heating": "printing", "calibrating": "printing"}
        st = src.get("status")
        return {
            "sn": d.get("sn") or "",
            "device_id": str(d.get("deviceID") or device_id),
            "name": d.get("printerName") or "",
            "model": (raw.get("product") or {}).get("name") if isinstance(raw.get("product"), dict) else "",
            "online": bool(live) or d.get("online") is not False,
            "state": state_map.get(st, state_map.get(str(st).lower(), str(st) or "unknown")),
            "progress": num("progress") or 0,
            "file": num("fileName") or "",
            "layer": num("printLayer"),
            "layers": num("targetLayer"),
            "nozzle_temp": src.get("nozzleTemps"),
            "nozzle_target": src.get("nozzleTargetTemps"),
            "bed_temp": src.get("platformCurTemperature"),
            "bed_target": src.get("platformTargetTemperature"),
            "chamber_temp": src.get("chamberTemperature"),
            "remain_min": round((src.get("estimateTime") or 0) / 60),
            "light": src.get("light"),
            "error_code": src.get("errorCode"),
            "hls": d.get("hlsStream") or "",
            "rtmp": d.get("stream") or "",
            "g_topic": g_topic,
            "live": bool(live),
        }

    # ---------------- 指令 ---------------- #
    def send(self, g_topic: str, payload: Dict[str, Any]) -> None:
        self.mqtt(g_topic).publish(g_topic, payload, qos=1)

    def job_control(self, g_topic: str, action: str) -> None:
        self.send(g_topic, {"cmd": "jobCtl_cmd", "args": {"action": action}})

    def set_light(self, g_topic: str, on: bool) -> None:
        self.send(g_topic, {"cmd": "lightControl_cmd", "args": {"action": "on" if on else "off"}})

    def camera(self, device_id: str, g_topic: str, wait: float = 30.0) -> str:
        """下发 streamCtrl_cmd open，等 m3u8 出流，返回 HLS 地址（浏览器/ffmpeg 都能吃）"""
        try:
            self.send(g_topic, {"cmd": "streamCtrl_cmd", "args": {"action": "open"}})
        except Exception:
            pass
        hls = ""
        deadline = time.time() + wait
        while time.time() < deadline:
            info = self.detail(device_id).get("detail") or {}
            hls = info.get("hlsStream") or hls
            if hls:
                try:
                    r = requests.get(hls, timeout=6)
                    if r.status_code == 200 and "#EXTM3U" in r.text:
                        return hls
                except Exception:
                    pass
            time.sleep(3)
        if hls:
            return hls
        raise FFError("摄像头开流超时（设备休眠或摄像头被占用）")

    # ---------------- 上传 + 一键打印 ---------------- #
    @staticmethod
    def _md5(path: Path) -> str:
        h = hashlib.md5()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    def upload(self, path: Path, thumb: Optional[Path] = None) -> Dict[str, Any]:
        month = datetime.now().strftime("%Y-%m")
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        base = f"slicer-{month}/{uuid.uuid4().hex[:8]}"
        keys = {"gcode": f"{base}/gcodeFile/{ts}.3mf"}
        if thumb:
            keys["thumb"] = f"{base}/thumbFile/{ts}.png"
        cfg = self._request("POST", f"{self.api}/api/v2/external/truck/device/upload/config",
                            json={"opType": "common", "contentType": "application/octet-stream",
                                  "keys": list(keys.values())}, headers=self._headers()) or {}
        key_map = cfg.get("keyMap") or {}
        meta: Dict[str, Any] = {}
        for kind, key in keys.items():
            url = key_map.get(key)
            local = path if kind == "gcode" else thumb
            if not (url and local):
                continue
            with open(local, "rb") as fh:      # 预签名 URL 不能带 Authorization 头
                r = requests.put(url, data=fh, headers={"Content-Type": "application/octet-stream"}, timeout=1800)
            if r.status_code >= 400:
                raise FFError(f"上传失败 HTTP {r.status_code}: {r.text[:200]}")
            meta[kind] = {
                "name": Path(local).name,
                "md5": self._md5(Path(local)),
                "size": Path(local).stat().st_size,
                "storageKey": key,
                "storageUrl": url.split("?")[0],
                "contentType": "application/octet-stream" if kind == "gcode" else "image/png",
            }
        meta["bucket"], meta["endpoint"] = cfg.get("bucket"), cfg.get("endpoint")
        return meta

    def print_file(self, device_id: str, gcode_path: str, thumb_path: Optional[str] = None,
                   leveling: bool = False, flow_calibration: bool = False,
                   time_lapse: bool = False, print_now: bool = True) -> Dict[str, Any]:
        raw = self.detail(device_id)
        detail = raw.get("detail") or {}
        sn, g_topic = detail.get("sn"), raw.get("gTopic")
        if not (sn and g_topic):
            raise FFError("设备详情缺少 sn / gTopic，无法下发打印")
        up = self.upload(Path(gcode_path), Path(thumb_path) if thumb_path else None)
        g = up["gcode"]
        # 云端先建任务（App 行为），失败不阻断本地下发
        try:
            self._request("POST", f"{self.api}/api/v2/external/truck/slicer/cloud_job", json={
                "deviceID": [device_id], "bucket": up.get("bucket"), "endpoint": up.get("endpoint"),
                "fileMeta": g, "thumbMeta": up.get("thumb"), "printNow": print_now,
                "levelingBeforePrint": leveling, "flowCalibration": flow_calibration,
                "firstLayerInspection": False, "timeLapseVideo": time_lapse,
                "useMs": False, "ifs": False, "tCount": 0, "ms": [],
                "appLocalSlice": True, "plateNo": 1,
            }, headers=self._headers())
        except Exception:
            pass
        payload = {
            "cmd": "newJob_cmd", "jobRouter": 1,
            "jobInfo": [[sn, g["name"], g["storageUrl"]]],
            "args": {
                "filename": g["name"], "fileMd5": g["md5"], "filepath": g["storageUrl"],
                "thumbPath": (up.get("thumb") or {}).get("storageUrl", ""),
                "printNow": print_now, "leveling": leveling, "flowCalibration": flow_calibration,
                "timeLapseVideo": time_lapse, "firstLayerInspection": False,
                "ifs": False, "useMs": False, "tCount": 0, "ms": [],
            },
        }
        self.send(g_topic, payload)
        return {"ok": True, "file": g["name"], "size": g["size"], "cmd": "newJob_cmd"}
