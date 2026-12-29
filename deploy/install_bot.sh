#!/usr/bin/env bash
set -euo pipefail

DOMAIN=""
PORT="18765"

while [ $# -gt 0 ]; do
  case "$1" in
    --domain)
      DOMAIN="$2"; shift 2 ;;
    --port)
      PORT="$2"; shift 2 ;;
    *)
      echo "[错误] 未知参数: $1"; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${APP_DIR}/.venv-bot"
SERVICE_TEMPLATE="${SCRIPT_DIR}/oci-bot.service"
SERVICE_TARGET="/etc/systemd/system/oci-bot.service"
CURRENT_USER="$(id -un)"

echo "=== 安装 OCI 零信任纯监控 Telegram Bot ==="
echo "项目目录: ${APP_DIR}"
echo "运行用户: ${CURRENT_USER}"

git -C "${APP_DIR}" config core.fileMode false 2>/dev/null || true
chmod +x "${APP_DIR}"/deploy/*.sh 2>/dev/null || true

if ! command -v python3 >/dev/null 2>&1 || ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq
    sudo apt-get install -y -qq python3 python3-venv curl
  else
    echo "[错误] 请先安装 python3 和 python3-venv。"
    exit 1
  fi
fi

if [ ! -d "${VENV_DIR}" ] || [ ! -f "${VENV_DIR}/bin/pip" ]; then
  rm -rf "${VENV_DIR}"
  python3 -m venv "${VENV_DIR}"
fi

echo "安装轻量 Bot 依赖（不含 oci SDK）..."
"${VENV_DIR}/bin/pip" install --quiet --upgrade pip
"${VENV_DIR}/bin/pip" install --quiet -r "${APP_DIR}/requirements-bot.txt"

if [ -z "${DOMAIN}" ] && [ -t 0 ]; then
  read -r -p "请输入已解析到本机的域名（启用自动 HTTPS；直接回车则使用公网 IP 模式）: " DOMAIN || true
fi

LISTEN_HOST="0.0.0.0"
PUBLIC_URL=""

if [ -n "${DOMAIN}" ]; then
  echo "配置 HTTPS 域名模式: https://${DOMAIN}"
  if ! command -v caddy >/dev/null 2>&1; then
    echo "正在安装 Caddy（自动申请并续期 Let's Encrypt HTTPS 证书）..."
    sudo apt-get update -qq
    sudo apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    sudo apt-get update -qq
    sudo apt-get install -y -qq caddy
  fi
  sudo tee /etc/caddy/Caddyfile >/dev/null << EOF
${DOMAIN} {
    reverse_proxy 127.0.0.1:${PORT}
}
EOF
  sudo systemctl enable --now caddy
  sudo systemctl reload caddy
  LISTEN_HOST="127.0.0.1"
  PUBLIC_URL="https://${DOMAIN}"
  echo "✅ Caddy HTTPS 反代已配置（请确保安全组/防火墙已放行 TCP 80 和 443）"
else
  PUB_IP="$(curl -fsSL --max-time 5 https://api.ipify.org 2>/dev/null || echo '<你的Bot服务器IP>')"
  LISTEN_HOST="0.0.0.0"
  PUBLIC_URL="http://${PUB_IP}:${PORT}"
  echo "配置公网 IP 模式: ${PUBLIC_URL}（请确保安全组/防火墙已放行 TCP ${PORT}）"
fi

if [ ! -f "${APP_DIR}/bot_config.yaml" ]; then
  cp "${APP_DIR}/bot_config.example.yaml" "${APP_DIR}/bot_config.yaml"
  chmod 600 "${APP_DIR}/bot_config.yaml"
fi

# Update report_server fields cleanly via Python
"${VENV_DIR}/bin/python" - "${APP_DIR}/bot_config.yaml" "${LISTEN_HOST}" "${PORT}" "${PUBLIC_URL}" << 'PY'
import sys, yaml
path, host, port, pub_url = sys.argv[1:5]
with open(path, "r", encoding="utf-8") as fh:
    cfg = yaml.safe_load(fh) or {}
cfg.setdefault("report_server", {})
cfg["report_server"]["enabled"] = True
cfg["report_server"]["listen_host"] = host
cfg["report_server"]["listen_port"] = int(port)
cfg["report_server"]["public_url"] = pub_url
cfg.setdefault("monitor", {"offline_alert_minutes": 75, "check_interval_minutes": 10})
with open(path, "w", encoding="utf-8") as fh:
    yaml.safe_dump(cfg, fh, allow_unicode=True, sort_keys=False)
PY
chmod 600 "${APP_DIR}/bot_config.yaml"

TMP_SERVICE="$(mktemp)"
sed \
  -e "s|__USER__|${CURRENT_USER}|g" \
  -e "s|__WORKDIR__|${APP_DIR}|g" \
  -e "s|__PYTHON__|${VENV_DIR}/bin/python|g" \
  "${SERVICE_TEMPLATE}" > "${TMP_SERVICE}"

sudo cp "${TMP_SERVICE}" "${SERVICE_TARGET}"
rm -f "${TMP_SERVICE}"
# Prevent Ubuntu unattended-upgrades / needrestart from repeatedly restarting oci-bot
if [ -d /etc/needrestart ] || command -v needrestart >/dev/null 2>&1; then
  sudo mkdir -p /etc/needrestart/conf.d
  echo '$nrconf{override_rc}{qr/^oci-bot\.service$/} = 0;' | sudo tee /etc/needrestart/conf.d/99-oci-bot.conf >/dev/null
fi
sudo systemctl daemon-reload

if sudo systemctl is-active --quiet oci-bot; then
  echo "检测到 oci-bot 已在运行，正在自动重启以加载最新版本..."
  sudo systemctl restart oci-bot
  echo "✅ oci-bot 已自动重启！"
fi

echo ""
echo "=== Bot 安装完成！==="
echo "上报地址已设置为: ${PUBLIC_URL}"
echo ""
echo "请按顺序操作："
echo "1. 检查并填入 telegram.bot_token 与 admin_user_ids："
echo "   nano ${APP_DIR}/bot_config.yaml && chmod 600 ${APP_DIR}/bot_config.yaml"
echo "2. 首次启动服务（如已自动重启可跳过）："
echo "   sudo systemctl enable --now oci-bot"
echo "   sudo journalctl -u oci-bot -f"
echo "3. 后续一键拉取更新并自动重启："
echo "   bash ${APP_DIR}/deploy/update_bot.sh"
echo "4. 验证健康接口："
echo "   curl ${PUBLIC_URL}/health"
