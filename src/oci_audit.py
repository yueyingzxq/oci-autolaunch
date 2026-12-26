"""OCI Audit API fallback for historical LaunchInstance attempt counts on legacy jump hosts."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

MAX_AUDIT_LOOKBACK_DAYS = 7
DEFAULT_MAX_PAGES = 15
CHUNK_HOURS = 24
DEFAULT_TIMEOUT_SECONDS = 15.0


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_launch_attempt_event(ev: Any) -> bool:
    """Return True strictly for LaunchInstance.begin audit events.

    In OCI Audit, every LaunchInstance API call emits `.begin` with the HTTP status
    (500/429/200). Synchronously failed calls (e.g. Out of host capacity) never emit
    `.end`, so counting `.begin` records every attempt strictly once without double-counting.
    """
    event_type = str(getattr(ev, "event_type", "") or "").lower()
    if event_type.endswith(".launchinstance.begin"):
        return True
    if event_type.endswith(".begin") or event_type.endswith(".end"):
        return False

    data = getattr(ev, "data", None)
    if not data:
        return False
    return str(getattr(data, "event_name", "") or "") == "LaunchInstance"


def _extract_resource_name(data: Any) -> str:
    name = getattr(data, "resource_name", None)
    if name:
        return str(name)
    req = getattr(data, "request", None)
    if req is not None:
        params = getattr(req, "parameters", None)
        if isinstance(params, dict):
            for k in ("displayName", "display_name"):
                if params.get(k):
                    return str(params[k])
    return ""


def query_audit_launch_stats(
    oci_client: Any,
    compartment_id: str,
    start_time: datetime,
    now_utc: datetime | None = None,
    exclude_display_names: set[str] | None = None,
    default_target: str = "",
    max_pages: int = DEFAULT_MAX_PAGES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Query OCI Audit events to recover historical LaunchInstance attempts and 429 counts."""
    now = (_to_utc(now_utc) or datetime.now(timezone.utc)).replace(microsecond=0)
    start = (_to_utc(start_time) or (now - timedelta(days=1))).replace(microsecond=0)
    uptime_seconds = max(0.0, (now - start).total_seconds())

    clamp_floor = (now - timedelta(days=MAX_AUDIT_LOOKBACK_DAYS)).replace(microsecond=0)
    if start < clamp_floor:
        effective_start = clamp_floor
        window_note = f"近{MAX_AUDIT_LOOKBACK_DAYS}天审计"
    else:
        effective_start = start
        window_note = "自开机起审计"

    excluded = set(exclude_display_names or set())
    total_attempts = 0
    rate_limit_hits = 0
    capacity_errors = 0
    success_count = 0
    last_event_time: datetime | None = None
    last_status_code = ""
    last_msg = ""
    last_target = ""

    try:
        config, oci_mod = oci_client.get_raw_config_and_oci()
        audit_client = oci_mod.audit.AuditClient(config)
        base_client = getattr(audit_client, "base_client", None)
        if base_client is not None:
            try:
                base_client.timeout = (5, 10)
            except Exception:
                pass

        retry_mod = getattr(oci_mod, "retry", None)
        none_retry_cls = getattr(retry_mod, "NoneRetryStrategy", None) if retry_mod else None
        retry_strategy = none_retry_cls() if callable(none_retry_cls) else None

        pages_fetched = 0
        truncated_reason = ""
        deadline = time.monotonic() + max(0.01, float(timeout_seconds))
        chunk_step = timedelta(hours=CHUNK_HOURS)
        # Walk newest-first so partial results always capture the latest activity
        chunk_end = now

        while chunk_end > effective_start and not truncated_reason:
            if pages_fetched >= max_pages:
                truncated_reason = f"前{max_pages}页"
                break
            if time.monotonic() >= deadline:
                truncated_reason = f"限时{int(timeout_seconds)}s"
                break

            chunk_start = max(effective_start, chunk_end - chunk_step)
            page: str | None = None

            while True:
                if pages_fetched >= max_pages:
                    truncated_reason = f"前{max_pages}页"
                    break
                if time.monotonic() >= deadline:
                    truncated_reason = f"限时{int(timeout_seconds)}s"
                    break

                kwargs: dict[str, Any] = {
                    "compartment_id": compartment_id,
                    "start_time": chunk_start,
                    "end_time": chunk_end,
                }
                if page:
                    kwargs["page"] = page
                if retry_strategy is not None:
                    kwargs["retry_strategy"] = retry_strategy
                resp = audit_client.list_events(**kwargs)
                pages_fetched += 1

                for ev in getattr(resp, "data", None) or []:
                    if not _is_launch_attempt_event(ev):
                        continue
                    data = getattr(ev, "data", None)
                    if not data:
                        continue
                    res_name = _extract_resource_name(data)
                    if res_name in excluded or res_name.startswith("oci-runner-"):
                        continue

                    ev_resp = getattr(data, "response", None)
                    status_str = str(getattr(ev_resp, "status", "") or "")
                    msg_str = str(getattr(ev_resp, "message", "") or "")
                    ev_time = _to_utc(getattr(ev, "event_time", None))

                    # Exclude the jump host's own creation call even if resource_name is blank
                    if (
                        status_str in ("200", "201")
                        and ev_time is not None
                        and abs((ev_time - start).total_seconds()) <= 60
                    ):
                        continue

                    total_attempts += 1
                    if status_str == "429":
                        rate_limit_hits += 1
                    elif status_str == "500":
                        capacity_errors += 1
                    elif status_str in ("200", "201"):
                        success_count += 1

                    if ev_time and (last_event_time is None or ev_time >= last_event_time):
                        last_event_time = ev_time
                        last_status_code = status_str
                        last_msg = msg_str
                        if res_name:
                            last_target = res_name

                headers = getattr(resp, "headers", None) or {}
                next_page = (
                    getattr(resp, "next_page", None)
                    or headers.get("opc-next-page")
                    or headers.get("OPC-NEXT-PAGE")
                )
                if not next_page:
                    break
                page = next_page

            chunk_end = chunk_start

        if truncated_reason:
            window_note = f"最近部分审计({truncated_reason})"
    except Exception as exc:
        logger.warning("查询 OCI 审计日志统计抢机次数失败: %s", exc)
        return {
            "has_telemetry": False,
            "telemetry_source": "audit",
            "uptime_seconds": uptime_seconds,
            "audit_error": str(exc),
        }

    if total_attempts == 0:
        return {
            "has_telemetry": False,
            "telemetry_source": "audit",
            "uptime_seconds": uptime_seconds,
            "audit_window_note": window_note,
        }

    snipe_status = "RATE_LIMITED" if last_status_code == "429" else "RUNNING"
    stale_minutes = (
        max(0.0, (now - last_event_time).total_seconds() / 60.0)
        if last_event_time
        else None
    )
    last_status = (
        f"HTTP {last_status_code} ({last_msg[:100]})"
        if last_msg
        else f"HTTP {last_status_code}"
    )

    return {
        "has_telemetry": True,
        "telemetry_source": "audit",
        "snipe_status": snipe_status,
        "current_target": last_target or default_target,
        "total_attempts": total_attempts,
        "target_attempts": total_attempts,
        "rate_limit_hits": rate_limit_hits,
        "capacity_errors": capacity_errors,
        "success_count": success_count,
        "done_progress": "",
        "last_status": last_status,
        "started_at": start.isoformat(),
        "updated_at": last_event_time.isoformat() if last_event_time else "",
        "uptime_seconds": uptime_seconds,
        "stale_minutes": stale_minutes,
        "audit_window_note": window_note,
    }
