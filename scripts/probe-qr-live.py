#!/usr/bin/env python3
"""诊断：监听私聊二维码消息，秒级试多种认证参数组合并记录 errorID。

只在排查"二维码认证失败"时手动运行；不参与生产逻辑。
用法：python scripts/probe-qr-live.py <OB11_ACCESS_TOKEN>
"""

import asyncio
import hashlib
import io
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import websockets
import zxingcpp
from PIL import Image

WS = "ws://127.0.0.1:3001"
OWNER = "1000000001"
SECRET = "XcW5FW4cPArBXEk4vzKz3CIrMuA5EVVW"
URL = "http://ai.sys-allnet.cn/wc_aime/api/get_data"
CHIPS = {
    "默认keychip": "A63E-01C28055905",
    "工具仓库keychip": "A63E-01E68606624",
    "表内keychip": "A63E01C2562",
}
CLIENT_ID = "A63E01C2805"


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {msg}", flush=True)


def auth(chip, tz_hours, code, *, json_header=True):
    ts = datetime.now(timezone(timedelta(hours=tz_hours))).strftime("%y%m%d%H%M%S")
    key = hashlib.sha256((chip + ts + SECRET).encode()).hexdigest().upper()
    payload = {"chipID": chip, "openGameID": "MAID", "key": key, "qrCode": code, "timestamp": ts}
    headers = {"User-Agent": "WC_AIME_LIB", "Host": "ai.sys-all.cn"}
    if json_header:
        headers["Content-Type"] = "application/json"
    else:
        headers["Contention"] = "Keep-Alive"
    req = urllib.request.Request(
        URL, data=json.dumps(payload, separators=(",", ":")).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def qr_age(qr_text):
    """解析二维码内置时间戳，返回 (时间字符串, 年龄秒数)。"""
    try:
        embedded = qr_text[9:21]
        made = datetime.strptime(embedded, "%y%m%d%H%M%S")
        return embedded, (datetime.now() - made).total_seconds()
    except Exception:
        return "?", None


def make_key(chip, ts, form):
    """几种可能的签名形式，用来判断是不是密钥/算法变了。"""
    raw = {
        "chip+ts+key": chip + ts + SECRET,
        "chip+ts": chip + ts,
        "key+chip+ts": SECRET + chip + ts,
        "chip+ts+key+MAID": chip + ts + SECRET + "MAID",
    }[form]
    return hashlib.sha256(raw.encode()).hexdigest().upper()


def auth_with_ts(chip, ts, code, *, json_header=True, form="chip+ts+key"):
    key = make_key(chip, ts, form)
    payload = {"chipID": chip, "openGameID": "MAID", "key": key, "qrCode": code, "timestamp": ts}
    headers = {"User-Agent": "WC_AIME_LIB", "Host": "ai.sys-all.cn"}
    if json_header:
        headers["Content-Type"] = "application/json"
    else:
        headers["Contention"] = "Keep-Alive"
    req = urllib.request.Request(
        URL, data=json.dumps(payload, separators=(",", ":")).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def probe(qr_text):
    embedded, age = qr_age(qr_text)
    age_text = f"{age:.1f}" if age is not None else "?"
    log(f"二维码内置时间 {embedded}，年龄 {age_text} 秒，长度 {len(qr_text)}")
    now_ts = datetime.now().strftime("%y%m%d%H%M%S")
    variants = []
    for chip_name, chip in CHIPS.items():
        variants.append((f"{chip_name}/签名chip+ts+key", chip, now_ts, qr_text[-64:], True, "chip+ts+key"))
    variants += [
        ("默认/签名chip+ts(无密钥)", CHIPS["默认keychip"], now_ts, qr_text[-64:], True, "chip+ts"),
        ("默认/签名key+chip+ts", CHIPS["默认keychip"], now_ts, qr_text[-64:], True, "key+chip+ts"),
        ("默认/签名含MAID", CHIPS["默认keychip"], now_ts, qr_text[-64:], True, "chip+ts+key+MAID"),
        ("默认/clientId当chip", CLIENT_ID, now_ts, qr_text[-64:], True, "chip+ts+key"),
        ("默认/整串码", CHIPS["默认keychip"], now_ts, qr_text, True, "chip+ts+key"),
        ("默认/参考请求头", CHIPS["默认keychip"], now_ts, qr_text[-64:], False, "chip+ts+key"),
    ]
    if embedded != "?":
        variants.append(("默认/用二维码时间戳签名", CHIPS["默认keychip"], embedded, qr_text[-64:], True, "chip+ts+key"))
    for label, chip, ts, code, jh, form in variants:
        try:
            data = auth_with_ts(chip, ts, code, json_header=jh, form=form)
            uid, token = data.get("userID"), data.get("token")
            log(f"{label}: errorID={data.get('errorID')} userID={uid} token={'有' if token else '无'}")
            if uid not in (None, -1) and token:
                log(f"*** 成功组合：{label}（二维码年龄 {age_text} 秒）***")
                return label
        except Exception as exc:
            log(f"{label}: 异常 {type(exc).__name__}: {str(exc)[:80]}")
    # 最后试一次「挑战-应答」：拿服务端返回的 key/timestamp 再发一次
    try:
        first = auth_with_ts(CHIPS["默认keychip"], now_ts, qr_text[-64:])
        log(f"挑战: 第一次 errorID={first.get('errorID')} key={str(first.get('key'))[:12]}… ts={first.get('timestamp')}")
        for label, key, ts in (
            ("应答/服务端key+服务端ts", first.get("key", ""), first.get("timestamp", "")),
            ("应答/服务端key+当前ts", first.get("key", ""), now_ts),
        ):
            body = json.dumps({"chipID": CHIPS["默认keychip"], "openGameID": "MAID", "key": key,
                               "qrCode": qr_text[-64:], "timestamp": ts}, separators=(",", ":")).encode()
            req = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json",
                "User-Agent": "WC_AIME_LIB", "Host": "ai.sys-all.cn"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
            log(f"{label}: errorID={data.get('errorID')} userID={data.get('userID')} token={'有' if data.get('token') else '无'}")
            if data.get("userID") not in (None, -1) and data.get("token"):
                log(f"*** 挑战-应答成功：{label}（码龄 {age:.1f}s）***")
                return label
    except Exception as exc:
        log(f"挑战-应答异常：{type(exc).__name__}: {str(exc)[:60]}")
    log(f"本轮全部失败（二维码年龄 {age_text} 秒）")
    return None


async def main():
    token = sys.argv[1]
    log("监听私聊二维码消息中…")
    async with websockets.connect(WS, additional_headers={"Authorization": f"Bearer {token}"}) as ws:
        while True:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=86400)
            except asyncio.TimeoutError:
                log("等待超时，退出")
                return
            try:
                event = json.loads(raw)
            except Exception:
                continue
            if event.get("post_type") != "message" or event.get("message_type") != "private":
                continue
            if str(event.get("user_id")) != OWNER:
                continue
            images = [seg for seg in event.get("message", []) if seg.get("type") == "image"]
            if not images:
                continue
            url = images[0].get("data", {}).get("url") or ""
            log(f"收到二维码消息，开始下载 {url[:60]}…")
            try:
                with urllib.request.urlopen(url, timeout=10) as resp:
                    data = resp.read()
                text = (zxingcpp.read_barcodes(Image.open(io.BytesIO(data)))[0].text or "").strip()
            except Exception as exc:
                log(f"下载/解码失败：{type(exc).__name__}")
                continue
            probe(text)


if __name__ == "__main__":
    asyncio.run(main())
