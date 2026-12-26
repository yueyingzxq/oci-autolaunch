#!/usr/bin/env python3
"""Scheme-B multi-user isolated Telegram Control Bot for Oracle Cloud auto-launching."""

from __future__ import annotations

import argparse
import asyncio
import html
import logging
import sys
from pathlib import Path
from typing import Any

import yaml

from src.bot_runner_mgr import RunnerManager
from src.bot_store import AccountStore, validate_account_name
from src.cloud_init import DEFAULT_CODE_ARCHIVE_URL
from src.presets import PRESETS
from src.report_server import StatusReportServer
from src.telegram_notifier import format_duration

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent

STATE_ACC_NAME = 1
STATE_ACC_CONFIG = 2
STATE_ACC_PEM = 3


def load_bot_config(path: str) -> dict[str, Any]:
    cfg_path = Path(path).expanduser().resolve()
    if not cfg_path.is_file():
        raise FileNotFoundError(f"找不到 Bot 配置文件: {cfg_path}")
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("bot_config.yaml 根节点必须是映射/对象")
    tg = data.get("telegram") or {}
    if not tg.get("bot_token"):
        raise ValueError("bot_config.yaml 缺少 telegram.bot_token")
    return data


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else "N/A"))


def _is_private_chat(update: Any) -> bool:
    chat = getattr(update, "effective_chat", None)
    return bool(chat and getattr(chat, "type", "") == "private")


def _format_snipe_status_label(runner: dict[str, Any]) -> str:
    if not runner.get("has_telemetry"):
        src = runner.get("telemetry_source", "")
        lc = runner.get("lifecycle_state", "UNKNOWN")
        if src == "push" or lc == "PROVISIONING":
            return "⏳ 等待跳板机首次主动推送（初始化中）"
        if src == "legacy":
            return "ℹ️ 旧版跳板机（未启用主动推送；可点下方手动查一次 OCI）"
        return f"ℹ️ 暂无次数上报（OCI 状态: {lc}）"
    st = runner.get("snipe_status", "")
    mapping = {
        "RUNNING": "🔄 抢机中",
        "RATE_LIMITED": "⚠️ 限流退避中",
        "COMPLETED": "✅ 已全部完成",
        "FATAL_STOP": "🛑 异常已停止",
        "STOPPED": "⏹️ 已手动停止",
    }
    label = mapping.get(st, f"ℹ️ {st}")
    src = runner.get("telemetry_source", "")
    if src == "audit":
        label += "（审计日志）"
    elif src == "audit_cached":
        label += "（上次手动同步缓存）"
    elif src == "tags_cached":
        label += "（标签同步缓存）"
    elif src == "push":
        label += "（主动推送）"
    return label


def _format_spec_brief(item: dict[str, Any]) -> str:
    shape = str(item.get("shape", "") or "")
    ocpus = float(item.get("ocpus", 0) or 0)
    mem = float(item.get("memory_in_gbs", 0) or 0)
    disk = int(item.get("boot_volume_size_in_gbs", 0) or 0)

    if shape == "VM.Standard.A1.Flex":
        label = "ARM"
    elif shape == "VM.Standard.E2.1.Micro":
        label = "AMD Micro"
        if ocpus <= 0:
            ocpus = 1.0
        if mem <= 0:
            mem = 1.0
    else:
        label = shape or "VM"

    parts: list[str] = []
    if ocpus > 0 or mem > 0:
        parts.append(f"{ocpus:g}C/{mem:g}G")
    if disk > 0:
        parts.append(f"{disk}G盘")
    return f"{label} ({'/'.join(parts)})" if parts else label


def _format_runner_block(runner: dict[str, Any], detailed: bool = False) -> str:
    label = _format_snipe_status_label(runner)
    src = runner.get("telemetry_source", "")
    is_audit = src in ("audit", "audit_cached")
    is_push = src == "push"
    is_cached_sync = src in ("audit_cached", "tags_cached")
    lines = [
        f"• 跳板机: <code>{_esc(runner.get('display_name'))}</code> ({_esc(runner.get('lifecycle_state'))})",
        f"  状态: {label}",
    ]
    if runner.get("has_telemetry"):
        total_att = runner.get("total_attempts", 0)
        tgt_att = runner.get("target_attempts", 0)
        tgt = runner.get("current_target") or "N/A"
        done = runner.get("done_progress") or ""
        hits_429 = runner.get("rate_limit_hits", 0)
        prog_part = f" | 进度: {done}" if done else ""
        lines.append(
            f"  当前目标: <code>{_esc(tgt)}</code>{prog_part}"
        )
        if is_audit:
            win_note = runner.get("audit_window_note") or "审计日志"
            lines.append(
                f"  累计抢机: <b>{total_att}</b> 次（{_esc(win_note)}）| 429: {hits_429} 次"
            )
        else:
            lines.append(
                f"  累计抢机: <b>{total_att}</b> 次（当前目标 {tgt_att} 次）| 429: {hits_429} 次"
            )
        uptime = runner.get("uptime_seconds")
        stale = runner.get("stale_minutes")
        time_parts: list[str] = []
        if uptime is not None:
            time_parts.append(f"已运行 {format_duration(uptime)}")
        if stale is not None:
            if is_cached_sync:
                stale_label = "同步于"
            elif is_audit:
                stale_label = "最近请求"
            elif is_push:
                stale_label = "收到推送"
            else:
                stale_label = "上报于"
            time_parts.append(f"{stale_label} {int(stale)} 分钟前")
        if time_parts:
            lines.append("  " + " | ".join(time_parts))
        stale_threshold = 25 if is_audit else 20
        if (
            not is_cached_sync
            and stale is not None
            and stale > stale_threshold
            and runner.get("snipe_status") == "RUNNING"
        ):
            lines.append("  ⚠️ <i>超过阈值未见新推送/活动，可能正在长退避或进程异常</i>")
        if detailed and runner.get("last_status"):
            lines.append(f"  最近结果: <code>{_esc(runner['last_status'])}</code>")
        if detailed and is_audit:
            lines.append("  数据来源: OCI 审计日志（手动单账号查询，2~10 分钟延迟）")
        elif detailed and is_push:
            lines.append("  数据来源: 跳板机主动推送本地缓存（0 次调 OCI）")
    else:
        uptime = runner.get("uptime_seconds")
        if uptime is not None:
            lines.append(f"  已运行 {format_duration(uptime)}")
        if detailed and runner.get("audit_error"):
            lines.append(f"  ⚠️ 审计查询报错: <code>{_esc(str(runner['audit_error'])[:200])}</code>")
        elif detailed and src == "legacy":
            lines.append("  提示: 老跳板机无主动推送，可点击「手动查一次 OCI」查看审计统计。")

    # Detailed progress breakdown: completed vs pending targets with machine specs
    completed_list = runner.get("completed_targets") or []
    pending_list = runner.get("pending_targets") or []
    if completed_list:
        lines.append(f"  ✅ 已完成 ({len(completed_list)}):")
        for ci in completed_list:
            spec = _format_spec_brief(ci)
            ip_part = f" | IP: <code>{_esc(ci['public_ip'])}</code>" if ci.get("public_ip") else ""
            lines.append(
                f"    • <code>{_esc(ci.get('display_name'))}</code> — {_esc(spec)}{ip_part}"
            )
    if pending_list:
        lines.append(f"  ⏳ 未完成 ({len(pending_list)}):")
        for pi in pending_list:
            spec = _format_spec_brief(pi)
            marker = "▶ " if pi.get("active") else ""
            tag = " [抢机中]" if pi.get("active") else ""
            lines.append(
                f"    • {marker}<code>{_esc(pi.get('display_name'))}</code> — {_esc(spec)}{tag}"
            )
    return "\n".join(lines)


def _format_account_status_card(status: dict[str, Any], detailed: bool = False) -> str:
    acc = status["account_name"]
    region = status.get("region", "")
    header = f"<b>[{_esc(acc)}]</b> ({_esc(region)})"
    if status.get("error"):
        return f"{header}\n❌ 查询失败: <code>{_esc(str(status['error'])[:200])}</code>"

    runners = status.get("active_runners") or []
    parts = [header]
    shown_free_ids: set[str] = set()
    if not runners:
        parts.append("• 当前无运行中的抢机跳板机")
    else:
        for r in runners:
            parts.append(_format_runner_block(r, detailed=detailed))
            for ci in r.get("completed_targets") or []:
                if ci.get("id"):
                    shown_free_ids.add(str(ci["id"]))
                if ci.get("display_name"):
                    shown_free_ids.add(str(ci["display_name"]))

    if detailed:
        free_insts = [
            fi
            for fi in (status.get("free_instances") or [])
            if str(fi.get("id", "")) not in shown_free_ids
            and str(fi.get("display_name", "")) not in shown_free_ids
        ]
        if free_insts:
            parts.append("已有免费实例:")
            for fi in free_insts:
                spec = _format_spec_brief(fi)
                parts.append(
                    f"  ✅ <code>{_esc(fi.get('display_name'))}</code> — {_esc(spec)} | {_esc(fi.get('lifecycle_state'))}"
                )
    return "\n".join(parts)


def run_bot(config_path: str) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
        from telegram.ext import (
            Application,
            CallbackQueryHandler,
            CommandHandler,
            ContextTypes,
            ConversationHandler,
            MessageHandler,
            filters,
        )
    except ImportError:
        print(
            "未安装 python-telegram-bot，请先执行: pip install -r requirements-bot.txt",
            file=sys.stderr,
        )
        return 1

    bot_cfg = load_bot_config(config_path)
    tg_cfg = bot_cfg["telegram"]
    admin_ids = {int(x) for x in (tg_cfg.get("admin_user_ids") or [])}
    static_allowed_ids = {int(x) for x in (tg_cfg.get("allowed_user_ids") or [])}
    storage_cfg = bot_cfg.get("storage") or {}
    runner_defaults = bot_cfg.get("runner_defaults") or {}
    rep_srv_cfg = bot_cfg.get("report_server") or {}

    data_dir = Path(storage_cfg.get("data_dir", "./bot_data"))
    if not data_dir.is_absolute():
        data_dir = (Path(config_path).expanduser().resolve().parent / data_dir).resolve()

    store = AccountStore(data_dir)
    report_server: StatusReportServer | None = None
    report_public_url = ""
    if bool(rep_srv_cfg.get("enabled", False)):
        listen_host = str(rep_srv_cfg.get("listen_host", "0.0.0.0"))
        listen_port = int(rep_srv_cfg.get("listen_port", 18765))
        report_server = StatusReportServer(store=store, host=listen_host, port=listen_port)
        report_server.start()
        report_public_url = str(rep_srv_cfg.get("public_url", "") or "").strip()

    mgr = RunnerManager(
        store=store,
        project_root=PROJECT_ROOT,
        runner_boot_volume_gb=int(runner_defaults.get("runner_boot_volume_gb", 50)),
        code_archive_url=str(
            runner_defaults.get("code_archive_url") or DEFAULT_CODE_ARCHIVE_URL
        ),
        report_webhook_url=report_public_url,
    )

    async def check_auth(update: Update, require_private: bool = True) -> bool:
        user = update.effective_user
        if require_private and not _is_private_chat(update):
            if update.callback_query:
                await update.callback_query.answer(
                    "请私聊本 Bot 操作", show_alert=True
                )
            elif update.effective_message:
                await update.effective_message.reply_text(
                    "🔒 为保护你的 OCI 私钥与服务器密码，请直接<b>私聊</b>本 Bot 操作。",
                    parse_mode="HTML",
                )
            return False

        if not user or not store.is_user_authorized(user.id, admin_ids, static_allowed_ids):
            if update.callback_query:
                await update.callback_query.answer("未授权访问", show_alert=True)
            elif update.effective_message:
                uid = user.id if user else "unknown"
                await update.effective_message.reply_text(
                    f"⛔ 你尚未获得使用授权。\n"
                    f"请将你的 User ID <code>{uid}</code> 发送给管理员授权（可使用 /myid 查看）。",
                    parse_mode="HTML",
                )
            return False
        return True

    async def check_admin(update: Update) -> bool:
        user = update.effective_user
        if not user or int(user.id) not in admin_ids:
            if update.effective_message:
                await update.effective_message.reply_text("⛔ 仅管理员可执行此命令。")
            return False
        return True

    async def _try_delete_msg(message: Any) -> bool:
        try:
            await message.delete()
            return True
        except Exception:
            return False

    def main_menu_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("➕ 添加账号", callback_data="menu:add_account"),
                    InlineKeyboardButton("📋 我的账号", callback_data="menu:accounts"),
                ],
                [
                    InlineKeyboardButton("🚀 发起抢机", callback_data="menu:snipe"),
                    InlineKeyboardButton("📊 抢机状态", callback_data="menu:status"),
                ],
                [
                    InlineKeyboardButton("🖥️ 我的跳板机", callback_data="menu:runners"),
                ],
            ]
        )

    # --- Open command: /myid ---
    async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        chat = update.effective_chat
        await update.effective_message.reply_text(
            f"你的 Telegram User ID: <code>{user.id if user else 'N/A'}</code>\n"
            f"当前 Chat ID: <code>{chat.id if chat else 'N/A'}</code>",
            parse_mode="HTML",
        )

    # --- Admin authorization commands ---
    async def cmd_grant(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_admin(update):
            return
        args = context.args or []
        if not args:
            await update.effective_message.reply_text("用法: /grant <UserID> [备注]")
            return
        label = " ".join(args[1:]) if len(args) > 1 else ""
        try:
            entry = store.grant_user(args[0], update.effective_user.id, label=label)
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {exc}")
            return
        await update.effective_message.reply_text(
            f"✅ 已授权用户 <code>{entry['user_id']}</code>"
            + (f"（备注: {_esc(entry['label'])}）" if entry["label"] else "")
            + "\n对方现可私聊本 Bot 使用全部功能（数据完全隔离）。",
            parse_mode="HTML",
        )

    async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_admin(update):
            return
        args = context.args or []
        if not args:
            await update.effective_message.reply_text("用法: /revoke <UserID>")
            return
        try:
            ok = store.revoke_user(args[0])
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {exc}")
            return
        if ok:
            await update.effective_message.reply_text(
                f"🗑️ 已取消用户 <code>{_esc(args[0])}</code> 的动态授权。", parse_mode="HTML"
            )
        else:
            await update.effective_message.reply_text("未在动态授权列表中找到该用户。")

    async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_admin(update):
            return
        granted = store.list_granted_users()
        lines = ["👥 <b>授权用户列表</b>"]
        if admin_ids:
            lines.append("\n<b>管理员:</b>")
            for uid in sorted(admin_ids):
                cnt = store.count_user_accounts(uid)
                lines.append(f"• <code>{uid}</code> (账号数: {cnt})")
        if static_allowed_ids:
            lines.append("\n<b>静态白名单:</b>")
            for uid in sorted(static_allowed_ids):
                cnt = store.count_user_accounts(uid)
                lines.append(f"• <code>{uid}</code> (账号数: {cnt})")
        lines.append("\n<b>动态授权好友:</b>")
        if not granted:
            lines.append("• (暂无)")
        else:
            for uid, info in sorted(granted.items()):
                cnt = store.count_user_accounts(uid)
                note = f" — {_esc(info.get('label'))}" if info.get("label") else ""
                lines.append(f"• <code>{uid}</code>{note} (账号数: {cnt})")
        await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")

    # --- Start / Help ---
    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        is_admin = int(update.effective_user.id) in admin_ids
        admin_hint = (
            "\n\n<b>管理员命令：</b>\n"
            "/grant &lt;UserID&gt; [备注] — 授权好友自助使用\n"
            "/revoke &lt;UserID&gt; — 撤销好友授权\n"
            "/users — 查看授权名单"
            if is_admin
            else ""
        )
        text = (
            "🤖 <b>OCI 多用户自动抢机 Bot</b>（数据隔离版）\n\n"
            "<b>开始前请先准备 2 样东西：</b>\n"
            "1. OCI 控制台 <i>My Profile → Tokens and keys → API keys → Add API key</i> 生成的私钥 <code>.pem</code> 文件\n"
            "2. 添加 API Key 后弹窗里的 <code>[DEFAULT]</code> 配置文本（含 user/fingerprint/tenancy/region）\n"
            "<i>无需手动配置 VCN/子网/防火墙：抢机前 Bot 会自动检查并补齐公网子网、0.0.0.0/0→IGW 路由及 IPv4 全流量放行规则。</i>\n\n"
            "<b>常用命令：</b>\n"
            "/add_account — 添加我的 OCI 账号\n"
            "/accounts — 查看/管理账号与网络\n"
            "/snipe — 选择账号与预设方案发起抢机\n"
            "/status [账号] — 查询在抢账号状态与累计次数\n"
            "/runners — 管理我的临时 AMD 跳板机\n"
            "/instances [账号] — 查看活动实例\n"
            "/myid — 查看我的 Telegram User ID"
            f"{admin_hint}"
        )
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=main_menu_keyboard()
        )

    # --- Add Account Conversation ---
    async def add_account_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not await check_auth(update):
            return ConversationHandler.END
        msg = (
            "📋 <b>先决条件确认</b>：请准备好 OCI API Key 的 <code>[DEFAULT]</code> 配置文本和 <code>.pem</code> 私钥文件。\n"
            "（所有凭证仅保存在你个人的隔离目录，别人无法访问。）\n\n"
            "请输入账号<b>别名</b>（仅限字母、数字、<code>_</code>、<code>-</code>，如 <code>tokyo1</code>）：\n"
            "发送 /cancel 可取消。"
        )
        if update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.message.reply_text(msg, parse_mode="HTML")
        else:
            await update.effective_message.reply_text(msg, parse_mode="HTML")
        return STATE_ACC_NAME

    async def add_account_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not await check_auth(update):
            return ConversationHandler.END
        try:
            name = validate_account_name(update.effective_message.text or "")
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {exc}\n请重新输入：")
            return STATE_ACC_NAME
        context.user_data["new_acc_name"] = name
        await update.effective_message.reply_text(
            f"账号别名: <code>{_esc(name)}</code>\n\n"
            "请粘贴 OCI 控制台生成的 <code>[DEFAULT]</code> 配置文本"
            "（包含 user / fingerprint / tenancy / region）：",
            parse_mode="HTML",
        )
        return STATE_ACC_CONFIG

    async def add_account_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not await check_auth(update):
            return ConversationHandler.END
        context.user_data["new_acc_cfg"] = update.effective_message.text or ""
        deleted = await _try_delete_msg(update.effective_message)
        tip = "（已自动清理你发送的配置消息）\n\n" if deleted else ""
        await update.effective_message.reply_text(
            f"{tip}请以<b>文件形式</b>上传对应的 OCI API 私钥（<code>.pem</code>）：",
            parse_mode="HTML",
        )
        return STATE_ACC_PEM

    async def add_account_pem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not await check_auth(update):
            return ConversationHandler.END
        doc = update.effective_message.document
        if not doc:
            await update.effective_message.reply_text("请上传 .pem 私钥文件（非纯文本）。")
            return STATE_ACC_PEM

        owner_id = update.effective_user.id
        name = context.user_data.get("new_acc_name", "")
        cfg_text = context.user_data.get("new_acc_cfg", "")
        await update.effective_message.reply_text("⏳ 正在校验指纹并测试 OCI API 连通性...")

        try:
            tg_file = await doc.get_file()
            pem_bytes = bytes(await tg_file.download_as_bytearray())
            await _try_delete_msg(update.effective_message)
            meta = store.save_account(owner_id, name, cfg_text, pem_bytes, verify_fingerprint=True)
            info = await asyncio.to_thread(mgr.verify_account_connection, owner_id, name)
        except Exception as exc:
            try:
                store.delete_account(owner_id, name)
            except Exception:
                pass
            await update.effective_message.reply_text(
                f"❌ 账号验证失败（已回滚）:\n<pre>{_esc(exc)}</pre>",
                parse_mode="HTML",
            )
            return ConversationHandler.END

        context.user_data.pop("new_acc_name", None)
        context.user_data.pop("new_acc_cfg", None)
        await update.effective_message.reply_text(
            f"✅ 账号 <code>{_esc(name)}</code> 添加并验证成功！\n"
            f"Region: <code>{_esc(meta['region'])}</code>\n"
            f"可用区数量: {len(info.get('availability_domains', []))}\n\n"
            "接下来可点击「🚀 发起抢机」；抢机前会自动检查并补齐公网子网、路由及 IPv4 全流量放行规则。",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return ConversationHandler.END

    async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        context.user_data.pop("new_acc_name", None)
        context.user_data.pop("new_acc_cfg", None)
        await update.effective_message.reply_text("已取消操作。")
        return ConversationHandler.END

    # --- Accounts & Instances ---
    async def show_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        accounts = store.list_accounts(owner_id)
        target = update.callback_query.message if update.callback_query else update.effective_message
        if update.callback_query:
            await update.callback_query.answer()
        if not accounts:
            await target.reply_text("你还没有保存任何 OCI 账号，发送 /add_account 添加。")
            return
        lines = ["📋 <b>我的 OCI 账号</b>:"]
        keyboard = []
        for a in accounts:
            lines.append(f"• <code>{_esc(a['name'])}</code> ({_esc(a['region'])})")
            keyboard.append(
                [
                    InlineKeyboardButton(f"🌐 初始化网络 ({a['name']})", callback_data=f"net:{a['name']}"),
                    InlineKeyboardButton(f"📦 实例 ({a['name']})", callback_data=f"inst:{a['name']}"),
                    InlineKeyboardButton("🗑️", callback_data=f"delacc:{a['name']}"),
                ]
            )
        await target.reply_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    async def cmd_instances(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        args = context.args or []
        accounts = store.list_accounts(owner_id)
        if not args:
            if len(accounts) == 1:
                acc_name = accounts[0]["name"]
            else:
                await update.effective_message.reply_text("用法: /instances <账号别名>")
                return
        else:
            acc_name = args[0].strip()

        await _reply_instances(update.effective_message, owner_id, acc_name)

    async def _reply_instances(message: Any, owner_id: int, acc_name: str) -> None:
        try:
            items = await asyncio.to_thread(mgr.get_account_instances, owner_id, acc_name)
        except Exception as exc:
            await message.reply_text(f"❌ 查询失败: <pre>{_esc(exc)}</pre>", parse_mode="HTML")
            return
        if not items:
            await message.reply_text(f"账号 <code>{_esc(acc_name)}</code> 当前无活动实例。", parse_mode="HTML")
            return
        lines = [f"📦 <b>账号 <code>{_esc(acc_name)}</code> 活动实例 ({len(items)})</b>:"]
        for i in items:
            lines.append(
                f"• <code>{_esc(i['display_name'])}</code> | <code>{_esc(i['shape'])}</code> "
                f"| {_esc(i['lifecycle_state'])}"
            )
        await message.reply_text("\n".join(lines), parse_mode="HTML")

    # --- Snipe Wizard ---
    async def show_snipe_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        target = update.callback_query.message if update.callback_query else update.effective_message
        if update.callback_query:
            await update.callback_query.answer()
        accounts = store.list_accounts(owner_id)
        if not accounts:
            await target.reply_text("请先使用 /add_account 添加你的 OCI 账号。")
            return
        kb = [
            [InlineKeyboardButton(f"{a['name']} ({a['region']})", callback_data=f"sn_acc:{a['name']}")]
            for a in accounts
        ]
        await target.reply_text(
            "🚀 <b>第 1/4 步：选择要抢机的 OCI 账号</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    # --- Live Snipe Status (Zero-OCI-Call Local Push Cache) ---
    async def _reply_status_menu(target: Any, owner_id: int) -> None:
        accounts = store.list_accounts(owner_id)
        if not accounts:
            await target.reply_text("你还没有保存任何 OCI 账号，发送 /add_account 添加。")
            return
        kb = [[InlineKeyboardButton("🔄 一键查询全部（0 次调 OCI）", callback_data="st_all")]]
        for a in accounts:
            kb.append(
                [InlineKeyboardButton(f"🔍 {a['name']} ({a['region']})", callback_data=f"st_acc:{a['name']}")]
            )
        tip = ""
        if not report_public_url:
            tip = (
                "\n\n⚠️ <i>当前未配置 <code>report_server.public_url</code>，"
                "新拉起的跳板机也不会启用主动推送。请在 bot_config.yaml 补齐后重启 oci-bot。</i>"
            )
        await target.reply_text(
            "📊 <b>抢机状态与次数查询</b>\n"
            "🔒 默认只读取<b>跳板机主动推送的本地缓存</b>（不从 Bot 服务器调用任何账号 OCI API）。"
            f"{tip}",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def _reply_all_statuses(target: Any, owner_id: int) -> None:
        accounts = store.list_accounts(owner_id)
        if not accounts:
            await target.reply_text("你还没有保存任何 OCI 账号，发送 /add_account 添加。")
            return
        active = mgr.get_all_local_statuses(owner_id)
        if not active:
            kb = [
                [InlineKeyboardButton("🔄 重新刷新", callback_data="st_all")],
                [InlineKeyboardButton("🚀 发起抢机", callback_data="menu:snipe")],
            ]
            await target.reply_text(
                f"📊 本地记录中暂无正在抢机的跳板机（共 {len(accounts)} 个账号，0 次调 OCI）。",
                reply_markup=InlineKeyboardMarkup(kb),
            )
            return

        total_attempts = sum(
            r.get("total_attempts", 0)
            for s in active
            for r in (s.get("active_runners") or [])
            if r.get("has_telemetry")
        )
        blocks = [_format_account_status_card(s, detailed=False) for s in active]
        header = (
            f"📊 <b>当前在抢账号汇总</b>（活跃 {len(active)} / 总账号 {len(accounts)} 个"
            f" | 累计 {total_attempts} 次）\n"
            "🔒 <i>本地推送缓存 · 0 次调 OCI</i>\n"
        )
        has_legacy = any(
            r.get("telemetry_source") in ("legacy", "audit_cached", "tags_cached")
            for s in active
            for r in (s.get("active_runners") or [])
        )
        kb = [[InlineKeyboardButton("🔄 刷新全部", callback_data="st_all")]]
        if has_legacy:
            kb.append(
                [
                    InlineKeyboardButton(
                        "🔎 同步老跳板机 OCI 次数（写入本地缓存）",
                        callback_data="st_sync_legacy",
                    )
                ]
            )
        row: list[InlineKeyboardButton] = []
        for s in active:
            acc = s["account_name"]
            row.append(InlineKeyboardButton(f"🔍 {acc}", callback_data=f"st_acc:{acc}"))
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
        await target.reply_text(
            header + "\n" + "\n\n".join(blocks),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def _reply_account_status(target: Any, owner_id: int, acc_name: str) -> None:
        try:
            st = mgr.get_local_account_status(owner_id, acc_name)
        except Exception as exc:
            await target.reply_text(
                f"❌ 读取账号 <code>{_esc(acc_name)}</code> 本地状态失败:\n<pre>{_esc(exc)}</pre>",
                parse_mode="HTML",
            )
            return
        kb: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton("🔄 刷新缓存", callback_data=f"st_acc:{acc_name}"),
                InlineKeyboardButton("📊 查询全部", callback_data="st_all"),
            ],
            [
                InlineKeyboardButton(
                    "🔎 手动查一次 OCI（老跳板机兜底）",
                    callback_data=f"st_oci:{acc_name}",
                )
            ],
        ]
        for r in st.get("active_runners") or []:
            if r.get("tracked"):
                suffix = r["instance_id"][-12:]
                kb.append(
                    [
                        InlineKeyboardButton(
                            f"🗑️ 终结 {r['display_name']}",
                            callback_data=f"term_ask:{acc_name}:{suffix}",
                        )
                    ]
                )
        await target.reply_text(
            "📊 <b>账号抢机详情</b>（🔒 本地推送缓存 · 0 次调 OCI）\n\n"
            + _format_account_status_card(st, detailed=True),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def _reply_account_status_live_oci(target: Any, owner_id: int, acc_name: str) -> None:
        await target.reply_text(
            f"⏳ 正在手动查询账号 <code>{_esc(acc_name)}</code> 的 OCI 状态/审计日志（限时 25s）...",
            parse_mode="HTML",
        )
        try:
            st = await asyncio.wait_for(
                asyncio.to_thread(mgr.get_account_snipe_status, owner_id, acc_name),
                timeout=25,
            )
        except asyncio.TimeoutError:
            await target.reply_text(
                f"⏱️ 查询账号 <code>{_esc(acc_name)}</code> 超时（OCI 审计日志返回过慢），请稍后重试。",
                parse_mode="HTML",
            )
            return
        except Exception as exc:
            await target.reply_text(
                f"❌ 查询账号 <code>{_esc(acc_name)}</code> 失败:\n<pre>{_esc(exc)}</pre>",
                parse_mode="HTML",
            )
            return
        kb: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton("🔄 回到本地缓存", callback_data=f"st_acc:{acc_name}"),
                InlineKeyboardButton("📊 查询全部", callback_data="st_all"),
            ]
        ]
        await target.reply_text(
            "🔎 <b>账号 OCI 实时查询结果</b>\n\n" + _format_account_status_card(st, detailed=True),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        args = context.args or []
        if args:
            await _reply_account_status(update.effective_message, owner_id, args[0].strip())
            return
        await _reply_status_menu(update.effective_message, owner_id)

    # --- Runners Management ---
    async def show_runners(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        target = update.callback_query.message if update.callback_query else update.effective_message
        if update.callback_query:
            await update.callback_query.answer()
        runners = [r for r in store.list_runners(owner_id) if r.get("status") != "TERMINATED"]
        if not runners:
            await target.reply_text("你当前没有运行中的临时 AMD 跳板机记录。")
            return
        lines = ["🖥️ <b>我的跳板机</b>:"]
        kb = []
        for idx, r in enumerate(runners):
            acc = r["account_name"]
            iid = r["instance_id"]
            lines.append(
                f"{idx + 1}. [{_esc(acc)}] <code>{_esc(r['display_name'])}</code>\n"
                f"   规格: <code>{_esc(r['shape'])}</code> | 预设: <code>{_esc(r['preset_key'])}</code>"
            )
            kb.append(
                [
                    InlineKeyboardButton(
                        f"🗑️ 终结 {r['display_name']}",
                        callback_data=f"term_ask:{acc}:{iid[-12:]}",
                    )
                ]
            )
        await target.reply_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    def _find_runner_by_suffix(
        owner_id: int, acc_name: str, suffix: str
    ) -> dict[str, Any] | None:
        for r in store.list_runners(owner_id, acc_name):
            if r.get("instance_id", "").endswith(suffix):
                return r
        return None

    async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        query = update.callback_query
        data = query.data or ""

        if data == "menu:accounts":
            await show_accounts(update, context)
            return
        if data == "menu:snipe":
            await show_snipe_accounts(update, context)
            return
        if data == "menu:status":
            await query.answer()
            await _reply_status_menu(query.message, owner_id)
            return
        if data == "menu:runners":
            await show_runners(update, context)
            return

        await query.answer()

        if data == "st_all":
            await _reply_all_statuses(query.message, owner_id)
            return

        if data == "st_sync_legacy":
            await query.message.reply_text(
                "⏳ 正在并发同步老跳板机的 OCI 审计日志次数并写入本地缓存（限时 25s）..."
            )
            try:
                legacy_accounts = [
                    acc["name"]
                    for acc in store.list_accounts(owner_id)
                    if any(
                        r.get("status") != "TERMINATED" and not r.get("push_enabled")
                        for r in store.list_runners(owner_id, acc["name"])
                    )
                ]

                async def _sync_one(acc_name: str) -> dict[str, Any]:
                    try:
                        return await asyncio.wait_for(
                            asyncio.to_thread(mgr.get_account_snipe_status, owner_id, acc_name),
                            timeout=25,
                        )
                    except asyncio.TimeoutError:
                        return {"account_name": acc_name, "error": "查询超时（>25s）"}
                    except Exception as exc:
                        return {"account_name": acc_name, "error": str(exc)}

                synced = (
                    await asyncio.gather(*(_sync_one(n) for n in legacy_accounts))
                    if legacy_accounts
                    else []
                )
                sync_errs = [s for s in synced if s.get("error")]
                if sync_errs:
                    err_lines = "\n".join(
                        f"• {_esc(s['account_name'])}: <code>{_esc(str(s['error'])[:120])}</code>"
                        for s in sync_errs
                    )
                    await query.message.reply_text(
                        f"⚠️ 部分老跳板机同步失败:\n{err_lines}", parse_mode="HTML"
                    )
            except Exception as exc:
                await query.message.reply_text(
                    f"❌ 同步老跳板机失败:\n<pre>{_esc(exc)}</pre>", parse_mode="HTML"
                )
            await _reply_all_statuses(query.message, owner_id)
            return

        if data.startswith("st_acc:"):
            acc_name = data.split(":", 1)[1]
            await _reply_account_status(query.message, owner_id, acc_name)
            return

        if data.startswith("st_oci:"):
            acc_name = data.split(":", 1)[1]
            await _reply_account_status_live_oci(query.message, owner_id, acc_name)
            return

        if data.startswith("inst:"):
            acc_name = data.split(":", 1)[1]
            await _reply_instances(query.message, owner_id, acc_name)
            return

        if data.startswith("net:"):
            acc_name = data.split(":", 1)[1]
            await query.message.reply_text("⏳ 正在检查并初始化网络、路由及 IPv4 全流量放行规则...")
            try:
                res = await asyncio.to_thread(mgr.prepare_account_network, owner_id, acc_name)
            except Exception as exc:
                await query.message.reply_text(
                    f"❌ 网络检查/初始化失败:\n<pre>{_esc(exc)}</pre>", parse_mode="HTML"
                )
                return
            sub = res["subnet"]
            acts = res["actions_taken"]
            act_text = (
                "\n".join(f"• {_esc(a)}" for a in acts)
                if acts
                else "• 所有规则均已就绪，无需修改。"
            )
            await query.message.reply_text(
                f"✅ <b>账号 <code>{_esc(acc_name)}</code> 网络已就绪</b>\n"
                f"公网子网: <code>{_esc(sub['display_name'])}</code> ({_esc(sub['cidr_block'])})\n"
                f"执行动作:\n{act_text}",
                parse_mode="HTML",
            )
            return

        if data.startswith("delacc:"):
            acc_name = data.split(":", 1)[1]
            store.delete_account(owner_id, acc_name)
            await query.message.reply_text(f"🗑️ 已删除账号 <code>{_esc(acc_name)}</code>。", parse_mode="HTML")
            return

        # Wizard step 2: choose preset
        if data.startswith("sn_acc:"):
            acc_name = data.split(":", 1)[1]
            kb = [
                [InlineKeyboardButton(p.title, callback_data=f"sn_pre:{acc_name}:{p.key}")]
                for p in PRESETS.values()
            ]
            await query.message.reply_text(
                f"🚀 <b>第 2/4 步：选择 Always Free 预设方案</b>（账号: <code>{_esc(acc_name)}</code>）",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb),
            )
            return

        # Wizard step 3: choose login mode
        if data.startswith("sn_pre:"):
            _, acc_name, preset_key = data.split(":", 2)
            kb = [
                [
                    InlineKeyboardButton(
                        "🔑 仅 SSH 私钥回传（推荐）",
                        callback_data=f"sn_log:{acc_name}:{preset_key}:ssh_key",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🔐 随机强密码 + SSH 私钥",
                        callback_data=f"sn_log:{acc_name}:{preset_key}:both",
                    )
                ],
            ]
            await query.message.reply_text(
                "🚀 <b>第 3/4 步：选择新抢到实例的登录方式</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb),
            )
            return

        # Wizard step 4: live quota & network readiness check
        if data.startswith("sn_log:"):
            _, acc_name, preset_key, login_mode = data.split(":", 3)
            await query.message.reply_text("⏳ 正在实时校验免费额度、网络状态及可用跳板机规格...")
            try:
                quota = await asyncio.to_thread(
                    mgr.check_account_free_quota, owner_id, acc_name, preset_key
                )
            except Exception as exc:
                await query.message.reply_text(
                    f"❌ 预检失败: <pre>{_esc(exc)}</pre>", parse_mode="HTML"
                )
                return

            trial_info = quota.get("trial") or {}
            trial_summary = _esc(trial_info.get("summary") or "未知")

            if not quota["ok"]:
                errs = "\n".join(f"• {_esc(e)}" for e in quota["errors"])
                await query.message.reply_text(
                    f"🛑 <b>预检未通过，已阻止开跳板机</b>\n"
                    f"赠金/试用状态: {trial_summary}\n"
                    f"{errs}",
                    parse_mode="HTML",
                )
                return

            net_info = quota.get("network") or {}
            if net_info.get("ready"):
                net_line = "✅ 公网子网 / 0.0.0.0/0 路由 / IPv4 全流量规则均已就绪"
            else:
                missing_text = "、".join(net_info.get("missing") or ["网络配置"])
                net_line = f"🛠️ 确认后将自动补齐：{_esc(missing_text)}"

            eff_targets = quota.get("effective_targets") or []
            tgt_text = " + ".join(
                f"{t.display_name}({t.shape}, {t.boot_volume_size_in_gbs}G)"
                for t in eff_targets
            )
            skipped_notes = quota.get("skipped_notes") or []
            skip_line = (
                "\n已自动跳过: " + "；".join(_esc(s) for s in skipped_notes)
                if skipped_notes
                else ""
            )
            paid_line = ""
            if quota.get("existing_paid_count", 0) > 0:
                paid_line = (
                    f"\n已有付费/赠金机: {quota['existing_paid_count']} 台 / "
                    f"{quota.get('existing_paid_storage_gb', 0)} GB（不计入免费额度）"
                )

            warns = (
                "\n\n⚠️ " + "\n⚠️ ".join(_esc(w) for w in quota["warnings"])
                if quota["warnings"]
                else ""
            )
            kb = [
                [
                    InlineKeyboardButton(
                        "✅ 确认配置网络并开跳板机抢机",
                        callback_data=f"sn_go:{acc_name}:{preset_key}:{login_mode}",
                    )
                ],
                [InlineKeyboardButton("❌ 取消", callback_data="menu:runners")],
            ]
            await query.message.reply_text(
                "🚀 <b>第 4/4 步：确认启动抢机</b>\n"
                f"账号: <code>{_esc(acc_name)}</code> ({_esc(quota['region'])})\n"
                f"赠金/试用状态: {trial_summary}\n"
                f"预设: <code>{_esc(quota['preset_title'])}</code>\n"
                f"实际将抢: <code>{_esc(tgt_text)}</code>{skip_line}\n"
                f"登录方式: <code>{_esc(login_mode)}</code>\n"
                f"已有免费机: {quota['existing_free_count']} 台 / {quota['existing_free_storage_gb']} GB"
                f"{paid_line}\n"
                f"临时跳板机规格: <code>{_esc(quota['runner_shape'])}</code> (50 GB 启动卷)\n"
                f"网络预检: {net_line}"
                f"{warns}",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb),
            )
            return

        # Launch runner! Always notify strictly to the initiating user's private chat
        if data.startswith("sn_go:"):
            _, acc_name, preset_key, login_mode = data.split(":", 3)
            notify_chat_id = str(owner_id)
            rl_overrides = {
                "min_interval_seconds": int(runner_defaults.get("min_interval_seconds", 75)),
                "max_interval_seconds": int(runner_defaults.get("max_interval_seconds", 115)),
                "heartbeat_interval_hours": float(runner_defaults.get("heartbeat_interval_hours", 24)),
            }
            await query.message.reply_text("⏳ 正在自动配置网络/IPv4规则并拉起临时 AMD 跳板机...")
            try:
                rec = await asyncio.to_thread(
                    mgr.launch_runner_for_account,
                    owner_id,
                    acc_name,
                    preset_key,
                    login_mode,
                    tg_cfg["bot_token"],
                    notify_chat_id,
                    rl_overrides,
                    str(tg_cfg.get("api_base", "https://api.telegram.org")),
                )
            except Exception as exc:
                await query.message.reply_text(
                    f"❌ 创建跳板机失败:\n<pre>{_esc(exc)}</pre>", parse_mode="HTML"
                )
                return

            net_acts = rec.get("network_actions") or []
            net_summary = (
                "\n网络已自动配置:\n" + "\n".join(f"  • {_esc(a)}" for a in net_acts)
                if net_acts
                else "\n网络状态: 已就绪（无需修改）"
            )
            suffix = rec["instance_id"][-12:]
            kb = [
                [
                    InlineKeyboardButton(
                        "📊 查看实时状态与次数",
                        callback_data=f"st_acc:{acc_name}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🗑️ 抢完点此终结跳板机（含删盘）",
                        callback_data=f"term_ask:{acc_name}:{suffix}",
                    )
                ],
            ]
            await query.message.reply_text(
                "✅ <b>临时 AMD 跳板机已创建，正在自动初始化抢机服务！</b>\n"
                f"账号: <code>{_esc(acc_name)}</code>\n"
                f"跳板机: <code>{_esc(rec['display_name'])}</code>\n"
                f"规格: <code>{_esc(rec['shape'])}</code>\n"
                f"Cloud-Init 大小: {rec['cloud_init_b64_bytes']} / 32000 bytes"
                f"{net_summary}\n\n"
                "约 2~3 分钟后你会在当前私聊收到抢机启动通知；若初始化失败会自动告警。",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb),
            )
            return

        # Two-step terminate confirmation (strictly scoped to owner_id)
        if data.startswith("term_ask:"):
            _, acc_name, suffix = data.split(":", 2)
            rec = _find_runner_by_suffix(owner_id, acc_name, suffix)
            if not rec:
                await query.message.reply_text("未找到对应跳板机记录。")
                return
            kb = [
                [
                    InlineKeyboardButton(
                        "⚠️ 确认永久终结并删除 50GB 启动卷",
                        callback_data=f"term_do:{acc_name}:{suffix}",
                    )
                ]
            ]
            await query.message.reply_text(
                f"请确认你已验证新抢到的免费机可以正常 SSH 登录，再终结跳板机：\n"
                f"账号: <code>{_esc(acc_name)}</code>\n"
                f"跳板机: <code>{_esc(rec['display_name'])}</code>\n"
                f"OCID: <code>{_esc(rec['instance_id'])}</code>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb),
            )
            return

        if data.startswith("term_do:"):
            _, acc_name, suffix = data.split(":", 2)
            rec = _find_runner_by_suffix(owner_id, acc_name, suffix)
            if not rec:
                await query.message.reply_text("未找到对应跳板机记录。")
                return
            try:
                await asyncio.to_thread(mgr.terminate_runner, owner_id, acc_name, rec["instance_id"])
            except Exception as exc:
                await query.message.reply_text(
                    f"❌ 终结跳板机失败: <pre>{_esc(exc)}</pre>", parse_mode="HTML"
                )
                return
            await query.message.reply_text(
                f"✅ 已发起终结跳板机 <code>{_esc(rec['display_name'])}</code>（并同步删除其启动卷）。",
                parse_mode="HTML",
            )

    app = Application.builder().token(tg_cfg["bot_token"]).build()
    conv = ConversationHandler(
        entry_points=[
            CommandHandler("add_account", add_account_start),
            CallbackQueryHandler(add_account_start, pattern="^menu:add_account$"),
        ],
        states={
            STATE_ACC_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_account_name)],
            STATE_ACC_CONFIG: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_account_config)],
            STATE_ACC_PEM: [MessageHandler(filters.Document.ALL, add_account_pem)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
    )

    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("grant", cmd_grant))
    app.add_handler(CommandHandler("revoke", cmd_revoke))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(conv)
    app.add_handler(CommandHandler("accounts", show_accounts))
    app.add_handler(CommandHandler("snipe", show_snipe_accounts))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("runners", show_runners))
    app.add_handler(CommandHandler("instances", cmd_instances))
    app.add_handler(CallbackQueryHandler(handle_callback))

    logger.info("多用户隔离 Telegram 控制 Bot 已启动（仅限私聊 + 主动推送零关联模式）...")
    try:
        app.run_polling(allowed_updates=Update.ALL_TYPES)
    finally:
        if report_server is not None:
            report_server.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Oracle Cloud 方案 B 多用户隔离 Telegram 控制机器人"
    )
    parser.add_argument(
        "-c",
        "--config",
        default="bot_config.yaml",
        help="Bot 配置文件路径（默认: bot_config.yaml）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_bot(args.config)


if __name__ == "__main__":
    sys.exit(main())
