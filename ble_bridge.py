#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MixHub 蓝牙桥接 (BlueZ BLE central).

运行在 mixhub-finder 所在设备上:
  * 后台线程持续做 LE 扫描 (过滤 16-bit 发现标签 0xFCF1 / 名称 MixHub-), 通过 BlueZ
    ObjectManager 的 GetManagedObjects 轮询维护蓝牙设备列表;
  * 收到配网请求后连接目标设备 (GATT peripheral, 由 openstick-wifi-portal 的
    ble_provision.py 提供), 写入 WiFi 配置并轮询状态直到成功/失败;
  * 同一时刻只允许一个配网任务, 任务结束后自动断开并恢复扫描。

手机端 (iOS Safari / Android Chrome / 微信内置浏览器) 只访问 find 服务的普通 HTTP
接口, 不依赖 Web Bluetooth。

依赖: python3-dbus, python3-gi (apt install python3-dbus python3-gi)。
缺少依赖或没有蓝牙适配器时自动降级: /api/ble/* 返回 available=false, 其它功能不受影响。
"""

import json
import os
import sys
import threading
import time
import uuid as _uuid
from urllib.request import ProxyHandler, Request, build_opener

try:
    import dbus
    _DEPS_OK = True
    _DEPS_ERR = ""
except Exception as _exc:  # pragma: no cover
    dbus = None
    _DEPS_OK = False
    _DEPS_ERR = repr(_exc)

BLUEZ = "org.bluez"
DISCOVERY_UUID_16 = "fcf1"
DISCOVERY_UUID_FULL = "0000fcf1-0000-1000-8000-00805f9b34fb"
SERVICE_UUID = "6d697868-7562-4d48-8000-000000000001"
CHAR_INFO_UUID = "6d697868-7562-4d48-8000-000000000002"
CHAR_STATUS_UUID = "6d697868-7562-4d48-8000-000000000003"
CHAR_CONFIG_UUID = "6d697868-7562-4d48-8000-000000000004"
CHAR_CTRL_UUID = "6d697868-7562-4d48-8000-000000000005"

CONFIG_CHUNK = 16
DISCOVERY_POLL = 1.0
DEVICE_STALE = 60.0
CONNECT_TIMEOUT = 25.0
STATUS_TIMEOUT = 70.0

STATE_WIFI = 1
STATE_HOTSPOT = 2
STATE_CONNECTING = 4
STATE_ETHERNET = 8

LOCAL_PORTAL = os.environ.get("FINDER_LOCAL_PORTAL", "http://127.0.0.1").rstrip("/")
LOCAL_JOB_TIMEOUT = 90.0

log = lambda msg: sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
_opener = build_opener(ProxyHandler({}))


def _local_portal(path, data=None, timeout=1.5):
    """请求本机配网服务 (find 所在设备自身运行 openstick-wifi-portal)。"""
    req = Request(
        LOCAL_PORTAL + path,
        data=(json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None),
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "mixhub-finder"} if data is not None else
                {"Accept": "application/json", "User-Agent": "mixhub-finder"},
    )
    with _opener.open(req, timeout=timeout) as resp:
        code = getattr(resp, "status", 200)
        raw = resp.read(65536)
    return code, json.loads(raw.decode("utf-8", "replace"))


def _norm_uuid(s):
    try:
        return str(_uuid.UUID(str(s)))
    except Exception:
        return str(s or "").lower()


def _short_uuid(s):
    u = _norm_uuid(s)
    if u.startswith("0000") and u.endswith("-0000-1000-8000-00805f9b34fb"):
        return u[4:8]
    return u


def _to_bytes(val):
    """dbus ay / bytes / list -> bytes"""
    try:
        return bytes(bytearray(int(b) & 0xFF for b in val))
    except Exception:
        return b""


def validate_wifi(ssid, password):
    import re
    if not isinstance(ssid, str) or not isinstance(password, str):
        return "参数错误"
    sb = ssid.encode("utf-8", "replace")
    if not sb.strip() or len(sb) > 32:
        return "WiFi 名称长度需为 1–32 字节"
    if any(c in ssid for c in ("\x00", "\n", "\r")):
        return "WiFi 名称包含非法字符"
    if password:
        pb = password.encode("utf-8", "replace")
        if not (8 <= len(pb) <= 63) and not re.match(r"^[0-9a-fA-F]{64}$", password):
            return "密码长度需为 8–63 位"
        if any(c in password for c in ("\x00", "\n", "\r")):
            return "密码包含非法字符"
    return None


class BleError(Exception):
    pass


class BleBridge:
    def __init__(self, enabled=True):
        self.enabled = bool(enabled)
        self.available = False
        self.reason = "尚未启动" if self.enabled else "已禁用"
        self.scanning = False
        self.adapter_address = None
        self._lock = threading.RLock()
        self._devices = {}  # address -> dict
        self._jobs = {}  # job id -> dict
        self._job_order = []
        self._active_job = None
        self._provision_lock = threading.Lock()
        self._started = False
        self._local_cache = (0.0, None)

    # ------------------------------------------------------------ 生命周期
    def start(self):
        if not self.enabled:
            return
        if not _DEPS_OK:
            self.reason = "缺少 python3-dbus/python3-gi: %s" % _DEPS_ERR
            log("BLE 桥接未启用: " + self.reason)
            return
        if self._started:
            return
        self._started = True
        self.reason = "正在启动蓝牙扫描…"
        threading.Thread(target=self._scan_loop, name="ble-scan", daemon=True).start()

    # ------------------------------------------------------------ 列表
    def devices(self):
        now = time.time()
        out = []
        with self._lock:
            for addr, rec in list(self._devices.items()):
                age = now - rec["last_seen"]
                if age > DEVICE_STALE:
                    continue
                item = dict(rec)
                item["age"] = round(age, 1)
                item["online"] = age <= DEVICE_STALE
                bits = int(rec.get("state_bits") or 0)
                item["flags"] = {
                    "wifi": bool(bits & STATE_WIFI),
                    "hotspot": bool(bits & STATE_HOTSPOT),
                    "connecting": bool(bits & STATE_CONNECTING),
                    "ethernet": bool(bits & STATE_ETHERNET),
                }
                out.append(item)
        # find 所在设备 (.35) 自己也在发 BLE 广播, 但同一块蓝牙适配器无法扫描/连接自己,
        # 因此把它作为"本机"条目加入列表; 它的配网走本机 HTTP 接口 (127.0.0.1/api/connect)。
        local = self._local_device(now)
        if local and not any(d["address"] == local["address"] for d in out):
            out.append(local)
        out.sort(key=lambda d: (d.get("name") or "", d["address"]))
        return out

    def _local_portal_status(self, now):
        t, val = self._local_cache
        if val is not None and now - t < 2.0:
            return val
        try:
            code, st = _local_portal("/api/status", timeout=1.2)
            val = st if (code == 200 and isinstance(st, dict)) else None
        except Exception:
            val = None
        self._local_cache = (now, val)
        return val

    def _local_device(self, now):
        st = self._local_portal_status(now)
        if not st:
            return None
        ble = st.get("ble") if isinstance(st.get("ble"), dict) else {}
        addr = str(ble.get("address") or "").strip().upper()
        if not addr:
            return None
        att = st.get("attempt") if isinstance(st.get("attempt"), dict) else {}
        eth = st.get("ethernet") if isinstance(st.get("ethernet"), dict) else {}
        hs = st.get("hotspot") if isinstance(st.get("hotspot"), dict) else {}
        bits = 0
        if st.get("mode") == "client" or st.get("connected"):
            bits |= STATE_WIFI
        if st.get("mode") == "ap" or hs.get("active"):
            bits |= STATE_HOTSPOT
        if st.get("mode") == "connecting" or att.get("state") == "connecting" or st.get("resetting"):
            bits |= STATE_CONNECTING
        if eth.get("connected") or eth.get("link_up"):
            bits |= STATE_ETHERNET
        name = str(ble.get("name") or ("MixHub-" + addr.replace(":", "")[-6:].lower()))
        return {
            "address": addr,
            "name": name,
            "id": name[7:] if name.startswith("MixHub-") else "",
            "rssi": None,
            "state_bits": bits,
            "connected": False,
            "local": True,
            "last_seen": now,
            "age": 0.0,
            "online": True,
            "flags": {
                "wifi": bool(bits & STATE_WIFI),
                "hotspot": bool(bits & STATE_HOTSPOT),
                "connecting": bool(bits & STATE_CONNECTING),
                "ethernet": bool(bits & STATE_ETHERNET),
            },
        }

    def status(self):
        with self._lock:
            active = dict(self._jobs[self._active_job]) if self._active_job and self._active_job in self._jobs else None
        return {
            "enabled": self.enabled,
            "available": bool(self.available),
            "reason": self.reason,
            "scanning": bool(self.scanning),
            "adapter": self.adapter_address,
            "devices": self.devices(),
            "job": active,
        }

    # ------------------------------------------------------------ 扫描线程
    def _scan_loop(self):
        bus = None
        adapter_path = None
        adapter = None
        om = None
        last_start = 0.0
        while True:
            try:
                if bus is None:
                    bus = dbus.SystemBus(private=True)
                    root = bus.get_object(BLUEZ, "/")
                    om = dbus.Interface(root, "org.freedesktop.DBus.ObjectManager")
                    objs = om.GetManagedObjects()
                    preferred = os.environ.get("FINDER_BLE_ADAPTER", "").strip()
                    for path, ifaces in objs.items():
                        if "org.bluez.Adapter1" not in ifaces:
                            continue
                        if preferred and preferred not in path:
                            continue
                        adapter_path = str(path)
                        break
                    if not adapter_path:
                        self.available = False
                        self.scanning = False
                        self.reason = "未找到蓝牙适配器 (bluez 未启动?)"
                        raise BleError(self.reason)
                    adapter_obj = bus.get_object(BLUEZ, adapter_path)
                    adapter = dbus.Interface(adapter_obj, "org.bluez.Adapter1")
                    props = dbus.Interface(adapter_obj, "org.freedesktop.DBus.Properties")
                    try:
                        self.adapter_address = str(props.Get("org.bluez.Adapter1", "Address")).upper()
                    except Exception:
                        self.adapter_address = None
                    try:
                        if not bool(props.Get("org.bluez.Adapter1", "Powered")):
                            props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True))
                    except Exception:
                        pass
                    try:
                        adapter.SetDiscoveryFilter({
                            "Transport": dbus.String("le"),
                            "UUIDs": dbus.Array([dbus.String(DISCOVERY_UUID_FULL)], signature="s"),
                            "DuplicateData": dbus.Boolean(True),
                        })
                    except Exception as exc:
                        log("BLE SetDiscoveryFilter 失败(继续): %r" % (exc,))
                    self.available = True
                    self.reason = "正在扫描蓝牙设备…"
                    log("BLE 扫描已启动 adapter=%s (%s)" % (adapter_path, self.adapter_address))
                now = time.time()
                if now - last_start >= 3.0:
                    last_start = now
                    try:
                        adapter.StartDiscovery()
                        self.scanning = True
                    except Exception as exc:
                        msg = str(exc).lower()
                        if "inprogress" in msg or "already" in msg:
                            self.scanning = True
                        else:
                            self.scanning = False
                            self.reason = "蓝牙扫描启动失败: %s" % (exc,)
                self._poll_devices(om)
                if self.available and self.reason.startswith("蓝牙扫描启动失败"):
                    self.reason = "正在扫描蓝牙设备…"
            except Exception as exc:
                self.scanning = False
                if not self.available:
                    self.reason = self.reason if "未找到" in self.reason else ("等待蓝牙服务: %s" % (exc,))
                else:
                    self.reason = "蓝牙扫描异常: %s" % (exc,)
                try:
                    if bus is not None:
                        bus.close()
                except Exception:
                    pass
                bus = None
                adapter_path = None
                adapter = None
                om = None
                time.sleep(3)
                continue
            time.sleep(DISCOVERY_POLL)

    def _poll_devices(self, om):
        objs = om.GetManagedObjects()
        now = time.time()
        seen = set()
        for path, ifaces in objs.items():
            dev = ifaces.get("org.bluez.Device1")
            if not dev:
                continue
            try:
                addr = str(dev.get("Address", "")).upper()
                if not addr or addr == (self.adapter_address or ""):
                    continue
                name = str(dev.get("Name") or dev.get("Alias") or "")
                uuids = [str(u).lower() for u in (dev.get("UUIDs") or [])]
                mfr = dev.get("ManufacturerData") or {}
                is_mixhub = False
                state_bits = 0
                mfr_id = ""
                for k, v in mfr.items():
                    try:
                        if int(k) != 0xFFFF:
                            continue
                        raw = _to_bytes(v)
                        if len(raw) >= 2 and raw[0:2] == b"MH":
                            is_mixhub = True
                            if len(raw) >= 3:
                                state_bits = raw[2]
                            if len(raw) >= 6:
                                mfr_id = raw[3:6].hex()
                            break
                    except Exception:
                        continue
                if not is_mixhub:
                    has_uuid = any(_short_uuid(u) == DISCOVERY_UUID_16 for u in uuids)
                    if has_uuid or name.startswith("MixHub-"):
                        is_mixhub = True
                if not is_mixhub:
                    continue
                rssi = dev.get("RSSI")
                rssi = int(rssi) if rssi is not None else None
                seen.add(addr)
                dev_id = name[7:] if name.startswith("MixHub-") else ""
                if not dev_id and mfr_id:
                    dev_id = mfr_id
                if not name.startswith("MixHub-") and mfr_id:
                    name = "MixHub-" + mfr_id
                rec = {
                    "address": addr,
                    "name": name or ("MixHub-" + addr.replace(":", "")[-6:].lower()),
                    "id": dev_id,
                    "rssi": rssi,
                    "state_bits": int(state_bits),
                    "connected": bool(dev.get("Connected", False)),
                    "last_seen": now,
                }
                with self._lock:
                    old = self._devices.get(addr)
                    if not old:
                        log("BLE 设备发现: %s (%s) rssi=%s" % (rec["name"], addr, rssi))
                        rec["first_seen"] = now
                    else:
                        rec["first_seen"] = old.get("first_seen", now)
                    self._devices[addr] = rec
            except Exception:
                continue
        # 清理已不存在的设备 (仍保留给过期时间处理, 这里仅在 BlueZ 完全看不到时删除)
        return seen

    # ------------------------------------------------------------ 配网任务
    def _busy(self):
        with self._lock:
            if self._active_job:
                j = self._jobs.get(self._active_job)
                if j and j.get("state") in ("queued", "connecting", "writing", "waiting"):
                    return j
        return None

    def start_provision(self, ssid, password, hidden=False, address=None):
        err = validate_wifi(ssid, password)
        if err:
            raise ValueError(err)
        devs = self.devices()
        if not address:
            if len(devs) == 1:
                address = devs[0]["address"]
            elif not devs:
                raise BleError("未扫描到可配网的 MixHub 蓝牙设备")
            else:
                raise BleError("发现多台蓝牙设备，请指定目标设备地址")
        address = str(address).upper()
        rec = next((d for d in devs if d["address"] == address), None)
        is_local = bool(rec and rec.get("local"))
        job_id = "%s-%s" % (time.strftime("%Y%m%d%H%M%S"), os.urandom(2).hex())
        job = {
            "id": job_id,
            "state": "queued",
            "message": "正在准备蓝牙连接…",
            "address": address,
            "name": (rec or {}).get("name") or ("MixHub-" + address.replace(":", "")[-6:].lower()),
            "ssid": ssid,
            "hidden": bool(hidden),
            "local": is_local,
            "ip": None,
            "created": time.time(),
            "updated": time.time(),
            "finished": None,
        }
        with self._lock:
            active = self._busy()
            if active:
                raise BleError("已有蓝牙配网任务正在进行 (%s)，请稍候" % active.get("name", ""))
            self._jobs[job_id] = job
            self._job_order.append(job_id)
            for old in self._job_order[:-20]:
                self._jobs.pop(old, None)
            self._job_order = self._job_order[-20:]
            self._active_job = job_id
        target = self._run_local_job if is_local else self._run_job
        threading.Thread(target=target, args=(job_id, ssid, password or "", bool(hidden), address),
                         name="ble-job", daemon=True).start()
        return dict(job)

    def _run_local_job(self, job_id, ssid, password, hidden, address):
        """本机 (find 所在设备) 配网: 直接调用本机配网服务 HTTP 接口, 与热点配网同一流程。"""
        t0 = time.time()
        ok = False
        msg = ""
        ip = None
        try:
            self._update_job(job_id, state="connecting", message="正在提交本机配网请求…")
            base_id = 0
            try:
                _, st0 = _local_portal("/api/status", timeout=3)
                nid = (st0.get("attempt") or {}).get("id") if isinstance(st0, dict) else None
                base_id = int(nid or 0)
            except Exception:
                base_id = 0
            try:
                code, resp = _local_portal("/api/connect", {
                    "ssid": ssid, "password": password, "hidden": bool(hidden),
                }, timeout=8)
            except Exception as exc:
                raise BleError("本机配网服务不可用: %s" % (exc,))
            if code not in (200, 202) or not isinstance(resp, dict) or not resp.get("ok"):
                err = resp.get("error") if isinstance(resp, dict) else None
                raise BleError(err or "本机配网服务拒绝请求 (HTTP %s)" % code)
            self._update_job(job_id, state="waiting", message="设备正在连接 WiFi…")
            deadline = time.time() + LOCAL_JOB_TIMEOUT
            while time.time() < deadline:
                time.sleep(1.0)
                try:
                    _, st = _local_portal("/api/status", timeout=3)
                except Exception as exc:
                    msg = "读取本机配网状态失败: %s" % (exc,)
                    continue
                att = st.get("attempt") if isinstance(st, dict) else None
                if not isinstance(att, dict):
                    continue
                if int(att.get("id") or 0) <= base_id and att.get("state") not in ("ok", "error"):
                    continue
                state = att.get("state")
                if state == "ok":
                    ok = True
                    ip = att.get("ip") or st.get("ip")
                    msg = att.get("message") or "WiFi 连接成功"
                    break
                if state == "error":
                    msg = att.get("message") or "WiFi 连接失败，请检查密码后重试"
                    break
                if state == "connecting":
                    self._update_job(job_id, message="设备正在连接 WiFi…")
            if not ok and not msg:
                msg = "等待本机连接结果超时，请检查 WiFi 密码或设备状态"
        except BleError as exc:
            msg = str(exc)
        except Exception as exc:
            msg = "本机配网异常: %r" % (exc,)
        elapsed = round(time.time() - t0, 1)
        self._update_job(job_id,
                         state="ok" if ok else "error",
                         message=msg,
                         ip=ip if ok else None,
                         elapsed=elapsed,
                         finished=time.time())
        if ok:
            log("本机配网成功: %s -> ssid='%s' ip=%s (%.1fs)" % (address, ssid, ip, elapsed))
        else:
            log("本机配网失败: %s ssid='%s': %s (%.1fs)" % (address, ssid, msg, elapsed))

    def _update_job(self, job_id, **kw):
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.update(kw)
            job["updated"] = time.time()

    def get_job(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def _run_job(self, job_id, ssid, password, hidden, address):
        t0 = time.time()
        ok = False
        msg = ""
        ip = None
        bus = None
        dev_obj = None
        dev_iface = None
        try:
            self._update_job(job_id, state="connecting", message="正在通过蓝牙连接设备…")
            bus = dbus.SystemBus(private=True)
            root = bus.get_object(BLUEZ, "/")
            om = dbus.Interface(root, "org.freedesktop.DBus.ObjectManager")
            objs = om.GetManagedObjects()
            adapter_path = None
            for path, ifaces in objs.items():
                if "org.bluez.Adapter1" in ifaces:
                    adapter_path = str(path)
                    break
            if not adapter_path:
                raise BleError("蓝牙适配器不可用")
            adapter_obj = bus.get_object(BLUEZ, adapter_path)
            adapter = dbus.Interface(adapter_obj, "org.bluez.Adapter1")
            try:
                adapter.StopDiscovery()
            except Exception:
                pass
            dev_path = None
            for path, ifaces in om.GetManagedObjects().items():
                d = ifaces.get("org.bluez.Device1")
                if d and str(d.get("Address", "")).upper() == address:
                    dev_path = str(path)
                    break
            if not dev_path:
                raise BleError("蓝牙设备已离线，请确保设备已上电并在附近")
            dev_obj = bus.get_object(BLUEZ, dev_path)
            dprops = dbus.Interface(dev_obj, "org.freedesktop.DBus.Properties")
            dev_iface = dbus.Interface(dev_obj, "org.bluez.Device1")
            props = dev_obj.GetAll("org.bluez.Device1", dbus_interface="org.freedesktop.DBus.Properties")
            if not bool(props.get("Connected", False)):
                try:
                    dev_iface.Connect()
                except Exception as exc:
                    m = str(exc).lower()
                    if "alreadyconnected" not in m and "inprogress" not in m:
                        raise BleError("蓝牙连接失败: %s" % (exc,))
            # 等待 GATT 服务解析
            deadline = time.time() + CONNECT_TIMEOUT
            resolved = False
            while time.time() < deadline:
                try:
                    if bool(dprops.Get("org.bluez.Device1", "ServicesResolved")):
                        resolved = True
                        break
                except Exception:
                    pass
                time.sleep(0.5)
            if not resolved:
                raise BleError("蓝牙 GATT 服务解析超时，设备可能不支持蓝牙配网或尚未运行新版本")

            # 查找 GATT 特征
            objs = om.GetManagedObjects()
            svc_path = None
            for path, ifaces in objs.items():
                if not str(path).startswith(dev_path + "/"):
                    continue
                svc = ifaces.get("org.bluez.GattService1")
                if svc and _norm_uuid(svc.get("UUID", "")) == SERVICE_UUID:
                    svc_path = str(path)
                    break
            if not svc_path:
                raise BleError("设备未提供 MixHub 蓝牙配网服务")
            chars = {}
            for path, ifaces in objs.items():
                if not str(path).startswith(svc_path + "/"):
                    continue
                ch = ifaces.get("org.bluez.GattCharacteristic1")
                if not ch:
                    continue
                if str(ch.get("Service", "")) != svc_path:
                    continue
                chars[_norm_uuid(ch.get("UUID", ""))] = str(path)
            for need, nm in ((CHAR_INFO_UUID, "INFO"), (CHAR_STATUS_UUID, "STATUS"),
                             (CHAR_CONFIG_UUID, "CONFIG"), (CHAR_CTRL_UUID, "CTRL")):
                if need not in chars:
                    raise BleError("设备缺少 GATT 特征 %s" % nm)

            def char_iface(uuid_):
                return dbus.Interface(bus.get_object(BLUEZ, chars[uuid_]), "org.bluez.GattCharacteristic1")

            def read_json(uuid_):
                raw = _to_bytes(char_iface(uuid_).ReadValue(dbus.Dictionary({}, signature="sv")))
                return json.loads(raw.decode("utf-8", "replace"))

            ctrl = char_iface(CHAR_CTRL_UUID)
            cfg = char_iface(CHAR_CONFIG_UUID)
            status_ch = char_iface(CHAR_STATUS_UUID)

            try:
                initial = read_json(CHAR_STATUS_UUID)
                start_seq = int(initial.get("seq") or 0)
            except Exception:
                start_seq = 0
            try:
                info = read_json(CHAR_INFO_UUID)
                if info.get("name"):
                    self._update_job(job_id, name=info.get("name"))
            except Exception:
                pass

            # 清空配置缓冲 -> 分片写入 JSON
            opts = dbus.Dictionary({}, signature="sv")
            try:
                ctrl.WriteValue(dbus.Array([dbus.Byte(b) for b in b"CLEAR"], signature="y"), opts)
            except Exception as exc:
                raise BleError("清空设备配置缓冲失败: %s" % (exc,))
            payload = json.dumps({
                "v": 1, "ssid": ssid, "password": password,
                "hidden": bool(hidden), "ts": int(time.time()),
            }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(payload) > 1024:
                raise BleError("WiFi 配置数据过长")
            self._update_job(job_id, state="writing", message="正在通过蓝牙发送 WiFi 配置…")
            chunks = [payload[i:i + CONFIG_CHUNK] for i in range(0, len(payload), CONFIG_CHUNK)]
            for idx, part in enumerate(chunks):
                try:
                    cfg.WriteValue(
                        dbus.Array([dbus.Byte(b) for b in part], signature="y"),
                        dbus.Dictionary({"offset": dbus.UInt16(0)}, signature="sv"),
                    )
                except Exception as exc:
                    raise BleError("蓝牙写入配置失败 (%d/%d): %s" % (idx + 1, len(chunks), exc))
                time.sleep(0.03)

            self._update_job(job_id, state="waiting", message="配置已发送，设备正在连接 WiFi…")
            deadline = time.time() + STATUS_TIMEOUT
            last_state = None
            last_msg = ""
            while time.time() < deadline:
                time.sleep(1.0)
                try:
                    st = read_json(CHAR_STATUS_UUID)
                except Exception as exc:
                    last_msg = "读取设备状态失败: %s" % (exc,)
                    continue
                seq = int(st.get("seq") or 0)
                state = str(st.get("state") or "idle")
                message = str(st.get("message") or "")
                if seq <= start_seq:
                    # 设备还没解析完配置 (分片未全部到达/校验中)
                    continue
                if state == "ok":
                    ok = True
                    ip = st.get("ip")
                    msg = message or "WiFi 连接成功"
                    break
                if state == "error":
                    msg = message or "WiFi 连接失败，请检查密码后重试"
                    break
                if state == "connecting":
                    if last_state != "connecting":
                        last_state = "connecting"
                    if message and message != last_msg:
                        last_msg = message
                        self._update_job(job_id, message=message)
                else:
                    # idle / 未知: 设备可能已重启或返回旧状态
                    if seq == start_seq:
                        continue
            if not ok and not msg:
                msg = last_msg or "等待设备连接结果超时，请检查 WiFi 密码或设备状态"
        except BleError as exc:
            msg = str(exc)
        except Exception as exc:
            msg = "蓝牙配网异常: %r" % (exc,)
        finally:
            try:
                if dev_obj is not None and dev_iface is not None:
                    try:
                        dev_iface.Disconnect()
                    except Exception:
                        pass
            except Exception:
                pass
            if bus is not None:
                try:
                    bus.close()
                except Exception:
                    pass
        elapsed = round(time.time() - t0, 1)
        self._update_job(job_id,
                         state="ok" if ok else "error",
                         message=msg,
                         ip=ip if ok else None,
                         elapsed=elapsed,
                         finished=time.time())
        if ok:
            log("BLE 配网成功: %s -> ssid='%s' ip=%s (%.1fs)" % (address, ssid, ip, elapsed))
        else:
            log("BLE 配网失败: %s ssid='%s': %s (%.1fs)" % (address, ssid, msg, elapsed))


# ---------------------------------------------------------------------------
# 延迟初始化单例, 供 server.py 调用
# ---------------------------------------------------------------------------
_bridge = None
_init_lock = threading.Lock()


def get_bridge():
    global _bridge
    if _bridge is not None:
        return _bridge
    with _init_lock:
        if _bridge is None:
            mode = os.environ.get("FINDER_BLE", "auto").strip().lower()
            enabled = mode not in ("0", "false", "no", "off", "disabled")
            _bridge = BleBridge(enabled=enabled)
            _bridge.start()
        return _bridge
