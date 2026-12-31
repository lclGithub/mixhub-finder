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
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from urllib.request import ProxyHandler, Request, build_opener

try:
    from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
except Exception as exc:  # pragma: no cover
    sys.stderr.write("missing dependency 'zeroconf': %s\n" % exc)
    sys.exit(1)

try:
    import ble_bridge
except Exception as _ble_exc:  # pragma: no cover - 缺少依赖时降级为仅 mDNS
    ble_bridge = None
    sys.stderr.write("ble_bridge unavailable: %r\n" % (_ble_exc,))

HOST = os.environ.get("FINDER_HOST", "127.0.0.1")
PORT = int(os.environ.get("FINDER_PORT", "8895"))
SERVICE_TYPE = os.environ.get("FINDER_SERVICE_TYPE", "_mixhub._tcp.local.")
STALE = float(os.environ.get("FINDER_STALE", "30"))
STATUS_INTERVAL = max(1.0, float(os.environ.get("FINDER_STATUS_INTERVAL", "3")))
STATUS_TIMEOUT = max(0.3, float(os.environ.get("FINDER_STATUS_TIMEOUT", "2")))
STATUS_MAX_AGE = max(STATUS_INTERVAL * 2, float(os.environ.get("FINDER_STATUS_MAX_AGE", "15")))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(BASE_DIR, "index.html")

_lock = threading.Lock()
_devices = {}  # service name -> record
_statuses = {}  # service name -> {"ip", "time", "status"} 来自设备 /api/status
_zeroconf = None

# 设备在局域网内, 必须绕过系统代理直连
_opener = build_opener(ProxyHandler({}))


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
        # 设备同时有热点地址 (192.168.4.x) 和局域网地址时, 优先展示局域网地址
        ips.sort(key=lambda ip: (ip.startswith("192.168.4."), ip))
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
    # 所有 MixHub 设备的 mDNS 主机名统一暴露为 MixHub.local。
    # 测试局域网同时存在多台同名设备时 avahi 会临时改名为 MixHub-2.local / MixHub-3.local,
    # 这里统一归一化; 生产环境单台设备本身解析结果就是 MixHub.local。
    if re.match(r"^mixhub(-\d+)?\.local$", host, re.I):
        host = "MixHub.local"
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


def _fetch_portal_status(ip, port):
    """读取配网服务 /api/status, 获取设备当前是 WiFi 还是网口接入."""
    host = "[%s]" % ip if ":" in ip else ip
    if port and port != 80:
        url = "http://%s:%d/api/status" % (host, port)
    else:
        url = "http://%s/api/status" % host
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "mixhub-finder"})
    with _opener.open(req, timeout=STATUS_TIMEOUT) as resp:
        if getattr(resp, "status", 200) != 200:
            raise RuntimeError("HTTP %s" % resp.status)
        raw = resp.read(65536)
    data = json.loads(raw.decode("utf-8", "replace"))
    if not isinstance(data, dict):
        raise ValueError("bad status payload")
    return data


def _network_from_status(st):
    """从配网 /api/status 提取接入方式: WiFi(客户端) / 网口 / 两者 / 热点 / 未连接."""
    eth = st.get("ethernet") if isinstance(st.get("ethernet"), dict) else {}
    hs = st.get("hotspot") if isinstance(st.get("hotspot"), dict) else {}
    wifi = bool(st.get("connected"))
    ethernet = bool(eth.get("connected") or eth.get("link_up"))
    hotspot = bool(hs.get("active"))
    if wifi and ethernet:
        kind = "both"
    elif wifi:
        kind = "wifi"
    elif ethernet:
        kind = "ethernet"
    elif hotspot:
        kind = "hotspot"
    else:
        kind = "none"
    return {
        "kind": kind,
        "mode": st.get("mode"),
        "wifi": wifi,
        "ethernet": ethernet,
        "hotspot": hotspot,
        "ssid": st.get("ssid") if wifi else None,
        "wifi_ip": st.get("ip") if wifi else None,
        "ethernet_iface": eth.get("iface") if ethernet else None,
        "ethernet_ip": eth.get("ip") if ethernet else None,
        "hotspot_ssid": hs.get("ssid") if hotspot else None,
        "hotspot_ip": hs.get("ip") if hotspot else None,
    }


def _device_key(name):
    """设备唯一标识: 统一用小写设备短名 (如 mixhub-25bb69), 用于合并 mDNS 与蓝牙发现结果。"""
    return str(name or "").split(".")[0].strip().lower()


def _mdns_keys():
    """当前最近通过 mDNS 发现的设备短名列表。"""
    now = time.time()
    with _lock:
        return [_device_key(rec["name"]) for rec in _devices.values()
                if now - rec["last_seen"] <= STALE * 3]


def _ble_status():
    """返回蓝牙桥接状态 (含设备列表); 不可用时返回 None。"""
    if ble_bridge is None:
        return None
    try:
        bridge = ble_bridge.get_bridge()
        bridge.mdns_keys_fn = _mdns_keys
        bridge.set_known_lan(_mdns_keys())
        return bridge.status()
    except Exception as exc:
        return {"enabled": False, "available": False, "reason": "蓝牙桥接异常: %r" % (exc,),
                "scanning": False, "adapter": None, "devices": [], "job": None}


def _network_from_ble_info(info, flags):
    """蓝牙设备只有广播状态位 + INFO 特征 (局域网地址等) 时, 构造与 portal status 相同的网络结构。"""
    info = info if isinstance(info, dict) else {}
    flags = flags if isinstance(flags, dict) else {}
    if not any(flags.get(k) for k in ("wifi", "ethernet", "hotspot", "connecting")):
        # 广播状态位全为 0 时退回 INFO 的联网信息
        wifi = bool(info.get("wifi_ip") or info.get("mode") == "client")
        ethernet = bool(info.get("ethernet") or info.get("ethernet_ip"))
        hotspot = bool(info.get("hotspot") or info.get("mode") == "ap")
    else:
        wifi = bool(flags.get("wifi"))
        ethernet = bool(flags.get("ethernet"))
        hotspot = bool(flags.get("hotspot"))
    if wifi and ethernet:
        kind = "both"
    elif wifi:
        kind = "wifi"
    elif ethernet:
        kind = "ethernet"
    elif hotspot:
        kind = "hotspot"
    else:
        kind = "none"
    return {
        "kind": kind,
        "mode": info.get("mode"),
        "wifi": wifi,
        "ethernet": ethernet,
        "hotspot": hotspot,
        "ssid": info.get("ssid") if wifi else None,
        "wifi_ip": info.get("wifi_ip") or (info.get("ip") if wifi else None),
        "ethernet_iface": info.get("ethernet_iface") if ethernet else None,
        "ethernet_ip": info.get("ethernet_ip") if ethernet else None,
        "hotspot_ssid": info.get("hotspot_ssid") if hotspot else None,
        "hotspot_ip": info.get("hotspot_ip") if hotspot else None,
    }


def _status_loop():
    """后台轮询在线设备的配网服务 /api/status, 缓存 WiFi/网口接入状态.

    mDNS 发现的设备按设备 id 缓存; 仅通过蓝牙发现(但蓝牙 INFO 已传出局域网 IP)的设备
    按 "ble:<设备短名>" 缓存, 以便合并后的设备条目展示完整的配网状态。
    """
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="portal-status")
    while True:
        try:
            now = time.time()
            with _lock:
                mdns_targets = [
                    (rec["id"], rec["ip"], rec.get("port") or 80, _device_key(rec["name"]))
                    for rec in _devices.values()
                    if now - rec["last_seen"] <= STALE
                ]
            mdns_keys = {k for _, _, _, k in mdns_targets}
            ble_targets = []
            bst = _ble_status()
            if bst and bst.get("available"):
                for d in bst.get("devices") or []:
                    if not d.get("online"):
                        continue
                    key = _device_key(d.get("name"))
                    info = d.get("info") if isinstance(d.get("info"), dict) else {}
                    ip = d.get("ip") or info.get("ip")
                    if key and ip and key not in mdns_keys:
                        ble_targets.append(("ble:" + key, ip, 80, key))
            targets = list(mdns_targets) + list(ble_targets)
            if targets:
                futures = {
                    pool.submit(_fetch_portal_status, ip, port): (key, ip, short)
                    for key, ip, port, short in targets
                }
                for fut, (key, ip, short) in futures.items():
                    try:
                        st = fut.result()
                    except Exception:
                        # 设备暂时不可达(开关机/切换网络), 保留旧状态直到过期
                        continue
                    with _lock:
                        _statuses[key] = {"ip": ip, "time": time.time(), "status": st, "key": short}
        except Exception as exc:
            log("status error: %r" % (exc,))
        time.sleep(STATUS_INTERVAL)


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
            _statuses.pop(name, None)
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


def _portal_brief(st):
    return {
        "mode": st.get("mode"),
        "connected": bool(st.get("connected")),
        "ssid": st.get("ssid"),
        "ip": st.get("ip"),
        "ethernet": st.get("ethernet"),
        "hotspot": st.get("hotspot"),
        "ble": st.get("ble"),
    }


def snapshot():
    """统一设备列表: 同一台设备无论经 mDNS、蓝牙还是两者同时发现, 只显示一条记录。"""
    now = time.time()
    bst = _ble_status()
    ble_devs = []
    if bst and bst.get("available"):
        ble_devs = bst.get("devices") or []

    merged = {}  # device key -> unified entry
    with _lock:
        for rec in _devices.values():
            age = now - rec["last_seen"]
            if age > STALE * 3:
                continue
            online = age <= STALE
            key = _device_key(rec["name"])
            entry = {
                "key": key,
                "name": rec["name"],
                "host": rec["host"],
                "ip": rec["ip"],
                "ips": list(rec.get("ips") or [rec["ip"]]),
                "port": rec.get("port") or 80,
                "url": rec.get("url") or ("http://%s/" % rec["ip"]),
                "properties": rec.get("properties") or {},
                "online": online,
                "age": round(age, 1),
                "last_seen": rec["last_seen"],
                "sources": {"mdns": True, "ble": False},
                "ble": None,
                "mdns": {"host": rec["host"], "ip": rec["ip"], "online": online},
                "portal": None,
                "network": None,
                "network_age": None,
            }
            st_rec = _statuses.get(rec["id"])
            if st_rec and st_rec.get("ip") == rec["ip"] and now - st_rec["time"] <= STATUS_MAX_AGE:
                st = st_rec["status"]
                entry["portal"] = _portal_brief(st)
                entry["network"] = _network_from_status(st)
                entry["network_age"] = round(now - st_rec["time"], 1)
            merged[key] = entry

    for d in ble_devs:
        if not d.get("online"):
            continue
        key = _device_key(d.get("name"))
        if not key:
            continue
        info = d.get("info") if isinstance(d.get("info"), dict) else {}
        ble_info = {
            "address": d.get("address"),
            "name": d.get("name"),
            "id": d.get("id"),
            "rssi": d.get("rssi"),
            "age": d.get("age"),
            "online": d.get("online"),
            "connected": d.get("connected"),
            "state_bits": d.get("state_bits"),
            "flags": d.get("flags"),
            "info": info or None,
            "info_age": d.get("info_age"),
            "info_error": d.get("info_error"),
        }
        entry = merged.get(key)
        if entry is None:
            ip = d.get("ip") or info.get("ip")
            ips = list(d.get("ips") or [])
            if ip and ip not in ips:
                ips.insert(0, ip)
            entry = {
                "key": key,
                "name": d.get("name"),
                "host": (info.get("mdns") or d.get("mdns") or "MixHub.local") if ip else None,
                "ip": ip,
                "ips": ips,
                "port": 80,
                "url": ("http://%s/" % ip) if ip else None,
                "properties": {},
                "online": True,
                "age": d.get("age"),
                "last_seen": now - float(d.get("age") or 0),
                "sources": {"mdns": False, "ble": True},
                "ble": ble_info,
                "mdns": None,
                "portal": None,
                "network": _network_from_ble_info(info, d.get("flags")),
                "network_age": d.get("info_age"),
            }
            st_rec = _statuses.get("ble:" + key)
            if st_rec and st_rec.get("ip") == ip and now - st_rec["time"] <= STATUS_MAX_AGE:
                st = st_rec["status"]
                entry["portal"] = _portal_brief(st)
                entry["network"] = _network_from_status(st)
                entry["network_age"] = round(now - st_rec["time"], 1)
            merged[key] = entry
        else:
            entry["sources"]["ble"] = True
            entry["ble"] = ble_info
            entry["online"] = True
            if not entry.get("ip") and d.get("ip"):
                entry["ip"] = d["ip"]
                entry["host"] = entry.get("host") or info.get("mdns") or "MixHub.local"
                entry["url"] = "http://%s/" % d["ip"]
                entry["ips"] = list(d.get("ips") or [d["ip"]])
            if entry.get("network") is None and info:
                entry["network"] = _network_from_ble_info(info, d.get("flags"))
                entry["network_age"] = d.get("info_age")

    items = list(merged.values())
    items.sort(key=lambda d: (not d["online"], (d.get("name") or "").lower(), d.get("ip") or ""))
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
            bst = self._ble_payload()
            payload = {
                "ok": True,
                "service_type": SERVICE_TYPE,
                "scan_time": time.time(),
                "devices": devices,
                "ble": {
                    "enabled": bst.get("enabled"),
                    "available": bst.get("available"),
                    "reason": bst.get("reason"),
                    "scanning": bst.get("scanning"),
                    "adapter": bst.get("adapter"),
                    "job": bst.get("job"),
                },
            }
            self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
            return
        if path == "/api/health":
            ble_ok = False
            try:
                ble_ok = bool(ble_bridge and ble_bridge.get_bridge().available)
            except Exception:
                ble_ok = False
            self._send(200, json.dumps({"ok": True, "devices": len(snapshot()), "ble": ble_ok}),
                       "application/json; charset=utf-8")
            return
        if path in ("/api/ble/devices", "/api/ble/status"):
            self._send(200, json.dumps(self._ble_payload(), ensure_ascii=False),
                       "application/json; charset=utf-8")
            return
        if path == "/api/ble/scan":
            qs = parse_qs(urlparse(self.path).query)
            address = (qs.get("address", [""])[0] or "").strip().upper()
            force = (qs.get("force", ["0"])[0] or "").strip().lower() in ("1", "true", "yes")
            if not address or not re.match(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$", address):
                self._send(400, json.dumps({"ok": False, "error": "缺少或无效的设备蓝牙地址"},
                                           ensure_ascii=False), "application/json; charset=utf-8")
                return
            if ble_bridge is None:
                self._send(503, json.dumps({"ok": False, "error": "蓝牙模块未加载，请先安装 python3-dbus/python3-gi"},
                                           ensure_ascii=False), "application/json; charset=utf-8")
                return
            try:
                br = ble_bridge.get_bridge()
                br.pause_enrich(60)
                res = br.query_device(address, with_scan=True, force_scan=force, blocking=False)
            except Exception as exc:
                msg = str(exc)
                busy = ("蓝牙正忙" in msg) or ("已有配网任务" in msg)
                self._send(409 if busy else 502,
                           json.dumps({"ok": False, "error": msg}, ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            payload = {"ok": True}
            payload.update(res)
            self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
            return
        if path.startswith("/api/ble/jobs/"):
            job_id = path[len("/api/ble/jobs/"):].strip("/")
            job = None
            if ble_bridge is not None:
                try:
                    job = ble_bridge.get_bridge().get_job(job_id)
                except Exception:
                    job = None
            if not job:
                self._send(404, json.dumps({"ok": False, "error": "任务不存在或已过期"},
                                           ensure_ascii=False), "application/json; charset=utf-8")
                return
            self._send(200, json.dumps({"ok": True, "job": job}, ensure_ascii=False),
                       "application/json; charset=utf-8")
            return
        self._send(404, json.dumps({"ok": False, "error": "not found"}), "application/json; charset=utf-8")

    def _ble_payload(self):
        if ble_bridge is None:
            return {"ok": True, "available": False, "enabled": False,
                    "reason": "蓝牙模块未加载 (缺少 python3-dbus/python3-gi)",
                    "scanning": False, "adapter": None, "devices": [], "job": None}
        try:
            st = ble_bridge.get_bridge().status()
        except Exception as exc:
            st = {"enabled": False, "available": False, "reason": "蓝牙桥接异常: %r" % (exc,),
                  "scanning": False, "adapter": None, "devices": [], "job": None}
        payload = {"ok": True}
        payload.update(st)
        return payload

    def _read_json_body(self, limit=16384):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0:
            return {}
        if n > limit:
            n = limit
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            raise ValueError("请求格式错误 (需要 JSON)")
        if not isinstance(data, dict):
            raise ValueError("请求格式错误 (需要 JSON 对象)")
        return data

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/ble/provision":
            try:
                data = self._read_json_body()
            except ValueError as exc:
                self._send(400, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            if ble_bridge is None:
                self._send(503, json.dumps({"ok": False, "error": "蓝牙模块未加载，请先安装 python3-dbus/python3-gi"},
                                           ensure_ascii=False), "application/json; charset=utf-8")
                return
            ssid = data.get("ssid", "")
            password = data.get("password", "") or ""
            hidden = bool(data.get("hidden", False))
            address = (data.get("address") or "").strip() or None
            try:
                br = ble_bridge.get_bridge()
                br.pause_enrich(120)
                job = br.start_provision(ssid, password, hidden, address)
            except ValueError as exc:
                self._send(400, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            except Exception as exc:
                code = 409 if "已有蓝牙配网任务" in str(exc) else 503
                self._send(code, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                           "application/json; charset=utf-8")
                return
            self._send(202, json.dumps({"ok": True, "job": job}, ensure_ascii=False),
                       "application/json; charset=utf-8")
            return
        self._send(404, json.dumps({"ok": False, "error": "not found"}), "application/json; charset=utf-8")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()


def main():
    global _zeroconf
    _zeroconf = Zeroconf()
    browser = ServiceBrowser(_zeroconf, SERVICE_TYPE, _Listener())
    threading.Thread(target=_refresh_loop, daemon=True).start()
    threading.Thread(target=_status_loop, daemon=True).start()
    if ble_bridge is not None:
        try:
            b = ble_bridge.get_bridge()
            b.mdns_keys_fn = _mdns_keys
            if b.enabled:
                log("ble bridge starting (mode=%s)" % os.environ.get("FINDER_BLE", "auto"))
            else:
                log("ble bridge disabled by FINDER_BLE")
        except Exception as exc:
            log("ble bridge init error: %r" % (exc,))
    log("mdns browsing %s (stale=%.0fs, status poll=%ss)" % (SERVICE_TYPE, STALE, int(STATUS_INTERVAL)))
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
