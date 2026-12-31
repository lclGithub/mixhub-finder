#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MixHub 现场蓝牙代理 (本地 BLE 代理 + WebSocket).

部署在待配网设备现场的带蓝牙 Linux/Armbian 盒子上(不能是被配网设备自身, 同一适配器不能既做外设又做主机).
托管在任意位置的 find 网页通过 WSS 连接本代理(推荐经 Cloudflare Tunnel 子域名, 如
ble.chuizikeji.com -> http://127.0.0.1:8896), 由本代理通过 BlueZ 扫描/连接/配网,
因此 iOS Safari / 安卓浏览器 / 微信内置浏览器都无需 Web Bluetooth 或额外 App 即可给附近设备配网.

环境变量:
  BLE_PROXY_HOST      监听地址, 默认 127.0.0.1 (由 cloudflared 反代; 局域网直连可设 0.0.0.0)
  BLE_PROXY_PORT      监听端口, 默认 8896
  FINDER_BLE          蓝牙桥接开关, 默认 auto (auto/1 开启, 0/false 关闭)
  FINDER_BLE_ADAPTER  指定蓝牙适配器 D-Bus 路径子串 (如 hci0), 留空自动选择第一个
"""

import base64
import hashlib
import json
import os
import re
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    import ble_bridge
except Exception as _exc:  # pragma: no cover
    ble_bridge = None
    sys.stderr.write("ble_bridge unavailable: %r\n" % (_exc,))

HOST = os.environ.get("BLE_PROXY_HOST", "127.0.0.1")
PORT = int(os.environ.get("BLE_PROXY_PORT", "8896"))
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 4 * 1024 * 1024
_ADDR_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# WebSocket (RFC 6455) 最小实现 (文本帧 + ping/pong/close)
# ---------------------------------------------------------------------------
def _ws_read_frame(rfile):
    hdr = rfile.read(2)
    if len(hdr) < 2:
        return None, None
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    ln = b2 & 0x7F
    if ln == 126:
        ext = rfile.read(2)
        if len(ext) < 2:
            return None, None
        ln = struct.unpack(">H", ext)[0]
    elif ln == 127:
        ext = rfile.read(8)
        if len(ext) < 8:
            return None, None
        ln = struct.unpack(">Q", ext)[0]
    if ln > MAX_FRAME:
        raise ValueError("websocket frame too large")
    mask = rfile.read(4) if masked else b""
    data = rfile.read(ln) if ln else b""
    if len(data) < ln:
        return None, None
    if masked and data:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return opcode, data


def _ws_send(conn, payload, opcode=1):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    n = len(payload)
    hdr = bytes([0x80 | (opcode & 0x0F)])
    if n < 126:
        hdr += bytes([n])
    elif n < 65536:
        hdr += bytes([126]) + struct.pack(">H", n)
    else:
        hdr += bytes([127]) + struct.pack(">Q", n)
    conn.sendall(hdr + payload)


# ---------------------------------------------------------------------------
# RPC: 请求 {"id": n, "type": "...", ...}  响应 {"id": n, "ok": bool, "data"|"error": ...}
# type: status | devices | scan | provision | job | ping
# ---------------------------------------------------------------------------
def _bridge():
    if ble_bridge is None:
        raise RuntimeError("蓝牙模块未加载，请先安装 python3-dbus/python3-gi")
    return ble_bridge.get_bridge()


def _proxy_status():
    try:
        b = _bridge()
        st = b.status()
    except Exception as exc:
        st = {"enabled": False, "available": False, "reason": "蓝牙桥接异常: %r" % (exc,),
              "scanning": False, "adapter": None, "devices": [], "job": None}
    st = dict(st)
    st["proxy"] = True
    st["ok"] = True
    st["server_time"] = time.time()
    return st


def _dispatch(req):
    if not isinstance(req, dict):
        return {"ok": False, "error": "请求格式错误 (需要 JSON 对象)", "code": 400}
    typ = str(req.get("type") or "").strip().lower()
    if typ in ("status", "devices", "hello"):
        return {"ok": True, "data": _proxy_status()}
    if typ == "ping":
        return {"ok": True, "data": {"pong": time.time()}}
    if typ == "scan":
        address = str(req.get("address") or "").strip().upper()
        force = bool(req.get("force"))
        if not address or not _ADDR_RE.match(address):
            return {"ok": False, "error": "缺少或无效的设备蓝牙地址", "code": 400}
        try:
            b = _bridge()
            if not b.available:
                return {"ok": False, "error": b.reason or "蓝牙适配器不可用", "code": 503}
            # 交互请求优先: 暂停后台 INFO 刷新, 若恰好有后台连接占锁则等待其结束(最多 45s)
            b.pause_enrich(60)
            deadline = time.time() + 45
            res = None
            while True:
                try:
                    res = b.query_device(address, with_scan=True, force_scan=force, blocking=False)
                    break
                except Exception as exc:
                    msg = str(exc)
                    busy = ("蓝牙正忙" in msg) or ("已有配网任务" in msg)
                    if busy and time.time() < deadline:
                        b.pause_enrich(60)
                        time.sleep(0.6)
                        continue
                    raise
            b.pause_enrich(60)
        except Exception as exc:
            msg = str(exc)
            busy = ("蓝牙正忙" in msg) or ("已有配网任务" in msg)
            code = 409 if busy else (503 if "未加载" in msg else 502)
            return {"ok": False, "error": msg, "code": code}
        out = {"ok": True}
        out.update(res)
        return {"ok": True, "data": out}
    if typ == "provision":
        ssid = str(req.get("ssid") or "")
        password = str(req.get("password") or "")
        hidden = bool(req.get("hidden"))
        address = (str(req.get("address") or "").strip() or None)
        try:
            b = _bridge()
            if not b.available:
                return {"ok": False, "error": b.reason or "蓝牙适配器不可用", "code": 503}
            b.pause_enrich(120)
            job = b.start_provision(ssid, password, hidden, address)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "code": 400}
        except Exception as exc:
            msg = str(exc)
            code = 409 if "已有蓝牙配网任务" in msg else 503
            return {"ok": False, "error": msg, "code": code}
        return {"ok": True, "data": {"ok": True, "job": job}}
    if typ == "job":
        job_id = str(req.get("job_id") or req.get("id_of_job") or "").strip()
        if not job_id:
            return {"ok": False, "error": "缺少任务 ID", "code": 400}
        try:
            b = _bridge()
            job = b.get_job(job_id)
            if job and job.get("state") in ("queued", "connecting", "writing", "waiting"):
                b.pause_enrich(90)
        except Exception:
            job = None
        if not job:
            return {"ok": False, "error": "任务不存在或已过期", "code": 404}
        return {"ok": True, "data": {"ok": True, "job": job}}
    return {"ok": False, "error": "未知请求类型: %s" % typ, "code": 400}


class Handler(BaseHTTPRequestHandler):
    server_version = "mixhub-ble-proxy"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s %s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), self.address_string(), fmt % args))
        sys.stdout.flush()

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/ws/ble":
            self._handle_ws()
            return
        if path == "/api/health":
            st = _proxy_status()
            payload = {"ok": True, "proxy": True, "ble": bool(st.get("available")),
                       "adapter": st.get("adapter"), "reason": st.get("reason"), "devices": len(st.get("devices") or [])}
            self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
            return
        if path in ("/", "/index.html"):
            st = _proxy_status()
            html = ("<!doctype html><meta charset='utf-8'><title>MixHub BLE Proxy</title>"
                    "<body style='font-family:sans-serif;padding:24px'>"
                    "<h2>MixHub 现场蓝牙代理</h2>"
                    "<p>WebSocket 端点: <code>%s/ws/ble</code></p>"
                    "<p>蓝牙: %s %s</p>"
                    "<p>在 find 页面「现场蓝牙代理」中填写本代理的 HTTPS/WSS 域名即可使用。</p>"
                    % (self.headers.get("Host") or "127.0.0.1:%d" % PORT,
                       "可用" if st.get("available") else "不可用",
                       ("(%s)" % st.get("reason")) if st.get("reason") and not st.get("available") else ""))
            self._send(200, html, "text/html; charset=utf-8")
            return
        self._send(404, json.dumps({"ok": False, "error": "not found"}), "application/json; charset=utf-8")

    # ------------------------------------------------------------ WebSocket
    def _handle_ws(self):
        key = self.headers.get("Sec-WebSocket-Key")
        upgrade = (self.headers.get("Upgrade") or "").lower()
        if not key or "websocket" not in upgrade:
            self._send(400, json.dumps({"ok": False, "error": "需要 WebSocket 升级请求"},
                                       ensure_ascii=False), "application/json; charset=utf-8")
            return
        accept = base64.b64encode(hashlib.sha1((key.strip() + WS_GUID).encode("ascii")).digest()).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n\r\n" % accept
        )
        try:
            self.wfile.write(handshake.encode("ascii"))
            self.wfile.flush()
        except Exception:
            return
        self.close_connection = True
        peer = "%s:%s" % self.client_address[:2]
        log("ws client connected: %s" % peer)
        conn = self.connection
        try:
            while True:
                opcode, data = _ws_read_frame(self.rfile)
                if opcode is None:
                    break
                if opcode == 8:  # close
                    try:
                        _ws_send(conn, b"", 8)
                    except Exception:
                        pass
                    break
                if opcode == 9:  # ping
                    try:
                        _ws_send(conn, data or b"", 10)
                    except Exception:
                        break
                    continue
                if opcode == 10:  # pong
                    continue
                if opcode not in (1, 2):
                    continue
                try:
                    req = json.loads((data or b"").decode("utf-8", "replace"))
                except Exception:
                    resp = {"id": None, "ok": False, "error": "请求格式错误 (需要 JSON)", "code": 400}
                else:
                    t0 = time.time()
                    try:
                        resp = _dispatch(req)
                    except Exception as exc:
                        resp = {"id": None, "ok": False, "error": "代理内部错误: %r" % (exc,), "code": 500}
                    resp["id"] = req.get("id") if isinstance(req, dict) else None
                    typ = str(req.get("type") or "") if isinstance(req, dict) else ""
                    elapsed = time.time() - t0
                    if typ in ("scan", "provision"):
                        log("ws %s addr=%s ok=%s %.1fs" % (
                            typ, str(req.get("address") or "-"), resp.get("ok"), elapsed))
                try:
                    _ws_send(conn, json.dumps(resp, ensure_ascii=False))
                except Exception:
                    break
        except Exception as exc:
            log("ws client %s closed: %r" % (peer, exc))
        finally:
            log("ws client disconnected: %s" % peer)


def main():
    if ble_bridge is not None:
        try:
            b = ble_bridge.get_bridge()
            if b.enabled:
                log("ble bridge starting (mode=%s)" % os.environ.get("FINDER_BLE", "auto"))
            else:
                log("ble bridge disabled by FINDER_BLE")
        except Exception as exc:
            log("ble bridge init error: %r" % (exc,))
    else:
        log("ble_bridge unavailable; proxy will report BLE unavailable")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    log("mixhub ble proxy listening on %s:%d (ws path /ws/ble)" % (HOST, PORT))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
