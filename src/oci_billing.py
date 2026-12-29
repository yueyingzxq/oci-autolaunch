"""OCI trial credit and 30-day account age eligibility checker."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

TRIAL_WINDOW_DAYS = 30.0


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _try_query_trial_credit(config: dict[str, Any], oci_mod: Any) -> dict[str, Any] | None:
    """Best-effort query of active/trial credit balance via OneSubscription API."""
    onesub = getattr(oci_mod, "onesubscription", None)
    if onesub is None:
        return None
    client_cls = getattr(onesub, "SubscribedServiceClient", None)
    if client_cls is None:
        return None

    try:
        client = client_cls(config)
        resp = client.list_subscribed_services(compartment_id=config["tenancy"])
        records = list(getattr(resp, "data", None) or [])
    except Exception as exc:
        logger.debug("OneSubscription 赠金接口不可用，回退至 30 天账龄校验: %s", exc)
        return None

    best: dict[str, Any] | None = None
    for svc in records:
        available = _to_float(getattr(svc, "available_amount", None))
        if available is None:
            funded = _to_float(getattr(svc, "funded_allocation_value", None))
            if funded is None:
                funded = _to_float(getattr(svc, "total_value", None))
            used = _to_float(getattr(svc, "used_amount", None))
            if funded is not None and used is not None:
                available = max(0.0, funded - used)
        if available is None:
            continue

        cur_obj = getattr(svc, "currency", None)
        iso_code = getattr(cur_obj, "iso_code", None) if cur_obj else None
        currency = str(iso_code or "USD")
        time_end = _to_utc(getattr(svc, "time_end", None))
        candidate = {
            "remaining": available,
            "currency": currency,
            "time_end": time_end,
        }
        if best is None or candidate["remaining"] > best["remaining"]:
            best = candidate

    return best


def _get_account_created_at(config: dict[str, Any], oci_mod: Any) -> datetime | None:
    """Query earliest creation timestamp across root compartment and API user."""
    identity_mod = getattr(oci_mod, "identity", None)
    if identity_mod is None:
        return None
    id_client_cls = getattr(identity_mod, "IdentityClient", None)
    if id_client_cls is None:
        return None

    timestamps: list[datetime] = []
    try:
        id_client = id_client_cls(config)
    except Exception as exc:
        logger.warning("初始化 IdentityClient 查询账龄失败: %s", exc)
        return None

    try:
        comp = id_client.get_compartment(compartment_id=config["tenancy"]).data
        dt = _to_utc(getattr(comp, "time_created", None))
        if dt:
            timestamps.append(dt)
    except Exception as exc:
        logger.debug("查询 tenancy 创建时间失败: %s", exc)

    try:
        user_id = config.get("user")
        if user_id:
            user = id_client.get_user(user_id=user_id).data
            dt = _to_utc(getattr(user, "time_created", None))
            if dt:
                timestamps.append(dt)
    except Exception as exc:
        logger.debug("查询 user 创建时间失败: %s", exc)

    return min(timestamps) if timestamps else None


def check_trial_credit_eligibility(
    oci_client: Any,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Check whether an account is eligible to launch a temporary paid AMD jump host.

    Priority:
      1. OneSubscription credit balance API (when accessible and numeric balance exists)
      2. Account creation date <= 30 days fallback
      3. Block if neither can be determined safely
    """
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    config, oci_mod = oci_client.get_raw_config_and_oci()

    # 1. Try credit balance API first
    credit = _try_query_trial_credit(config, oci_mod)
    if credit is not None:
        remaining = float(credit["remaining"])
        currency = credit["currency"]
        time_end = credit.get("time_end")
        expired = time_end is not None and time_end <= now

        if not expired and remaining > 0:
            end_note = (
                f"（有效期至 {time_end.strftime('%Y-%m-%d')}）" if time_end else ""
            )
            return {
                "eligible": True,
                "source": "credit_api",
                "credit_remaining": round(remaining, 2),
                "currency": currency,
                "time_end": time_end.isoformat() if time_end else None,
                "account_created_at": None,
                "account_age_days": None,
                "trial_days_remaining": None,
                "summary": f"赠金余额: 约 {remaining:.2f} {currency}{end_note}",
                "error": "",
            }

        reason = (
            f"赠金已过期（到期日 {time_end.strftime('%Y-%m-%d')}）"
            if expired and time_end
            else f"赠金余额不足（剩余 {remaining:.2f} {currency}）"
        )
        return {
            "eligible": False,
            "source": "credit_api",
            "credit_remaining": round(remaining, 2),
            "currency": currency,
            "time_end": time_end.isoformat() if time_end else None,
            "account_created_at": None,
            "account_age_days": None,
            "trial_days_remaining": None,
            "summary": reason,
            "error": f"{reason}，已阻止使用赠金开跳板机。",
        }

    # 2. Fallback to 30-day account creation window
    created_at = _get_account_created_at(config, oci_mod)
    if created_at is not None:
        age_days = max(0.0, (now - created_at).total_seconds() / 86400.0)
        remaining_days = max(0.0, TRIAL_WINDOW_DAYS - age_days)
        date_str = created_at.strftime("%Y-%m-%d")

        if age_days <= TRIAL_WINDOW_DAYS:
            return {
                "eligible": True,
                "source": "account_age",
                "credit_remaining": None,
                "currency": "",
                "time_end": None,
                "account_created_at": created_at.isoformat(),
                "account_age_days": round(age_days, 1),
                "trial_days_remaining": round(remaining_days, 1),
                "summary": (
                    f"未获取到赠金数值，按账龄判定：创建于 {date_str}"
                    f"（已用 {age_days:.1f} 天，剩余约 {remaining_days:.1f} 天试用期）"
                ),
                "error": "",
            }

        msg = (
            f"账号创建于 {date_str}（已满 {age_days:.1f} 天，超过 30 天试用期），"
            "且未查询到有效赠金余额，已阻止使用赠金开跳板机。"
        )
        return {
            "eligible": False,
            "source": "account_age",
            "credit_remaining": None,
            "currency": "",
            "time_end": None,
            "account_created_at": created_at.isoformat(),
            "account_age_days": round(age_days, 1),
            "trial_days_remaining": 0.0,
            "summary": f"已超 30 天试用期（创建于 {date_str}）",
            "error": msg,
        }

    # 3. Neither credit API nor account age available
    return {
        "eligible": False,
        "source": "unknown",
        "credit_remaining": None,
        "currency": "",
        "time_end": None,
        "account_created_at": None,
        "account_age_days": None,
        "trial_days_remaining": None,
        "summary": "无法确认赠金余额或账龄",
        "error": "无法获取赠金余额或账号创建日期，出于安全已阻止使用赠金开跳板机。",
    }


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _to_utc(dt)


def evaluate_trial_expiry_deadline(
    trial_info: dict[str, Any],
    *,
    now_utc: datetime | None = None,
    max_trial_days: float = 29.5,
    buffer_hours: float = 12.0,
    min_credit: float = 5.0,
) -> dict[str, Any]:
    """Evaluate whether a paid jump host should self-terminate to avoid post-trial billing.

    Never returns should_terminate=True on unknown/missing billing information.
    """
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    source = str((trial_info or {}).get("source") or "unknown")

    if source == "credit_api":
        remaining = _to_float(trial_info.get("credit_remaining"))
        currency = str(trial_info.get("currency") or "USD")
        time_end = _parse_iso_utc(trial_info.get("time_end"))
        cutoff = (
            time_end - timedelta(hours=max(0.0, float(buffer_hours)))
            if time_end is not None
            else None
        )
        hours_remaining = (
            (cutoff - now).total_seconds() / 3600.0 if cutoff is not None else None
        )

        if remaining is not None and min_credit > 0 and remaining <= float(min_credit):
            return {
                "should_terminate": True,
                "reason": f"赠金余额已降至安全阈值以下（剩余 {remaining:.2f} {currency}，阈值 {min_credit:g}）",
                "cutoff_utc": cutoff,
                "hours_remaining": 0.0,
            }
        if cutoff is not None and now >= cutoff:
            end_str = time_end.strftime("%Y-%m-%d %H:%M UTC") if time_end else ""
            return {
                "should_terminate": True,
                "reason": f"距离赠金到期（{end_str}）不足 {buffer_hours:g} 小时",
                "cutoff_utc": cutoff,
                "hours_remaining": 0.0,
            }
        return {
            "should_terminate": False,
            "reason": "",
            "cutoff_utc": cutoff,
            "hours_remaining": hours_remaining,
        }

    if source == "account_age":
        created_at = _parse_iso_utc(trial_info.get("account_created_at"))
        if created_at is None:
            return {
                "should_terminate": False,
                "reason": "",
                "cutoff_utc": None,
                "hours_remaining": None,
            }
        cutoff = created_at + timedelta(days=float(max_trial_days))
        hours_remaining = (cutoff - now).total_seconds() / 3600.0
        if now >= cutoff:
            age_days = max(0.0, (now - created_at).total_seconds() / 86400.0)
            return {
                "should_terminate": True,
                "reason": f"跳板机所属账号账龄已达 {age_days:.2f} 天（安全阈值 {max_trial_days:g} 天，距 30 天满期不足 {(TRIAL_WINDOW_DAYS - max_trial_days) * 24:.0f} 小时）",
                "cutoff_utc": cutoff,
                "hours_remaining": 0.0,
            }
        return {
            "should_terminate": False,
            "reason": "",
            "cutoff_utc": cutoff,
            "hours_remaining": hours_remaining,
        }

    return {
        "should_terminate": False,
        "reason": "",
        "cutoff_utc": None,
        "hours_remaining": None,
    }


def get_account_created_at_iso(oci_client: Any) -> str:
    """Best-effort query returning the account creation timestamp as ISO UTC string."""
    get_raw = getattr(oci_client, "get_raw_config_and_oci", None)
    if not callable(get_raw):
        return ""
    try:
        config, oci_mod = get_raw()
        dt = _get_account_created_at(config, oci_mod)
    except Exception as exc:
        logger.debug("查询账号创建日期失败（忽略）: %s", exc)
        return ""
    return dt.isoformat() if dt is not None else ""


def format_account_age(
    created_at_iso: str | None,
    now_utc: datetime | None = None,
) -> str:
    """Format account age for display in notifications, e.g. '12.3 天（创建于 2026-12-17）'."""
    dt = _parse_iso_utc(created_at_iso)
    if dt is None:
        return ""
    now = _to_utc(now_utc) or datetime.now(timezone.utc)
    age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return f"{age_days:.1f} 天（创建于 {dt.strftime('%Y-%m-%d')}）"
