#!/usr/bin/env python3
"""CLI entry point for OCI Auto Launcher."""

from __future__ import annotations

import argparse
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import yaml

from src.config import AppConfig, load_config, validate_config
from src.launcher import EXIT_FATAL_STOP, EXIT_SUCCESS, LauncherService
from src.oci_client import OciClientWrapper
from src.oci_network import ensure_public_network_ready
from src.presets import PRESETS, get_preset
from src.relay_notifier import BotRelayNotifier
from src.telegram_notifier import TelegramNotifier


def setup_logging(log_file: str | None = None) -> None:
    """Configure stdout logging plus optional 5MB x 3 rotating file logging."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                filename=str(path),
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
        )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


def _build_notifier(cfg: AppConfig) -> Any:
    if (
        not cfg.telegram.enabled
        and cfg.report.resolved_bot_url
        and cfg.report.token
    ):
        return BotRelayNotifier(
            bot_url=cfg.report.resolved_bot_url,
            token=cfg.report.token,
            node_name=cfg.report.node_name or cfg.account_label,
        )
    return TelegramNotifier(
        enabled=cfg.telegram.enabled,
        bot_token=cfg.telegram.bot_token,
        chat_id=cfg.telegram.chat_id,
        api_base=cfg.telegram.api_base,
    )


def _write_discovered_config(
    output_path: Path,
    discovered: dict[str, Any],
    oci_config_file: str,
    oci_profile: str,
    shape: str,
    preset_key: str,
    force: bool,
) -> None:
    if output_path.exists() and not force:
        print(
            f"[跳过] 目标文件已存在: {output_path}（如需覆盖请加上 --force）",
            file=sys.stderr,
        )
        return

    subnets = discovered["subnets"]
    preferred_subnet = next(
        (s for s in subnets if s.get("public_ip_allowed")),
        subnets[0] if subnets else None,
    )
    images = discovered["images"]
    preferred_image = images[0] if images else None

    if preset_key:
        preset = get_preset(preset_key)
        data: dict[str, Any] = {
            "account_label": "",
            "enforce_free_tier_limits": True,
            "oci": {
                "config_file": oci_config_file,
                "profile": oci_profile,
            },
            "instance": {
                "compartment_id": discovered["compartment_id"],
                "availability_domains": discovered["availability_domains"],
                "subnet_id": preferred_subnet["id"] if preferred_subnet else "",
                "assign_public_ip": True,
                "ssh_public_key_file": "~/.ssh/oci_vm_ed25519.pub",
                "ssh_public_key": "",
                "ssh_private_key_file": "~/.ssh/oci_vm_ed25519",
                "login_mode": "ssh_key",
                "login_user": "ubuntu",
                "auto_select_image": True,
            },
            "targets": [
                {
                    "display_name": t.display_name,
                    "shape": t.shape,
                    "ocpus": t.ocpus,
                    "memory_in_gbs": t.memory_in_gbs,
                    "boot_volume_size_in_gbs": t.boot_volume_size_in_gbs,
                    "auto_select_image": True,
                }
                for t in preset.targets
            ],
            "rate_limit": {
                "min_interval_seconds": 75,
                "max_interval_seconds": 115,
                "too_many_requests_base_backoff_seconds": 300,
                "too_many_requests_max_backoff_seconds": 3600,
                "max_consecutive_429_before_pause": 5,
                "transient_error_backoff_seconds": 180,
                "max_consecutive_unknown_errors": 5,
                "heartbeat_interval_hours": 24,
                "wait_for_public_ip_timeout_seconds": 180,
            },
            "telegram": {
                "enabled": True,
                "bot_token": "",
                "chat_id": "",
                "api_base": "https://api.telegram.org",
            },
            "runtime": {
                "state_dir": "./state",
                "log_file": "./logs/launcher.log",
                "stop_if_instance_exists": True,
            },
        }
    else:
        is_flex = shape.endswith(".Flex")
        data = {
            "oci": {
                "config_file": oci_config_file,
                "profile": oci_profile,
            },
            "instance": {
                "display_name": "oci-arm-free" if "A1" in shape else "oci-free-vm",
                "compartment_id": discovered["compartment_id"],
                "availability_domains": discovered["availability_domains"],
                "subnet_id": preferred_subnet["id"] if preferred_subnet else "",
                "image_id": preferred_image["id"] if preferred_image else "",
                "shape": shape,
                "ocpus": 4 if is_flex else 1,
                "memory_in_gbs": 24 if is_flex else 1,
                "boot_volume_size_in_gbs": 50,
                "assign_public_ip": True,
                "ssh_public_key_file": "~/.ssh/oci_vm_ed25519.pub",
                "ssh_public_key": "",
            },
            "rate_limit": {
                "min_interval_seconds": 75,
                "max_interval_seconds": 115,
                "too_many_requests_base_backoff_seconds": 300,
                "too_many_requests_max_backoff_seconds": 3600,
                "max_consecutive_429_before_pause": 5,
                "transient_error_backoff_seconds": 180,
                "max_consecutive_unknown_errors": 5,
                "heartbeat_interval_hours": 24,
                "wait_for_public_ip_timeout_seconds": 180,
            },
            "telegram": {
                "enabled": True,
                "bot_token": "",
                "chat_id": "",
                "api_base": "https://api.telegram.org",
            },
            "runtime": {
                "state_dir": "./state",
                "log_file": "./logs/launcher.log",
                "stop_if_instance_exists": True,
            },
        }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)
    print(f"\n[已生成] 预填充配置文件: {output_path}")
    if preset_key:
        print(f"已应用 Always Free 预设方案: {preset_key} ({get_preset(preset_key).title})")
    print("请编辑该文件，填入 telegram.bot_token 和 telegram.chat_id，并核对子网/镜像/规格。")


def cmd_discover(args: argparse.Namespace) -> int:
    oci_config_file = args.oci_config
    oci_profile = args.profile
    compartment_id = args.compartment_id

    if not args.oci_config and Path(args.config).expanduser().is_file():
        cfg = load_config(args.config)
        oci_config_file = cfg.oci.config_file
        oci_profile = cfg.oci.profile
        compartment_id = compartment_id or cfg.instance.compartment_id or None

    oci_config_file = oci_config_file or "~/.oci/config"
    client = OciClientWrapper(oci_config_file, oci_profile)
    info = client.discover_resources(shape=args.shape, compartment_id=compartment_id)

    print("=== OCI 资源发现结果 ===")
    print(f"Region:         {info['region']}")
    print(f"Tenancy OCID:   {info['tenancy_id']}")
    print(f"Compartment ID: {info['compartment_id']}")
    print("\n可用区 (Availability Domains):")
    for ad in info["availability_domains"]:
        print(f"  - {ad}")

    print("\n子网 (Subnets):")
    if not info["subnets"]:
        print("  (未找到可用子网，请先在控制台创建 VCN 和公网子网)")
    for s in info["subnets"]:
        pub_flag = "允许公网IP" if s["public_ip_allowed"] else "禁止公网IP"
        print(f"  - {s['display_name']} ({s['cidr_block']}, {pub_flag})")
        print(f"    id: {s['id']}")

    print(f"\n兼容镜像 (Shape={args.shape}, Top 5):")
    if not info["images"]:
        print("  (未找到兼容镜像)")
    for img in info["images"]:
        print(f"  - {img['display_name']} [{img['operating_system']} {img['operating_system_version']}]")
        print(f"    id: {img['id']}")

    if args.write_config:
        _write_discovered_config(
            output_path=Path(args.write_config).expanduser(),
            discovered=info,
            oci_config_file=oci_config_file,
            oci_profile=oci_profile,
            shape=args.shape,
            preset_key=args.preset,
            force=args.force,
        )
    return EXIT_SUCCESS


def cmd_test_tg(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    notifier = _build_notifier(cfg)
    if isinstance(notifier, BotRelayNotifier):
        ok = notifier.send_message(
            f"🔔 <b>OCI 抢机节点中转测试通知</b>\n"
            f"节点 <code>{cfg.report.node_name or cfg.account_label}</code> 与 Bot 监控通道连接正常！"
        )
        if ok:
            print("Bot 中转测试通知发送成功！")
            return EXIT_SUCCESS
        print("Bot 中转测试通知发送失败，请检查 report.bot_url、token 及网络。", file=sys.stderr)
        return 1

    if not cfg.telegram.enabled:
        print("配置中 telegram.enabled 为 false 且未配置 report.bot_url/token，无法发送测试通知。", file=sys.stderr)
        return 1
    if not cfg.telegram.bot_token or not cfg.telegram.chat_id:
        print("请先填写 telegram.bot_token 和 telegram.chat_id。", file=sys.stderr)
        return 1

    ok = notifier.send_message(
        "🔔 <b>OCI 抢机服务 Telegram 测试通知</b>\n"
        "如果你收到这条消息，说明机器人配置正常！"
    )
    if ok:
        print("Telegram 测试消息发送成功！")
        return EXIT_SUCCESS
    print("Telegram 测试消息发送失败，请检查 bot_token、chat_id 及服务器网络。", file=sys.stderr)
    return 1


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    errors = validate_config(cfg, require_instance_ids=True)
    if errors:
        print("配置校验失败:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return EXIT_FATAL_STOP

    client = OciClientWrapper(cfg.oci.config_file, cfg.oci.profile)
    ads, warnings = client.preflight_check(cfg)

    print("=== OCI 抢机预检通过 ===")
    print(f"Region:   {client.region}")
    print(f"轮询 AD:  {', '.join(ads)}")
    print(
        f"请求间隔: {cfg.rate_limit.min_interval_seconds}~{cfg.rate_limit.max_interval_seconds} 秒"
    )
    targets = cfg.effective_targets()
    print(f"目标数量: {len(targets)} 台")
    for idx, tgt in enumerate(targets, start=1):
        existing = client.find_existing_instance(tgt.compartment_id, tgt.display_name)
        status_text = (
            f"已存在 ({existing['id']}, {existing['lifecycle_state']})"
            if existing
            else "无（可开始抢机）"
        )
        print(
            f"  [{idx}] {tgt.display_name} | {tgt.shape} "
            f"({tgt.ocpus:g}C/{tgt.memory_in_gbs:g}G/{tgt.boot_volume_size_in_gbs}G盘) "
            f"| 登录={tgt.login_mode} | 同名实例={status_text}"
        )

    for warn in warnings:
        print(f"[警告] {warn}")
    return EXIT_SUCCESS


def cmd_init_network(args: argparse.Namespace) -> int:
    oci_config_file = args.oci_config
    oci_profile = args.profile
    compartment_id = args.compartment_id

    if not args.oci_config and Path(args.config).expanduser().is_file():
        cfg = load_config(args.config)
        oci_config_file = cfg.oci.config_file
        oci_profile = cfg.oci.profile
        compartment_id = compartment_id or cfg.instance.compartment_id or None

    oci_config_file = oci_config_file or "~/.oci/config"
    client = OciClientWrapper(oci_config_file, oci_profile)
    target_comp = compartment_id or client.get_tenancy_id()
    result = ensure_public_network_ready(client, target_comp)
    sub = result["subnet"]
    print("=== OCI 网络检查与初始化完成 ===")
    print(f"公网子网: {sub['display_name']} ({sub['cidr_block']})")
    print(f"子网 ID:  {sub['id']}")
    if result["actions_taken"]:
        print("已自动执行的变更:")
        for act in result["actions_taken"]:
            print(f"  - {act}")
    else:
        print("网络、0.0.0.0/0 -> IGW 路由与 IPv4 全流量放行规则均已就绪，无需修改。")
    return EXIT_SUCCESS


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg.runtime.log_file)
    client = OciClientWrapper(cfg.oci.config_file, cfg.oci.profile)
    notifier = _build_notifier(cfg)
    service = LauncherService(cfg=cfg, oci_client=client, notifier=notifier)
    return service.run()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Oracle Cloud 低风控自动抢机服务（支持多目标预设、Telegram 通知与 systemd 部署）"
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.yaml",
        help="配置文件路径（默认: config.yaml）",
    )

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--discover",
        action="store_true",
        help="自动查询 Tenancy、Region、AD、子网及兼容 Ubuntu 镜像",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="校验配置文件并执行 OCI API 预检（不创建实例）",
    )
    mode.add_argument(
        "--init-network",
        action="store_true",
        help="自动检查并补齐 VCN、公网子网、0.0.0.0/0 -> IGW 路由及 IPv4 全流量放行规则",
    )
    mode.add_argument(
        "--test-tg",
        action="store_true",
        help="发送一条 Telegram 测试通知",
    )
    mode.add_argument(
        "--run",
        action="store_true",
        help="启动自动抢机主循环（成功后发送通知并退出）",
    )

    parser.add_argument(
        "--shape",
        default="VM.Standard.A1.Flex",
        help="--discover 查询兼容镜像使用的实例规格（默认: VM.Standard.A1.Flex）",
    )
    parser.add_argument(
        "--preset",
        choices=list(PRESETS.keys()),
        default="",
        help="--discover --write-config 可选套用的 Always Free 多目标预设方案",
    )
    parser.add_argument(
        "--oci-config",
        default="",
        help="--discover 可选指定 ~/.oci/config 路径",
    )
    parser.add_argument(
        "--profile",
        default="DEFAULT",
        help="--discover 可选指定 OCI config profile（默认: DEFAULT）",
    )
    parser.add_argument(
        "--compartment-id",
        default="",
        help="--discover 可选指定 Compartment OCID（默认使用 Tenancy OCID）",
    )
    parser.add_argument(
        "--write-config",
        default="",
        help="--discover 时将发现结果写入指定 YAML 配置文件路径",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="配合 --write-config 使用，允许覆盖已存在的配置文件",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.discover:
        return cmd_discover(args)
    if args.check:
        return cmd_check(args)
    if args.init_network:
        return cmd_init_network(args)
    if args.test_tg:
        return cmd_test_tg(args)
    if args.run:
        return cmd_run(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
