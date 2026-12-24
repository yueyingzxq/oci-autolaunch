"""Orchestrates Scheme-B temporary paid AMD jump hosts with multi-user isolation and auto network setup."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable

from .bot_store import AccountStore
from .cloud_init import DEFAULT_CODE_ARCHIVE_URL, generate_runner_cloud_init
from .config import InstanceConfig
from .oci_client import OciClientWrapper
from .oci_network import ensure_public_network_ready, inspect_public_network
from .presets import FREE_SHAPES, get_preset, validate_free_tier_targets

logger = logging.getLogger(__name__)


class RunnerManager:
    """Validates Always Free quotas, prepares public networking, launches jump hosts, and terminates them."""

    def __init__(
        self,
        store: AccountStore,
        project_root: Path,
        client_factory: Callable[[str], Any] | None = None,
        runner_boot_volume_gb: int = 50,
        code_archive_url: str = DEFAULT_CODE_ARCHIVE_URL,
    ) -> None:
        self.store = store
        self.project_root = Path(project_root).resolve()
        self._client_factory = client_factory or (lambda cfg_path: OciClientWrapper(cfg_path))
        self.runner_boot_volume_gb = max(50, int(runner_boot_volume_gb))
        self.code_archive_url = (code_archive_url or DEFAULT_CODE_ARCHIVE_URL).strip()

    def _get_client(self, owner_id: int | str, account_name: str) -> tuple[dict[str, Any], Any]:
        acc = self.store.get_account(owner_id, account_name)
        client = self._client_factory(acc["oci_config_path"])
        return acc, client

    def verify_account_connection(
        self, owner_id: int | str, account_name: str
    ) -> dict[str, Any]:
        acc, client = self._get_client(owner_id, account_name)
        info = client.discover_resources(
            shape="VM.Standard.A1.Flex", compartment_id=acc["tenancy"]
        )
        return info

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
        """Inspect live OCI instances, boot volumes, and public network readiness (read-only)."""
        preset = get_preset(preset_key)
        acc, client = self._get_client(owner_id, account_name)
        tenancy = acc["tenancy"]
        discovered = client.discover_resources(
            shape="VM.Standard.A1.Flex", compartment_id=tenancy
        )
        ads = discovered.get("availability_domains") or []

        net_status = inspect_public_network(client, tenancy)

        active_instances = client.list_active_instances(tenancy)
        known_runner_ids = {
            r.get("instance_id")
            for r in self.store.list_runners(owner_id, account_name)
            if r.get("status") != "TERMINATED"
        }

        existing_free: list[dict[str, Any]] = []
        runner_count = 0
        for inst in active_instances:
            name = str(inst.get("display_name", ""))
            if inst.get("id") in known_runner_ids or name.startswith("oci-runner-"):
                runner_count += 1
                continue
            if inst.get("shape") in FREE_SHAPES:
                existing_free.append(inst)

        total_bv_gb = 0
        try:
            for ad in ads:
                for bv in client.list_boot_volumes(tenancy, ad):
                    total_bv_gb += int(bv.get("size_in_gbs", 0) or 0)
        except Exception as exc:
            logger.warning("查询启动卷总量失败，按已有免费实例数估算: %s", exc)
            total_bv_gb = (len(existing_free) + runner_count) * 50

        existing_free_storage_gb = max(0, total_bv_gb - runner_count * self.runner_boot_volume_gb)
        errors = validate_free_tier_targets(
            preset.targets,
            existing_free_instances=existing_free,
            existing_free_storage_gb=existing_free_storage_gb,
        )
        warnings: list[str] = []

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
            "region": discovered.get("region", acc["region"]),
            "tenancy": tenancy,
            "ads": ads,
            "subnet": net_status.get("subnet"),
            "network": net_status,
            "runner_shape": runner_shape,
            "existing_free_count": len(existing_free),
            "existing_free_storage_gb": existing_free_storage_gb,
            "active_runner_count": runner_count,
            "preset_title": preset.title,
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
        """Validate free-tier quota, auto-prepare public network & IPv4 rules, and launch jump host."""
        quota = self.check_account_free_quota(owner_id, account_name, preset_key)
        if not quota["ok"]:
            raise RuntimeError("无法启动跳板机:\n- " + "\n- ".join(quota["errors"]))

        acc, client = self._get_client(owner_id, account_name)
        net_result = ensure_public_network_ready(client, acc["tenancy"])
        subnet = net_result["subnet"]

        ad = quota["ads"][0]
        runner_shape = quota["runner_shape"]
        runner_image_id = client.resolve_latest_ubuntu_image(acc["tenancy"], runner_shape)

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
            login_mode=login_mode,
            rate_limit_overrides=rate_limit_overrides,
            telegram_api_base=telegram_api_base,
            code_archive_url=self.code_archive_url,
        )

        ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        runner_name = f"oci-runner-{account_name}-{ts}"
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

        record = {
            "instance_id": created["id"],
            "display_name": created["display_name"],
            "shape": created["shape"],
            "region": quota["region"],
            "availability_domain": created["availability_domain"],
            "preset_key": preset_key,
            "login_mode": login_mode,
            "cloud_init_b64_bytes": len(user_data_b64),
            "network_actions": net_result["actions_taken"],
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
