#!/usr/bin/env bash
# 在 MixHub 设备(如 Armbian/Debian)上安装 MixHub 设备发现服务:
#   /opt/mixhub-finder + systemd 服务 mixhub-finder.service, 监听 0.0.0.0:8895。
# 用法: sudo bash deploy/install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行: sudo bash $0" >&2
  exit 1
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/mixhub-finder
UNIT=/etc/systemd/system/mixhub-finder.service

# 依赖: Debian 自带 python3-zeroconf(优先 apt), 没有 apt 时退回 pip
if ! python3 -c 'import zeroconf' >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    # 设备上可能配置了无关的第三方源, update 失败不影响安装已缓存的 python3-zeroconf
    apt-get update -y || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3-zeroconf \
      || (apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-zeroconf)
  else
    python3 -m pip install --break-system-packages 'zeroconf>=0.130' || python3 -m pip install 'zeroconf>=0.130'
  fi
fi

# 蓝牙桥接依赖: BlueZ D-Bus 绑定 (缺少时 find 仍可运行, 仅蓝牙配网不可用)
if ! python3 -c 'import dbus, gi' >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -y || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3-dbus python3-gi \
      || (apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-dbus python3-gi) || true
  fi
fi
systemctl enable bluetooth >/dev/null 2>&1 || true

install -d -m 755 "$DEST"
install -m 644 "$ROOT/server.py" "$DEST/server.py"
install -m 644 "$ROOT/ble_bridge.py" "$DEST/ble_bridge.py"
install -m 644 "$ROOT/index.html" "$DEST/index.html"
[ -f "$ROOT/README.md" ] && install -m 644 "$ROOT/README.md" "$DEST/README.md"

install -m 644 "$ROOT/deploy/mixhub-finder.service" "$UNIT"
systemctl daemon-reload
systemctl enable mixhub-finder.service
systemctl restart mixhub-finder.service
sleep 1
systemctl --no-pager --full status mixhub-finder.service | head -12 || true
IP="$(ip -4 -o addr show scope global | awk '{print $4}' | cut -d/ -f1 | grep -v '^192\.168\.4\.' | head -1)"
echo "MixHub 设备发现已安装并启动: http://${IP:-<设备IP>}:8895/"
