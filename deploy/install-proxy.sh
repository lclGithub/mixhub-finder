#!/usr/bin/env bash
# 在待配网设备现场的带蓝牙 Armbian/Linux 盒子上安装「现场蓝牙代理」:
#   /opt/mixhub-ble-proxy + systemd 服务 mixhub-ble-proxy.service, 仅监听 127.0.0.1:8896
#   再由 cloudflared 隧道把 https://ble.chuizikeji.com 反代到 http://127.0.0.1:8896
# 用法: sudo bash deploy/install-proxy.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行: sudo bash $0" >&2
  exit 1
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/mixhub-ble-proxy
UNIT=/etc/systemd/system/mixhub-ble-proxy.service

# 蓝牙桥接依赖: BlueZ D-Bus 绑定
if ! python3 -c 'import dbus, gi' >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -y || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3-dbus python3-gi \
      || (apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-dbus python3-gi) || true
  fi
fi
systemctl enable bluetooth >/dev/null 2>&1 || true

install -d -m 755 "$DEST"
install -m 644 "$ROOT/ble_proxy.py" "$DEST/ble_proxy.py"
install -m 644 "$ROOT/ble_bridge.py" "$DEST/ble_bridge.py"
[ -f "$ROOT/README.md" ] && install -m 644 "$ROOT/README.md" "$DEST/README.md"

install -m 644 "$ROOT/deploy/mixhub-ble-proxy.service" "$UNIT"
systemctl daemon-reload
systemctl enable mixhub-ble-proxy.service
systemctl restart mixhub-ble-proxy.service
sleep 1
systemctl --no-pager --full status mixhub-ble-proxy.service | head -12 || true
echo "现场蓝牙代理已监听 127.0.0.1:8896 ; 用 cloudflared 将 https://<代理域名> 反代到 http://127.0.0.1:8896"
echo "例如: cloudflared tunnel --url http://127.0.0.1:8896  或正式隧道 Public Hostname -> http://127.0.0.1:8896"
