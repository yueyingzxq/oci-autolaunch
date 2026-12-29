#!/usr/bin/env python3
"""Zero-OCI, zero-trust pure monitor & notification relay Telegram Bot."""

from __future__ import annotations

import argparse
import asyncio
import html
import io
import logging
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from src.bot_store import NodeStore, _parse_iso_utc, validate_node_name
from src.telegram_notifier import format_duration

logger = logging.getLogger(__name__)

DEFAULT_QUICK_SETUP_URL = (
    "https://raw.githubusercontent.com/yueyingzxq/oci-autolaunch/main/deploy/quick_setup.sh"
)
STATE_NODE_NAME = 1

USER_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "打开主菜单"),
    ("new_node", "新建抢机节点并生成一键部署命令"),
    ("status", "查看节点抢机状态与进度"),
    ("nodes", "管理我的节点（重置Token/移除）"),
    ("myid", "查看我的 Telegram User ID"),
)
ADMIN_EXTRA_COMMANDS: tuple[tuple[str, str], ...] = (
    ("grant", "授权好友使用（仅管理员）"),
    ("revoke", "撤销好友授权（仅管理员）"),
    ("users", "查看授权名单（仅管理员）"),
)


async def register_bot_commands(
    bot_api: Any,
    admin_ids: set[int],
    *,
    command_cls: Any = None,
    default_scope: Any = None,
    private_scope: Any = None,
    chat_scope_cls: Any = None,
) -> None:
    """Register role-based Telegram '/' command hints (regular users vs. admins)."""
    if (
        command_cls is None
        or default_scope is None
        or private_scope is None
        or chat_scope_cls is None
    ):
        from telegram import (
            BotCommand,
            BotCommandScopeAllPrivateChats,
            BotCommandScopeChat,
            BotCommandScopeDefault,
        )

        command_cls = command_cls or BotCommand
        default_scope = default_scope or BotCommandScopeDefault()
        private_scope = private_scope or BotCommandScopeAllPrivateChats()
        chat_scope_cls = chat_scope_cls or BotCommandScopeChat

    user_cmds = [command_cls(cmd, desc) for cmd, desc in USER_BOT_COMMANDS]
    admin_cmds = user_cmds + [
        command_cls(cmd, desc) for cmd, desc in ADMIN_EXTRA_COMMANDS
    ]

    try:
        await bot_api.set_my_commands(user_cmds, scope=default_scope)
        await bot_api.set_my_commands(user_cmds, scope=private_scope)
    except Exception as exc:
        logger.warning("注册默认 Telegram 命令菜单失败: %s", exc)

    for uid in sorted(admin_ids):
        try:
            await bot_api.set_my_commands(
                admin_cmds, scope=chat_scope_cls(chat_id=uid)
            )
        except Exception as exc:
            logger.warning("为管理员 %s 注册命令菜单失败: %s", uid, exc)

    logger.info(
        "已注册 Telegram 命令菜单 (普通用户 %d 条, 管理员 %d 人)",
        len(USER_BOT_COMMANDS),
        len(admin_ids),
    )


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


def _format_spec_brief(item: dict[str, Any]) -> str:
    shape = str(item.get("shape", "") or "")
    ocpus = float(item.get("ocpus", 0) or 0)
    mem = float(item.get("memory_in_gbs", 0) or 0)
    disk = int(item.get("boot_volume_size_in_gbs", 0) or 0)

    if shape == "VM.Standard.A1.Flex":
        label = "ARM"
    elif shape == "VM.Standard.E2.1.Micro":
        label = "AMD Micro"
        ocpus = ocpus or 1.0
        mem = mem or 1.0
    else:
        label = shape or "VM"

    parts: list[str] = []
    if ocpus > 0 or mem > 0:
        parts.append(f"{ocpus:g}C/{mem:g}G")
    if disk > 0:
        parts.append(f"{disk}G盘")
    return f"{label} ({'/'.join(parts)})" if parts else label


def _extract_arch_attempts(node: dict[str, Any]) -> tuple[int, int]:
    """Return (arm_attempts, amd_attempts), falling back to item-level breakdown."""
    arm_raw = node.get("arm_attempts")
    amd_raw = node.get("amd_attempts")
    arm_att = int(arm_raw or 0)
    amd_att = int(amd_raw or 0)
    if arm_att == 0 and amd_att == 0 and arm_raw is None and amd_raw is None:
        for item in list(node.get("completed_targets") or []) + list(
            node.get("pending_targets") or []
        ):
            cnt = int(item.get("attempts", 0) or 0)
            sh = str(item.get("shape", "") or "").upper()
            if ".A1." in sh or ".A2." in sh or "ARM" in sh:
                arm_att += cnt
            elif sh:
                amd_att += cnt
    return arm_att, amd_att


def _format_node_card(
    node: dict[str, Any],
    detailed: bool = False,
    offline_minutes: float = 75.0,
    now_utc: datetime | None = None,
) -> str:
    now = now_utc or datetime.now(timezone.utc)
    name = node.get("node_name", "unknown")
    st = str(node.get("status") or "PENDING_SETUP").upper()

    recv_dt = _parse_iso_utc(node.get("received_at"))
    started_dt = _parse_iso_utc(node.get("started_at")) or _parse_iso_utc(
        node.get("created_at")
    )
    stale_sec = (now - recv_dt).total_seconds() if recv_dt else None
    stale_min = stale_sec / 60.0 if stale_sec is not None else None
    uptime_sec = (now - started_dt).total_seconds() if started_dt else None

    is_offline = (
        st in ("RUNNING", "RATE_LIMITED")
        and stale_min is not None
        and stale_min >= offline_minutes
    )
    status_labels = {
        "PENDING_SETUP": "⏳ 待部署（尚未收到首次心跳）",
        "RUNNING": "🔄 抢机中",
        "RATE_LIMITED": "⚠️ 限流退避中",
        "COMPLETED": "✅ 已全部完成",
        "FATAL_STOP": "🛑 异常已停止",
        "STOPPED": "⏹️ 已手动停止",
    }
    label = "🔴 心跳超时疑似失联" if is_offline else status_labels.get(st, f"ℹ️ {st}")

    lines = [
        f"<b>[{_esc(name)}]</b>",
        f"• 状态: {label}",
    ]

    acct_dt = _parse_iso_utc(node.get("account_created_at"))
    if acct_dt is not None:
        acct_age_days = max(0.0, (now - acct_dt).total_seconds() / 86400.0)
        lines.append(
            f"• 账号年龄: <b>{acct_age_days:.1f}</b> 天（创建于 {acct_dt.strftime('%Y-%m-%d')}）"
        )

    if st != "PENDING_SETUP" or node.get("total_attempts", 0):
        total_att = int(node.get("total_attempts", 0) or 0)
        tgt_att = int(node.get("target_attempts", 0) or 0)
        hits_429 = int(node.get("rate_limit_hits", 0) or 0)
        cur_tgt = node.get("current_target") or ""
        done = node.get("done_progress") or ""
        if cur_tgt:
            prog = f" | 进度: {done}" if done else ""
            lines.append(f"• 当前目标: <code>{_esc(cur_tgt)}</code>{prog}")
        arm_att, amd_att = _extract_arch_attempts(node)
        if arm_att > 0 or amd_att > 0:
            lines.append(
                f"• 累计抢机: <b>{total_att}</b> 次（ARM <b>{arm_att}</b> 次 / AMD <b>{amd_att}</b> 次）| 429: {hits_429} 次"
            )
        else:
            lines.append(
                f"• 累计抢机: <b>{total_att}</b> 次（当前目标 {tgt_att} 次）| 429: {hits_429} 次"
            )
        time_parts: list[str] = []
        if uptime_sec is not None:
            time_parts.append(f"已运行 {format_duration(uptime_sec)}")
        if stale_sec is not None:
            if stale_sec < 60:
                time_parts.append(f"更新于 {max(0, int(stale_sec))} 秒前")
            else:
                time_parts.append(f"更新于 {int(stale_sec // 60)} 分钟前")
        if time_parts:
            lines.append("• " + " | ".join(time_parts))
        if detailed and node.get("last_status"):
            lines.append(f"• 最近结果: <code>{_esc(node['last_status'])}</code>")
    elif detailed:
        lines.append("• 提示: 请在你的 AMD 跳板机 SSH 中执行部署命令。")

    completed_list = node.get("completed_targets") or []
    pending_list = node.get("pending_targets") or []
    if completed_list:
        lines.append(f"  ✅ 已完成 ({len(completed_list)}):")
        for ci in completed_list:
            spec = _format_spec_brief(ci)
            att = int(ci.get("attempts", 0) or 0)
            att_part = f" · 共 {att} 次" if att > 0 else ""
            ip_part = f" | IP: <code>{_esc(ci['public_ip'])}</code>" if ci.get("public_ip") else ""
            lines.append(
                f"    • <code>{_esc(ci.get('display_name'))}</code> — {_esc(spec)}{att_part}{ip_part}"
            )
    if pending_list:
        lines.append(f"  ⏳ 未完成 ({len(pending_list)}):")
        for pi in pending_list:
            spec = _format_spec_brief(pi)
            marker = "▶ " if pi.get("active") else ""
            att = int(pi.get("attempts", 0) or 0)
            att_part = f" · 已试 {att} 次" if att > 0 else ""
            tag = " [抢机中]" if pi.get("active") else ""
            lines.append(
                f"    • {marker}<code>{_esc(pi.get('display_name'))}</code> — {_esc(spec)}{att_part}{tag}"
            )
    return "\n".join(lines)


def _build_deploy_command(
    node_name: str, bot_url: str, token: str, script_url: str
) -> str:
    clean_url = bot_url.rstrip("/")
    return (
        f"curl -fsSL {script_url} | bash -s -- "
        f"--name {node_name} --bot-url {clean_url} --token {token}"
    )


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

    from src.report_server import StatusReportServer

    bot_cfg = load_bot_config(config_path)
    tg_cfg = bot_cfg["telegram"]
    admin_ids = {int(x) for x in (tg_cfg.get("admin_user_ids") or [])}
    static_allowed_ids = {int(x) for x in (tg_cfg.get("allowed_user_ids") or [])}
    storage_cfg = bot_cfg.get("storage") or {}
    rep_srv_cfg = bot_cfg.get("report_server") or {}
    monitor_cfg = bot_cfg.get("monitor") or {}

    offline_minutes = float(monitor_cfg.get("offline_alert_minutes", 75.0))
    check_interval_minutes = max(1.0, float(monitor_cfg.get("check_interval_minutes", 10.0)))
    public_url = str(rep_srv_cfg.get("public_url", "") or "").strip().rstrip("/")
    quick_setup_url = str(
        monitor_cfg.get("quick_setup_url") or DEFAULT_QUICK_SETUP_URL
    ).strip()

    data_dir = Path(storage_cfg.get("data_dir", "./bot_data"))
    if not data_dir.is_absolute():
        data_dir = (Path(config_path).expanduser().resolve().parent / data_dir).resolve()

    store = NodeStore(data_dir)
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}
    app_holder: dict[str, Any] = {}

    async def _deliver_relay_event(event: dict[str, Any]) -> None:
        app_obj = app_holder.get("app")
        if app_obj is None:
            return
        chat_id = int(event["owner_id"])
        doc = event.get("document")
        if doc:
            bio = io.BytesIO(doc["bytes"])
            bio.name = doc["filename"]
            await app_obj.bot.send_document(
                chat_id=chat_id,
                document=bio,
                filename=doc["filename"],
                caption=doc.get("caption") or None,
                parse_mode="HTML",
            )
            return
        text = event.get("text") or ""
        if text:
            await app_obj.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

    def _notify_callback_from_http(event: dict[str, Any]) -> None:
        loop = loop_holder.get("loop")
        if loop is None:
            return
        asyncio.run_coroutine_threadsafe(_deliver_relay_event(event), loop)

    report_server: StatusReportServer | None = None
    if bool(rep_srv_cfg.get("enabled", True)):
        report_server = StatusReportServer(
            store=store,
            host=str(rep_srv_cfg.get("listen_host", "127.0.0.1")),
            port=int(rep_srv_cfg.get("listen_port", 18765)),
            notify_callback=_notify_callback_from_http,
        )

    async def _offline_watchdog_loop(app_obj: Application) -> None:
        while True:
            await asyncio.sleep(check_interval_minutes * 60.0)
            try:
                stale_nodes = store.find_stale_running_nodes(offline_minutes)
                for n in stale_nodes:
                    uid = int(n["owner_id"])
                    nname = n["node_name"]
                    age = int(n.get("age_minutes", offline_minutes))
                    await app_obj.bot.send_message(
                        chat_id=uid,
                        text=(
                            f"🔴 <b>抢机节点心跳超时告警</b>\n"
                            f"节点: <code>{_esc(nname)}</code>\n"
                            f"已超过 <b>{age}</b> 分钟未收到心跳推送。\n"
                            "请登录你的 AMD 跳板机检查服务状态：\n"
                            "<code>sudo systemctl status oci-launcher</code>"
                        ),
                        parse_mode="HTML",
                    )
                    store.mark_offline_alerted(uid, nname)
            except Exception as exc:
                logger.warning("离线心跳巡检异常: %s", exc)

    watchdog_task: dict[str, asyncio.Task[Any]] = {}

    async def _post_init(app_obj: Application) -> None:
        loop_holder["loop"] = asyncio.get_running_loop()
        app_holder["app"] = app_obj
        await register_bot_commands(app_obj.bot, admin_ids)
        if report_server is not None:
            report_server.start()
        watchdog_task["task"] = asyncio.create_task(_offline_watchdog_loop(app_obj))

    async def _post_shutdown(app_obj: Application) -> None:
        task = watchdog_task.get("task")
        if task is not None:
            task.cancel()
        if report_server is not None:
            report_server.stop()

    async def check_auth(update: Update, require_private: bool = True) -> bool:
        user = update.effective_user
        if require_private and not _is_private_chat(update):
            if update.callback_query:
                await update.callback_query.answer("请私聊本 Bot 操作", show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(
                    "🔒 为保护你的节点与密钥信息，请直接<b>私聊</b>本 Bot 操作。",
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

    def main_menu_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("➕ 新建抢机节点", callback_data="menu:new_node"),
                    InlineKeyboardButton("📊 查看节点状态", callback_data="menu:status"),
                ],
                [
                    InlineKeyboardButton("🖥️ 管理节点", callback_data="menu:nodes"),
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
            + "\n对方现可私聊本 Bot 创建并监控自己的抢机节点。",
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
                lines.append(f"• <code>{uid}</code> (节点数: {store.count_user_nodes(uid)})")
        if static_allowed_ids:
            lines.append("\n<b>静态白名单:</b>")
            for uid in sorted(static_allowed_ids):
                lines.append(f"• <code>{uid}</code> (节点数: {store.count_user_nodes(uid)})")
        lines.append("\n<b>动态授权好友:</b>")
        if not granted:
            lines.append("• (暂无)")
        else:
            for uid, info in sorted(granted.items()):
                note = f" — {_esc(info.get('label'))}" if info.get("label") else ""
                lines.append(
                    f"• <code>{uid}</code>{note} (节点数: {store.count_user_nodes(uid)})"
                )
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
            "🤖 <b>OCI 零信任纯监控抢机 Bot</b>\n\n"
            "🔒 <b>本 Bot 永远不接触你的 OCI 私钥、不调用任何 Oracle API。</b>\n"
            "仅负责生成部署命令、接收跳板机心跳监控、并中转抢机通知到你的私聊。\n\n"
            "<b>3 步轻松开始：</b>\n"
            "1. 点「➕ 新建抢机节点」，获取专属一键部署命令\n"
            "2. 在你自己 OCI 账号开一台低配 AMD 机，SSH 进去粘贴执行（交互向导会自动配好凭证、VCN 网络、IPv4 全放行和抢机服务）\n"
            "3. 关掉 SSH，静等通知：<b>每轮抢机静默同步实时次数</b>（随时可查实时进度）、<b>失联主动告警</b>、<b>每天 1 次运行汇报</b>、<b>抢到立刻通知</b>\n\n"
            "<b>命令列表：</b>\n"
            "/new_node — 新建节点并生成部署命令\n"
            "/status [节点名] — 查看节点抢机进度与明细\n"
            "/nodes — 管理/重置/移除节点\n"
            "/myid — 查看我的 Telegram User ID"
            f"{admin_hint}"
        )
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=main_menu_keyboard()
        )

    # --- New Node Wizard ---
    async def new_node_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not await check_auth(update):
            return ConversationHandler.END
        if not public_url:
            msg = "⚠️ 管理员尚未在 <code>bot_config.yaml</code> 中配置 <code>report_server.public_url</code>。"
            target = update.callback_query.message if update.callback_query else update.effective_message
            if update.callback_query:
                await update.callback_query.answer()
            await target.reply_text(msg, parse_mode="HTML")
            return ConversationHandler.END

        msg = (
            "➕ <b>新建抢机节点</b>\n"
            "请输入一个节点<b>别名</b>（仅限字母、数字、<code>_</code>、<code>-</code>，如 <code>tokyo1</code>）：\n"
            "发送 /cancel 可取消。"
        )
        if update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.message.reply_text(msg, parse_mode="HTML")
        else:
            await update.effective_message.reply_text(msg, parse_mode="HTML")
        return STATE_NODE_NAME

    async def new_node_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        if not await check_auth(update):
            return ConversationHandler.END
        owner_id = update.effective_user.id
        try:
            name = validate_node_name(update.effective_message.text or "")
            token = secrets.token_hex(24)
            store.create_node(owner_id, name, token)
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {exc}\n请重新输入：")
            return STATE_NODE_NAME

        cmd = _build_deploy_command(name, public_url, token, quick_setup_url)
        await update.effective_message.reply_text(
            f"✅ 节点 <code>{_esc(name)}</code> 已创建！\n\n"
            "<b>请先在你的 OCI 控制台准备：</b>\n"
            "1. 开一台低配 AMD Ubuntu 实例（如 E4.Flex 1C1G / 50G 盘）\n"
            "2. 在 <i>My Profile → Tokens and keys → API keys → Add API key</i> 下载 <code>.pem</code> 私钥并复制 <code>[DEFAULT]</code> 配置\n\n"
            "<b>SSH 登录你的 AMD 机后，粘贴执行这一条命令即可：</b>\n"
            f"<pre>{_esc(cmd)}</pre>\n"
            "<i>（该 Token 仅用于上报监控与转发通知到你的私聊，服务端只存哈希值。）</i>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return ConversationHandler.END

    async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        await update.effective_message.reply_text("已取消操作。")
        return ConversationHandler.END

    # --- Status Views ---
    async def _reply_status_menu(target: Any, owner_id: int) -> None:
        nodes = store.list_nodes(owner_id)
        if not nodes:
            await target.reply_text("你还没有创建任何抢机节点，点击 /new_node 新建。")
            return
        kb = [[InlineKeyboardButton("🔄 一键查询全部节点", callback_data="st_all")]]
        for n in nodes:
            nn = n["node_name"]
            kb.append([InlineKeyboardButton(f"🔍 {nn}", callback_data=f"st_node:{nn}")])
        await target.reply_text(
            "📊 <b>节点抢机状态监控</b>\n（纯本地监控缓存 · 零 OCI 调用）",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def _reply_all_statuses(target: Any, owner_id: int) -> None:
        nodes = store.list_nodes(owner_id)
        if not nodes:
            await target.reply_text("你还没有创建任何抢机节点，点击 /new_node 新建。")
            return
        total_attempts = sum(int(n.get("total_attempts", 0) or 0) for n in nodes)
        total_arm = sum(_extract_arch_attempts(n)[0] for n in nodes)
        total_amd = sum(_extract_arch_attempts(n)[1] for n in nodes)
        arch_summary = (
            f"：ARM {total_arm} / AMD {total_amd}"
            if (total_arm > 0 or total_amd > 0)
            else ""
        )
        cards = [
            _format_node_card(n, detailed=False, offline_minutes=offline_minutes)
            for n in nodes
        ]
        header = (
            f"📊 <b>我的抢机节点汇总</b>（共 {len(nodes)} 个 | 累计 {total_attempts} 次{arch_summary}）\n"
            "🔒 <i>零信任纯监控 · Bot 0 次触达 OCI</i>\n"
        )
        kb = [[InlineKeyboardButton("🔄 刷新全部", callback_data="st_all")]]
        row: list[InlineKeyboardButton] = []
        for n in nodes:
            nn = n["node_name"]
            row.append(InlineKeyboardButton(f"🔍 {nn}", callback_data=f"st_node:{nn}"))
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
        await target.reply_text(
            header + "\n" + "\n\n".join(cards),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def _reply_node_status(target: Any, owner_id: int, node_name: str) -> None:
        try:
            node = store.get_node(owner_id, node_name)
        except Exception as exc:
            await target.reply_text(f"❌ {exc}")
            return
        kb = [
            [
                InlineKeyboardButton("🔄 刷新", callback_data=f"st_node:{node_name}"),
                InlineKeyboardButton("📊 全部节点", callback_data="st_all"),
            ],
            [
                InlineKeyboardButton("🔑 重置命令/Token", callback_data=f"rot:{node_name}"),
                InlineKeyboardButton("🗑️ 移除节点", callback_data=f"del_ask:{node_name}"),
            ],
        ]
        await target.reply_text(
            "📊 <b>节点详情</b>\n\n"
            + _format_node_card(node, detailed=True, offline_minutes=offline_minutes),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        args = context.args or []
        if args:
            await _reply_node_status(update.effective_message, owner_id, args[0].strip())
            return
        await _reply_status_menu(update.effective_message, owner_id)

    # --- Node Management ---
    async def show_nodes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        target = update.callback_query.message if update.callback_query else update.effective_message
        if update.callback_query:
            await update.callback_query.answer()
        nodes = store.list_nodes(owner_id)
        if not nodes:
            await target.reply_text("你还没有任何抢机节点，发送 /new_node 新建。")
            return
        lines = ["🖥️ <b>我的抢机节点</b>:"]
        kb = []
        for n in nodes:
            nn = n["node_name"]
            st = n.get("status", "PENDING_SETUP")
            lines.append(f"• <code>{_esc(nn)}</code> — {_esc(st)}")
            kb.append(
                [
                    InlineKeyboardButton(f"📊 {nn}", callback_data=f"st_node:{nn}"),
                    InlineKeyboardButton("🔑 重置Token", callback_data=f"rot:{nn}"),
                    InlineKeyboardButton("🗑️", callback_data=f"del_ask:{nn}"),
                ]
            )
        await target.reply_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await check_auth(update):
            return
        owner_id = update.effective_user.id
        query = update.callback_query
        data = query.data or ""

        if data == "menu:status":
            await query.answer()
            await _reply_status_menu(query.message, owner_id)
            return
        if data == "menu:nodes":
            await show_nodes(update, context)
            return

        await query.answer()

        if data == "st_all":
            await _reply_all_statuses(query.message, owner_id)
            return
        if data.startswith("st_node:"):
            await _reply_node_status(query.message, owner_id, data.split(":", 1)[1])
            return
        if data.startswith("rot:"):
            nn = data.split(":", 1)[1]
            if not public_url:
                await query.message.reply_text("⚠️ 未配置 report_server.public_url。")
                return
            try:
                new_token = secrets.token_hex(24)
                store.rotate_node_token(owner_id, nn, new_token)
            except Exception as exc:
                await query.message.reply_text(f"❌ 重置失败: {exc}")
                return
            cmd = _build_deploy_command(nn, public_url, new_token, quick_setup_url)
            await query.message.reply_text(
                f"🔑 节点 <code>{_esc(nn)}</code> 的旧 Token 已吊销，新部署命令：\n"
                f"<pre>{_esc(cmd)}</pre>",
                parse_mode="HTML",
            )
            return
        if data.startswith("del_ask:"):
            nn = data.split(":", 1)[1]
            kb = [
                [
                    InlineKeyboardButton(
                        f"⚠️ 确认移除 {nn} 并吊销 Token",
                        callback_data=f"del_do:{nn}",
                    )
                ]
            ]
            await query.message.reply_text(
                f"确认从监控中移除节点 <code>{_esc(nn)}</code>？（旧 Token 将立即失效；如需销毁云端 AMD 机，请在 OCI 控制台操作）",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb),
            )
            return
        if data.startswith("del_do:"):
            nn = data.split(":", 1)[1]
            ok = store.delete_node(owner_id, nn)
            if ok:
                await query.message.reply_text(
                    f"🗑️ 已移除节点 <code>{_esc(nn)}</code> 并吊销其上报 Token。",
                    parse_mode="HTML",
                )
            else:
                await query.message.reply_text("未找到该节点。")

    app = (
        Application.builder()
        .token(tg_cfg["bot_token"])
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )

    conv = ConversationHandler(
        entry_points=[
            CommandHandler("new_node", new_node_start),
            CallbackQueryHandler(new_node_start, pattern="^menu:new_node$"),
        ],
        states={
            STATE_NODE_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, new_node_name)],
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
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("nodes", show_nodes))
    app.add_handler(CallbackQueryHandler(handle_callback))

    logger.info("OCI 零信任纯监控 Telegram Bot 已启动...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Oracle Cloud 零信任纯监控与通知中转 Telegram 机器人"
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
