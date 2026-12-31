#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MixHub 蓝牙桥接 (BlueZ BLE central).

运行在 mixhub-finder 所在设备上:
  * 后台线程持续做 LE 扫描 (过滤 16-bit 发现标签 0xFCF1 / 名称 MixHub-), 通过 BlueZ
    ObjectManager 的 GetManagedObjects 轮询维护蓝牙设备列表;
  * 后台线程定期连接蓝牙设备读取 INFO 特征 (设备通过蓝牙传出的局域网地址/联网状态等),
    供 find 页面与 mDNS 设备合并显示;
  * 收到请求后连接目标设备 (GATT peripheral, 由 openstick-wifi-portal 的
    ble_provision.py 提供): 可读取设备扫描到的附近 WiFi 列表 (SCAN 特征), 或写入 WiFi
    配置并轮询状态直到成功/失败;
  * 同一时刻只允许一个蓝牙连接任务 (查询/扫描列表/配网), 任务结束后自动断开并恢复扫描。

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
CHAR_SCAN_UUID = "6d697868-7562-4d48-8000-000000000006"

CONFIG_CHUNK = 16
SCAN_CHUNK_LIMIT = 9000
DISCOVERY_POLL = 1.0
DEVICE_STALE = 60.0
CONNECT_TIMEOUT = 25.0
STATUS_TIMEOUT = 70.0
INFO_TTL = 25.0            # 后台刷新设备 INFO (蓝牙传出的局域网地址等) 的周期
INFO_FAIL_BACKOFF = 8.0    # 查询失败后的重试间隔
INFO_STALE = 180.0         # 超过该时间的 INFO 不再展示
SCAN_CACHE_TTL = 20.0

STATE_WIFI = 1
STATE_HOTSPOT = 2
STATE_CONNECTING = 4
STATE_ETHERNET = 8

log = lambda msg: sys.stdout.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))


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
        self._infos = {}    # address -> {"attempt": ts, "ts": ts, "info": dict, "error": str}
        self._scans = {}    # address -> {"ts": ts, "networks": [...], "info": dict}
        self._jobs = {}     # job id -> dict
        self._job_order = []
        self._active_job = None
        # 同一时刻只允许一个蓝牙连接 (后台 INFO 刷新 / 读取 WiFi 列表 / 配网任务)
        self._conn_lock = threading.Lock()
        self._conn_active = False
        self._started = False
        # 已被局域网 mDNS 发现的设备短名集合: 这些设备的 IP/状态由 mDNS + /api/status 提供,
        # 不需要后台反复通过蓝牙连接去读 INFO (每次连接约 10-20 秒)。
        self._known_lan = set()
        # 交互请求(扫描 WiFi 列表/开始配网)前调用 pause_enrich 暂停后台 INFO 刷新, 避免后台连接长期占锁
        self.enrich_pause_until = 0.0
        # 由 server.py 注入: 返回当前已通过 mDNS 发现的设备短名列表 (每次刷新, 避免竞态)
        self.mdns_keys_fn = None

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
        self._start_ts = time.time()
        self.reason = "正在启动蓝牙扫描…"
        threading.Thread(target=self._scan_loop, name="ble-scan", daemon=True).start()
        threading.Thread(target=self._enrich_loop, name="ble-enrich", daemon=True).start()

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
                info_rec = self._infos.get(addr) or {}
                info = info_rec.get("info")
                info_ts = float(info_rec.get("ts") or 0)
                if isinstance(info, dict) and info and (now - info_ts) <= INFO_STALE:
                    item["info"] = info
                    item["info_age"] = round(now - info_ts, 1)
                    item["ip"] = info.get("ip")
                    item["ips"] = list(info.get("ips") or [])
                    item["mdns"] = info.get("mdns") or "MixHub.local"
                else:
                    item["info"] = None
                    item["info_age"] = None
                    item["ip"] = None
                    item["ips"] = []
                    item["mdns"] = None
                item["info_error"] = info_rec.get("error")
                out.append(item)
        out.sort(key=lambda d: (d.get("name") or "", d["address"]))
        return out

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
                if not self._conn_active:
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
                else:
                    self.scanning = False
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
        return seen

    def set_known_lan(self, keys):
        """告知桥接哪些设备短名已通过局域网 mDNS 发现 (跳过其后台 INFO 查询)。"""
        self._known_lan = set(str(k).split(".")[0].strip().lower() for k in (keys or []))

    def pause_enrich(self, seconds=30.0):
        """暂停后台 INFO 刷新一段时间, 让交互请求 (scan / provision) 优先拿到蓝牙连接。"""
        try:
            self.enrich_pause_until = max(self.enrich_pause_until, time.time() + float(seconds))
        except Exception:
            pass

    # ------------------------------------------------------------ 后台 INFO 刷新
    def _enrich_loop(self):
        """为仅通过蓝牙发现的设备读取 INFO 特征 (蓝牙传出的局域网 IP、SSID、网口/热点状态等)。

        已被 mDNS 发现的设备由 /api/status 提供状态, 不在这里重复连接, 避免频繁占用蓝牙。
        """
        while True:
            try:
                if self.enabled and self.available and (time.time() - getattr(self, "_start_ts", 0)) >= 8.0:
                    now = time.time()
                    if now < getattr(self, "enrich_pause_until", 0.0):
                        time.sleep(0.5)
                        continue
                    known = set(self._known_lan)
                    if self.mdns_keys_fn is not None:
                        try:
                            known |= set(str(k).split(".")[0].strip().lower()
                                         for k in (self.mdns_keys_fn() or []))
                        except Exception:
                            pass
                    for d in self.devices():
                        if d.get("age", 999) > 15:
                            continue
                        if str(d.get("name") or "").split(".")[0].strip().lower() in known:
                            continue
                        addr = d["address"]
                        with self._lock:
                            rec = dict(self._infos.get(addr) or {})
                        has_info = bool(rec.get("info"))
                        last_try = float(rec.get("attempt") or 0)
                        wait = INFO_TTL if has_info else INFO_FAIL_BACKOFF
                        if now - last_try < wait:
                            continue
                        if self._busy() or self._conn_active or self._conn_lock.locked():
                            break
                        try:
                            self.query_device(addr, with_scan=False, blocking=False)
                        except Exception as exc:
                            with self._lock:
                                r = dict(self._infos.get(addr) or {})
                                r["attempt"] = time.time()
                                r["error"] = str(exc)
                                self._infos[addr] = r
                        break  # 每轮只处理一台, 下一轮重新评估
            except Exception as exc:
                log("BLE INFO 刷新异常: %r" % (exc,))
            time.sleep(1.0)

    # ------------------------------------------------------------ 连接辅助
    def _note_info(self, address, info=None, error=None):
        with self._lock:
            rec = dict(self._infos.get(address) or {})
            rec["attempt"] = time.time()
            if info is not None:
                rec["info"] = info
                rec["ts"] = time.time()
                rec["error"] = None
            elif error:
                rec["error"] = str(error)
            self._infos[address] = rec

    def _open_gatt(self, address):
        """连接设备并定位 MixHub GATT 特征。成功返回 ctx, 失败抛出 BleError 并清理连接。"""
        bus = None
        dev_iface = None
        try:
            bus = dbus.SystemBus(private=True)
            root = bus.get_object(BLUEZ, "/")
            om = dbus.Interface(root, "org.freedesktop.DBus.ObjectManager")
            objs = om.GetManagedObjects()
            adapter_path = None
            preferred = os.environ.get("FINDER_BLE_ADAPTER", "").strip()
            for path, ifaces in objs.items():
                if "org.bluez.Adapter1" in ifaces:
                    if preferred and preferred not in str(path):
                        continue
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
                # 外设刚断开连接后可能需要一点时间才重新开始广播, Connect 可能超时;
                # 这里用较短的 D-Bus 超时重试, 期间 bluetoothd 仍在后台尝试连接 (InProgress)。
                last_exc = None
                connect_deadline = time.time() + 40.0
                attempt = 0
                while time.time() < connect_deadline and attempt < 4:
                    attempt += 1
                    remaining = max(3.0, min(12.0, connect_deadline - time.time()))
                    try:
                        dev_iface.Connect(timeout=remaining)
                        last_exc = None
                        break
                    except Exception as exc:
                        m = str(exc).lower()
                        if "alreadyconnected" in m or "inprogress" in m:
                            last_exc = None
                            break
                        last_exc = exc
                        log("BLE 连接 %s 第 %d 次未完成: %s" % (address, attempt, exc))
                        if time.time() < connect_deadline:
                            time.sleep(1.5)
                if last_exc is not None:
                    raise BleError("蓝牙连接失败(%d 次重试): %s" % (attempt, last_exc))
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

            return {
                "bus": bus,
                "dev_obj": dev_obj,
                "dev_iface": dev_iface,
                "dprops": dprops,
                "chars": chars,
                "char_iface": char_iface,
                "read_json": read_json,
                "address": address,
            }
        except Exception:
            try:
                if dev_iface is not None:
                    try:
                        dev_iface.Disconnect()
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                if bus is not None:
                    bus.close()
            except Exception:
                pass
            if isinstance(sys.exc_info()[1], BleError):
                raise
            raise

    @staticmethod
    def _close_gatt(ctx):
        if not ctx:
            return
        try:
            if ctx.get("dev_iface") is not None:
                try:
                    ctx["dev_iface"].Disconnect()
                except Exception as exc:
                    log("BLE 断开连接返回异常(继续): %r" % (exc,))
                # 等待 BlueZ 确认断开, 避免外设仍认为处于连接状态而停止广播
                try:
                    dprops = ctx.get("dprops")
                    deadline = time.time() + 3.0
                    while dprops is not None and time.time() < deadline:
                        time.sleep(0.2)
                        if not bool(dprops.Get("org.bluez.Device1", "Connected")):
                            break
                except Exception:
                    pass
        except Exception:
            pass
        try:
            if ctx.get("bus") is not None:
                ctx["bus"].close()
        except Exception:
            pass

    def _read_scan(self, ctx):
        """读取设备扫描到的附近 WiFi 列表 (SCAN 特征, 长数据按 offset 分片读取)。"""
        chars = ctx["chars"]
        if CHAR_SCAN_UUID not in chars:
            raise BleError("设备固件不支持通过蓝牙读取 WiFi 列表，请手动输入 WiFi 名称或升级配网服务")
        ch = ctx["char_iface"](CHAR_SCAN_UUID)
        raw = b""
        off = 0
        while off < SCAN_CHUNK_LIMIT:
            opts = dbus.Dictionary({"offset": dbus.UInt16(off)}, signature="sv")
            chunk = _to_bytes(ch.ReadValue(opts))
            if not chunk:
                break
            raw += chunk
            off += len(chunk)
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                continue
        if not raw:
            raise BleError("设备未返回 WiFi 列表")
        return json.loads(raw.decode("utf-8"))

    # ------------------------------------------------------------ 查询设备 (INFO / SCAN)
    def query_device(self, address, with_scan=False, force_scan=False, blocking=True):
        """连接设备读取 INFO (局域网地址等), 可选读取设备扫描到的 WiFi 列表。

        返回 {"address", "info", "networks", "elapsed"}; 同一时刻只允许一个蓝牙连接。
        """
        address = str(address or "").strip().upper()
        if not address:
            raise BleError("缺少设备蓝牙地址")
        if not self._conn_lock.acquire(blocking=blocking):
            raise BleError("蓝牙正忙（正在配网或查询其他设备），请稍后重试")
        self._conn_active = True
        ctx = None
        t0 = time.time()
        try:
            if self._busy():
                raise BleError("已有配网任务正在进行，请稍候再试")
            ctx = self._open_gatt(address)
            try:
                info = ctx["read_json"](CHAR_INFO_UUID)
            except Exception as exc:
                raise BleError("读取设备信息失败: %s" % (exc,))
            if not isinstance(info, dict):
                info = {}
            networks = None
            if with_scan:
                try:
                    if force_scan and CHAR_CTRL_UUID in ctx["chars"]:
                        ctx["char_iface"](CHAR_CTRL_UUID).WriteValue(
                            dbus.Array([dbus.Byte(b) for b in b"SCAN"], signature="y"),
                            dbus.Dictionary({}, signature="sv"),
                        )
                        time.sleep(0.15)
                    scan = self._read_scan(ctx)
                except BleError:
                    raise
                except Exception as exc:
                    raise BleError("读取设备 WiFi 列表失败: %s" % (exc,))
                if isinstance(scan, dict) and isinstance(scan.get("networks"), list):
                    networks = []
                    for n in scan.get("networks"):
                        if not isinstance(n, dict) or not n.get("ssid"):
                            continue
                        try:
                            sig = int(n.get("signal") or 0)
                        except Exception:
                            sig = 0
                        networks.append({
                            "ssid": str(n.get("ssid"))[:64],
                            "signal": sig,
                            "secure": bool(n.get("secure")),
                        })
                    networks.sort(key=lambda x: -x["signal"])
                else:
                    networks = []
            self._note_info(address, info=info)
            if with_scan:
                with self._lock:
                    self._scans[address] = {"ts": time.time(), "networks": networks or [], "info": info}
            return {
                "address": address,
                "info": info,
                "networks": networks,
                "elapsed": round(time.time() - t0, 1),
            }
        except BleError:
            if not with_scan:
                self._note_info(address, error="查询失败")
            raise
        except Exception as exc:
            if not with_scan:
                self._note_info(address, error=repr(exc))
            raise BleError("蓝牙查询异常: %r" % (exc,))
        finally:
            self._close_gatt(ctx)
            self._conn_active = False
            try:
                self._conn_lock.release()
            except Exception:
                pass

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
        job_id = "%s-%s" % (time.strftime("%Y%m%d%H%M%S"), os.urandom(2).hex())
        job = {
            "id": job_id,
            "state": "queued",
            "message": "正在准备蓝牙连接…",
            "address": address,
            "name": (rec or {}).get("name") or ("MixHub-" + address.replace(":", "")[-6:].lower()),
            "ssid": ssid,
            "hidden": bool(hidden),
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
        threading.Thread(target=self._run_job, args=(job_id, ssid, password or "", bool(hidden), address),
                         name="ble-job", daemon=True).start()
        return dict(job)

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
        ctx = None
        try:
            self._update_job(job_id, state="connecting", message="正在通过蓝牙连接设备…")
            if not self._conn_lock.acquire(timeout=15):
                raise BleError("蓝牙正忙，请稍后重试")
            self._conn_active = True
            ctx = self._open_gatt(address)
            chars = ctx["chars"]
            char_iface = ctx["char_iface"]
            read_json = ctx["read_json"]

            ctrl = char_iface(CHAR_CTRL_UUID)
            cfg = char_iface(CHAR_CONFIG_UUID)

            try:
                initial = read_json(CHAR_STATUS_UUID)
                start_seq = int(initial.get("seq") or 0)
            except Exception:
                start_seq = 0
            try:
                info = read_json(CHAR_INFO_UUID)
                if isinstance(info, dict) and info.get("name"):
                    self._update_job(job_id, name=info.get("name"))
            except Exception:
                info = None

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
            status_obj = None
            while time.time() < deadline:
                time.sleep(1.0)
                try:
                    st = read_json(CHAR_STATUS_UUID)
                except Exception as exc:
                    last_msg = "读取设备状态失败: %s" % (exc,)
                    continue
                status_obj = st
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
            # 更新 INFO 缓存: 成功时立刻带上新 IP
            if ok:
                base = dict(info or {})
                if ip:
                    base["ip"] = ip
                    ips = list(base.get("ips") or [])
                    if ip not in ips:
                        ips.insert(0, ip)
                    base["ips"] = ips
                if base:
                    base["name"] = base.get("name") or ssid
                    with self._lock:
                        old = self._infos.get(address) or {}
                        merged = dict(old.get("info") or {})
                        merged.update(base)
                        self._infos[address] = {
                            "attempt": time.time(), "ts": time.time(),
                            "info": merged, "error": None,
                        }
            elif isinstance(status_obj, dict):
                # 失败时设备恢复原网络, 尝试同步最新 INFO 以便页面显示正确状态
                try:
                    info2 = read_json(CHAR_INFO_UUID)
                    if isinstance(info2, dict) and info2:
                        self._note_info(address, info=info2)
                except Exception:
                    pass
        except BleError as exc:
            msg = str(exc)
        except Exception as exc:
            msg = "蓝牙配网异常: %r" % (exc,)
        finally:
            self._close_gatt(ctx)
            if self._conn_active:
                self._conn_active = False
                try:
                    self._conn_lock.release()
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
