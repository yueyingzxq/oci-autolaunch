#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${APP_DIR}/.venv"
SERVICE_TEMPLATE="${SCRIPT_DIR}/oci-launcher.service"
SERVICE_TARGET="/etc/systemd/system/oci-launcher.service"
CURRENT_USER="$(id -un)"

echo "=== 安装 OCI 自动抢机服务 ==="
echo "项目目录: ${APP_DIR}"
echo "运行用户: ${CURRENT_USER}"

if [ "${CURRENT_USER}" = "root" ]; then
  echo "[提示] 当前以 root 用户运行，~ 指向 /root（建议使用普通用户如 ubuntu 运行，先执行 exit 退出 root）。"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[错误] 未找到 python3，请先安装: sudo apt update && sudo apt install -y python3 python3-venv python3-pip"
  exit 1
fi

if ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "检测到缺少 python3-venv / ensurepip，正在通过 apt-get 自动安装..."
    sudo apt-get update
    sudo apt-get install -y python3-venv
    if [ -d "${VENV_DIR}" ] && [ ! -f "${VENV_DIR}/bin/pip" ]; then
      echo "清理此前未创建完整的虚拟环境目录: ${VENV_DIR}"
      rm -rf "${VENV_DIR}"
    fi
  else
    echo "[错误] 当前 Python 缺少 venv 或 ensurepip 模块，请先手动安装 python3-venv。"
    exit 1
  fi
fi

if [ ! -d "${VENV_DIR}" ]; then
  echo "创建 Python 虚拟环境: ${VENV_DIR}"
  python3 -m venv "${VENV_DIR}"
elif [ ! -f "${VENV_DIR}/bin/pip" ]; then
  echo "检测到不完整的虚拟环境目录，正在重建: ${VENV_DIR}"
  rm -rf "${VENV_DIR}"
  python3 -m venv "${VENV_DIR}"
fi

echo "安装 Python 依赖..."
"${VENV_DIR}/bin/pip" install --upgrade pip >/dev/null
"${VENV_DIR}/bin/pip" install -r "${APP_DIR}/requirements.txt"

SSH_KEY="${HOME}/.ssh/oci_vm_ed25519"
if [ ! -f "${SSH_KEY}" ]; then
  mkdir -p "${HOME}/.ssh"
  chmod 700 "${HOME}/.ssh"
  echo "生成目标实例登录用 SSH 密钥: ${SSH_KEY}"
  ssh-keygen -t ed25519 -N "" -f "${SSH_KEY}" -C "oci-auto-launcher"
else
  echo "已存在 SSH 密钥: ${SSH_KEY}"
fi

# Tighten permissions on sensitive files if present
if [ -d "${HOME}/.oci" ]; then
  chmod 700 "${HOME}/.oci"
  [ -f "${HOME}/.oci/config" ] && chmod 600 "${HOME}/.oci/config"
  shopt -s nullglob
  for pem in "${HOME}/.oci/"*.pem; do
    chmod 600 "${pem}"
  done
  shopt -u nullglob
fi
if [ -f "${APP_DIR}/config.yaml" ]; then
  chmod 600 "${APP_DIR}/config.yaml"
fi

echo "生成并安装 systemd 服务: ${SERVICE_TARGET}"
TMP_SERVICE="$(mktemp)"
sed \
  -e "s|__USER__|${CURRENT_USER}|g" \
  -e "s|__WORKDIR__|${APP_DIR}|g" \
  -e "s|__PYTHON__|${VENV_DIR}/bin/python|g" \
  "${SERVICE_TEMPLATE}" > "${TMP_SERVICE}"

sudo cp "${TMP_SERVICE}" "${SERVICE_TARGET}"
rm -f "${TMP_SERVICE}"
# Prevent Ubuntu unattended-upgrades / needrestart from repeatedly restarting oci-launcher
if [ -d /etc/needrestart ] || command -v needrestart >/dev/null 2>&1; then
  sudo mkdir -p /etc/needrestart/conf.d
  echo '$nrconf{override_rc}{qr/^oci-launcher\.service$/} = 0;' | sudo tee /etc/needrestart/conf.d/99-oci-launcher.conf >/dev/null
fi
sudo systemctl daemon-reload

echo ""
echo "=== 安装完成！请按顺序执行以下命令 ==="
echo "1. 自动发现资源并生成配置（确保 ~/.oci/config 已配好）:"
echo "   ${VENV_DIR}/bin/python ${APP_DIR}/oci_launcher.py --discover --write-config ${APP_DIR}/config.yaml"
echo ""
echo "2. 编辑 config.yaml，填入 telegram.bot_token 和 telegram.chat_id："
echo "   nano ${APP_DIR}/config.yaml && chmod 600 ${APP_DIR}/config.yaml"
echo ""
echo "3. 测试 Telegram 通知:"
echo "   ${VENV_DIR}/bin/python ${APP_DIR}/oci_launcher.py -c ${APP_DIR}/config.yaml --test-tg"
echo ""
echo "4. 执行 OCI 预检:"
echo "   ${VENV_DIR}/bin/python ${APP_DIR}/oci_launcher.py -c ${APP_DIR}/config.yaml --check"
echo ""
echo "5. 启动并设置开机自启:"
echo "   sudo systemctl enable --now oci-launcher"
echo "   sudo journalctl -u oci-launcher -f"
