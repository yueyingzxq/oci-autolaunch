#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${APP_DIR}/.venv-bot"
SERVICE_TEMPLATE="${SCRIPT_DIR}/oci-bot.service"
SERVICE_TARGET="/etc/systemd/system/oci-bot.service"
CURRENT_USER="$(id -un)"

echo "=== 更新并重启 OCI 零信任纯监控 Telegram Bot ==="
echo "项目目录: ${APP_DIR}"

cd "${APP_DIR}"
git config core.fileMode false
git pull --ff-only
chmod +x "${APP_DIR}"/deploy/*.sh

if [ ! -f "${VENV_DIR}/bin/pip" ]; then
  echo "[错误] 未找到 Bot 虚拟环境 ${VENV_DIR}，请先运行 ./deploy/install_bot.sh"
  exit 1
fi

echo "同步轻量 Bot 依赖..."
"${VENV_DIR}/bin/pip" install --quiet -r "${APP_DIR}/requirements-bot.txt"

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

echo "重启 oci-bot 服务..."
sudo systemctl reset-failed oci-bot 2>/dev/null || true
sudo systemctl restart oci-bot
sleep 2

if ! sudo systemctl is-active --quiet oci-bot; then
  echo "[错误] oci-bot 启动失败，最近日志如下："
  sudo journalctl -u oci-bot -n 30 --no-pager
  exit 1
fi

if [ -f "${APP_DIR}/bot_config.yaml" ]; then
  PUBLIC_URL="$("${VENV_DIR}/bin/python" - "${APP_DIR}/bot_config.yaml" << 'PY'
import sys, yaml
with open(sys.argv[1], "r", encoding="utf-8") as fh:
    cfg = yaml.safe_load(fh) or {}
print(str((cfg.get("report_server") or {}).get("public_url") or "").strip().rstrip("/"))
PY
)"
  if [ -n "${PUBLIC_URL}" ]; then
    echo "验证健康接口: ${PUBLIC_URL}/health"
    if HEALTH_RESP="$(curl -fsS --max-time 5 "${PUBLIC_URL}/health" 2>/dev/null)"; then
      echo "健康检查通过: ${HEALTH_RESP}"
    else
      echo "[提示] 暂未通过 ${PUBLIC_URL}/health 校验（服务可能仍在初始化，或请检查反代/防火墙）。"
    fi
  fi
fi

echo ""
echo "✅ oci-bot 更新并重启完成！"
echo "--- 最近日志 ---"
sudo journalctl -u oci-bot -n 10 --no-pager
