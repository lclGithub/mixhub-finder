# MixHub 设备发现

极简网页服务：通过 mDNS 自动扫描局域网内运行 MixHub 配网服务的设备，快速显示设备名称与局域网 IP，点击卡片直接进入设备配网界面。

对外域名：`https://find.chuizikeji.com`（Cloudflare Tunnel `mixhub-find` 通过设备本机 `http://127.0.0.1:8895` 反代）。服务和隧道都运行在第三台 MixHub 设备（`192.168.31.35`）上，本电脑不再运行。

## 功能

- 浏览器 mDNS 服务 `_mixhub._tcp.local.`（由各设备的 `openstick-wifi-portal` 安装脚本通过 avahi 广播）。所有设备的主机名/avahi `host-name` 统一为 `MixHub`，生产环境单台设备的 mDNS 地址恒为 `MixHub.local`；`/api/devices` 的 `host` 字段统一归一化为 `MixHub.local`（多台测试设备在同一局域网时 avahi 会临时改名 `MixHub-2.local`/`MixHub-3.local`，仅作归一化处理，不改变设备配置）。
- 极简移动端友好页面，风格与配网页面一致；每 5 秒自动刷新。
- 设备卡片显示：设备名、在线状态、配网接入状态（WiFi / 网口 / 热点，含 SSID 与网卡名）、局域网 IP、主机名、入口地址；点击直接打开 `http://<设备IP>/`。
- 配网状态：后台线程定时请求各在线设备的 `http://<设备IP>/api/status`，提取当前是否通过 WiFi（`connected` + `ssid`）或网口（`ethernet`）接入，以及热点是否开启；结果缓存在 `/api/devices` 的 `network` 字段中（`kind`: `wifi` / `ethernet` / `both` / `hotspot` / `none`）。
- **蓝牙（BLE）发现与配网（优先入口）**：find 服务所在设备（`.35`）通过 BlueZ 作为 BLE 主机持续扫描附近发出 `MixHub-*` 广播的设备。手机无需连接设备热点，点设备卡片上的「蓝牙配网」即可由服务器经蓝牙把 WiFi 凭据下发给设备并返回结果（成功显示设备 IP）。手机端只使用普通 HTTP/JSON，不依赖 Web Bluetooth，**iOS Safari、Android Chrome、微信内置浏览器均可使用**；设备热点配网（`MixHub` → `192.168.4.1`）与蓝牙配网同时可用、互不影响。缺少 `python3-dbus`/`python3-gi` 或蓝牙适配器时自动降级，仅 mDNS 功能不受影响。
- **统一设备列表**：mDNS 发现的 `MixHub-<id6>._mixhub._tcp.local.` 与 BLE 广播的 `MixHub-<id6>` 按短名 `mixhub-<id6>` 合并，同一台设备在 `/api/devices` 与页面上只显示一张卡片（`sources` 标明 `mdns`/`ble`，同时附带 `ble` 与 `mdns` 详情）。
- **已配网设备直接展示「已连接」卡片**：设备一旦已连接 WiFi 和/或已接入网口（含仅网口接入，来自 `/api/status` 或 BLE INFO），首页卡片直接按设备配网页面的已连接样式展示：徽标「已连接 WiFi / 网口 / WiFi + 网口」、当前 WiFi SSID、WiFi 局域网 IP、网口接入状态与网口 IP、`http://<IP>` 提示、「进入MixHub融合网关」(`:8888`)、「请求远程调试」(`:8889`)、「更换 WiFi →」与「重置 WiFi（忘记当前网络）」。更换 WiFi 在设备支持 BLE 时直接打开蓝牙配网弹层（可远程经 find 蓝牙桥接或手机直连重新选网），否则打开设备页面 `http://<IP>/?setup=1`；重置 WiFi 打开 `http://<IP>/?reset=1`（设备端自动弹出确认框）。
- **未配网设备卡片**：显示设备名、在线状态、网络 chips（WiFi/网口/热点及 SSID/网卡名）、IP（无局域网地址时显示“尚未接入局域网”）、`MixHub.local`、蓝牙信号、来源标签。有 BLE 时主按钮为「蓝牙配网」、次按钮为「进入配网页面 →」；仅 mDNS 设备只显示「进入配网页面 →」。
- **蓝牙传递局域网地址与设备端 WiFi 列表**：仅通过蓝牙发现的设备，后台线程每约 25 秒短暂连接读取 INFO 特征（含 `ip/ips/wifi_ip/ethernet_ip/ethernet_iface/hotspot_ssid/hotspot_ip/mode/ssid/ethernet/hotspot/mdns`），用于在未接入（或尚未被 mDNS 发现）时展示设备局域网 IP 与状态；设备端新增 SCAN 特征返回设备扫描到的附近 WiFi 列表。
- **手机蓝牙直连（Web Bluetooth，异地可用）**：页面支持手机浏览器直接作为 BLE 主机连接身边的设备（`navigator.bluetooth.requestDevice` 过滤 `namePrefix: MixHub-` / 服务 `0xfcf1`，使用与 find 服务端完全相同的 GATT 协议：读 INFO/SCAN、写 CTRL `CLEAR`/`SCAN` 与 CONFIG、轮询 STATUS）。此时 **find 服务只负责托管页面（可部署在任何地方），手机与设备在用户身边即可完成配网**，不要求设备在 find 服务的蓝牙覆盖范围内；通过手机读到的设备同样合并进统一设备卡片（来源标签「手机蓝牙」），设备上报的局域网 IP 也会显示。浏览器支持情况：Android Chrome/Edge、桌面 Chrome/Edge 原生支持；iOS/iPadOS Safari 不支持原生 Web Bluetooth，可安装 App Store 的 **Bluefy** 浏览器（内置 Web Bluetooth）或 **beacio** Safari 扩展后打开本页；微信内置浏览器不支持，需点右上角「在浏览器中打开」。页面会检测 `navigator.bluetooth`，不支持时给出上述引导。注意：手机与设备仍必须在蓝牙范围内（约 10 米），这是 BLE 物理限制；若设备与手机也相隔异地，需要设备附近有本地 BLE 网关（见下方「现场蓝牙代理」）。
- **现场蓝牙代理（自托管页面 + 本地 BLE 代理，推荐异地场景）**：find 页面托管在任意 HTTPS 位置（如 `https://find.chuizikeji.com`），手机与待配网设备在同一现场，现场另有一台带蓝牙的盒子运行 `ble_proxy.py`（**不能是待配网设备自身**，同一适配器不能既做外设又做主机）。页面「现场蓝牙代理」面板填入代理地址（如 `ble.chuizikeji.com`——HTTPS 页面自动使用 `wss://`，路径为空自动补 `/ws/ble`），页面经 WebSocket 向代理发送 RPC 完成扫描/配网。此时手机无需 Web Bluetooth、无需安装 App，**iOS Safari、Android Chrome、微信内置浏览器均可直接配网**。代理设备按 `mixhub-<id6>` 合并进统一设备卡片（来源标签「现场代理」，`sources.proxy=true`）；通道优先级：手机直连 > 现场代理 > find 服务端蓝牙；代理不可用时自动降级到其余通道。
- **蓝牙配网弹层**：复用热点配网的「扫描附近 WiFi → 选择 → 输入密码 → 连接」流程（弹层同时服务于 find 服务端蓝牙与手机蓝牙直连两种通道）。打开弹层即调用 `/api/ble/scan?address=...` 读取设备扫描到的 WiFi 列表（名称、已加密、信号条），点击选中并回填 SSID；支持手动输入 SSID、隐藏网络复选框、密码明文切换（选中开放网络时隐藏密码输入）；「重新扫描」带 `force=1` 写 CTRL `SCAN` 让设备端强制重新扫描；提交 `/api/ble/provision` 后每秒轮询任务进度，成功显示 IP 与打开链接，失败给出原因并提示热点配网 `MixHub` / `192.168.4.1` 仍可用。
- 接口：
  - `GET /api/devices`：统一设备列表（每台设备一条，含 `key`/`sources{mdns,ble}`/`ble`/`mdns`/`ip`/`url`/`network`/`portal`），顶层 `ble` 字段为蓝牙桥接状态（含 `available`、`job`）
  - `GET /api/health`：健康检查（含 `ble` 是否可用）
  - `GET /api/ble/devices`：当前扫描到的 MixHub 蓝牙设备（地址、名称、RSSI、广播状态位 `flags`，以及缓存的 `info`/`info_age`/`ip`/`ips`/`mdns`/`info_error`）及蓝牙可用状态/当前任务
  - `GET /api/ble/scan?address=AA:BB:..&force=0|1`：经蓝牙读取目标设备扫描到的附近 WiFi 列表与 INFO：成功 `200` 返回 `{"ok":true,"info":{...},"networks":[...]}`；`400` 地址非法；`409` 蓝牙正忙（有其他连接/任务）；`502` 蓝牙读取失败；`503` 蓝牙不可用。`force=1` 会让设备端强制重新扫描
  - `POST /api/ble/provision`：JSON `{"address":"AA:BB:..","ssid":"...","password":"...","hidden":false}`，`address` 省略且仅发现一台设备时可自动选择；返回 `202` 与 `job`，同一时刻只允许一个任务（`409`）
  - `GET /api/ble/jobs/<id>`：轮询配网任务进度：`state` 为 `queued`/`connecting`/`writing`/`waiting`/`ok`/`error`，成功时带 `ip`，失败时 `message` 给出原因

## 运行

依赖 Python 3 + `zeroconf`；蓝牙发现/配网另需 BlueZ（`bluetooth.service`）与 `python3-dbus`、`python3-gi`（缺失时自动降级，仅 mDNS 可用）：

```bash
pip install -r requirements.txt
python server.py
```

### 设备端 systemd 部署（推荐）

在 MixHub 设备（如第三台 `192.168.31.35`，Armbian/Debian）上执行：

```bash
sudo bash deploy/install.sh
```

脚本会安装 `python3-zeroconf`（apt）及蓝牙桥接依赖 `python3-dbus`/`python3-gi`（apt，失败不阻塞安装）、复制 `server.py`/`ble_bridge.py`/`index.html` 到 `/opt/mixhub-finder`，安装并启用 `mixhub-finder.service`（以固定非 root 用户 `nobody`/`nogroup` 运行——不能用 `DynamicUser=yes`，否则连接系统 D-Bus/BlueZ 会 `NoReply`；`FINDER_HOST=0.0.0.0`、`FINDER_PORT=8895`、`FINDER_BLE=auto`，开机自启、异常自动重启）。安装后访问 `http://<设备IP>:8895/` 即可，例如 `http://192.168.31.35:8895/`。

> 蓝牙配网由 find 服务所在设备的蓝牙适配器完成；`/api/ble/devices` 只显示该适配器扫描到的附近设备（目标设备需已部署带 `ble_provision.py` 的新版 `openstick-wifi-portal`）。find 所在设备本身无法通过自己的蓝牙主机连接自己，给它配网请用热点（`MixHub` → `192.168.4.1`）或局域网 `http://<IP>/` 页面。

默认监听 `127.0.0.1:8895`；在设备上通过 systemd 部署时监听 `0.0.0.0:8895`（局域网/Cloudflare 隧道可达）。环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FINDER_HOST` | `127.0.0.1` | 监听地址，局域网直连可设 `0.0.0.0` |
| `FINDER_PORT` | `8895` | 监听端口 |
| `FINDER_SERVICE_TYPE` | `_mixhub._tcp.local.` | 要浏览的 mDNS 服务类型 |
| `FINDER_STALE` | `30` | 超过多少秒未刷新视为离线 |
| `FINDER_STATUS_INTERVAL` | `3` | 轮询设备 `/api/status` 的间隔（秒） |
| `FINDER_STATUS_TIMEOUT` | `2` | 单个设备 `/api/status` 请求超时（秒） |
| `FINDER_STATUS_MAX_AGE` | `15` | 配网状态超过多少秒未刷新则不再展示 |
| `FINDER_BLE` | `auto` | 蓝牙发现/配网：`auto`/`1` 开启（缺少依赖或适配器时降级），`0`/`false` 关闭 |
| `FINDER_BLE_ADAPTER` | 空 | 指定蓝牙适配器 D-Bus 路径子串（如 `hci0`），留空自动选择第一个 |

## 现场蓝牙代理（异地配网）

适用于：find 服务部署在云端/异地，手机与待配网设备在同一现场。现场一台带蓝牙的 Linux 盒子（Armbian/Debian，如另一台 MixHub 设备）运行 `ble_proxy.py`，手机浏览器加载 find 页面后通过 `wss://` 连接该代理，由代理用本地蓝牙适配器扫描并给附近设备配网。

```
手机浏览器 (iOS Safari / 安卓 / 微信) ──HTTPS──> find 页面 (可异地托管)
        │
        └── WSS (WebSocket /ws/ble) ──> 现场盒子 ble_proxy.py ──BLE──> 待配网设备 MixHub-xxxxxx
```

### 现场盒子部署

```bash
sudo bash deploy/install-proxy.sh
```

脚本会安装 BlueZ 与 `python3-dbus`/`python3-gi`，复制 `ble_proxy.py`/`ble_bridge.py` 到 `/opt/mixhub-ble-proxy`，安装并启用 `mixhub-ble-proxy.service`（`User=nobody`/`Group=nogroup`，监听 `BLE_PROXY_HOST:BLE_PROXY_PORT`，默认 `127.0.0.1:8896`）。安装后本机自检：

```bash
curl -s http://127.0.0.1:8896/api/health
# {"ok": true, "proxy": true, "ble": true, "adapter": "..", "devices": N}
```

浏览器直接访问 `http://<盒子IP>:8896/` 可看到说明页；`/api/health` 返回代理/蓝牙状态；`/ws/ble` 为 WebSocket RPC 入口。

### 公网 WSS（HTTPS 页面的硬要求）

find 页面在 HTTPS 下**不能**连 `ws://` 局域网地址（浏览器混合内容拦截）。请给现场盒子配置 Cloudflare Tunnel（或带受信证书的反向代理），增加一个公网主机名指向 `http://127.0.0.1:8896`，例如：

- Cloudflare 控制台 → 对应隧道 → Public Hostname：`ble.chuizikeji.com` → `http://127.0.0.1:8896`
- DNS：代理 CNAME `ble` → `<隧道 ID>.cfargotunnel.com`

然后打开 `https://find.chuizikeji.com/`，在「现场蓝牙代理」面板输入 `ble.chuizikeji.com` 点连接即可（地址保存在 `localStorage['mixhub.px.url']`，下次自动重连，断线每 3 秒重试）。

### 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BLE_PROXY_HOST` | `127.0.0.1` | 代理监听地址（前面有隧道/反代时保持回环即可） |
| `BLE_PROXY_PORT` | `8896` | 代理监听端口 |
| `FINDER_BLE` | `auto` | 同 find 服务：`auto`/`1` 开启、`0`/`false` 关闭 |
| `FINDER_BLE_ADAPTER` | 空 | 指定蓝牙适配器（如 `hci0`） |

### WebSocket 协议（`/ws/ble`）

手写 RFC6455（文本帧 + ping/pong/close），JSON RPC：

- 请求：`{"id": n, "type": "...", ...}`；响应：`{"id": n, "ok": true, "data": {...}}` 或 `{"id": n, "ok": false, "error": "...", "code": 4xx}`
- `status`：蓝牙可用性、适配器地址、扫描到的设备（含缓存的 `info`）与当前任务
- `hello` / `ping`：连通性与延迟探测
- `devices`：当前发现的设备列表
- `scan`：`{"address": "AA:BB:..", "force": false}` → 读取设备 INFO 与附近 WiFi 列表
- `provision`：`{"address": "...", "ssid": "...", "password": "...", "hidden": false}` → 返回 `job`
- `job`：`{"job_id": "..."}` → 轮询配网任务进度

连接锁与后台 INFO 刷新：代理在 `scan`/`provision`/`job` 前会调用 `ble_bridge.pause_enrich()` 让后台 INFO 刷新暂时让出蓝牙适配器（60/120/90 秒），遇到 `409 蓝牙正忙` 自动等待重试（最多 45 秒）；find 服务的 `/api/ble/scan` 与 `/api/ble/provision` 同样会暂停后台刷新。

> 注意：同一个蓝牙适配器同一时刻只能服务一个主机连接。现场代理应运行在**独立的现场盒子**上；不要把代理和 find 服务部署在同一台只有单个蓝牙适配器的设备上（两个进程会争用适配器）。同一现场有多个代理时，页面同一时刻只连接一个代理地址。

## 设备端 mDNS 广播

`openstick-wifi-portal` 的 `install.sh` 会写入 `/etc/avahi/services/mixhub-portal.service` 并重启 avahi：

```xml
<service-group>
  <name replace-wildcards="no">MixHub-<machine-id 前 6 位></name>
  <service>
    <type>_mixhub._tcp</type>
    <port>80</port>
    <txt-record>path=/</txt-record>
    <txt-record>product=mixhub</txt-record>
  </service>
</service-group>
```

## Cloudflare Tunnel

`find.chuizikeji.com` 使用**独立隧道** `mixhub-find`（token 运行模式），connector 直接运行在第三台设备上，源站为设备本机回环地址：

- 隧道 `mixhub-find`：Public Hostname `find.chuizikeji.com` → `http://127.0.0.1:8895`
- DNS：代理 CNAME `find` → `<mixhub-find 隧道 ID>.cfargotunnel.com`
- 远程管理隧道 `mixhub-license` 仅保留 `mixhub.chuizikeji.com` → `http://127.0.0.1:8890`，不再承载 find 路由

因为源站是设备本机的 `127.0.0.1:8895`，第三台设备的局域网 IP 变化（例如 WiFi 重新获取地址、切换热点模式）不会影响 `find.chuizikeji.com`；只要设备能访问外网，隧道就会自动重连。设备端部署步骤：

```bash
# 1. 安装 arm64 版 cloudflared 到 /usr/local/bin/cloudflared
# 2. 在 Cloudflare 控制台创建隧道 mixhub-find，添加 Public Hostname find.chuizikeji.com -> http://127.0.0.1:8895
# 3. 写入 token（权限 600，勿提交到仓库）
sudo install -d -m 755 /etc/cloudflared
printf 'TUNNEL_TOKEN=<隧道 token>\n' | sudo tee /etc/cloudflared/mixhub-find.env >/dev/null
sudo chmod 600 /etc/cloudflared/mixhub-find.env
# 4. 安装并启动 systemd 服务
sudo install -m 644 deploy/mixhub-find-tunnel.service /etc/systemd/system/mixhub-find.service
sudo systemctl daemon-reload && sudo systemctl enable --now mixhub-find.service
```

## 本电脑（Windows）已停用

服务已完整迁移到第三台设备；本电脑的 finder 进程、启动文件夹 `MixHubFinder.vbs`、`%LOCALAPPDATA%\mixhub-finder-autostart` 与桌面“启动MixHub设备发现”脚本均已移除。`start-finder-hidden.cmd`、`install-autostart.ps1` 仅作历史遗留，不再使用。
