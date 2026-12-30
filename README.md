# MixHub 设备发现

极简网页服务：通过 mDNS 自动扫描局域网内运行 MixHub 配网服务的设备，快速显示设备名称与局域网 IP，点击卡片直接进入设备配网界面。

对外域名：`https://find.chuizikeji.com`（Cloudflare Tunnel `mixhub-find` 通过设备本机 `http://127.0.0.1:8895` 反代）。服务和隧道都运行在第三台 MixHub 设备（`192.168.31.35`）上，本电脑不再运行。

## 功能

- 浏览器 mDNS 服务 `_mixhub._tcp.local.`（由各设备的 `openstick-wifi-portal` 安装脚本通过 avahi 广播）。所有设备的主机名/avahi `host-name` 统一为 `MixHub`，生产环境单台设备的 mDNS 地址恒为 `MixHub.local`；`/api/devices` 的 `host` 字段统一归一化为 `MixHub.local`（多台测试设备在同一局域网时 avahi 会临时改名 `MixHub-2.local`/`MixHub-3.local`，仅作归一化处理，不改变设备配置）。
- 极简移动端友好页面，风格与配网页面一致；每 5 秒自动刷新。
- 设备卡片显示：设备名、在线状态、配网接入状态（WiFi / 网口 / 热点，含 SSID 与网卡名）、局域网 IP、主机名、入口地址；点击直接打开 `http://<设备IP>/`。
- 配网状态：后台线程定时请求各在线设备的 `http://<设备IP>/api/status`，提取当前是否通过 WiFi（`connected` + `ssid`）或网口（`ethernet`）接入，以及热点是否开启；结果缓存在 `/api/devices` 的 `network` 字段中（`kind`: `wifi` / `ethernet` / `both` / `hotspot` / `none`）。
- **蓝牙（BLE）发现与配网**：find 服务所在设备（`.35`）通过 BlueZ 作为 BLE 主机持续扫描附近发出 `MixHub-*` 广播的设备，页面新增「蓝牙配网」区块：手机无需连接设备热点，点「蓝牙配网」输入 WiFi 名称/密码即可由服务器经蓝牙把凭据下发给设备并返回结果（成功显示设备 IP）。手机端只使用普通 HTTP/JSON，不依赖 Web Bluetooth，**iOS Safari、Android Chrome、微信内置浏览器均可使用**；设备热点配网（`MixHub`）与蓝牙配网同时可用、互不影响。缺少 `python3-dbus`/`python3-gi` 或蓝牙适配器时自动降级，仅 mDNS 功能不受影响。
- 接口：
  - `GET /api/devices`：当前发现的设备列表（JSON，含 `network` 配网状态与 `portal` 原始状态摘要）
  - `GET /api/health`：健康检查（含 `ble` 是否可用）
  - `GET /api/ble/devices`：当前扫描到的 MixHub 蓝牙设备（地址、名称、RSSI、广播状态位 `flags`）及蓝牙可用状态/当前任务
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

脚本会安装 `python3-zeroconf`（apt）及蓝牙桥接依赖 `python3-dbus`/`python3-gi`（apt，失败不阻塞安装）、复制 `server.py`/`ble_bridge.py`/`index.html` 到 `/opt/mixhub-finder`，安装并启用 `mixhub-finder.service`（`DynamicUser` 运行，`FINDER_HOST=0.0.0.0`、`FINDER_PORT=8895`、`FINDER_BLE=auto`，开机自启、异常自动重启）。安装后访问 `http://<设备IP>:8895/` 即可，例如 `http://192.168.31.35:8895/`。

> 蓝牙配网由 find 服务所在设备的蓝牙适配器完成；`/api/ble/devices` 显示该适配器扫描到的附近设备（目标设备需已部署带 `ble_provision.py` 的新版 `openstick-wifi-portal`）。find 所在设备自己（如 `.35`）也在发 BLE 广播，但同一块适配器无法扫描/连接自己，因此它不会出现在 BlueZ 扫描结果里；服务会从本机配网服务 `/api/status` 读取它的 BLE 广播信息，作为 `"local": true` 的「本机」条目加入列表，配网任务改走本机 `http://127.0.0.1/api/connect`（与热点配网同一套连接流程，不经过蓝牙）。可在 `FINDER_LOCAL_PORTAL` 覆盖本机配网服务地址（默认 `http://127.0.0.1`）。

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
