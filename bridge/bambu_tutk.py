#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拓竹 TUTK 直连取流（复刻 Bambu Handy APP 的画面通道）。

原理：
  1. 用云账号 token 调 /iot-service/api/user/ttcode，云端向打印机推送
     liveview.prepare 让其启用 TUTK server，并返回 20 位 ttcode(即 TUTK UID)
     + authkey + passwd + region。
  2. bambu_stream.exe（Go + go2rtc 的纯 Go TUTK 协议栈）用该 ttcode 走
     UDP:32761 LAN P2P 直连打印机，输出裸 H.264 Annex-B 到 stdout。
  3. camera.H264PipeFrameSource 把 stdout 交给 ffmpeg 转 MJPEG。

Bridge 部署在与打印机同网段的主机上，因此走 LAN P2P 直连；
网页端经公网隧道访问 Bridge，用户看到的就是外网实时画面。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from bambu_cloud import BambuCloud, BambuError

_TTCODE_CACHE: Dict[str, tuple] = {}   # sn -> (expire_ts, ttcode, passwd, authkey, region)


def exe_path(name: str = "bambu_stream2.exe") -> Optional[str]:
    """定位取流 exe：打包版在 exe 同目录，源码版在 ../spaghetti-nexus-full/tutk/。
    优先 bambu_stream2(DTLS/framed liveview，复刻 APP)，兜底 bambu_stream(simple)。"""
    candidates = []
    if getattr(sys, "frozen", False):
        here = Path(sys.executable).resolve().parent
        candidates.append(here / name)
    here = Path(__file__).resolve().parent
    candidates += [
        here / name,
        here / "exe" / name,
        Path("C:/Users/jn/spaghetti-nexus-full/tutk/bambu_stream2") / name,
        Path("C:/Users/jn/spaghetti-nexus-full/tutk/bambu_stream") / "bambu_stream.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def available() -> bool:
    return exe_path() is not None


def mint_ttcode(sn: str, force: bool = False) -> Dict[str, str]:
    """获取（并缓存）ttcode 凭证。ttcode 约 5 分钟有效，提前 60s 刷新。"""
    now = time.time()
    cached = _TTCODE_CACHE.get(sn)
    if not force and cached and cached[0] > now + 60:
        _, ttcode, passwd, authkey, region = cached
        return {"ttcode": ttcode, "passwd": passwd, "authkey": authkey, "region": region}

    cloud = BambuCloud("cn")
    if not cloud.load_state():
        raise BambuError("拓竹未登录，无法获取 TUTK 凭证")
    tok = cloud.access_token
    reg = cloud.region or "cn"
    base = "https://api.bambulab.cn/v1" if reg == "cn" else "https://api.bambulab.com/v1"
    try:
        r = requests.post(
            base + "/iot-service/api/user/ttcode",
            headers={
                "Authorization": "Bearer " + tok,
                "Content-Type": "application/json",
                "User-Agent": "BambuHandy/4.6.1 (Android 14)",
            },
            json={"dev_id": sn, "protocols": ["tutk"]},
            timeout=15,
        )
        d = r.json()
    except Exception as exc:
        raise BambuError(f"获取 TUTK 凭证失败: {exc}") from exc
    ttcode = d.get("ttcode")
    if not ttcode:
        raise BambuError(f"TUTK 凭证无效: {d.get('error') or d.get('message') or r.status_code}")
    passwd = d.get("passwd") or ""
    authkey = d.get("authkey") or ""
    region = d.get("region") or reg
    _TTCODE_CACHE[sn] = (now + 240, ttcode, passwd, authkey, region)
    return {"ttcode": ttcode, "passwd": passwd, "authkey": authkey, "region": region}


def stream_cmd(ip: str, sn: str) -> List[str]:
    """构建输出裸 H.264 到 stdout 的命令（供 H264PipeFrameSource 使用）。"""
    exe = exe_path("bambu_stream2.exe")
    if not exe:
        exe = exe_path("bambu_stream.exe")
    if not exe:
        raise BambuError("未找到 TUTK 取流组件（bambu_stream2.exe）")
    cred = mint_ttcode(sn)
    host = ip
    if exe.endswith("bambu_stream2.exe"):
        # DTLS/framed liveview: host ttcode authkey passwd
        return [exe, host, cred["ttcode"], cred["authkey"], cred["passwd"]]
    # simple 兜底: host ttcode passwd authkey
    return [exe, host, cred["ttcode"], cred["passwd"], cred["authkey"]]
