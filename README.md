# MixHub 设备发现

极简网页服务：通过 mDNS 自动扫描局域网内运行 MixHub 配网服务的设备，快速显示设备名称、局域网 IP 与配网接入状态，点击卡片直接进入设备配网界面。

对外域名：`https://find.chuizikeji.com`（Cloudflare Tunnel `mixhub-find` 通过设备本机 `http://127.0.0.1:8895` 反代）。服务和隧道都运行在第三台 MixHub 设备（`192.168.31.35`）上，本电脑不再运行。

## 功能

- 浏览器 mDNS 服务 `_mixhub._tcp.local.`（由各设备的 `openstick-wifi-portal` 安装脚本通过 avahi 广播）。所有设备的主机名/avahi `host-name` 统一为 `MixHub`，生产环境单台设备的 mDNS 地址恒为 `MixHub.local`；`/api/devices` 的 `host` 字段统一归一化为 `MixHub.local`（多台测试设备在同一局域网时 avahi 会临时改名 `MixHub-2.local`/`MixHub-3.local`，仅作归一化处理，不改变设备配置）。
- 极简移动端友好页面，风格与配网页面一致；每 5 秒自动刷新。
- 设备卡片显示：设备名、在线状态、配网接入状态（WiFi / 网口 / 热点，含 SSID 与网卡名）、局域网 IP、主机名、入口地址；点击直接打开 `http://<设备IP>/`。
- 配网状态：后台线程定时请求各在线设备的 `http://<设备IP>/api/status`，提取当前是否通过 WiFi（`connected` + `ssid`）或网口（`ethernet`）接入，以及热点是否开启；结果缓存在 `/api/devices` 的 `network` 字段中（`kind`: `wifi` / `ethernet` / `both` / `hotspot` / `none`）。
- **已配网设备直接展示「已连接」卡片**：设备一旦已连接 WiFi 和/或已接入网口（含仅网口接入），首页卡片直接按设备配网页面的已连接样式展示：徽标「已连接 WiFi / 网口 / WiFi + 网口」、当前 WiFi SSID、WiFi 局域网 IP、网口接入状态与网口 IP、`http://<IP>` 提示、「进入MixHub融合网关」(`:8888`)、「请求远程调试」(`:8889`)、「更换 WiFi →」(`http://<IP>/?setup=1`) 与「重置 WiFi（忘记当前网络）」(`http://<IP>/?reset=1`)。
- **未配网/热点模式设备卡片**：显示设备名、在线状态、网络 chips（WiFi/网口/热点及 SSID/网卡名）、IP、`MixHub.local`、来源标签「局域网」与「进入配网页面 →」按钮。未加入局域网的设备不会出现在列表中，请连接设备热点 `MixHub` 后访问 `http://192.168.4.1` 配网（设备端 `openstick-wifi-portal` 自带热点 + Captive Portal）。
- 接口：
  - `GET /api/devices`：设备列表（每台设备一条，含 `key`/`sources{mdns}`/`mdns`/`ip`/`url`/`network`/`portal`）
  - `GET /api/health`：健康检查（含当前发现设备数）

## 运行

依赖 Python 3 + `zeroconf`：

```bash
pip install -r requirements.txt
python server.py
```

### 设备端 systemd 部署（推荐）

在 MixHub 设备（如第三台 `192.168.31.35`，Armbian/Debian）上执行：

```bash
sudo bash deploy/install.sh
```

脚本会安装 `python3-zeroconf`（apt），复制 `server.py`/`index.html` 到 `/opt/mixhub-finder`（并清理旧版本遗留文件），安装并启用 `mixhub-finder.service`（以非 root 用户 `nobody`/`nogroup` 运行：`FINDER_HOST=0.0.0.0`、`FINDER_PORT=8895`，开机自启、异常自动重启）。安装后访问 `http://<设备IP>:8895/` 即可，例如 `http://192.168.31.35:8895/`。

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
