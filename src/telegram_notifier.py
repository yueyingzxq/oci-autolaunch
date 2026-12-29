"""Telegram Bot notification helper using Python standard library."""

from __future__ import annotations

import html
import json
import logging
import mimetypes
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:
    from .config import AppConfig, InstanceConfig

logger = logging.getLogger(__name__)


def format_duration(seconds: float) -> str:
    """Format elapsed seconds into a concise human-readable Chinese string."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes:
        parts.append(f"{minutes}分钟")
    if secs or not parts:
        parts.append(f"{secs}秒")
    return " ".join(parts)


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else "N/A"))


def _format_target_spec(inst: Any) -> str:
    shape = getattr(inst, "shape", "")
    disk = getattr(inst, "boot_volume_size_in_gbs", 50)
    if str(shape).endswith(".Flex"):
        ocpus = getattr(inst, "ocpus", 0)
        mem = getattr(inst, "memory_in_gbs", 0)
        return f"{shape} ({ocpus:g}C/{mem:g}G/{disk}G盘)"
    return f"{shape} ({disk}G盘)"


class TelegramNotifier:
    def __init__(
        self,
        enabled: bool,
        bot_token: str,
        chat_id: str,
        api_base: str = "https://api.telegram.org",
        timeout: int = 15,
    ) -> None:
        self.enabled = enabled
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout

    def _post_with_retry(
        self, url: str, data: bytes, headers: dict[str, str], label: str
    ) -> bool:
        delays = (0, 2, 4)
        for attempt, delay in enumerate(delays, start=1):
            if delay > 0:
                time.sleep(delay)
            req = urllib.request.Request(
                url,
                data=data,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if body.get("ok"):
                        return True
                    logger.error(
                        "Telegram %s API 返回异常 (尝试 %d/%d): %s",
                        label,
                        attempt,
                        len(delays),
                        body,
                    )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                logger.error(
                    "Telegram %s HTTP 错误 %s (尝试 %d/%d): %s",
                    label,
                    exc.code,
                    attempt,
                    len(delays),
                    err_body,
                )
            except Exception as exc:
                logger.error(
                    "Telegram %s 发送失败 (尝试 %d/%d): %s",
                    label,
                    attempt,
                    len(delays),
                    exc,
                )
        return False

    def send_message(self, text: str) -> bool:
        """Send an HTML-formatted message to Telegram with short retry backoff."""
        if not self.enabled:
            return False
        if not self.bot_token or not self.chat_id:
            logger.warning("Telegram 未配置 bot_token 或 chat_id，跳过通知")
            return False

        url = f"{self.api_base}/bot{self.bot_token}/sendMessage"
        payload = json.dumps(
            {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        return self._post_with_retry(
            url, payload, {"Content-Type": "application/json"}, "sendMessage"
        )

    def send_document(
        self,
        file_path: str,
        filename: str | None = None,
        caption: str = "",
    ) -> bool:
        """Upload a local file (e.g., SSH private key) via Telegram sendDocument."""
        if not self.enabled:
            return False
        if not self.bot_token or not self.chat_id:
            logger.warning("Telegram 未配置 bot_token 或 chat_id，跳过文件发送")
            return False

        path = Path(file_path).expanduser()
        if not path.is_file():
            logger.error("待发送的 Telegram 文件不存在: %s", path)
            return False

        upload_name = filename or path.name
        mime_type = mimetypes.guess_type(upload_name)[0] or "application/octet-stream"
        file_bytes = path.read_bytes()

        boundary = f"----OCIBoundary{uuid.uuid4().hex}"
        chunks: list[bytes] = []

        def _add_field(name: str, value: str) -> None:
            chunks.append(f"--{boundary}\r\n".encode("utf-8"))
            chunks.append(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            )
            chunks.append(f"{value}\r\n".encode("utf-8"))

        _add_field("chat_id", self.chat_id)
        if caption:
            _add_field("caption", caption)
            _add_field("parse_mode", "HTML")

        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            (
                f'Content-Disposition: form-data; name="document"; '
                f'filename="{upload_name}"\r\n'
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(file_bytes)
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)

        url = f"{self.api_base}/bot{self.bot_token}/sendDocument"
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        return self._post_with_retry(url, body, headers, "sendDocument")

    def notify_started(
        self,
        cfg: AppConfig,
        ads: list[str],
        targets: Sequence[InstanceConfig] | None = None,
        account_age: str = "",
    ) -> bool:
        rl = cfg.rate_limit
        queue = list(targets) if targets is not None else cfg.effective_targets()
        account_line = (
            f"账号: <code>{_esc(cfg.account_label)}</code>\n"
            if cfg.account_label
            else ""
        )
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
            "🚀 <b>OCI 自动抢机已启动</b>\n"
            f"{account_line}"
            f"{age_line}"
            f"{body_lines}"
            f"可用区: <code>{ad_text}</code>\n"
            f"请求间隔: {rl.min_interval_seconds}~{rl.max_interval_seconds} 秒（随机抖动）\n"
            f"心跳间隔: {rl.heartbeat_interval_hours:g} 小时"
        )
        return self.send_message(msg)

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

        progress_tag = ""
        if target_index is not None and total_targets is not None and total_targets > 1:
            progress_tag = f" ({target_index}/{total_targets})"
        title = (
            f"✅ <b>OCI 实例抢机成功{progress_tag}！</b>"
            if progress_tag and target_index != total_targets
            else f"✅ <b>OCI 实例抢机成功{progress_tag}，服务已停止！</b>"
        )
        account_line = (
            f"账号: <code>{_esc(account_label)}</code>\n" if account_label else ""
        )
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
            f"{account_line}"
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
        return self.send_message(msg)

    def notify_all_completed(
        self,
        completed_list: list[dict[str, Any]],
        account_label: str = "",
        account_age: str = "",
    ) -> bool:
        account_line = (
            f"账号: <code>{_esc(account_label)}</code>\n" if account_label else ""
        )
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
            f"{account_line}"
            f"{age_line}"
            f"{summary}\n\n"
            "请先验证新实例均可正常 SSH 登录，再在控制台或 Bot 中"
            "<b>终结临时 AMD 跳板机并勾选删除其启动卷</b>。"
        )
        return self.send_message(msg)

    def notify_already_exists(
        self, info: dict[str, Any], account_label: str = ""
    ) -> bool:
        public_ip = info.get("public_ip") or "N/A"
        private_ip = info.get("private_ip") or "N/A"
        account_line = (
            f"账号: <code>{_esc(account_label)}</code>\n" if account_label else ""
        )
        msg = (
            "ℹ️ <b>检测到目标实例已存在，跳过该目标</b>\n"
            f"{account_line}"
            f"实例名称: <code>{_esc(info.get('display_name'))}</code>\n"
            f"OCID: <code>{_esc(info.get('id'))}</code>\n"
            f"状态: <code>{_esc(info.get('lifecycle_state'))}</code>\n"
            f"可用区: <code>{_esc(info.get('availability_domain'))}</code>\n"
            f"公网 IP: <code>{_esc(public_ip)}</code>\n"
            f"内网 IP: <code>{_esc(private_ip)}</code>"
        )
        return self.send_message(msg)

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
        extra = ""
        if account_label:
            extra += f"账号: <code>{_esc(account_label)}</code>\n"
        if account_age:
            extra += f"账号年龄: <code>{_esc(account_age)}</code>\n"
        if target_name:
            extra += f"当前目标: <code>{_esc(target_name)}</code>\n"
        msg = (
            "💓 <b>OCI 抢机服务运行心跳</b>\n"
            f"{extra}"
            f"已尝试次数: {attempts}\n"
            f"已运行时长: {format_duration(elapsed_seconds)}\n"
            f"累计 429 限流次数: {rate_limit_hits}\n"
            f"最近状态: <code>{_esc(last_status)}</code>"
        )
        return self.send_message(msg)

    def notify_rate_limited(
        self, consecutive_429: int, backoff_seconds: float, account_label: str = ""
    ) -> bool:
        account_line = (
            f"账号: <code>{_esc(account_label)}</code>\n" if account_label else ""
        )
        msg = (
            "⚠️ <b>OCI 接口触发限流 (429 TooManyRequests)</b>\n"
            f"{account_line}"
            f"连续限流次数: {consecutive_429}\n"
            f"已进入保护性退避，暂停时长: {format_duration(backoff_seconds)}\n"
            "如频繁触发，请调大 config.yaml 中的 min/max_interval_seconds。"
        )
        return self.send_message(msg)

    def notify_fatal_error(
        self, reason: str, detail: str, account_label: str = ""
    ) -> bool:
        account_line = (
            f"账号: <code>{_esc(account_label)}</code>\n" if account_label else ""
        )
        truncated = detail if len(detail) <= 1200 else detail[:1200] + "..."
        msg = (
            "🛑 <b>OCI 抢机服务因错误已停止</b>\n"
            f"{account_line}"
            f"原因: <code>{_esc(reason)}</code>\n"
            f"详情: <pre>{_esc(truncated)}</pre>\n"
            "请排查配置、权限、配额或镜像后重新启动服务。"
        )
        return self.send_message(msg)
