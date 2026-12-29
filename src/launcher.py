"""Core auto-launcher loop with single-instance locking, sequential multi-target queue, and backoff."""

from __future__ import annotations

import json
import logging
import os
import random
import signal
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig, InstanceConfig, resolve_ssh_public_key, validate_config
from .oci_billing import (
    check_trial_credit_eligibility,
    evaluate_trial_expiry_deadline,
    format_account_age,
    get_account_created_at_iso,
)
from .oci_errors import ErrorAction, classify_error
from .presets import FREE_SHAPES
from .telegram_notifier import TelegramNotifier, _esc, format_duration

logger = logging.getLogger(__name__)

# Process exit codes coordinated with deploy/oci-launcher.service
EXIT_SUCCESS = 0
EXIT_TRANSIENT_FAILURE = 1
EXIT_FATAL_STOP = 2


class LockAcquisitionError(RuntimeError):
    """Raised when another launcher process already holds the lock."""


class ProcessLock:
    """Cross-platform non-blocking exclusive file lock."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fh: Any = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.tell() == 0:
                    fh.write(" ")
                    fh.flush()
                    fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise LockAcquisitionError(
                f"已有另一个抢机进程正在运行（锁文件: {self.lock_path}）"
            ) from exc

        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            finally:
                self._fh = None

    def __enter__(self) -> "ProcessLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_completed_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _serialize_target_spec(
    target: InstanceConfig, active: bool = False, attempts: int = 0
) -> dict[str, Any]:
    return {
        "display_name": target.display_name,
        "shape": target.shape,
        "ocpus": float(target.ocpus),
        "memory_in_gbs": float(target.memory_in_gbs),
        "boot_volume_size_in_gbs": int(target.boot_volume_size_in_gbs),
        "active": bool(active),
        "attempts": int(attempts),
    }


def _serialize_completed_instance(
    target: InstanceConfig, info: dict[str, Any], attempts: int = 0
) -> dict[str, Any]:
    return {
        "id": str(info.get("id", "")),
        "display_name": str(info.get("display_name") or target.display_name),
        "shape": str(info.get("shape") or target.shape),
        "ocpus": float(info.get("ocpus", target.ocpus) or target.ocpus),
        "memory_in_gbs": float(
            info.get("memory_in_gbs", target.memory_in_gbs) or target.memory_in_gbs
        ),
        "boot_volume_size_in_gbs": int(
            info.get("boot_volume_size_in_gbs", target.boot_volume_size_in_gbs)
            or target.boot_volume_size_in_gbs
        ),
        "public_ip": str(info.get("public_ip") or ""),
        "lifecycle_state": str(info.get("lifecycle_state") or ""),
        "attempts": int(attempts),
    }


class LauncherService:
    """Anti-risk-control OCI instance auto-launcher service (single or round-robin multi-target)."""

    def __init__(
        self,
        cfg: AppConfig,
        oci_client: Any,
        notifier: TelegramNotifier,
        sleep_fn: Callable[[float], None] | None = None,
        clock_fn: Callable[[], float] | None = None,
        rng_fn: Callable[[float, float], float] | None = None,
        report_tags_every: int | None = None,
        host_oci_client_factory: Callable[[str, str], Any] | None = None,
        utc_now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.cfg = cfg
        self.oci_client = oci_client
        self.notifier = notifier
        self._custom_sleep = sleep_fn
        self._clock = clock_fn or time.monotonic
        self._rng = rng_fn or random.uniform
        self._host_oci_client_factory = host_oci_client_factory
        self._utc_now = utc_now_fn or (lambda: datetime.now(timezone.utc))
        default_every = getattr(cfg.report, "report_every_attempts", 0) if hasattr(cfg, "report") else 0
        self._report_tags_every = (
            max(1, int(report_tags_every))
            if report_tags_every is not None
            else (max(1, int(default_every)) if default_every else 0)
        )
        hb_mins = getattr(cfg.report, "heartbeat_push_minutes", 30.0) if hasattr(cfg, "report") else 30.0
        self._silent_push_interval_seconds = max(0.0, float(hb_mins) * 60.0)
        self._last_silent_push = -1e18
        self._stop_event = threading.Event()
        self.state_dir = Path(cfg.runtime.state_dir)
        self.lock_path = self.state_dir / "launcher.lock"
        self.completed_path = self.state_dir / "completed.json"
        self.stats_path = self.state_dir / "stats.json"

    def request_stop(self) -> None:
        self._stop_event.set()

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def _handler(signum: int, frame: Any) -> None:
            logger.info("收到停止信号 (%s)，正在优雅退出...", signum)
            self.request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass

    def _sleep_interruptibly(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        if self._custom_sleep is not None:
            self._custom_sleep(seconds)
            return
        self._stop_event.wait(timeout=seconds)

    def _maybe_send_heartbeat(
        self,
        start_time: float,
        last_heartbeat: float,
        attempts: int,
        rate_limit_hits: int,
        last_status: str,
        target_name: str = "",
        account_age: str = "",
    ) -> float:
        hours = self.cfg.rate_limit.heartbeat_interval_hours
        if hours <= 0:
            return last_heartbeat
        now = self._clock()
        if now - last_heartbeat >= hours * 3600:
            extra_kw: dict[str, Any] = {"account_age": account_age} if account_age else {}
            self.notifier.notify_heartbeat(
                attempts=attempts,
                elapsed_seconds=now - start_time,
                rate_limit_hits=rate_limit_hits,
                last_status=last_status,
                account_label=self.cfg.account_label,
                target_name=target_name,
                **extra_kw,
            )
            return now
        return last_heartbeat

    def _maybe_send_private_key(self, target: InstanceConfig, info: dict[str, Any]) -> None:
        if target.login_mode not in ("ssh_key", "both"):
            return
        priv_path = (target.ssh_private_key_file or "").strip()
        if not priv_path:
            return
        if not Path(priv_path).expanduser().is_file():
            logger.warning("配置的 ssh_private_key_file 不存在，跳过发送: %s", priv_path)
            return
        filename = f"{target.display_name}_id_ed25519.key"
        caption = (
            f"🔑 实例 <code>{target.display_name}</code> 的 SSH 私钥"
            + (f"（IP: <code>{info.get('public_ip')}</code>）" if info.get("public_ip") else "")
            + "\n请妥善保存到本地并设置权限 <code>chmod 600</code>。"
        )
        ok = self.notifier.send_document(priv_path, filename=filename, caption=caption)
        if not ok:
            logger.warning("发送目标实例 %s 的 SSH 私钥到 Telegram 失败", target.display_name)

    def _notify_success_compat(
        self,
        merged: dict[str, Any],
        attempts: int,
        elapsed_seconds: float,
        target_index: int,
        total_targets: int,
        account_age: str = "",
    ) -> None:
        extra_kw: dict[str, Any] = {"account_age": account_age} if account_age else {}
        # Preserve exact positional/keyword call signature for single-instance legacy tests
        if total_targets == 1 and not self.cfg.account_label and not merged.get("login_password"):
            self.notifier.notify_success(
                merged, attempts=attempts, elapsed_seconds=elapsed_seconds, **extra_kw
            )
            return
        self.notifier.notify_success(
            merged,
            attempts=attempts,
            elapsed_seconds=elapsed_seconds,
            account_label=self.cfg.account_label,
            login_info=(
                {"user": merged.get("login_user", "ubuntu"), "password": merged.get("login_password")}
                if merged.get("login_password")
                else None
            ),
            target_index=target_index,
            total_targets=total_targets,
            **extra_kw,
        )

    def _notify_fatal_compat(self, reason: str, detail: str) -> None:
        if self.cfg.account_label:
            self.notifier.notify_fatal_error(reason, detail, account_label=self.cfg.account_label)
        else:
            self.notifier.notify_fatal_error(reason, detail)

    def _send_plain_notice(self, text: str) -> None:
        send_fn = getattr(self.notifier, "send_message", None)
        if not callable(send_fn):
            return
        try:
            send_fn(text)
        except Exception as exc:
            logger.warning("发送辅助通知失败: %s", exc)

    def _resolve_host_termination_client(self) -> tuple[Any, bool] | None:
        host_cfg_file = (self.cfg.runtime.self_terminate_oci_config_file or "").strip()
        host_profile = (self.cfg.runtime.self_terminate_oci_profile or "DEFAULT").strip()
        if not host_cfg_file:
            return self.oci_client, False
        try:
            if self._host_oci_client_factory is not None:
                return self._host_oci_client_factory(host_cfg_file, host_profile), True
            from .oci_client import OciClientWrapper

            return OciClientWrapper(host_cfg_file, host_profile), True
        except Exception as exc:
            logger.warning("初始化跨账号跳板机凭证失败: %s", exc)
            self._send_plain_notice(
                f"⚠️ 初始化跳板机所属账号凭证失败，已取消自动销毁: <code>{_esc(exc)}</code>\n"
                "请手动登录跳板机所属账号控制台终结本机。"
            )
            return None

    def _maybe_self_terminate(
        self,
        completed_instance_ids: set[str],
        *,
        trigger_reason: str = "completed",
        trigger_summary: str = "",
    ) -> bool:
        if trigger_reason == "trial_expiry":
            if not self.cfg.runtime.self_terminate_on_trial_expiry:
                return False
        else:
            if not self.cfg.runtime.self_terminate_on_complete:
                return False

        get_self_id = getattr(self.oci_client, "get_self_instance_id", None)
        self_id = get_self_id() if callable(get_self_id) else None
        if not isinstance(self_id, str) or not self_id.startswith("ocid1.instance."):
            logger.warning("未检测到 OCI 实例元数据（可能非 OCI 跳板机），跳过自动销毁。")
            self._send_plain_notice(
                "⚠️ 未检测到 OCI 实例元数据（可能非 OCI 跳板机），已跳过自动销毁。"
            )
            return False

        if self_id in completed_instance_ids:
            logger.error(
                "安全保护拦截：当前实例 OCID (%s) 与已抢目标实例重复，拒绝自动销毁。",
                self_id,
            )
            self._send_plain_notice(
                "🛡️ 安全保护拦截：当前实例 OCID 与已抢目标实例重复，已拒绝自动销毁。"
            )
            return False

        resolved = self._resolve_host_termination_client()
        if resolved is None:
            return False
        term_client, is_cross_host = resolved

        try:
            detail = term_client.get_instance_detail(self_id)
        except Exception as exc:
            logger.warning("查询本机实例规格失败，取消自动销毁: %s", exc)
            self._send_plain_notice(
                "⚠️ 查询本机实例规格失败，出于安全已取消自动销毁，请手动检查控制台。"
            )
            return False

        shape = str(detail.get("shape") or "")
        name = str(detail.get("display_name") or self_id)
        if not shape or shape in FREE_SHAPES:
            logger.warning(
                "安全保护拦截：本机 %s (%s) 为免费机型或规格未知，拒绝自动销毁。",
                name,
                shape or "未知规格",
            )
            self._send_plain_notice(
                f"🛡️ 安全保护拦截：本机 <code>{_esc(name)}</code> "
                f"(<code>{_esc(shape or '未知规格')}</code>) 为 Always Free 免费机型或规格未知，"
                "已拒绝自动销毁。"
            )
            return False

        delay = max(0, int(self.cfg.runtime.self_terminate_delay_seconds))
        preserve_bv = bool(self.cfg.runtime.self_terminate_preserve_boot_volume)
        bv_text = "保留启动卷" if preserve_bv else "同时删除启动卷（停止计费）"
        cred_note = "（跨账号跳板机凭证）" if is_cross_host else ""
        if trigger_reason == "trial_expiry":
            title = f"⏰ <b>跳板机试用期即将到期，触发防扣费兜底自毁{cred_note}</b>"
            extra = (
                f"原因: {_esc(trigger_summary)}\n" if trigger_summary else ""
            )
            tail = f"将在 {delay} 秒后提交终结请求，避免试用期结束产生扣费。"
        else:
            title = f"🧹 <b>全部目标已抢机完成，即将自动销毁临时跳板机{cred_note}</b>"
            extra = ""
            tail = f"将在 {delay} 秒后提交终结请求（所有目标 IP/密钥已发送完毕）。"

        self._send_plain_notice(
            f"{title}\n"
            f"{extra}"
            f"实例: <code>{_esc(name)}</code>\n"
            f"规格: <code>{_esc(shape)}</code>\n"
            f"OCID: <code>{_esc(self_id)}</code>\n"
            f"启动卷处理: {bv_text}\n"
            f"{tail}"
        )

        if delay > 0:
            self._sleep_interruptibly(float(delay))
            if self._stop_event.is_set():
                logger.info("自毁倒计时期间收到停止信号，已取消自动销毁。")
                return False

        try:
            term_client.terminate_instance(self_id, preserve_boot_volume=preserve_bv)
        except Exception as exc:
            logger.error("自动销毁临时跳板机失败 (%s): %s", name, exc)
            self._send_plain_notice(
                f"⚠️ 自动销毁临时跳板机失败: <code>{_esc(exc)}</code>\n"
                f"请手动登录 OCI 控制台终结 <code>{_esc(name)}</code>，以免继续消耗赠金。"
            )
            return False

        logger.info(
            "已提交跳板机自毁请求: reason=%s id=%s name=%s preserve_boot_volume=%s",
            trigger_reason,
            self_id,
            name,
            preserve_bv,
        )
        self._send_plain_notice(
            "✅ <b>已提交跳板机自毁请求</b>\n"
            f"实例 <code>{_esc(name)}</code> 将在约 1 分钟内由 OCI 后台彻底释放并停止消耗赠金。"
        )
        return True

    def _load_stats(self) -> dict[str, Any]:
        raw = _load_completed_state(self.stats_path)
        return {
            "total_attempts": int(raw.get("total_attempts", 0) or 0),
            "total_429": int(raw.get("total_429", 0) or 0),
            "started_at_iso": str(raw.get("started_at_iso") or _utc_now_iso()),
            "account_created_at": str(raw.get("account_created_at") or ""),
            "target_attempts": {
                str(k): int(v or 0)
                for k, v in (raw.get("target_attempts") or {}).items()
            },
            "last_status": str(raw.get("last_status") or "启动中"),
        }

    def _push_webhook_status(self, payload: dict[str, Any]) -> bool:
        rep = getattr(self.cfg, "report", None)
        if not rep or not rep.token:
            return False
        report_url = getattr(rep, "resolved_report_url", "") or getattr(rep, "webhook_url", "")
        if not report_url:
            return False
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            report_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {rep.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except Exception as exc:
            logger.warning("推送抢机状态到 Bot 失败（不影响抢机）: %s", exc)
            return False

    def _report_status_tags(
        self,
        stats: dict[str, Any],
        status: str,
        target_name: str,
        target_attempts: int,
        done_count: int,
        total_targets: int,
        last_status: str,
        created_instances: list[dict[str, Any]] | None = None,
        pending_targets: list[dict[str, Any]] | None = None,
    ) -> None:
        updated_at = _utc_now_iso()
        stats["last_status"] = last_status
        stats["updated_at"] = updated_at
        stats["status"] = status
        if created_instances is not None:
            stats["created_instances"] = created_instances
            stats["completed_targets"] = created_instances
        if pending_targets is not None:
            stats["pending_targets"] = pending_targets
        try:
            _atomic_write_json(self.stats_path, stats)
        except Exception as exc:
            logger.warning("写入 stats.json 失败: %s", exc)

        rep = getattr(self.cfg, "report", None)
        report_url = (
            getattr(rep, "resolved_report_url", "") or getattr(rep, "webhook_url", "")
            if rep
            else ""
        )
        if rep and report_url and rep.token:
            completed_list = list(
                stats.get("completed_targets") or stats.get("created_instances") or []
            )
            arm_attempts = 0
            amd_attempts = 0
            tgt_map = stats.get("target_attempts") or {}
            for t in self.cfg.effective_targets():
                cnt = int(tgt_map.get(t.display_name, 0) or 0)
                sh = str(t.shape or "").upper()
                if ".A1." in sh or ".A2." in sh or "ARM" in sh:
                    arm_attempts += cnt
                elif sh:
                    amd_attempts += cnt
            node_name = getattr(rep, "node_name", "") or getattr(rep, "runner_name", "")
            payload = {
                "node_name": node_name,
                "runner_name": node_name,
                "account_label": self.cfg.account_label,
                "status": status,
                "current_target": target_name,
                "total_attempts": stats["total_attempts"],
                "target_attempts": target_attempts,
                "arm_attempts": arm_attempts,
                "amd_attempts": amd_attempts,
                "rate_limit_hits": stats["total_429"],
                "done_progress": f"{done_count}/{total_targets}",
                "last_status": last_status[:200],
                "started_at": stats["started_at_iso"],
                "account_created_at": str(stats.get("account_created_at") or ""),
                "updated_at": updated_at,
                "created_instances": completed_list,
                "completed_targets": completed_list,
                "pending_targets": list(stats.get("pending_targets") or []),
            }
            self._push_webhook_status(payload)
            self._last_silent_push = self._clock()

        # Only touch OCI freeform_tags when explicitly enabled
        if not (rep and rep.enable_oci_tags):
            return

        get_self = getattr(self.oci_client, "get_self_instance_id", None)
        update_tags = getattr(self.oci_client, "update_instance_tags", None)
        if not callable(get_self) or not callable(update_tags):
            return
        try:
            self_id = get_self()
        except Exception:
            return
        if not isinstance(self_id, str) or not self_id.startswith("ocid1.instance."):
            return

        tags = {
            "oci_snipe_status": status,
            "oci_snipe_target": target_name,
            "oci_snipe_attempts": str(stats["total_attempts"]),
            "oci_snipe_target_attempts": str(target_attempts),
            "oci_snipe_429": str(stats["total_429"]),
            "oci_snipe_done": f"{done_count}/{total_targets}",
            "oci_snipe_last_err": last_status[:160],
            "oci_snipe_started_at": stats["started_at_iso"],
            "oci_snipe_updated_at": updated_at,
        }
        try:
            update_tags(self_id, tags)
        except Exception as exc:
            logger.warning("更新抢机状态标签失败: %s", exc)

    def run(self) -> int:
        self._install_signal_handlers()
        lock = ProcessLock(self.lock_path)
        try:
            lock.acquire()
        except LockAcquisitionError as exc:
            logger.error("%s", exc)
            return EXIT_FATAL_STOP

        try:
            return self._run_locked()
        finally:
            lock.release()

    def _run_locked(self) -> int:
        targets = self.cfg.effective_targets()
        is_multi = len(targets) > 1
        completed_state = _load_completed_state(self.completed_path)

        # 1. Completed sentinel check (never re-launch after full completion)
        if completed_state.get("all_completed") is True or (
            not is_multi and completed_state.get("status") in {"created", "already_exists"}
        ):
            logger.info(
                "检测到已完成记录 %s，抢机任务已完成，直接退出（如需重开请先删除该文件）。",
                self.completed_path,
            )
            return EXIT_SUCCESS

        # 2. Local config validation
        errors = validate_config(self.cfg, require_instance_ids=True)
        if errors:
            detail = "\n".join(f"- {e}" for e in errors)
            logger.error("配置校验失败:\n%s", detail)
            self._notify_fatal_compat("配置校验失败", detail)
            return EXIT_FATAL_STOP

        ssh_keys: dict[str, str] = {}
        try:
            for tgt in targets:
                ssh_keys[tgt.display_name] = resolve_ssh_public_key(tgt)
        except Exception as exc:
            logger.error("SSH 公钥读取失败: %s", exc)
            self._notify_fatal_compat("SSH 公钥无效", str(exc))
            return EXIT_FATAL_STOP

        # 3. OCI preflight check
        try:
            ads, warnings = self.oci_client.preflight_check(self.cfg)
        except Exception as exc:
            logger.error("OCI 预检失败: %s", exc)
            self._notify_fatal_compat("OCI 预检失败", str(exc))
            return EXIT_FATAL_STOP

        for warn in warnings:
            logger.warning("预检警告: %s", warn)

        if not ads:
            msg = "未获取到任何可用区 (AD)"
            logger.error(msg)
            self._notify_fatal_compat("可用区为空", msg)
            return EXIT_FATAL_STOP

        # Prepare multi-target state tracking
        completed_targets: dict[str, Any] = dict(completed_state.get("completed_targets") or {})
        pending_targets = [t for t in targets if t.display_name not in completed_targets]

        if is_multi and not pending_targets:
            completed_state["all_completed"] = True
            _atomic_write_json(self.completed_path, completed_state)
            self.notifier.notify_all_completed(
                list(completed_targets.values()), account_label=self.cfg.account_label
            )
            return EXIT_SUCCESS

        # 4. Pre-check existing active instances across pending targets, then run round-robin loop
        rl = self.cfg.rate_limit
        start_time = self._clock()
        last_heartbeat = start_time
        stats = self._load_stats()
        if not stats.get("account_created_at"):
            stats["account_created_at"] = get_account_created_at_iso(self.oci_client)

        def _current_account_age() -> str:
            return format_account_age(
                stats.get("account_created_at"), now_utc=self._utc_now()
            )

        targets_by_name = {t.display_name: t for t in targets}
        target_index_map = {t.display_name: i for i, t in enumerate(targets, start=1)}

        def _completed_specs_snapshot() -> list[dict[str, Any]]:
            snaps: list[dict[str, Any]] = []
            for name, entry in completed_targets.items():
                inst_dict = entry.get("instance") or {}
                tgt_obj = targets_by_name.get(name, targets[0])
                cnt = int(stats["target_attempts"].get(name, 0) or entry.get("attempts", 0) or 0)
                snaps.append(_serialize_completed_instance(tgt_obj, inst_dict, attempts=cnt))
            return snaps

        def _pending_specs_snapshot(active_name: str = "") -> list[dict[str, Any]]:
            return [
                _serialize_target_spec(
                    t,
                    active=(t.display_name == active_name),
                    attempts=int(stats["target_attempts"].get(t.display_name, 0)),
                )
                for t in targets
                if t.display_name not in completed_targets
            ]

        for idx, target in enumerate(targets, start=1):
            if target.display_name in completed_targets:
                logger.info(
                    "目标 [%d/%d] %s 已在 completed.json 中完成，跳过。",
                    idx,
                    len(targets),
                    target.display_name,
                )
                continue

            if self._stop_event.is_set():
                logger.info("收到停止信号，已安全退出。")
                return EXIT_SUCCESS

            if self.cfg.runtime.stop_if_instance_exists:
                try:
                    existing = self.oci_client.find_existing_instance(
                        target.compartment_id,
                        target.display_name,
                    )
                except Exception as exc:
                    logger.error("检查同名实例失败 (%s): %s", target.display_name, exc)
                    self._notify_fatal_compat("检查已有实例失败", str(exc))
                    return EXIT_FATAL_STOP

                if existing is not None:
                    logger.info(
                        "发现同名未销毁实例 %s (%s)，跳过抢机。",
                        existing.get("display_name"),
                        existing.get("id"),
                    )
                    ip_info = self.oci_client.wait_and_get_instance_ips(
                        instance_id=existing["id"],
                        compartment_id=target.compartment_id,
                        timeout_seconds=min(60, rl.wait_for_public_ip_timeout_seconds),
                    )
                    merged = {**existing, **ip_info}
                    if not is_multi:
                        _atomic_write_json(
                            self.completed_path,
                            {
                                "status": "already_exists",
                                "recorded_at": _utc_now_iso(),
                                "instance": merged,
                            },
                        )
                        if self.cfg.account_label:
                            self.notifier.notify_already_exists(
                                merged, account_label=self.cfg.account_label
                            )
                        else:
                            self.notifier.notify_already_exists(merged)
                        return EXIT_SUCCESS

                    completed_targets[target.display_name] = {
                        "status": "already_exists",
                        "recorded_at": _utc_now_iso(),
                        "instance": merged,
                    }
                    _atomic_write_json(
                        self.completed_path,
                        {
                            "all_completed": len(completed_targets) >= len(targets),
                            "completed_targets": completed_targets,
                        },
                    )
                    self.notifier.notify_already_exists(
                        merged, account_label=self.cfg.account_label
                    )

        active_targets = [t for t in targets if t.display_name not in completed_targets]
        if not active_targets:
            if is_multi:
                _atomic_write_json(
                    self.completed_path,
                    {
                        "all_completed": True,
                        "completed_targets": completed_targets,
                    },
                )
                self.notifier.notify_all_completed(
                    list(completed_targets.values()), account_label=self.cfg.account_label
                )
            return EXIT_SUCCESS

        mode_label = "轮询交替" if len(active_targets) > 1 else "单目标"
        logger.info(
            "抢机服务启动: mode=%s targets=%d ads=%s interval=%d~%ds",
            mode_label,
            len(active_targets),
            ads,
            rl.min_interval_seconds,
            rl.max_interval_seconds,
        )
        start_age = _current_account_age()
        start_kw: dict[str, Any] = {"account_age": start_age} if start_age else {}
        if is_multi:
            self.notifier.notify_started(
                self.cfg, ads, targets=active_targets, **start_kw
            )
        else:
            self.notifier.notify_started(self.cfg, ads, **start_kw)

        first_target = active_targets[0]
        last_status = "启动中"
        self._report_status_tags(
            stats,
            status="RUNNING",
            target_name=first_target.display_name,
            target_attempts=int(stats["target_attempts"].get(first_target.display_name, 0)),
            done_count=len(completed_targets),
            total_targets=len(targets),
            last_status=last_status,
            created_instances=_completed_specs_snapshot(),
            pending_targets=_pending_specs_snapshot(active_name=first_target.display_name),
        )

        consecutive_429 = 0
        total_429 = 0
        consecutive_unknown = 0
        cursor = 0
        trial_cache: dict[str, Any] = {
            "last_checked_mono": -1e18,
            "info": None,
            "warn_sent": False,
        }

        def _check_trial_expiry_guard() -> tuple[bool, str]:
            rt = self.cfg.runtime
            if not rt.self_terminate_on_trial_expiry:
                return False, ""
            now_mono = self._clock()
            now_utc = self._utc_now()
            refresh_sec = max(1800.0, float(rt.trial_expiry_check_interval_hours) * 3600.0)
            if (
                trial_cache["info"] is None
                or (now_mono - trial_cache["last_checked_mono"]) >= refresh_sec
            ):
                resolved = self._resolve_host_termination_client()
                if resolved is not None:
                    host_client, _ = resolved
                    try:
                        trial_cache["info"] = check_trial_credit_eligibility(
                            host_client, now_utc=now_utc
                        )
                    except Exception as exc:
                        logger.debug("刷新跳板机试用期状态失败（沿用缓存）: %s", exc)
                trial_cache["last_checked_mono"] = now_mono

            info = trial_cache["info"]
            if not info:
                return False, ""
            verdict = evaluate_trial_expiry_deadline(
                info,
                now_utc=now_utc,
                max_trial_days=float(rt.trial_expiry_max_days),
                buffer_hours=float(rt.trial_expiry_buffer_hours),
                min_credit=float(rt.trial_expiry_min_credit),
            )
            if verdict["should_terminate"]:
                return True, str(verdict["reason"] or "跳板机所属账号试用期即将到期")
            hrs = verdict.get("hours_remaining")
            if hrs is not None and 0 < float(hrs) <= 24.0 and not trial_cache["warn_sent"]:
                trial_cache["warn_sent"] = True
                self._send_plain_notice(
                    "⏳ <b>跳板机试用期防扣费提醒</b>\n"
                    f"跳板机所属账号距离自动销毁兜底仅剩约 <b>{float(hrs):.1f}</b> 小时。\n"
                    "若届时仍未抢完目标，服务将自动销毁本机及启动卷以免扣费。"
                )
            return False, ""

        while active_targets and not self._stop_event.is_set():
            should_expire, expire_reason = _check_trial_expiry_guard()
            if should_expire:
                cur_target = active_targets[cursor % len(active_targets)]
                cur_attempts = int(stats["target_attempts"].get(cur_target.display_name, 0))
                logger.warning("触发跳板机试用期防扣费兜底自毁: %s", expire_reason)
                self._report_status_tags(
                    stats,
                    status="STOPPED",
                    target_name=cur_target.display_name,
                    target_attempts=cur_attempts,
                    done_count=len(completed_targets),
                    total_targets=len(targets),
                    last_status="试用期防扣费自动销毁",
                    created_instances=_completed_specs_snapshot(),
                    pending_targets=_pending_specs_snapshot(active_name=cur_target.display_name),
                )
                completed_ids = {
                    str((e.get("instance") or {}).get("id") or "")
                    for e in completed_targets.values()
                    if (e.get("instance") or {}).get("id")
                }
                self._maybe_self_terminate(
                    completed_ids,
                    trigger_reason="trial_expiry",
                    trigger_summary=expire_reason,
                )
                return EXIT_SUCCESS

            cursor %= len(active_targets)
            target = active_targets[cursor]
            idx = target_index_map[target.display_name]
            target_ads = list(target.availability_domains) if target.availability_domains else ads
            ssh_key = ssh_keys[target.display_name]
            prev_attempts = int(stats["target_attempts"].get(target.display_name, 0))
            ad = target_ads[prev_attempts % len(target_ads)]
            attempts = prev_attempts + 1
            stats["total_attempts"] += 1
            stats["target_attempts"][target.display_name] = attempts
            # Legacy configs (no targets list) pass AppConfig; targets-based configs (including 1-item) pass InstanceConfig
            launch_arg: Any = target if self.cfg.targets else self.cfg

            logger.info(
                "[%d/%d %s | 本目标第 %d 次 | 累计第 %d 次] 尝试创建实例 (%s)...",
                idx,
                len(targets),
                target.display_name,
                attempts,
                stats["total_attempts"],
                ad,
            )

            try:
                created = self.oci_client.launch_instance(launch_arg, ad, ssh_key)
            except Exception as exc:
                classified = classify_error(exc)
                last_status = f"{classified.reason} ({classified.status}/{classified.code})"
                sleep_seconds = 0.0
                next_cursor = (cursor + 1) % len(active_targets)
                next_target_name = active_targets[next_cursor].display_name

                if classified.action == ErrorAction.RETRY_CAPACITY:
                    consecutive_429 = 0
                    consecutive_unknown = 0
                    sleep_seconds = float(
                        self._rng(rl.min_interval_seconds, rl.max_interval_seconds)
                    )
                    if len(active_targets) > 1:
                        logger.info(
                            "[%s | 第 %d 次] 容量不足 (Out of host capacity, %s)，%.1f 秒后轮换至 %s",
                            target.display_name,
                            attempts,
                            ad,
                            sleep_seconds,
                            next_target_name,
                        )
                    else:
                        logger.info(
                            "[%s | 第 %d 次] 容量不足 (Out of host capacity, %s)，%.1f 秒后重试",
                            target.display_name,
                            attempts,
                            ad,
                            sleep_seconds,
                        )

                elif classified.action == ErrorAction.BACKOFF_RATE_LIMIT:
                    consecutive_429 += 1
                    total_429 += 1
                    stats["total_429"] += 1
                    consecutive_unknown = 0
                    raw_backoff = rl.too_many_requests_base_backoff_seconds * (
                        2 ** (consecutive_429 - 1)
                    )
                    capped = min(raw_backoff, rl.too_many_requests_max_backoff_seconds)
                    if consecutive_429 >= rl.max_consecutive_429_before_pause:
                        sleep_seconds = float(rl.too_many_requests_max_backoff_seconds)
                        logger.warning(
                            "[%s | 第 %d 次] 连续触发 %d 次 429 限流（账号级），发送告警并暂停 %s",
                            target.display_name,
                            attempts,
                            consecutive_429,
                            format_duration(sleep_seconds),
                        )
                        if self.cfg.account_label:
                            self.notifier.notify_rate_limited(
                                consecutive_429, sleep_seconds, account_label=self.cfg.account_label
                            )
                        else:
                            self.notifier.notify_rate_limited(consecutive_429, sleep_seconds)
                    else:
                        jitter = float(self._rng(0, min(60.0, capped * 0.1)))
                        sleep_seconds = min(
                            float(capped) + jitter,
                            float(rl.too_many_requests_max_backoff_seconds),
                        )
                        logger.warning(
                            "[%s | 第 %d 次] 触发 429 限流（账号级连续 %d 次），指数退避 %.1f 秒",
                            target.display_name,
                            attempts,
                            consecutive_429,
                            sleep_seconds,
                        )

                elif classified.action == ErrorAction.RETRY_TRANSIENT:
                    if classified.reason == "unknown_server_error":
                        consecutive_unknown += 1
                        logger.warning(
                            "[%s | 第 %d 次] 未知错误 (%d/%d): status=%s code=%s msg=%s",
                            target.display_name,
                            attempts,
                            consecutive_unknown,
                            rl.max_consecutive_unknown_errors,
                            classified.status,
                            classified.code,
                            classified.message,
                        )
                        if consecutive_unknown >= rl.max_consecutive_unknown_errors:
                            detail = (
                                f"连续出现 {consecutive_unknown} 次未知错误（当前目标 {target.display_name}）。\n"
                                f"最后错误: status={classified.status} code={classified.code} "
                                f"msg={classified.message}"
                            )
                            logger.error("达到连续未知错误阈值，停止服务: %s", detail)
                            self._report_status_tags(
                                stats,
                                status="FATAL_STOP",
                                target_name=target.display_name,
                                target_attempts=attempts,
                                done_count=len(completed_targets),
                                total_targets=len(targets),
                                last_status="连续未知错误过多",
                                created_instances=_completed_specs_snapshot(),
                                pending_targets=_pending_specs_snapshot(active_name=target.display_name),
                            )
                            self._notify_fatal_compat("连续未知错误过多", detail)
                            return EXIT_FATAL_STOP
                    else:
                        logger.warning(
                            "[%s | 第 %d 次] 临时网络/网关错误: status=%s code=%s msg=%s",
                            target.display_name,
                            attempts,
                            classified.status,
                            classified.code,
                            classified.message,
                        )
                    sleep_seconds = float(rl.transient_error_backoff_seconds)

                else:  # ErrorAction.STOP_FATAL
                    detail = (
                        f"目标={target.display_name}, status={classified.status}, "
                        f"code={classified.code}, message={classified.message}"
                    )
                    logger.error("[%s | 第 %d 次] 致命错误，立即停止: %s", target.display_name, attempts, detail)
                    self._report_status_tags(
                        stats,
                        status="FATAL_STOP",
                        target_name=target.display_name,
                        target_attempts=attempts,
                        done_count=len(completed_targets),
                        total_targets=len(targets),
                        last_status=f"{classified.code}: {classified.message}",
                        created_instances=_completed_specs_snapshot(),
                        pending_targets=_pending_specs_snapshot(active_name=target.display_name),
                    )
                    self._notify_fatal_compat(classified.code or "致命错误", detail)
                    return EXIT_FATAL_STOP

                now_ts = self._clock()
                by_attempts = (
                    self._report_tags_every > 0
                    and stats["total_attempts"] % self._report_tags_every == 0
                )
                by_interval = (
                    self._silent_push_interval_seconds > 0
                    and (now_ts - self._last_silent_push) >= self._silent_push_interval_seconds
                )
                if (
                    classified.action == ErrorAction.BACKOFF_RATE_LIMIT
                    or stats["total_attempts"] == 1
                    or by_attempts
                    or by_interval
                ):
                    tag_status = (
                        "RATE_LIMITED"
                        if classified.action == ErrorAction.BACKOFF_RATE_LIMIT
                        else "RUNNING"
                    )
                    self._report_status_tags(
                        stats,
                        status=tag_status,
                        target_name=target.display_name,
                        target_attempts=attempts,
                        done_count=len(completed_targets),
                        total_targets=len(targets),
                        last_status=last_status,
                        created_instances=_completed_specs_snapshot(),
                        pending_targets=_pending_specs_snapshot(active_name=target.display_name),
                    )

                last_heartbeat = self._maybe_send_heartbeat(
                    start_time=start_time,
                    last_heartbeat=last_heartbeat,
                    attempts=stats["total_attempts"],
                    rate_limit_hits=total_429,
                    last_status=last_status,
                    target_name=target.display_name,
                    account_age=_current_account_age(),
                )
                cursor = next_cursor
                self._sleep_interruptibly(sleep_seconds)
                continue

            # Launch succeeded! Reset account-level error counters & immediately persist sentinel
            consecutive_429 = 0
            consecutive_unknown = 0
            elapsed = self._clock() - start_time
            logger.info(
                "[%s | 第 %d 次] 实例创建请求成功! id=%s ad=%s，立即写入状态防止重复创建",
                target.display_name,
                attempts,
                created.get("id"),
                created.get("availability_domain"),
            )
            # Strip password before writing to disk if we only want it in TG
            safe_created = {k: v for k, v in created.items() if k != "login_password"}
            if not is_multi:
                _atomic_write_json(
                    self.completed_path,
                    {
                        "status": "created",
                        "recorded_at": _utc_now_iso(),
                        "attempts": attempts,
                        "elapsed_seconds": round(elapsed, 2),
                        "instance": safe_created,
                    },
                )
            else:
                completed_targets[target.display_name] = {
                    "status": "created",
                    "recorded_at": _utc_now_iso(),
                    "attempts": attempts,
                    "elapsed_seconds": round(elapsed, 2),
                    "instance": safe_created,
                }
                _atomic_write_json(
                    self.completed_path,
                    {
                        "all_completed": False,
                        "completed_targets": completed_targets,
                    },
                )

            ip_info = self.oci_client.wait_and_get_instance_ips(
                instance_id=created["id"],
                compartment_id=target.compartment_id,
                timeout_seconds=rl.wait_for_public_ip_timeout_seconds,
            )
            merged_for_notify = {**created, **ip_info}
            merged_for_disk = {**safe_created, **ip_info}
            total_elapsed = self._clock() - start_time

            if not is_multi:
                _atomic_write_json(
                    self.completed_path,
                    {
                        "status": "created",
                        "recorded_at": _utc_now_iso(),
                        "attempts": attempts,
                        "elapsed_seconds": round(total_elapsed, 2),
                        "instance": merged_for_disk,
                    },
                )
                self._notify_success_compat(
                    merged_for_notify,
                    attempts=attempts,
                    elapsed_seconds=total_elapsed,
                    target_index=1,
                    total_targets=1,
                    account_age=_current_account_age(),
                )
                summary_list = [
                    _serialize_completed_instance(target, merged_for_disk, attempts=attempts)
                ]
                self._report_status_tags(
                    stats,
                    status="COMPLETED",
                    target_name=target.display_name,
                    target_attempts=attempts,
                    done_count=1,
                    total_targets=1,
                    last_status="created",
                    created_instances=summary_list,
                    pending_targets=[],
                )
                self._maybe_send_private_key(target, merged_for_notify)
                logger.info(
                    "抢机完成并已发送 Telegram 通知: id=%s public_ip=%s，服务退出。",
                    merged_for_disk.get("id"),
                    merged_for_disk.get("public_ip"),
                )
                created_id = str(merged_for_disk.get("id") or "")
                self._maybe_self_terminate({created_id} if created_id else set())
                return EXIT_SUCCESS

            completed_targets[target.display_name] = {
                "status": "created",
                "recorded_at": _utc_now_iso(),
                "attempts": attempts,
                "elapsed_seconds": round(total_elapsed, 2),
                "instance": merged_for_disk,
            }
            active_targets.pop(cursor)
            all_done = len(active_targets) == 0
            if not all_done:
                cursor %= len(active_targets)
            _atomic_write_json(
                self.completed_path,
                {
                    "all_completed": all_done,
                    "completed_targets": completed_targets,
                },
            )
            self._notify_success_compat(
                merged_for_notify,
                attempts=attempts,
                elapsed_seconds=total_elapsed,
                target_index=idx,
                total_targets=len(targets),
                account_age=_current_account_age(),
            )
            summary_list = _completed_specs_snapshot()
            next_name = (
                active_targets[cursor].display_name if active_targets else target.display_name
            )
            next_pending = _pending_specs_snapshot(active_name=next_name if active_targets else "")
            self._report_status_tags(
                stats,
                status="COMPLETED" if all_done else "RUNNING",
                target_name=next_name,
                target_attempts=(
                    int(stats["target_attempts"].get(next_name, 0)) if active_targets else attempts
                ),
                done_count=len(completed_targets),
                total_targets=len(targets),
                last_status="created",
                created_instances=summary_list,
                pending_targets=next_pending,
            )
            self._maybe_send_private_key(target, merged_for_notify)
            if not all_done:
                logger.info(
                    "目标 %s 已完成并移出队列，等待短间隔后继续抢 %s...",
                    target.display_name,
                    next_name,
                )
                self._sleep_interruptibly(min(30.0, float(rl.min_interval_seconds)))

        if self._stop_event.is_set() and active_targets:
            cur_target = active_targets[cursor % len(active_targets)]
            cur_attempts = int(stats["target_attempts"].get(cur_target.display_name, 0))
            self._report_status_tags(
                stats,
                status="STOPPED",
                target_name=cur_target.display_name,
                target_attempts=cur_attempts,
                done_count=len(completed_targets),
                total_targets=len(targets),
                last_status="收到停止信号",
                created_instances=_completed_specs_snapshot(),
                pending_targets=_pending_specs_snapshot(active_name=cur_target.display_name),
            )
            logger.info("抢机服务收到停止信号，已安全退出（当前目标 %s）。", cur_target.display_name)
            return EXIT_SUCCESS

        if is_multi and not active_targets:
            done_age = _current_account_age()
            done_kw: dict[str, Any] = {"account_age": done_age} if done_age else {}
            self.notifier.notify_all_completed(
                list(completed_targets.values()),
                account_label=self.cfg.account_label,
                **done_kw,
            )
            logger.info("全部 %d 台目标实例已抢机完成，服务退出。", len(targets))
            completed_ids = {
                str((e.get("instance") or {}).get("id") or "")
                for e in completed_targets.values()
                if (e.get("instance") or {}).get("id")
            }
            self._maybe_self_terminate(completed_ids)
        return EXIT_SUCCESS
