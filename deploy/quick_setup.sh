#!/usr/bin/env bash
set -euo pipefail

NODE_NAME=""
BOT_URL=""
AGENT_TOKEN=""
REPO_TARBALL="https://github.com/yueyingzxq/oci-autolaunch/archive/refs/heads/main.tar.gz"
APP_DIR="${HOME}/oci-auto-launcher"

while [ $# -gt 0 ]; do
  case "$1" in
    --name)
      NODE_NAME="$2"; shift 2 ;;
    --bot-url)
      BOT_URL="$2"; shift 2 ;;
    --token)
      AGENT_TOKEN="$2"; shift 2 ;;
    --repo)
      REPO_TARBALL="$2"; shift 2 ;;
    --dir)
      APP_DIR="$2"; shift 2 ;;
    *)
      echo "[错误] 未知参数: $1"
      exit 1 ;;
  esac
done

if [ -z "${NODE_NAME}" ] || [ -z "${BOT_URL}" ] || [ -z "${AGENT_TOKEN}" ]; then
  echo "用法: quick_setup.sh --name <节点名> --bot-url <Bot地址> --token <专属Token>"
  exit 1
fi

CURRENT_USER="$(id -un)"
echo "=== OCI 自动抢机节点一键部署 ==="
echo "节点别名: ${NODE_NAME}"
echo "运行用户: ${CURRENT_USER}"
echo "安装目录: ${APP_DIR}"

if ! command -v python3 >/dev/null 2>&1 || ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
  echo "正在安装 python3 / python3-venv..."
  sudo apt-get update -qq
  sudo apt-get install -y -qq python3 python3-venv curl tar
fi

mkdir -p "${APP_DIR}"
echo "正在拉取最新代码..."
curl -fsSL --retry 3 --retry-delay 2 "${REPO_TARBALL}" | tar --strip-components=1 -xzf - -C "${APP_DIR}"
chmod +x "${APP_DIR}/oci_launcher.py" "${APP_DIR}/setup_wizard.py"

VENV_DIR="${APP_DIR}/.venv"
if [ ! -d "${VENV_DIR}" ] || [ ! -f "${VENV_DIR}/bin/pip" ]; then
  rm -rf "${VENV_DIR}"
  python3 -m venv "${VENV_DIR}"
fi

echo "正在安装 Python 依赖..."
"${VENV_DIR}/bin/pip" install --quiet --upgrade pip
"${VENV_DIR}/bin/pip" install --quiet -r "${APP_DIR}/requirements.txt"

echo ""
"${VENV_DIR}/bin/python" "${APP_DIR}/setup_wizard.py" \
  --name "${NODE_NAME}" \
  --bot-url "${BOT_URL}" \
  --token "${AGENT_TOKEN}" \
  --app-dir "${APP_DIR}" < /dev/tty

echo "正在运行预检..."
"${VENV_DIR}/bin/python" "${APP_DIR}/oci_launcher.py" -c "${APP_DIR}/config.yaml" --check

SERVICE_TARGET="/etc/systemd/system/oci-launcher.service"
TMP_SERVICE="$(mktemp)"
sed \
  -e "s|__USER__|${CURRENT_USER}|g" \
  -e "s|__WORKDIR__|${APP_DIR}|g" \
  -e "s|__PYTHON__|${VENV_DIR}/bin/python|g" \
  "${APP_DIR}/deploy/oci-launcher.service" > "${TMP_SERVICE}"

sudo cp "${TMP_SERVICE}" "${SERVICE_TARGET}"
rm -f "${TMP_SERVICE}"
# Prevent Ubuntu unattended-upgrades / needrestart from repeatedly restarting oci-launcher
if [ -d /etc/needrestart ] || command -v needrestart >/dev/null 2>&1; then
  sudo mkdir -p /etc/needrestart/conf.d
  echo '$nrconf{override_rc}{qr/^oci-launcher\.service$/} = 0;' | sudo tee /etc/needrestart/conf.d/99-oci-launcher.conf >/dev/null
fi
sudo systemctl daemon-reload
sudo systemctl reset-failed oci-launcher 2>/dev/null || true
sudo systemctl enable oci-launcher
sudo systemctl restart oci-launcher

echo ""
echo "=== 部署成功！抢机服务已在后台运行 ==="
sudo systemctl status oci-launcher --no-pager -l | head -n 12 || true
echo ""
echo "查看实时日志: sudo journalctl -u oci-launcher -f"
echo "你现在可以关闭 SSH，全程在 Telegram Bot 中查看 /status 和接收通知！"
