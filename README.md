# MixHub 设备发现

极简网页服务：通过 mDNS 自动扫描局域网内运行 MixHub 配网服务的设备，快速显示设备名称与局域网 IP，点击卡片直接进入设备配网界面。

对外域名：`https://find.chuizikeji.com`（Cloudflare Tunnel 反代到本机 `127.0.0.1:8895`）。

## 功能

- 浏览器 mDNS 服务 `_mixhub._tcp.local.`（由各设备的 `openstick-wifi-portal` 安装脚本通过 avahi 广播）。
- 极简移动端友好页面，风格与配网页面一致；每 5 秒自动刷新。
- 设备卡片显示：设备名、在线状态、局域网 IP、主机名、入口地址；点击直接打开 `http://<设备IP>/`。
- 接口：
  - `GET /api/devices`：当前发现的设备列表（JSON）
  - `GET /api/health`：健康检查

## 运行

依赖 Python 3 + `zeroconf`：

```bash
pip install -r requirements.txt
python server.py
```

默认监听 `127.0.0.1:8895`（仅本机，供 cloudflared 反代）。环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FINDER_HOST` | `127.0.0.1` | 监听地址，局域网直连可设 `0.0.0.0` |
| `FINDER_PORT` | `8895` | 监听端口 |
| `FINDER_SERVICE_TYPE` | `_mixhub._tcp.local.` | 要浏览的 mDNS 服务类型 |
| `FINDER_STALE` | `30` | 超过多少秒未刷新视为离线 |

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

现有远程管理隧道 `mixhub-license`（token 运行模式）增加一条 Public Hostname：

- `find.chuizikeji.com` → `http://127.0.0.1:8895`

同时在 `chuizikeji.com` 区域下创建代理 CNAME：`find` → `<tunnel-id>.cfargotunnel.com`。

## Windows 后台自启

`start-finder-hidden.cmd` 以隐藏方式启动服务并写日志到 `data/finder.{out,err}.log`；`install-autostart.ps1` 把启动脚本复制到 `%LOCALAPPDATA%\mixhub-finder-autostart` 并在启动文件夹创建 `MixHubFinder.vbs`。
