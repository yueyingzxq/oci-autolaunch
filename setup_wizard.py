#!/usr/bin/env python3
"""Interactive Chinese setup wizard for self-deployed OCI jump-host nodes."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Sequence

import yaml

from src.oci_auth_utils import (
    REQUIRED_OCI_KEYS,
    parse_oci_config_text,
    verify_pem_matches_fingerprint,
)
from src.oci_billing import check_trial_credit_eligibility
from src.oci_client import OciClientWrapper
from src.oci_network import ensure_public_network_ready
from src.presets import (
    FREE_SHAPES,
    PRESETS,
    TargetSpec,
    compute_remaining_targets,
    validate_free_tier_targets,
)
from src.relay_notifier import BotRelayNotifier

PRESET_ORDER = ("arm_amd_default", "arm_only", "two_arm", "two_amd")


def build_node_config_dict(
    node_name: str,
    compartment_id: str,
    subnet_id: str,
    availability_domains: Sequence[str],
    targets: Sequence[TargetSpec],
    login_mode: str,
    bot_url: str = "",
    token: str = "",
    oci_config_file: str = "~/.oci/config",
    ssh_public_key_file: str = "~/.ssh/oci_target_ed25519.pub",
    ssh_private_key_file: str = "~/.ssh/oci_target_ed25519",
    heartbeat_push_minutes: float = 30.0,
    heartbeat_interval_hours: float = 24.0,
    report_every_attempts: int = 1,
    self_terminate_on_complete: bool = False,
    self_terminate_preserve_boot_volume: bool = False,
    self_terminate_oci_config_file: str = "",
    self_terminate_oci_profile: str = "DEFAULT",
    self_terminate_on_trial_expiry: bool | None = None,
) -> dict[str, Any]:
    """Build config.yaml dictionary in Bot-relay mode (no Telegram Bot Token on jump host)."""
    if login_mode not in ("ssh_key", "password", "both"):
        raise ValueError(f"不支持的 login_mode: {login_mode}")
    clean_bot_url = bot_url.strip().rstrip("/")
    return {
        "account_label": node_name,
        "enforce_free_tier_limits": True,
        "oci": {
            "config_file": oci_config_file,
            "profile": "DEFAULT",
        },
        "instance": {
            "compartment_id": compartment_id,
            "availability_domains": list(availability_domains),
            "subnet_id": subnet_id,
            "assign_public_ip": True,
            "ssh_public_key_file": ssh_public_key_file,
            "ssh_public_key": "",
            "ssh_private_key_file": ssh_private_key_file,
            "login_mode": login_mode,
            "login_user": "ubuntu",
            "auto_select_image": True,
        },
        "targets": [
            {
                "display_name": t.display_name,
                "shape": t.shape,
                "ocpus": float(t.ocpus),
                "memory_in_gbs": float(t.memory_in_gbs),
                "boot_volume_size_in_gbs": int(t.boot_volume_size_in_gbs),
                "auto_select_image": True,
            }
            for t in targets
        ],
        "rate_limit": {
            "min_interval_seconds": 75,
            "max_interval_seconds": 115,
            "too_many_requests_base_backoff_seconds": 300,
            "too_many_requests_max_backoff_seconds": 3600,
            "max_consecutive_429_before_pause": 5,
            "transient_error_backoff_seconds": 180,
            "max_consecutive_unknown_errors": 5,
            "heartbeat_interval_hours": float(heartbeat_interval_hours),
            "wait_for_public_ip_timeout_seconds": 180,
        },
        "telegram": {
            "enabled": False,
            "bot_token": "",
            "chat_id": "",
            "api_base": "https://api.telegram.org",
        },
        "report": {
            "bot_url": clean_bot_url,
            "token": token.strip(),
            "node_name": node_name,
            "heartbeat_push_minutes": float(heartbeat_push_minutes),
            "report_every_attempts": int(report_every_attempts),
            "enable_oci_tags": False,
        },
        "runtime": {
            "state_dir": "./state",
            "log_file": "./logs/launcher.log",
            "stop_if_instance_exists": True,
            "self_terminate_on_complete": bool(self_terminate_on_complete),
            "self_terminate_preserve_boot_volume": bool(self_terminate_preserve_boot_volume),
            "self_terminate_delay_seconds": 10,
            "self_terminate_oci_config_file": self_terminate_oci_config_file.strip(),
            "self_terminate_oci_profile": self_terminate_oci_profile.strip() or "DEFAULT",
            "self_terminate_on_trial_expiry": (
                bool(self_terminate_on_complete)
                if self_terminate_on_trial_expiry is None
                else bool(self_terminate_on_trial_expiry)
            ),
            "trial_expiry_max_days": 29.5,
            "trial_expiry_buffer_hours": 12.0,
            "trial_expiry_min_credit": 5.0,
            "trial_expiry_check_interval_hours": 6.0,
        },
    }


def _check_bot_health(bot_url: str) -> bool:
    if not bot_url:
        return False
    url = f"{bot_url.rstrip('/')}/health"
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception as exc:
        print(f"[警告] 无法访问 Bot 健康接口 ({url}): {exc}")
        return False


def _flush_stdin_tty() -> None:
    if os.name == "nt" or not sys.stdin.isatty():
        return
    try:
        import termios

        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except Exception:
        pass


def _drain_trailing_tty_lines(timeout_seconds: float = 0.12) -> None:
    """Drain any immediately buffered trailing lines (e.g. blank line or OCI_API_KEY)."""
    if os.name == "nt" or not sys.stdin.isatty():
        return
    try:
        import select

        while True:
            ready, _, _ = select.select([sys.stdin], [], [], timeout_seconds)
            if not ready:
                break
            chunk = sys.stdin.readline()
            if not chunk:
                break
    except Exception:
        pass


def _read_multiline_config() -> str:
    print("\n请直接粘贴 OCI 控制台复制的 [DEFAULT] 配置原文（无需删除 key_file=... # TODO，程序会自动识别结束并替换）：")
    print("（若粘贴后未自动进入下一步，按一次回车即可）")
    lines: list[str] = []
    seen_keys: set[str] = set()
    while True:
        try:
            line = input()
        except EOFError:
            break
        stripped = line.strip()
        if not stripped:
            if lines:
                break
            continue
        lines.append(line)
        if "=" in stripped:
            key = stripped.split("=", 1)[0].strip().lower()
            if key:
                seen_keys.add(key)
            if key == "key_file" and all(req in seen_keys for req in REQUIRED_OCI_KEYS):
                _drain_trailing_tty_lines()
                break
    return "\n".join(lines).strip()


def _read_pem_text() -> str:
    print("\n请粘贴 OCI API 私钥 (.pem) 全文（包含 BEGIN PRIVATE KEY 到 END PRIVATE KEY）：")
    print("（若粘贴后未自动进入下一步，按一次回车即可）")
    lines: list[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        stripped = line.strip()
        if not stripped:
            if any("END " in ln and "PRIVATE KEY" in ln for ln in lines):
                break
            continue
        lines.append(line)
        if stripped == "OCI_API_KEY":
            break
        if stripped.startswith("-----END ") and "PRIVATE KEY-----" in stripped:
            _drain_trailing_tty_lines()
            break
    return "\n".join(lines).strip() + "\n"


def _setup_oci_credentials(
    cfg_filename: str = "config",
    pem_filename: str = "oci_api_key.pem",
    role_label: str = "目标抢机账号",
) -> Path:
    oci_dir = Path("~/.oci").expanduser()
    cfg_path = oci_dir / cfg_filename
    pem_path = oci_dir / pem_filename

    if cfg_path.is_file() and pem_path.is_file():
        ans = input(
            f"\n检测到已有「{role_label}」OCI 配置 ({cfg_path})，是否直接复用？[Y/n]: "
        ).strip().lower()
        if ans in ("", "y", "yes"):
            return cfg_path

    oci_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(oci_dir, 0o700)
    print(f"\n--- 配置「{role_label}」的 OCI API 凭证 ---")

    while True:
        cfg_text = _read_multiline_config()
        try:
            parsed = parse_oci_config_text(cfg_text)
        except Exception as exc:
            print(f"[错误] 配置格式不正确: {exc}，请重新粘贴。")
            continue

        pem_text = _read_pem_text()
        pem_bytes = pem_text.encode("utf-8")
        try:
            ok = verify_pem_matches_fingerprint(pem_bytes, parsed["fingerprint"])
        except Exception as exc:
            print(f"[错误] 私钥解析失败: {exc}，请重新粘贴。")
            continue

        if not ok:
            print("[错误] 私钥 (.pem) 与配置中的 fingerprint 不匹配！请核对后重新输入。")
            continue

        pem_path.write_bytes(pem_bytes)
        os.chmod(pem_path, 0o600)
        norm_cfg = (
            "[DEFAULT]\n"
            f"user={parsed['user']}\n"
            f"fingerprint={parsed['fingerprint']}\n"
            f"tenancy={parsed['tenancy']}\n"
            f"region={parsed['region']}\n"
            f"key_file={pem_path}\n"
        )
        cfg_path.write_text(norm_cfg, encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        print(f"✅ OCI 凭证已校验并保存到 {cfg_path}（权限 600）")
        return cfg_path


def _ensure_target_ssh_key() -> tuple[Path, Path]:
    ssh_dir = Path("~/.ssh").expanduser()
    ssh_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ssh_dir, 0o700)
    priv = ssh_dir / "oci_target_ed25519"
    pub = ssh_dir / "oci_target_ed25519.pub"
    if not priv.is_file() or not pub.is_file():
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv), "-C", "oci-target-vm"],
            check=True,
        )
    os.chmod(priv, 0o600)
    os.chmod(pub, 0o644)
    return priv, pub


def _prompt_preset() -> str:
    print("\n=== 选择 Always Free 抢机预设方案 ===")
    for idx, key in enumerate(PRESET_ORDER, start=1):
        plan = PRESETS[key]
        print(f"  {idx}. {plan.title} — {plan.description}")
    while True:
        choice = input("请输入序号 [1-4，默认 1]: ").strip() or "1"
        if choice in ("1", "2", "3", "4"):
            return PRESET_ORDER[int(choice) - 1]
        print("请输入 1~4 之间的数字。")


def _prompt_login_mode() -> str:
    print("\n=== 选择新抢到免费机的登录方式 ===")
    print("  1. 仅 SSH 私钥（抢到后通过 Bot 私聊回传私钥文件，推荐）")
    print("  2. 随机强密码 + SSH 私钥（私聊折叠发送随机密码并回传私钥）")
    while True:
        choice = input("请输入序号 [1-2，默认 1]: ").strip() or "1"
        if choice == "1":
            return "ssh_key"
        if choice == "2":
            return "both"
        print("请输入 1 或 2。")


def run_wizard(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir).expanduser().resolve()
    node_name = args.name.strip()
    bot_url = args.bot_url.strip().rstrip("/")
    token = args.token.strip()

    print("==========================================")
    print("  OCI 自动抢机节点 · 一键交互部署向导")
    print("==========================================")
    print(f"节点名称: {node_name}")
    print(f"监控 Bot: {bot_url or '(未指定)'}")
    if bot_url:
        if _check_bot_health(bot_url):
            print("✅ 与监控 Bot 连通正常！")
        else:
            cont = input("暂时无法连通 Bot，是否仍继续配置？[y/N]: ").strip().lower()
            if cont not in ("y", "yes"):
                return 1

    oci_cfg_path = _setup_oci_credentials(
        cfg_filename="config",
        pem_filename="oci_api_key.pem",
        role_label="目标抢机账号",
    )
    client = OciClientWrapper(str(oci_cfg_path), "DEFAULT")

    print("\n[1/4] 正在测试 OCI API 连通性...")
    tenancy_id = client.get_tenancy_id()
    ads = client.list_availability_domains(tenancy_id)
    print(f"✅ 连通成功！Region: {client.region} | 可用区: {', '.join(ads)}")

    self_id = client.get_self_instance_id()
    imds_meta = client.get_self_instance_metadata() if self_id else None
    same_acct_detail: dict[str, Any] | None = None
    is_cross_account_host = False
    if self_id:
        try:
            same_acct_detail = client.get_instance_detail(self_id)
        except Exception:
            is_cross_account_host = True
            print("  ℹ️ 检测到跨账号跳板机模式（当前跳板机不属于上述目标抢机账号）。")
    else:
        is_cross_account_host = True

    print("\n[2/4] 正在检查赠金 / 30 天试用期状态...")
    trial = check_trial_credit_eligibility(client)
    print(f"  {trial['summary']}")
    if not trial["eligible"]:
        if is_cross_account_host:
            print(
                "  ℹ️ 检测到跨账号/独立跳板机模式：目标账号虽已过 30 天试用期，"
                "但本服务强制仅抢 Always Free 永久免费实例，不会产生费用，自动继续。"
            )
        else:
            print(f"[警告] {trial['error']}")
            cont = input("是否仍继续部署抢机服务？[y/N]: ").strip().lower()
            if cont not in ("y", "yes"):
                return 1

    print("\n[3/4] 正在检查并自动补齐网络、路由及 IPv4 全流量放行规则...")
    net_res = ensure_public_network_ready(client, tenancy_id)
    subnet = net_res["subnet"]
    if net_res["actions_taken"]:
        for act in net_res["actions_taken"]:
            print(f"  • {act}")
    else:
        print("  ✅ 公网子网、0.0.0.0/0 -> IGW 路由及 IPv4 全流量规则均已就绪")
    print(f"  选用公网子网: {subnet['display_name']} ({subnet['cidr_block']})")

    print("\n[4/4] 正在检查当前已有免费实例...")
    active_instances = client.list_active_instances(tenancy_id)
    existing_free = [i for i in active_instances if i.get("shape") in FREE_SHAPES]
    existing_free_gb = 0
    if existing_free:
        print(f"  当前已有 {len(existing_free)} 台 Always Free 实例:")
        for fi in existing_free:
            print(f"    - {fi['display_name']} ({fi['shape']})")
        bv_sizes: dict[str, int] = {}
        inst_to_bv: dict[str, str] = {}
        try:
            for ad in ads:
                for bv in client.list_boot_volumes(tenancy_id, ad):
                    bv_sizes[str(bv["id"])] = int(bv.get("size_in_gbs", 0) or 0)
                for att in client.list_boot_volume_attachments(tenancy_id, ad):
                    inst_to_bv[str(att["instance_id"])] = str(att["boot_volume_id"])
        except Exception:
            pass
        for fi in existing_free:
            bid = inst_to_bv.get(str(fi.get("id", "")))
            existing_free_gb += bv_sizes[bid] if (bid and bid in bv_sizes) else 50
    else:
        print("  当前无 Always Free 实例。")

    _flush_stdin_tty()
    preset_key = _prompt_preset()
    preset = PRESETS[preset_key]
    effective_targets, skipped = compute_remaining_targets(preset.targets, existing_free)
    for note in skipped:
        print(f"  [自动跳过] {note}")
    if not effective_targets:
        print("❌ 当前账号已满足所选预设的全部免费额度，无需再抢机。")
        return 1

    quota_errors = validate_free_tier_targets(
        effective_targets,
        existing_free_instances=existing_free,
        existing_free_storage_gb=existing_free_gb,
    )
    if quota_errors:
        print("❌ 免费额度校验未通过:")
        for err in quota_errors:
            print(f"  - {err}")
        return 1

    login_mode = _prompt_login_mode()
    self_terminate_on_complete = False
    self_terminate_oci_config_file = ""
    if self_id and not is_cross_account_host and same_acct_detail is not None:
        self_shape = str(same_acct_detail.get("shape") or "")
        self_name = str(same_acct_detail.get("display_name") or self_id)
        if self_shape and self_shape not in FREE_SHAPES:
            print(f"\n检测到当前跳板机为临时付费机型: {self_name} ({self_shape})")
            ans = input(
                "是否在【抢机全部完成后】以及【满 29.5 天/赠金将尽前】自动销毁本机及启动卷以防扣费？[Y/n]: "
            ).strip().lower()
            self_terminate_on_complete = ans in ("", "y", "yes")
        else:
            print("\n检测到本机为 Always Free 免费机型，自动关闭完成后自毁功能以防误删。")
    elif self_id and is_cross_account_host:
        host_shape = str((imds_meta or {}).get("shape") or "")
        host_name = str((imds_meta or {}).get("display_name") or self_id)
        if host_shape and host_shape in FREE_SHAPES:
            print("\n检测到本跳板机为 Always Free 免费机型，自动关闭完成后自毁功能以防误删。")
        else:
            print(f"\n=== 跨账号跳板机自毁选项（本机: {host_name} / {host_shape or '未知规格'}）===")
            print("  1. 不配置（默认）— 抢机完成后发通知提醒你手动到跳板机所属账号控制台销毁本机")
            print("  2. 额外配置跳板机所属账号 API Key — 【抢完后】及【满 29.5 天/赠金将尽前】自动销毁本机及启动卷")
            st_choice = input("请输入序号 [1-2，默认 1]: ").strip() or "1"
            if st_choice == "2":
                host_cfg_path = _setup_oci_credentials(
                    cfg_filename="config_host",
                    pem_filename="oci_host_api_key.pem",
                    role_label="跳板机所属账号（B 账号）",
                )
                try:
                    host_client = OciClientWrapper(str(host_cfg_path), "DEFAULT")
                    host_detail = host_client.get_instance_detail(self_id)
                except Exception as exc:
                    print(f"[警告] 使用跳板机账号凭证查询本机失败（已关闭自动销毁，不影响抢机）: {exc}")
                else:
                    h_shape = str(host_detail.get("shape") or "")
                    if not h_shape or h_shape in FREE_SHAPES:
                        print("[安全拦截] 检测到跳板机为免费机型或规格未知，已关闭自动销毁。")
                    else:
                        self_terminate_on_complete = True
                        self_terminate_oci_config_file = str(host_cfg_path)
                        print(f"✅ 已绑定跳板机账号凭证，抢机全部完成后将自动销毁 {host_detail.get('display_name') or self_id} ({h_shape})")
    priv_key, pub_key = _ensure_target_ssh_key()

    cfg_dict = build_node_config_dict(
        node_name=node_name,
        compartment_id=tenancy_id,
        subnet_id=subnet["id"],
        availability_domains=ads,
        targets=effective_targets,
        login_mode=login_mode,
        bot_url=bot_url,
        token=token,
        oci_config_file=str(oci_cfg_path),
        ssh_public_key_file=str(pub_key),
        ssh_private_key_file=str(priv_key),
        self_terminate_on_complete=self_terminate_on_complete,
        self_terminate_oci_config_file=self_terminate_oci_config_file,
    )

    cfg_out = app_dir / "config.yaml"
    cfg_out.write_text(
        yaml.safe_dump(cfg_dict, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    os.chmod(cfg_out, 0o600)
    print(f"\n✅ 已生成配置文件: {cfg_out}（权限 600）")

    if bot_url and token:
        relay = BotRelayNotifier(bot_url=bot_url, token=token, node_name=node_name)
        if relay.send_message(
            f"🔔 <b>节点 <code>{node_name}</code> 部署向导测试成功</b>\n"
            "即将启动 systemd 后台抢机服务（每轮抢机静默同步实时次数，每天 1 次运行汇报，抢到立即通知）。"
        ):
            print("✅ 测试通知已通过 Bot 中转发送到你的 Telegram 私聊！")
        else:
            print("[警告] Bot 中转测试通知失败，请确认 token 与 Bot 服务状态。")

    print("\n=== 向导完成，即将启动抢机服务 ===")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="OCI 自动抢机节点交互式部署向导（零信任中转模式）"
    )
    parser.add_argument("--name", required=True, help="节点别名（与 Bot 中创建的一致）")
    parser.add_argument("--bot-url", default="", help="监控 Bot 地址（如 https://oci.example.com）")
    parser.add_argument("--token", default="", help="Bot 分配的专属上报/中转 Token")
    parser.add_argument(
        "--app-dir",
        default=str(Path(__file__).resolve().parent),
        help="项目目录（默认当前脚本所在目录）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_wizard(args)


if __name__ == "__main__":
    sys.exit(main())
