"""Self-contained single-gzip Cloud-Init generator under OCI's 32KB user_data limit."""

from __future__ import annotations

import ast
import base64
import gzip
import re
from pathlib import Path
from typing import Any, Sequence

import yaml

from .presets import TargetSpec, get_preset

OCI_MAX_USER_DATA_BASE64_BYTES = 32768
_HEREDOC_DELIM = "__OCI_END_7f3a__"

_BUNDLE_FILES = (
    "oci_launcher.py",
    "requirements.txt",
    "src/__init__.py",
    "src/config.py",
    "src/oci_errors.py",
    "src/oci_client.py",
    "src/telegram_notifier.py",
    "src/launcher.py",
    "src/presets.py",
    "deploy/oci-launcher.service",
)


def compact_python_source(source: str) -> str:
    """Safely strip docstrings/comments and shrink 4-space indentation via AST."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                node.body = node.body[1:] or [ast.Pass()]
    unparsed = ast.unparse(tree)
    compacted = "\n".join(
        re.sub(r"^( +)", lambda m: " " * (len(m.group(1)) // 4), ln)
        for ln in unparsed.splitlines()
    )
    # Sanity check that compacted Python still parses cleanly
    ast.parse(compacted)
    return compacted


def _emit_heredoc(target_path: str, content: str) -> str:
    if _HEREDOC_DELIM in content:
        raise ValueError(f"嵌入内容意外包含 heredoc 分隔符 {_HEREDOC_DELIM}: {target_path}")
    body = content.replace("\r\n", "\n")
    if not body.endswith("\n"):
        body += "\n"
    return f"cat << '{_HEREDOC_DELIM}' > {target_path}\n{body}{_HEREDOC_DELIM}\n"


def build_bundle_heredocs(project_root: Path) -> str:
    """Build shell heredoc commands writing compacted runtime files into $APP_DIR."""
    root = Path(project_root).resolve()
    parts = ['mkdir -p "$APP_DIR/src" "$APP_DIR/deploy"\n']
    for rel in _BUNDLE_FILES:
        src = root / rel
        if not src.is_file():
            raise FileNotFoundError(f"打包 cloud-init 缺少必需文件: {src}")
        text = src.read_text(encoding="utf-8").replace("\r\n", "\n")
        if rel.endswith(".py"):
            text = compact_python_source(text)
        parts.append(_emit_heredoc(f'"$APP_DIR/{rel}"', text))
    parts.append('chmod +x "$APP_DIR/oci_launcher.py"\n')
    return "".join(parts)


def _normalize_oci_config_for_runner(oci_config_text: str) -> str:
    """Ensure key_file points to /home/ubuntu/.oci/oci_api_key.pem on the runner VM."""
    lines = []
    has_key_file = False
    for raw_line in oci_config_text.strip().splitlines():
        line = raw_line.strip()
        if line.lower().startswith("key_file="):
            lines.append("key_file=/home/ubuntu/.oci/oci_api_key.pem")
            has_key_file = True
        else:
            lines.append(raw_line)
    if not has_key_file:
        lines.append("key_file=/home/ubuntu/.oci/oci_api_key.pem")
    return "\n".join(lines) + "\n"


def generate_runner_cloud_init(
    project_root: Path,
    account_label: str,
    oci_config_text: str,
    oci_api_key_pem: str,
    compartment_id: str,
    subnet_id: str,
    availability_domains: Sequence[str],
    telegram_bot_token: str,
    telegram_chat_id: str,
    preset_key: str = "arm_amd_default",
    custom_targets: Sequence[TargetSpec] | None = None,
    login_mode: str = "ssh_key",
    rate_limit_overrides: dict[str, Any] | None = None,
    telegram_api_base: str = "https://api.telegram.org",
) -> tuple[str, str]:
    """Generate a self-contained cloud-init script and single-pass gzip+base64 user_data.

    Cloud-init natively decompresses gzip-compressed user_data (0x1f 0x8b magic bytes),
    avoiding double-base64 inflation. Raises ValueError if base64 exceeds 32KB.
    """
    if login_mode not in ("ssh_key", "password", "both"):
        raise ValueError(f"不支持的 login_mode: {login_mode}")

    targets = list(custom_targets) if custom_targets else list(get_preset(preset_key).targets)
    if not targets:
        raise ValueError("targets 不能为空")

    rl: dict[str, Any] = {
        "min_interval_seconds": 75,
        "max_interval_seconds": 115,
        "too_many_requests_base_backoff_seconds": 300,
        "too_many_requests_max_backoff_seconds": 3600,
        "max_consecutive_429_before_pause": 5,
        "transient_error_backoff_seconds": 180,
        "max_consecutive_unknown_errors": 5,
        "heartbeat_interval_hours": 24,
        "wait_for_public_ip_timeout_seconds": 180,
    }
    if rate_limit_overrides:
        rl.update(rate_limit_overrides)

    config_dict: dict[str, Any] = {
        "account_label": account_label,
        "enforce_free_tier_limits": True,
        "oci": {
            "config_file": "/home/ubuntu/.oci/config",
            "profile": "DEFAULT",
        },
        "instance": {
            "compartment_id": compartment_id,
            "availability_domains": list(availability_domains),
            "subnet_id": subnet_id,
            "assign_public_ip": True,
            "ssh_public_key_file": "/home/ubuntu/.ssh/oci_target_ed25519.pub",
            "ssh_public_key": "",
            "ssh_private_key_file": "/home/ubuntu/.ssh/oci_target_ed25519",
            "login_mode": login_mode,
            "login_user": "ubuntu",
            "auto_select_image": True,
        },
        "targets": [
            {
                "display_name": t.display_name,
                "shape": t.shape,
                "ocpus": t.ocpus,
                "memory_in_gbs": t.memory_in_gbs,
                "boot_volume_size_in_gbs": int(t.boot_volume_size_in_gbs),
                "auto_select_image": True,
            }
            for t in targets
        ],
        "rate_limit": rl,
        "telegram": {
            "enabled": True,
            "bot_token": telegram_bot_token,
            "chat_id": str(telegram_chat_id),
            "api_base": telegram_api_base.rstrip("/"),
        },
        "runtime": {
            "state_dir": "/home/ubuntu/oci-auto-launcher/state",
            "log_file": "/home/ubuntu/oci-auto-launcher/logs/launcher.log",
            "stop_if_instance_exists": True,
        },
    }

    config_yaml = yaml.safe_dump(config_dict, allow_unicode=True, sort_keys=False)
    norm_oci_cfg = _normalize_oci_config_for_runner(oci_config_text)
    bundle_cmds = build_bundle_heredocs(project_root)

    api_base_clean = telegram_api_base.rstrip("/")
    safe_label = account_label.replace('"', "'")

    oci_cfg_doc = _emit_heredoc("/home/ubuntu/.oci/config", norm_oci_cfg)
    oci_pem_doc = _emit_heredoc("/home/ubuntu/.oci/oci_api_key.pem", oci_api_key_pem)
    app_cfg_doc = _emit_heredoc('"$APP_DIR/config.yaml"', config_yaml)

    script = (
        "#!/usr/bin/env bash\n"
        "set -Eeuo pipefail\n"
        'LOG_FILE="/var/log/oci-launcher-bootstrap.log"\n'
        'exec >>"$LOG_FILE" 2>&1\n'
        f'TG_TOKEN="{telegram_bot_token}"\n'
        f'TG_CHAT="{telegram_chat_id}"\n'
        f'TG_API="{api_base_clean}"\n'
        f'ACC_LABEL="{safe_label}"\n'
        "notify_err() {\n"
        " local rc=$?\n"
        ' local tail_log\n'
        ' tail_log="$(tail -n 25 "$LOG_FILE" 2>/dev/null || echo no-log)"\n'
        ' python3 - "$TG_API" "$TG_TOKEN" "$TG_CHAT" "$ACC_LABEL" "$rc" "$tail_log" << \'PY\' || true\n'
        "import html,json,sys,urllib.request\n"
        "api,tok,cid,acc,rc,log=sys.argv[1:7]\n"
        't=f"🚨 <b>Cloud-Init 初始化失败</b>\\n账号: <code>{html.escape(acc)}</code>\\n退出码: <code>{rc}</code>\\n<pre>{html.escape(log[-1500:])}</pre>"\n'
        'r=urllib.request.Request(f"{api}/bot{tok}/sendMessage",data=json.dumps({"chat_id":cid,"text":t,"parse_mode":"HTML"}).encode(),headers={"Content-Type":"application/json"},method="POST")\n'
        "urllib.request.urlopen(r,timeout=15).read()\n"
        "PY\n"
        "}\n"
        "trap notify_err ERR\n"
        'APP_DIR="/home/ubuntu/oci-auto-launcher"\n'
        'mkdir -p /home/ubuntu/.oci /home/ubuntu/.ssh "$APP_DIR"\n'
        "chmod 700 /home/ubuntu/.oci /home/ubuntu/.ssh\n"
        f"{oci_cfg_doc}"
        f"{oci_pem_doc}"
        "chmod 600 /home/ubuntu/.oci/config /home/ubuntu/.oci/oci_api_key.pem\n"
        f"{bundle_cmds}"
        f"{app_cfg_doc}"
        'chmod 600 "$APP_DIR/config.yaml"\n'
        "if [ ! -f /home/ubuntu/.ssh/oci_target_ed25519 ]; then\n"
        f' ssh-keygen -t ed25519 -N "" -f /home/ubuntu/.ssh/oci_target_ed25519 -C "oci-target-{safe_label}"\n'
        "fi\n"
        "chmod 600 /home/ubuntu/.ssh/oci_target_ed25519\n"
        "chmod 644 /home/ubuntu/.ssh/oci_target_ed25519.pub\n"
        'chown -R ubuntu:ubuntu /home/ubuntu/.oci /home/ubuntu/.ssh "$APP_DIR"\n'
        'if ! python3 -c "import venv,ensurepip" >/dev/null 2>&1; then\n'
        " export DEBIAN_FRONTEND=noninteractive\n"
        " apt-get update -qq && apt-get install -y -qq python3-venv\n"
        "fi\n"
        'sudo -u ubuntu python3 -m venv "$APP_DIR/.venv"\n'
        'sudo -u ubuntu "$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip\n'
        'sudo -u ubuntu "$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"\n'
        'sudo -u ubuntu "$APP_DIR/.venv/bin/python" "$APP_DIR/oci_launcher.py" -c "$APP_DIR/config.yaml" --check\n'
        'sed -e "s|__USER__|ubuntu|g" -e "s|__WORKDIR__|$APP_DIR|g" -e "s|__PYTHON__|$APP_DIR/.venv/bin/python|g" '
        '"$APP_DIR/deploy/oci-launcher.service" > /etc/systemd/system/oci-launcher.service\n'
        "systemctl daemon-reload\n"
        "systemctl enable --now oci-launcher\n"
        'echo "=== Bootstrap completed ==="\n'
    )

    gz_bytes = gzip.compress(script.encode("utf-8"), compresslevel=9)
    user_data_b64 = base64.b64encode(gz_bytes).decode("ascii")
    if len(user_data_b64) > OCI_MAX_USER_DATA_BASE64_BYTES:
        raise ValueError(
            f"生成的 Cloud-Init user_data 超过 OCI 32KB 限制: "
            f"{len(user_data_b64)} bytes > {OCI_MAX_USER_DATA_BASE64_BYTES} bytes"
        )
    return script, user_data_b64
