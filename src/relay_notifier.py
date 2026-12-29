"""Relay notifier that forwards jump-host Telegram alerts through the pure-monitor Bot."""

from __future__ import annotations

import base64
import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from .telegram_notifier import _esc, _format_target_spec, format_duration

if TYPE_CHECKING:
    from .config import AppConfig, InstanceConfig

logger = logging.getLogger(__name__)


class BotRelayNotifier:
    """Sends pre-formatted HTML notifications & documents via Bot POST /api/notify.

    Jump hosts NEVER need the Telegram Bot Token; the Bot relays notifications
    strictly to the node owner's private chat in memory without writing secrets to disk.
    """

    def __init__(
        self,
        bot_url: str,
        token: str,
        node_name: str = "",
        timeout: int = 15,
    ) -> None:
        self.bot_url = bot_url.strip().rstrip("/")
        self.token = token.strip()
        self.node_name = node_name.strip()
        self.timeout = timeout
        self.enabled = bool(self.bot_url and self.token)

    def _post_event(self, payload: dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        url = f"{self.bot_url}/api/notify"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        delays = (0, 2, 4)
        for attempt, delay in enumerate(delays, start=1):
            if delay > 0:
                time.sleep(delay)
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if 200 <= getattr(resp, "status", 200) < 300:
                        return True
                    logger.error(
                        "Bot 中转通知返回异常 (尝试 %d/%d): status=%s",
                        attempt,
                        len(delays),
                        getattr(resp, "status", "?"),
                    )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                logger.error(
                    "Bot 中转通知 HTTP 错误 %s (尝试 %d/%d): %s",
                    exc.code,
                    attempt,
                    len(delays),
                    err_body[:300],
                )
                if exc.code in (401, 403):
                    return False
            except Exception as exc:
                logger.error(
                    "Bot 中转通知发送失败 (尝试 %d/%d): %s",
                    attempt,
                    len(delays),
                    exc,
                )
        return False

    def send_message(self, text: str, event: str = "text") -> bool:
        return self._post_event(
            {
                "event": event,
                "node_name": self.node_name,
                "text": text,
            }
        )

    def send_document(
        self,
        file_path: str,
        filename: str | None = None,
        caption: str = "",
    ) -> bool:
        path = Path(file_path).expanduser()
        if not path.is_file():
            logger.error("待中转发送的文件不存在: %s", path)
            return False
        upload_name = filename or path.name
        content_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return self._post_event(
            {
                "event": "document",
                "node_name": self.node_name,
                "document": {
                    "filename": upload_name,
                    "content_b64": content_b64,
                    "caption": caption,
                },
            }
        )

    def notify_started(
        self,
        cfg: AppConfig,
        ads: list[str],
        targets: Sequence[InstanceConfig] | None = None,
        account_age: str = "",
    ) -> bool:
        rl = cfg.rate_limit
        queue = list(targets) if targets is not None else cfg.effective_targets()
        label = cfg.account_label or self.node_name
        node_line = f"节点: <code>{_esc(label)}</code>\n" if label else ""
        age_line = f"账号年龄: <code>{_esc(account_age)}</code>\n" if account_age else ""
        ad_text = ", ".join(_esc(ad) for ad in ads)

        if len(queue) == 1:
            inst = queue[0]
            body_lines = (
                f"实例名称: <code>{_esc(inst.display_name)}</code>\n"
                f"规格: <code>{_esc(_format_target_spec(inst))}</code>\n"
            )
        else:
            items = "\n".join(
                f"  {i}. <code>{_esc(t.display_name)}</code> — <code>{_esc(_format_target_spec(t))}</code>"
                for i, t in enumerate(queue, start=1)
            )
            body_lines = f"轮询队列 ({len(queue)} 台):\n{items}\n"

        msg = (
            "🚀 <b>OCI 自动抢机节点已上线</b>\n"
            f"{node_line}"
            f"{age_line}"
            f"{body_lines}"
            f"可用区: <code>{ad_text}</code>\n"
            f"请求间隔: {rl.min_interval_seconds}~{rl.max_interval_seconds} 秒（随机抖动）\n"
            f"每日汇报间隔: {rl.heartbeat_interval_hours:g} 小时"
        )
        return self.send_message(msg, event="started")

    def notify_success(
        self,
        info: dict[str, Any],
        attempts: int,
        elapsed_seconds: float,
        account_label: str = "",
        login_info: dict[str, Any] | None = None,
        target_index: int | None = None,
        total_targets: int | None = None,
        account_age: str = "",
    ) -> bool:
        public_ip = info.get("public_ip") or "待分配/请到控制台查看"
        private_ip = info.get("private_ip") or "N/A"
        login_user = (login_info or {}).get("user") or info.get("login_user") or "ubuntu"
        login_password = (login_info or {}).get("password") or info.get("login_password")
        label = account_label or self.node_name

        progress_tag = ""
        if target_index is not None and total_targets is not None and total_targets > 1:
            progress_tag = f" ({target_index}/{total_targets})"
        title = (
            f"✅ <b>OCI 实例抢机成功{progress_tag}！</b>"
            if progress_tag and target_index != total_targets
            else f"✅ <b>OCI 实例抢机成功{progress_tag}，服务已停止！</b>"
        )
        node_line = f"节点: <code>{_esc(label)}</code>\n" if label else ""
        age_line = f"账号年龄: <code>{_esc(account_age)}</code>\n" if account_age else ""
        ssh_line = (
            f"\nSSH 连接: <code>ssh {_esc(login_user)}@{_esc(public_ip)}</code>"
            if info.get("public_ip")
            else ""
        )
        pw_line = ""
        if login_password:
            pw_line = (
                f"\n登录用户: <code>{_esc(login_user)}</code>"
                f"\n初始强密码: <tg-spoiler><code>{_esc(login_password)}</code></tg-spoiler>"
                "（登录后请尽快修改）"
            )

        msg = (
            f"{title}\n"
            f"{node_line}"
            f"{age_line}"
            f"实例名称: <code>{_esc(info.get('display_name'))}</code>\n"
            f"OCID: <code>{_esc(info.get('id'))}</code>\n"
            f"规格: <code>{_esc(info.get('shape'))}</code>\n"
            f"可用区: <code>{_esc(info.get('availability_domain'))}</code>\n"
            f"状态: <code>{_esc(info.get('lifecycle_state'))}</code>\n"
            f"公网 IP: <code>{_esc(public_ip)}</code>\n"
            f"内网 IP: <code>{_esc(private_ip)}</code>"
            f"{ssh_line}"
            f"{pw_line}\n"
            f"总尝试次数: {attempts}\n"
            f"总耗时: {format_duration(elapsed_seconds)}"
        )
        return self.send_message(msg, event="target_success")

    def notify_all_completed(
        self,
        completed_list: list[dict[str, Any]],
        account_label: str = "",
        account_age: str = "",
    ) -> bool:
        label = account_label or self.node_name
        node_line = f"节点: <code>{_esc(label)}</code>\n" if label else ""
        age_line = f"账号年龄: <code>{_esc(account_age)}</code>\n" if account_age else ""
        lines: list[str] = []
        for i, item in enumerate(completed_list, start=1):
            inst = item.get("instance", item)
            lines.append(
                f"{i}. <code>{_esc(inst.get('display_name'))}</code> | "
                f"<code>{_esc(inst.get('shape'))}</code> | "
                f"IP: <code>{_esc(inst.get('public_ip') or 'N/A')}</code>"
            )
        summary = "\n".join(lines) if lines else "无"
        msg = (
            "🎉 <b>全部目标实例已抢机完成，服务已停止！</b>\n"
            f"{node_line}"
            f"{age_line}"
            f"{summary}\n\n"
            "请先验证新实例均可正常 SSH 登录，再前往 OCI 控制台终结临时 AMD 跳板机"
            "（勾选删除其启动卷），并在 Bot /nodes 中移除该节点以吊销 Token。"
        )
        return self.send_message(msg, event="all_completed")

    def notify_already_exists(
        self, info: dict[str, Any], account_label: str = ""
    ) -> bool:
        label = account_label or self.node_name
        node_line = f"节点: <code>{_esc(label)}</code>\n" if label else ""
        msg = (
            "ℹ️ <b>检测到目标实例已存在，跳过该目标</b>\n"
            f"{node_line}"
            f"实例名称: <code>{_esc(info.get('display_name'))}</code>\n"
            f"OCID: <code>{_esc(info.get('id'))}</code>\n"
            f"状态: <code>{_esc(info.get('lifecycle_state'))}</code>\n"
            f"公网 IP: <code>{_esc(info.get('public_ip') or 'N/A')}</code>"
        )
        return self.send_message(msg, event="already_exists")

    def notify_heartbeat(
        self,
        attempts: int,
        elapsed_seconds: float,
        rate_limit_hits: int,
        last_status: str,
        account_label: str = "",
        target_name: str = "",
        account_age: str = "",
    ) -> bool:
        label = account_label or self.node_name
        extra = ""
        if label:
            extra += f"节点: <code>{_esc(label)}</code>\n"
        if account_age:
            extra += f"账号年龄: <code>{_esc(account_age)}</code>\n"
        if target_name:
            extra += f"当前目标: <code>{_esc(target_name)}</code>\n"
        msg = (
            "💓 <b>OCI 抢机每日运行汇报</b>\n"
            f"{extra}"
            f"已尝试次数: {attempts}\n"
            f"已运行时长: {format_duration(elapsed_seconds)}\n"
            f"累计 429 限流次数: {rate_limit_hits}\n"
            f"最近状态: <code>{_esc(last_status)}</code>"
        )
        return self.send_message(msg, event="heartbeat_daily")

    def notify_rate_limited(
        self, consecutive_429: int, backoff_seconds: float, account_label: str = ""
    ) -> bool:
        label = account_label or self.node_name
        node_line = f"节点: <code>{_esc(label)}</code>\n" if label else ""
        msg = (
            "⚠️ <b>OCI 接口触发限流 (429 TooManyRequests)</b>\n"
            f"{node_line}"
            f"连续限流次数: {consecutive_429}\n"
            f"已进入保护性退避，暂停时长: {format_duration(backoff_seconds)}\n"
            "如频繁触发，请调大 config.yaml 中的 min/max_interval_seconds。"
        )
        return self.send_message(msg, event="rate_limited")

    def notify_fatal_error(
        self, reason: str, detail: str, account_label: str = ""
    ) -> bool:
        label = account_label or self.node_name
        node_line = f"节点: <code>{_esc(label)}</code>\n" if label else ""
        truncated = detail if len(detail) <= 1200 else detail[:1200] + "..."
        msg = (
            "🛑 <b>OCI 抢机服务因错误已停止</b>\n"
            f"{node_line}"
            f"原因: <code>{_esc(reason)}</code>\n"
            f"详情: <pre>{_esc(truncated)}</pre>\n"
            "请排查配置、权限、配额或镜像后重新启动服务。"
        )
        return self.send_message(msg, event="fatal_error")
