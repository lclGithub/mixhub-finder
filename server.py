#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MixHub 设备发现服务.

通过 mDNS 浏览局域网内运行 MixHub 配网服务的设备(_mixhub._tcp.local.),
提供极简网页列出设备名称与局域网 IP, 点击即可进入对应设备的配网界面.

环境变量:
  FINDER_HOST          监听地址, 默认 127.0.0.1 (由 cloudflared 隧道反代; 局域网直连可设 0.0.0.0)
  FINDER_PORT          监听端口, 默认 8895
  FINDER_SERVICE_TYPE  mDNS 服务类型, 默认 _mixhub._tcp.local.
  FINDER_STALE         设备超过多少秒未刷新视为离线, 默认 30
"""

import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
except Exception as exc:  # pragma: no cover
    sys.stderr.write("missing dependency 'zeroconf': %s\n" % exc)
    sys.exit(1)

HOST = os.environ.get("FINDER_HOST", "127.0.0.1")
PORT = int(os.environ.get("FINDER_PORT", "8895"))
SERVICE_TYPE = os.environ.get("FINDER_SERVICE_TYPE", "_mixhub._tcp.local.")
STALE = float(os.environ.get("FINDER_STALE", "30"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(BASE_DIR, "index.html")

_lock = threading.Lock()
_devices = {}  # service name -> record
_zeroconf = None


def log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def _pick_ipv4(info):
    ips = []
    try:
        for raw in info.parsed_addresses():
            if ":" in raw:
                continue
            if raw.startswith("127.") or raw.startswith("169.254."):
                continue
            if raw not in ips:
                ips.append(raw)
    except Exception:
        pass
    return ips


def _record(name, info):
    ips = _pick_ipv4(info)
    if not ips:
        return None
    props = {}
    try:
        for k, v in (info.properties or {}).items():
            key = k.decode("utf-8", "replace") if isinstance(k, bytes) else str(k)
            val = v.decode("utf-8", "replace") if isinstance(v, bytes) else ("" if v is None else str(v))
            props[key] = val
    except Exception:
        pass
    short = name.split(".")[0] if name else ""
    host = (info.server or "").rstrip(".")
    ip = ips[0]
    port = int(info.port or 80)
    return {
        "id": name,
        "name": short,
        "host": host,
        "ip": ip,
        "ips": ips,
        "port": port,
        "url": "http://%s/" % ip,
        "properties": props,
        "last_seen": time.time(),
    }


class _Listener(ServiceListener):
    def add_service(self, zc, type_, name):
        try:
            info = zc.get_service_info(type_, name, timeout=3000)
        except Exception:
            info = None
        if not info:
            return
        rec = _record(name, info)
        if not rec:
            return
        with _lock:
            old = _devices.get(name)
            if old and old.get("ip") != rec["ip"]:
                log("device changed: %s -> %s" % (rec["name"], rec["ip"]))
            elif not old:
                log("device found: %s -> %s" % (rec["name"], rec["ip"]))
            _devices[name] = rec

    def update_service(self, zc, type_, name):
        self.add_service(zc, type_, name)

    def remove_service(self, zc, type_, name):
        with _lock:
            rec = _devices.pop(name, None)
        if rec:
            log("device removed: %s" % rec["name"])


def _refresh_loop():
    """zeroconf 在记录未变化时不会重复回调 add/update, 因此定期主动刷新已发现设备,
    更新 last_seen(在线状态)与 IP, 避免设备长时间在线却被误判离线."""
    while True:
        time.sleep(5)
        try:
            with _lock:
                names = list(_devices.keys())
            for name in names:
                try:
                    info = _zeroconf.get_service_info(SERVICE_TYPE, name, timeout=2000)
                except Exception:
                    info = None
                if not info:
                    continue
                rec = _record(name, info)
                if not rec:
                    continue
                with _lock:
                    old = _devices.get(name)
                    if old and old.get("ip") != rec["ip"]:
                        log("device changed: %s -> %s" % (rec["name"], rec["ip"]))
                    if old:
                        rec["last_seen"] = time.time()
                        _devices[name] = rec
        except Exception as exc:
            log("refresh error: %r" % (exc,))


def snapshot():
    now = time.time()
    with _lock:
        items = []
        for rec in _devices.values():
            age = now - rec["last_seen"]
            if age > STALE * 3:
                continue
            item = dict(rec)
            item["online"] = age <= STALE
            item["age"] = round(age, 1)
            items.append(item)
    items.sort(key=lambda d: (not d["online"], d["name"].lower(), d["ip"]))
    return items


class Handler(BaseHTTPRequestHandler):
    server_version = "mixhub-finder"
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

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, "index.html missing", "text/plain; charset=utf-8")
            return
        if path == "/api/devices":
            devices = snapshot()
            payload = {
                "ok": True,
                "service_type": SERVICE_TYPE,
                "scan_time": time.time(),
                "devices": devices,
            }
            self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
            return
        if path == "/api/health":
            self._send(200, json.dumps({"ok": True, "devices": len(snapshot())}),
                       "application/json; charset=utf-8")
            return
        self._send(404, json.dumps({"ok": False, "error": "not found"}), "application/json; charset=utf-8")


def main():
    global _zeroconf
    _zeroconf = Zeroconf()
    browser = ServiceBrowser(_zeroconf, SERVICE_TYPE, _Listener())
    threading.Thread(target=_refresh_loop, daemon=True).start()
    log("mdns browsing %s (stale=%.0fs)" % (SERVICE_TYPE, STALE))
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    log("finder http listening on %s:%d" % (HOST, PORT))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            browser.cancel()
        except Exception:
            pass
        _zeroconf.close()


if __name__ == "__main__":
    main()
