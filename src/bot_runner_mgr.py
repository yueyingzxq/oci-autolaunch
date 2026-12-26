"""Orchestrates Scheme-B temporary paid AMD jump hosts with trial-credit check and free-only quota accounting."""

from __future__ import annotations

import logging
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .bot_store import AccountStore
from .cloud_init import DEFAULT_CODE_ARCHIVE_URL, generate_runner_cloud_init
from .config import InstanceConfig
from .oci_audit import query_audit_launch_stats
from .oci_billing import check_trial_credit_eligibility
from .oci_client import OciClientWrapper
from .oci_network import ensure_public_network_ready, inspect_public_network
from .presets import (
    FREE_SHAPES,
    TargetSpec,
    compute_remaining_targets,
    get_preset,
    validate_free_tier_targets,
)

logger = logging.getLogger(__name__)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def parse_snipe_tags(
    tags: dict[str, Any] | None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Parse oci_snipe_* freeform tags into structured live telemetry."""
    now = now_utc or datetime.now(timezone.utc)
    t = tags or {}
    status = str(t.get("oci_snipe_status", "") or "").strip()
    if not status:
        return {"has_telemetry": False}

    started_dt = _parse_iso_utc(t.get("oci_snipe_started_at"))
    updated_dt = _parse_iso_utc(t.get("oci_snipe_updated_at"))
    uptime_seconds = (
        max(0.0, (now - started_dt).total_seconds()) if started_dt else None
    )
    stale_minutes = (
        max(0.0, (now - updated_dt).total_seconds() / 60.0) if updated_dt else None
    )
    return {
        "has_telemetry": True,
        "telemetry_source": "tags",
        "snipe_status": status,
        "current_target": str(t.get("oci_snipe_target", "") or ""),
        "total_attempts": _safe_int(t.get("oci_snipe_attempts"), 0),
        "target_attempts": _safe_int(t.get("oci_snipe_target_attempts"), 0),
        "rate_limit_hits": _safe_int(t.get("oci_snipe_429"), 0),
        "done_progress": str(t.get("oci_snipe_done", "") or ""),
        "last_status": str(t.get("oci_snipe_last_err", "") or ""),
        "started_at": str(t.get("oci_snipe_started_at", "") or ""),
        "updated_at": str(t.get("oci_snipe_updated_at", "") or ""),
        "uptime_seconds": uptime_seconds,
        "stale_minutes": stale_minutes,
    }


def _planned_specs_for_runner(runner_rec: dict[str, Any]) -> list[TargetSpec]:
    raw_specs = runner_rec.get("target_specs")
    if isinstance(raw_specs, list) and raw_specs:
        out: list[TargetSpec] = []
        for s in raw_specs:
            if isinstance(s, dict) and s.get("shape"):
                out.append(
                    TargetSpec(
                        display_name=str(s.get("display_name") or ""),
                        shape=str(s.get("shape") or ""),
                        ocpus=float(s.get("ocpus", 1.0) or 1.0),
                        memory_in_gbs=float(s.get("memory_in_gbs", 1.0) or 1.0),
                        boot_volume_size_in_gbs=int(s.get("boot_volume_size_in_gbs", 50) or 50),
                    )
                )
        if out:
            return out
    preset_key = str(runner_rec.get("preset_key") or "").strip()
    if preset_key:
        try:
            return list(get_preset(preset_key).targets)
        except Exception:
            pass
    return []


def _build_progress_lists(
    runner_rec: dict[str, Any],
    existing_completed: list[dict[str, Any]],
    current_target_name: str = "",
    explicit_completed: list[dict[str, Any]] | None = None,
    explicit_pending: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (completed_targets, pending_targets) dicts with machine specs."""
    if explicit_completed is not None and explicit_pending is not None:
        return list(explicit_completed), list(explicit_pending)

    completed = list(explicit_completed) if explicit_completed is not None else list(existing_completed)
    planned = _planned_specs_for_runner(runner_rec)
    if not planned:
        return completed, []

    remaining, _ = compute_remaining_targets(planned, completed)
    pending: list[dict[str, Any]] = []
    active_marked = False
    for t in remaining:
        is_active = bool(current_target_name and t.display_name == current_target_name)
        if is_active:
            active_marked = True
        pending.append(
            {
                "display_name": t.display_name,
                "shape": t.shape,
                "ocpus": float(t.ocpus),
                "memory_in_gbs": float(t.memory_in_gbs),
                "boot_volume_size_in_gbs": int(t.boot_volume_size_in_gbs),
                "active": is_active,
            }
        )
    if pending and not active_marked:
        pending[0]["active"] = True
    return completed, pending


class RunnerManager:
    """Validates trial credits & Always Free quotas, prepares networking, launches & terminates jump hosts."""

    def __init__(
        self,
        store: AccountStore,
        project_root: Path,
        client_factory: Callable[[str], Any] | None = None,
        runner_boot_volume_gb: int = 50,
        code_archive_url: str = DEFAULT_CODE_ARCHIVE_URL,
        report_webhook_url: str = "",
    ) -> None:
        self.store = store
        self.project_root = Path(project_root).resolve()
        self._client_factory = client_factory or (lambda cfg_path: OciClientWrapper(cfg_path))
        self.runner_boot_volume_gb = max(50, int(runner_boot_volume_gb))
        self.code_archive_url = (code_archive_url or DEFAULT_CODE_ARCHIVE_URL).strip()
        self.report_webhook_url = (report_webhook_url or "").strip()

    def _get_client(self, owner_id: int | str, account_name: str) -> tuple[dict[str, Any], Any]:
        acc = self.store.get_account(owner_id, account_name)
        client = self._client_factory(acc["oci_config_path"])
        return acc, client

    def verify_account_connection(
        self, owner_id: int | str, account_name: str
    ) -> dict[str, Any]:
        """Lightweight single-call connectivity check (only lists availability domains)."""
        acc, client = self._get_client(owner_id, account_name)
        ads = client.list_availability_domains(acc["tenancy"])
        return {
            "region": acc.get("region", ""),
            "tenancy_id": acc["tenancy"],
            "availability_domains": ads,
        }

    def prepare_account_network(
        self, owner_id: int | str, account_name: str
    ) -> dict[str, Any]:
        """Idempotently ensure VCN, public subnet, 0.0.0.0/0 -> IGW route, and IPv4 all-traffic rules."""
        acc, client = self._get_client(owner_id, account_name)
        return ensure_public_network_ready(client, acc["tenancy"])

    def get_account_instances(
        self, owner_id: int | str, account_name: str
    ) -> list[dict[str, Any]]:
        acc, client = self._get_client(owner_id, account_name)
        return client.list_active_instances(acc["tenancy"])

    def check_account_free_quota(
        self, owner_id: int | str, account_name: str, preset_key: str
    ) -> dict[str, Any]:
        """Inspect trial credit/30-day eligibility, free-only quota, and public network readiness."""
        preset = get_preset(preset_key)
        acc, client = self._get_client(owner_id, account_name)
        tenancy = acc["tenancy"]
        # Use single AD listing call instead of full discover_resources to minimize OCI calls
        ads = client.list_availability_domains(tenancy)
        errors: list[str] = []
        warnings: list[str] = []

        # 1. Trial credit / 30-day account age verification
        trial = check_trial_credit_eligibility(client)
        if not trial["eligible"]:
            errors.append(trial["error"])

        # 2. Read-only network check
        net_status = inspect_public_network(client, tenancy)

        # 3. Separate Always Free instances vs paid/trial instances (including jump hosts)
        active_instances = client.list_active_instances(tenancy)
        known_runner_ids = {
            r.get("instance_id")
            for r in self.store.list_runners(owner_id, account_name)
            if r.get("status") != "TERMINATED"
        }

        existing_free: list[dict[str, Any]] = []
        existing_paid: list[dict[str, Any]] = []
        runner_count = 0
        for inst in active_instances:
            name = str(inst.get("display_name", ""))
            is_runner = inst.get("id") in known_runner_ids or name.startswith("oci-runner-")
            if is_runner:
                runner_count += 1
                existing_paid.append(inst)
            elif inst.get("shape") in FREE_SHAPES:
                existing_free.append(inst)
            else:
                existing_paid.append(inst)

        # 4. Accurate boot-volume accounting: ONLY count free instances' attached boot volumes
        bv_sizes: dict[str, int] = {}
        inst_to_bv: dict[str, str] = {}
        has_attachment_map = False
        try:
            for ad in ads:
                for bv in client.list_boot_volumes(tenancy, ad):
                    bv_sizes[str(bv["id"])] = int(bv.get("size_in_gbs", 0) or 0)
                if hasattr(client, "list_boot_volume_attachments"):
                    for att in client.list_boot_volume_attachments(tenancy, ad):
                        inst_to_bv[str(att["instance_id"])] = str(att["boot_volume_id"])
                    has_attachment_map = True
        except Exception as exc:
            logger.warning("查询启动卷详情失败，按实例数估算免费存储: %s", exc)

        existing_free_storage_gb = 0
        paid_storage_gb = 0
        attached_bv_ids: set[str] = set()

        for inst in existing_free:
            iid = str(inst.get("id", ""))
            bv_id = inst_to_bv.get(iid)
            if bv_id and bv_id in bv_sizes:
                existing_free_storage_gb += bv_sizes[bv_id]
                attached_bv_ids.add(bv_id)
            else:
                existing_free_storage_gb += 50

        for inst in existing_paid:
            iid = str(inst.get("id", ""))
            bv_id = inst_to_bv.get(iid)
            if bv_id and bv_id in bv_sizes:
                paid_storage_gb += bv_sizes[bv_id]
                attached_bv_ids.add(bv_id)

        if not has_attachment_map and existing_paid and bv_sizes:
            # Best-effort fallback when attachment listing isn't available
            paid_storage_gb = max(0, sum(bv_sizes.values()) - existing_free_storage_gb)

        non_runner_paid_count = max(0, len(existing_paid) - runner_count)
        if non_runner_paid_count > 0:
            size_note = f"（共 {paid_storage_gb} GB 启动卷）" if paid_storage_gb else ""
            warnings.append(
                f"检测到 {non_runner_paid_count} 台付费/赠金实例{size_note}，"
                "已从 Always Free 额度中排除；抢满免费机后请及时销毁并删盘。"
            )

        orphan_bvs = [
            bv_id for bv_id in bv_sizes if has_attachment_map and bv_id not in attached_bv_ids
        ]
        if orphan_bvs:
            orphan_gb = sum(bv_sizes[bid] for bid in orphan_bvs)
            warnings.append(
                f"检测到 {len(orphan_bvs)} 块未挂载的孤儿启动卷（共 {orphan_gb} GB），"
                "建议在控制台核对清理以免占用额度。"
            )

        # 5. Compute remaining unfulfilled Always Free targets
        effective_targets, skipped_notes = compute_remaining_targets(
            preset.targets, existing_free
        )
        if not effective_targets:
            errors.append("该账号已满足所选预设的全部免费额度（免费实例已满配），无需再抢机。")
        else:
            errors.extend(
                validate_free_tier_targets(
                    effective_targets,
                    existing_free_instances=existing_free,
                    existing_free_storage_gb=existing_free_storage_gb,
                )
            )

        if not ads:
            errors.append("未找到任何可用区 (AD)")

        runner_shape: str | None = None
        if ads:
            shapes = client.list_available_runner_shapes(tenancy, ads[0])
            if shapes:
                runner_shape = shapes[0]
            else:
                errors.append("未在当前区域找到可用的低配 AMD 跳板机规格")

        if runner_count > 0:
            warnings.append(
                f"检测到该账号已有 {runner_count} 台运行中的跳板机（oci-runner-*），避免并发触发风控。"
            )

        return {
            "ok": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "region": acc.get("region", ""),
            "tenancy": tenancy,
            "ads": ads,
            "subnet": net_status.get("subnet"),
            "network": net_status,
            "trial": trial,
            "runner_shape": runner_shape,
            "existing_free_count": len(existing_free),
            "existing_free_storage_gb": existing_free_storage_gb,
            "existing_paid_count": len(existing_paid),
            "existing_paid_storage_gb": paid_storage_gb,
            "active_runner_count": runner_count,
            "preset_title": preset.title,
            "effective_targets": effective_targets,
            "skipped_notes": skipped_notes,
        }

    def launch_runner_for_account(
        self,
        owner_id: int | str,
        account_name: str,
        preset_key: str,
        login_mode: str,
        telegram_bot_token: str,
        telegram_chat_id: str,
        rate_limit_overrides: dict[str, Any] | None = None,
        telegram_api_base: str = "https://api.telegram.org",
    ) -> dict[str, Any]:
        """Validate trial/quota, auto-prepare public network & IPv4 rules, and launch jump host."""
        quota = self.check_account_free_quota(owner_id, account_name, preset_key)
        if not quota["ok"]:
            raise RuntimeError("无法启动跳板机:\n- " + "\n- ".join(quota["errors"]))

        acc, client = self._get_client(owner_id, account_name)
        net_result = ensure_public_network_ready(client, acc["tenancy"])
        subnet = net_result["subnet"]

        ad = quota["ads"][0]
        runner_shape = quota["runner_shape"]
        runner_image_id = client.resolve_latest_ubuntu_image(acc["tenancy"], runner_shape)
        effective_targets = quota["effective_targets"]

        ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        runner_name = f"oci-runner-{account_name}-{ts}"
        report_token = secrets.token_hex(24) if self.report_webhook_url else ""

        _, user_data_b64 = generate_runner_cloud_init(
            project_root=self.project_root,
            account_label=account_name,
            oci_config_text=acc["oci_config_text"],
            oci_api_key_pem=acc["pem_text"],
            compartment_id=acc["tenancy"],
            subnet_id=subnet["id"],
            availability_domains=quota["ads"],
            telegram_bot_token=telegram_bot_token,
            telegram_chat_id=str(telegram_chat_id),
            preset_key=preset_key,
            custom_targets=effective_targets,
            login_mode=login_mode,
            rate_limit_overrides=rate_limit_overrides,
            telegram_api_base=telegram_api_base,
            code_archive_url=self.code_archive_url,
            report_webhook_url=self.report_webhook_url,
            report_token=report_token,
            runner_name=runner_name,
        )

        is_flex = runner_shape.endswith(".Flex")
        runner_cfg = InstanceConfig(
            display_name=runner_name,
            compartment_id=acc["tenancy"],
            availability_domains=[ad],
            subnet_id=subnet["id"],
            image_id=runner_image_id,
            shape=runner_shape,
            ocpus=1.0 if is_flex else 1.0,
            memory_in_gbs=1.0 if is_flex else 1.0,
            boot_volume_size_in_gbs=self.runner_boot_volume_gb,
            assign_public_ip=True,
            login_mode="ssh_key",
        )

        created = client.launch_instance(
            runner_cfg,
            availability_domain=ad,
            ssh_public_key="",
            user_data_b64=user_data_b64,
        )

        if report_token:
            self.store.register_report_token(
                token=report_token,
                owner_id=owner_id,
                account_name=account_name,
                runner_name=runner_name,
                instance_id=created["id"],
            )

        record = {
            "instance_id": created["id"],
            "display_name": created["display_name"],
            "shape": created["shape"],
            "region": quota["region"],
            "availability_domain": created["availability_domain"],
            "preset_key": preset_key,
            "targets": [t.display_name for t in effective_targets],
            "target_specs": [
                {
                    "display_name": t.display_name,
                    "shape": t.shape,
                    "ocpus": float(t.ocpus),
                    "memory_in_gbs": float(t.memory_in_gbs),
                    "boot_volume_size_in_gbs": int(t.boot_volume_size_in_gbs),
                }
                for t in effective_targets
            ],
            "login_mode": login_mode,
            "cloud_init_b64_bytes": len(user_data_b64),
            "network_actions": net_result["actions_taken"],
            "push_enabled": bool(report_token),
            "status": "ACTIVE",
        }
        self.store.add_runner(owner_id, account_name, record)
        return record

    def terminate_runner(
        self, owner_id: int | str, account_name: str, instance_id: str
    ) -> None:
        """Terminate jump host and permanently delete its boot volume to reclaim storage."""
        _, client = self._get_client(owner_id, account_name)
        client.terminate_instance(instance_id, preserve_boot_volume=False)
        self.store.mark_runner_terminated(owner_id, account_name, instance_id)

    def get_local_account_status(
        self,
        owner_id: int | str,
        account_name: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Return runner status strictly from local pushed cache (ZERO OCI API calls)."""
        now = now_utc or datetime.now(timezone.utc)
        acc = self.store.get_account(owner_id, account_name)
        live_map = self.store.get_live_statuses(owner_id, account_name)
        tracked = [
            r
            for r in self.store.list_runners(owner_id, account_name)
            if r.get("status") != "TERMINATED"
        ]

        active_runners: list[dict[str, Any]] = []
        created_instances: list[dict[str, Any]] = []
        seen_created_ids: set[str] = set()

        for r in tracked:
            iid = str(r.get("instance_id", ""))
            rname = str(r.get("display_name", ""))
            push = live_map.get(iid) or live_map.get(rname)

            started_dt = _parse_iso_utc((push or {}).get("started_at")) or _parse_iso_utc(
                r.get("recorded_at")
            )
            uptime_seconds = (
                max(0.0, (now - started_dt).total_seconds()) if started_dt else None
            )

            if push:
                recv_dt = _parse_iso_utc(push.get("received_at") or push.get("updated_at"))
                stale_minutes = (
                    max(0.0, (now - recv_dt).total_seconds() / 60.0) if recv_dt else None
                )
                for ci in push.get("created_instances") or []:
                    cid = str(ci.get("id") or ci.get("display_name") or "")
                    if cid and cid not in seen_created_ids:
                        seen_created_ids.add(cid)
                        created_instances.append(ci)
                cur_tgt = push.get("current_target") or ", ".join(r.get("targets") or [])
                has_explicit = (
                    "completed_targets" in push
                    and "pending_targets" in push
                    and (push.get("completed_targets") or push.get("pending_targets"))
                )
                comp_list, pend_list = _build_progress_lists(
                    r,
                    existing_completed=push.get("created_instances") or [],
                    current_target_name=cur_tgt,
                    explicit_completed=push.get("completed_targets") if has_explicit else None,
                    explicit_pending=push.get("pending_targets") if has_explicit else None,
                )
                active_runners.append(
                    {
                        "instance_id": iid,
                        "display_name": rname,
                        "shape": r.get("shape", ""),
                        "lifecycle_state": "ACTIVE",
                        "preset_key": r.get("preset_key", ""),
                        "tracked": True,
                        "has_telemetry": True,
                        "telemetry_source": str(push.get("source") or "push"),
                        "snipe_status": push.get("status", "RUNNING"),
                        "current_target": cur_tgt,
                        "total_attempts": int(push.get("total_attempts", 0) or 0),
                        "target_attempts": int(push.get("target_attempts", 0) or 0),
                        "rate_limit_hits": int(push.get("rate_limit_hits", 0) or 0),
                        "done_progress": str(push.get("done_progress", "") or ""),
                        "last_status": str(push.get("last_status", "") or ""),
                        "audit_window_note": str(push.get("audit_window_note", "") or ""),
                        "uptime_seconds": uptime_seconds,
                        "stale_minutes": stale_minutes,
                        "completed_targets": comp_list,
                        "pending_targets": pend_list,
                    }
                )
            else:
                comp_list, pend_list = _build_progress_lists(r, existing_completed=[])
                active_runners.append(
                    {
                        "instance_id": iid,
                        "display_name": rname,
                        "shape": r.get("shape", ""),
                        "lifecycle_state": "ACTIVE",
                        "preset_key": r.get("preset_key", ""),
                        "tracked": True,
                        "has_telemetry": False,
                        "telemetry_source": "push" if r.get("push_enabled") else "legacy",
                        "uptime_seconds": uptime_seconds,
                        "completed_targets": comp_list,
                        "pending_targets": pend_list,
                    }
                )

        return {
            "account_name": account_name,
            "region": acc.get("region", ""),
            "active_runners": active_runners,
            "free_instances": created_instances,
            "data_source": "local_push",
            "error": "",
        }

    def get_all_local_statuses(
        self,
        owner_id: int | str,
        include_idle: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return status of all accounts strictly from local cache (ZERO OCI API calls)."""
        results: list[dict[str, Any]] = []
        for acc in self.store.list_accounts(owner_id):
            st = self.get_local_account_status(owner_id, acc["name"], now_utc=now_utc)
            if include_idle or st["active_runners"]:
                results.append(st)
        return results

    def get_account_snipe_status(
        self,
        owner_id: int | str,
        account_name: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Aggregate live jump-host snipe telemetry and free-instance summary for one account."""
        acc, client = self._get_client(owner_id, account_name)
        tenancy = acc["tenancy"]
        active_instances = client.list_active_instances(tenancy)
        active_by_id = {str(i.get("id")): i for i in active_instances}

        tracked = [
            r
            for r in self.store.list_runners(owner_id, account_name)
            if r.get("status") != "TERMINATED"
        ]
        seen_runner_ids: set[str] = set()
        active_runners: list[dict[str, Any]] = []

        for r in tracked:
            iid = str(r.get("instance_id", ""))
            detail: dict[str, Any] | None = active_by_id.get(iid)
            if detail is None and hasattr(client, "get_instance_detail"):
                try:
                    fetched = client.get_instance_detail(iid)
                    if fetched.get("lifecycle_state") in {"TERMINATED", "TERMINATING"}:
                        self.store.mark_runner_terminated(owner_id, account_name, iid)
                        continue
                    detail = fetched
                except Exception as exc:
                    status_code = getattr(exc, "status", None)
                    if status_code == 404:
                        self.store.mark_runner_terminated(owner_id, account_name, iid)
                        continue
                    logger.warning("查询跳板机 %s 详情失败: %s", iid, exc)
                    detail = {
                        "id": iid,
                        "display_name": r.get("display_name", ""),
                        "shape": r.get("shape", ""),
                        "lifecycle_state": "UNKNOWN",
                        "freeform_tags": {},
                    }
            elif detail is None:
                self.store.mark_runner_terminated(owner_id, account_name, iid)
                continue

            seen_runner_ids.add(iid)
            display_name = detail.get("display_name") or r.get("display_name", "")
            lifecycle_state = detail.get("lifecycle_state", "UNKNOWN")
            telemetry = parse_snipe_tags(detail.get("freeform_tags"), now_utc=now_utc)
            if not telemetry.get("has_telemetry"):
                now = now_utc or datetime.now(timezone.utc)
                start_dt = _parse_iso_utc(detail.get("time_created")) or _parse_iso_utc(
                    r.get("recorded_at")
                )
                if (
                    lifecycle_state == "RUNNING"
                    and start_dt is not None
                    and hasattr(client, "get_raw_config_and_oci")
                ):
                    default_tgt = (
                        ", ".join(r.get("targets") or [])
                        or str(r.get("preset_key") or "")
                    )
                    audit_stats = query_audit_launch_stats(
                        client,
                        tenancy,
                        start_time=start_dt,
                        now_utc=now,
                        exclude_display_names={str(display_name)},
                        default_target=default_tgt,
                    )
                    telemetry.update(audit_stats)
                elif start_dt is not None:
                    telemetry["uptime_seconds"] = max(0.0, (now - start_dt).total_seconds())

            active_runners.append(
                {
                    "instance_id": iid,
                    "display_name": display_name,
                    "shape": detail.get("shape") or r.get("shape", ""),
                    "lifecycle_state": lifecycle_state,
                    "preset_key": r.get("preset_key", ""),
                    "tracked": True,
                    **telemetry,
                }
            )

        # Also include untracked active instances that report oci_snipe_status tags
        for inst in active_instances:
            iid = str(inst.get("id", ""))
            if iid in seen_runner_ids:
                continue
            tags = inst.get("freeform_tags") or {}
            if tags.get("oci_snipe_status"):
                telemetry = parse_snipe_tags(tags, now_utc=now_utc)
                active_runners.append(
                    {
                        "instance_id": iid,
                        "display_name": inst.get("display_name", ""),
                        "shape": inst.get("shape", ""),
                        "lifecycle_state": inst.get("lifecycle_state", "UNKNOWN"),
                        "preset_key": "",
                        "tracked": False,
                        **telemetry,
                    }
                )
                seen_runner_ids.add(iid)

        free_instances = [
            inst
            for inst in active_instances
            if inst.get("shape") in FREE_SHAPES and str(inst.get("id", "")) not in seen_runner_ids
        ]

        # Persist manual OCI sync telemetry into local live_status.json so /status stays cached
        sync_now = (now_utc or datetime.now(timezone.utc)).isoformat()
        created_summary = [
            {
                "id": str(fi.get("id", "")),
                "display_name": str(fi.get("display_name", "")),
                "shape": str(fi.get("shape", "")),
                "ocpus": float(fi.get("ocpus", 0.0) or 0.0),
                "memory_in_gbs": float(fi.get("memory_in_gbs", 0.0) or 0.0),
                "boot_volume_size_in_gbs": int(fi.get("boot_volume_size_in_gbs", 0) or 0),
                "public_ip": str(fi.get("public_ip", "") or ""),
                "lifecycle_state": str(fi.get("lifecycle_state", "")),
            }
            for fi in free_instances
        ]
        tracked_by_id = {str(r.get("instance_id", "")): r for r in tracked}
        for ar in active_runners:
            rec = tracked_by_id.get(ar["instance_id"], ar)
            comp_list, pend_list = _build_progress_lists(
                rec,
                existing_completed=created_summary,
                current_target_name=str(ar.get("current_target") or ""),
            )
            ar["completed_targets"] = comp_list
            ar["pending_targets"] = pend_list
            if ar.get("tracked") and ar.get("has_telemetry"):
                src = ar.get("telemetry_source", "tags")
                cached_source = "audit_cached" if src == "audit" else "tags_cached"
                self.store.save_live_status(
                    owner_id,
                    account_name,
                    ar["instance_id"],
                    {
                        "runner_name": ar["display_name"],
                        "instance_id": ar["instance_id"],
                        "source": cached_source,
                        "status": ar.get("snipe_status", "RUNNING"),
                        "current_target": ar.get("current_target", ""),
                        "total_attempts": int(ar.get("total_attempts", 0) or 0),
                        "target_attempts": int(ar.get("target_attempts", 0) or 0),
                        "rate_limit_hits": int(ar.get("rate_limit_hits", 0) or 0),
                        "done_progress": ar.get("done_progress", ""),
                        "last_status": ar.get("last_status", ""),
                        "started_at": ar.get("started_at", ""),
                        "updated_at": ar.get("updated_at", ""),
                        "received_at": sync_now,
                        "audit_window_note": ar.get("audit_window_note", ""),
                        "created_instances": created_summary,
                        "completed_targets": comp_list,
                        "pending_targets": pend_list,
                    },
                )

        return {
            "account_name": account_name,
            "region": acc.get("region", ""),
            "active_runners": active_runners,
            "free_instances": free_instances,
            "error": "",
        }

    def sync_legacy_runners_oci(
        self,
        owner_id: int | str,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Explicit manual sync ONLY for accounts with legacy (non-push) active runners."""
        results: list[dict[str, Any]] = []
        for acc in self.store.list_accounts(owner_id):
            acc_name = acc["name"]
            legacy = [
                r
                for r in self.store.list_runners(owner_id, acc_name)
                if r.get("status") != "TERMINATED" and not r.get("push_enabled")
            ]
            if not legacy:
                continue
            try:
                results.append(
                    self.get_account_snipe_status(owner_id, acc_name, now_utc=now_utc)
                )
            except Exception as exc:
                results.append(
                    {
                        "account_name": acc_name,
                        "region": acc.get("region", ""),
                        "active_runners": [],
                        "free_instances": [],
                        "error": str(exc),
                    }
                )
        return results

    def get_all_sniping_statuses(
        self,
        owner_id: int | str,
        include_idle: bool = False,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Query live snipe status across all saved accounts of owner_id (isolating per-account errors)."""
        results: list[dict[str, Any]] = []
        for acc in self.store.list_accounts(owner_id):
            acc_name = acc["name"]
            try:
                st = self.get_account_snipe_status(owner_id, acc_name, now_utc=now_utc)
            except Exception as exc:
                results.append(
                    {
                        "account_name": acc_name,
                        "region": acc.get("region", ""),
                        "active_runners": [],
                        "free_instances": [],
                        "error": str(exc),
                    }
                )
                continue
            if include_idle or st["active_runners"]:
                results.append(st)
        return results
