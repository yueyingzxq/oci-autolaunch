#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${APP_DIR}/.venv-bot"
SERVICE_TEMPLATE="${SCRIPT_DIR}/oci-bot.service"
SERVICE_TARGET="/etc/systemd/system/oci-bot.service"
CURRENT_USER="$(id -un)"

echo "=== 安装 OCI 方案 B Telegram 控制 Bot ==="
echo "项目目录: ${APP_DIR}"
echo "运行用户: ${CURRENT_USER}"

if [ "${CURRENT_USER}" = "root" ]; then
  echo "[提示] 当前以 root 用户运行，建议使用普通用户（如 ubuntu）运行。"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[错误] 未找到 python3，请先安装 python3 和 python3-venv。"
  exit 1
fi

if ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y python3-venv
    if [ -d "${VENV_DIR}" ] && [ ! -f "${VENV_DIR}/bin/pip" ]; then
      rm -rf "${VENV_DIR}"
    fi
  else
    echo "[错误] 缺少 python3-venv / ensurepip。"
    exit 1
  fi
fi

if [ ! -d "${VENV_DIR}" ] || [ ! -f "${VENV_DIR}/bin/pip" ]; then
  rm -rf "${VENV_DIR}"
  python3 -m venv "${VENV_DIR}"
fi

echo "安装 Bot 依赖..."
"${VENV_DIR}/bin/pip" install --upgrade pip >/dev/null
"${VENV_DIR}/bin/pip" install -r "${APP_DIR}/requirements-bot.txt"

if [ ! -f "${APP_DIR}/bot_config.yaml" ]; then
  cp "${APP_DIR}/bot_config.example.yaml" "${APP_DIR}/bot_config.yaml"
  chmod 600 "${APP_DIR}/bot_config.yaml"
  echo "已创建 ${APP_DIR}/bot_config.yaml（请编辑填入 bot_token 与白名单 ID）"
fi

TMP_SERVICE="$(mktemp)"
sed \
  -e "s|__USER__|${CURRENT_USER}|g" \
  -e "s|__WORKDIR__|${APP_DIR}|g" \
  -e "s|__PYTHON__|${VENV_DIR}/bin/python|g" \
  "${SERVICE_TEMPLATE}" > "${TMP_SERVICE}"

sudo cp "${TMP_SERVICE}" "${SERVICE_TARGET}"
rm -f "${TMP_SERVICE}"
sudo systemctl daemon-reload

echo ""
echo "=== Bot 安装完成！请按顺序操作 ==="
echo "1. 编辑 bot_config.yaml，填入 telegram.bot_token 与 allowed_user_ids/allowed_chat_ids："
echo "   nano ${APP_DIR}/bot_config.yaml && chmod 600 ${APP_DIR}/bot_config.yaml"
echo "2. 启动控制 Bot："
echo "   sudo systemctl enable --now oci-bot"
echo "   sudo journalctl -u oci-bot -f"
