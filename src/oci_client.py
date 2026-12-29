"""Lazy-imported OCI SDK client wrapper with NoneRetryStrategy enforcement."""

from __future__ import annotations

import base64
import logging
import secrets
import string
import time
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import AppConfig, InstanceConfig, resolve_ssh_public_key

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

INACTIVE_STATES = {"TERMINATED", "TERMINATING"}
RUNNER_SHAPE_PRIORITY = (
    "VM.Standard.E4.Flex",
    "VM.Standard.E5.Flex",
    "VM.Standard.E3.Flex",
    "VM.Standard.E2.1.Micro",
)
_PASSWORD_ALPHABET = (
    "abcdefghijkmnopqrstuvwxyz"
    "ABCDEFGHJKLMNPQRSTUVWXYZ"
    "23456789"
    "@#%+=-_"
)
_UNSET = object()


def generate_strong_password(length: int = 20) -> str:
    """Generate a strong, shell-safe random password containing mixed character classes."""
    length = max(12, int(length))
    required = [
        secrets.choice("abcdefghijkmnopqrstuvwxyz"),
        secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ"),
        secrets.choice("23456789"),
        secrets.choice("@#%+=-_"),
    ]
    rest = [secrets.choice(_PASSWORD_ALPHABET) for _ in range(length - len(required))]
    chars = required + rest
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def build_target_password_cloud_init(username: str, password: str) -> str:
    """Return base64 user_data script enabling SSH password auth for Ubuntu cloud images."""
    safe_user = username.strip() or "ubuntu"
    # Note: Ubuntu cloud images ship /etc/ssh/sshd_config.d/60-cloudimg-settings.conf
    # with PasswordAuthentication no; 99-oci-launcher.conf overrides it cleanly.
    escaped_pw = password.replace("\\", "\\\\").replace(":", "\\:")
    script = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"echo '{safe_user}:{password}' | chpasswd\n"
        "mkdir -p /etc/ssh/sshd_config.d\n"
        "cat > /etc/ssh/sshd_config.d/99-oci-launcher.conf << 'EOF'\n"
        "PasswordAuthentication yes\n"
        "KbdInteractiveAuthentication yes\n"
        "EOF\n"
        "if [ -f /etc/ssh/sshd_config.d/60-cloudimg-settings.conf ]; then\n"
        "  sed -i 's/^PasswordAuthentication no/PasswordAuthentication yes/' /etc/ssh/sshd_config.d/60-cloudimg-settings.conf || true\n"
        "fi\n"
        "systemctl restart ssh || systemctl restart sshd || true\n"
    )
    # Keep single quotes safe if password ever changes alphabet
    if "'" in password:
        script = script.replace(
            f"echo '{safe_user}:{password}' | chpasswd",
            f"printf '%s:%s\\n' \"{safe_user}\" \"{escaped_pw}\" | chpasswd",
        )
    return base64.b64encode(script.encode("utf-8")).decode("ascii")


def _import_oci() -> Any:
    try:
        import oci  # type: ignore

        return oci
    except ImportError as exc:
        raise RuntimeError(
            "未安装 oci SDK，请先执行: pip install -r requirements.txt"
        ) from exc


class OciClientWrapper:
    """Thin wrapper around OCI Identity, Compute, Blockstorage, and VirtualNetwork clients."""

    def __init__(self, config_file: str, profile: str = "DEFAULT") -> None:
        self.config_file = str(Path(config_file).expanduser())
        self.profile = profile
        self._oci: Any = None
        self._config: dict[str, Any] | None = None
        self._identity: Any = None
        self._compute: Any = None
        self._network: Any = None
        self._blockstorage: Any = None
        self._self_instance_id: Any = _UNSET
        self._base_freeform_tags: dict[str, str] | None = None

    def _ensure_initialized(self) -> None:
        if self._oci is not None:
            return
        oci = _import_oci()
        cfg_path = Path(self.config_file)
        if not cfg_path.is_file():
            raise FileNotFoundError(
                f"找不到 OCI API 配置文件: {cfg_path}（请先在 ~/.oci/config 配置 API Key）"
            )
        config = oci.config.from_file(str(cfg_path), self.profile)
        oci.config.validate_config(config)
        self._oci = oci
        self._config = config
        self._identity = oci.identity.IdentityClient(config)
        self._compute = oci.core.ComputeClient(config)
        self._network = oci.core.VirtualNetworkClient(config)
        self._blockstorage = oci.core.BlockstorageClient(config)

    @property
    def region(self) -> str:
        self._ensure_initialized()
        assert self._config is not None
        return str(self._config.get("region", ""))

    def get_network_context(self) -> tuple[Any, Any]:
        self._ensure_initialized()
        return self._network, self._oci.core.models

    def get_raw_config_and_oci(self) -> tuple[dict[str, Any], Any]:
        self._ensure_initialized()
        assert self._config is not None
        return self._config, self._oci

    def get_tenancy_id(self) -> str:
        self._ensure_initialized()
        assert self._config is not None
        return str(self._config["tenancy"])

    def list_availability_domains(self, compartment_id: str) -> list[str]:
        self._ensure_initialized()
        resp = self._identity.list_availability_domains(compartment_id=compartment_id)
        return [ad.name for ad in resp.data]

    def resolve_latest_ubuntu_image(self, compartment_id: str, shape: str) -> str:
        """Resolve newest AVAILABLE Ubuntu image compatible with shape (prefers non-Minimal 24.04/22.04)."""
        self._ensure_initialized()
        resp = self._compute.list_images(
            compartment_id=compartment_id,
            operating_system="Canonical Ubuntu",
            shape=shape,
            sort_by="TIMECREATED",
            sort_order="DESC",
            limit=20,
        )
        candidates = [
            img
            for img in resp.data
            if getattr(img, "lifecycle_state", "AVAILABLE") == "AVAILABLE"
        ]
        # Prefer standard (non-Minimal) 24.04 then 22.04 then newest available
        for ver in ("24.04", "22.04"):
            for img in candidates:
                name = str(getattr(img, "display_name", ""))
                os_ver = str(getattr(img, "operating_system_version", ""))
                if ver in os_ver and "Minimal" not in name:
                    return str(img.id)
        if candidates:
            return str(candidates[0].id)
        raise RuntimeError(f"未找到与规格 {shape} 兼容的 Canonical Ubuntu 镜像")

    def discover_resources(
        self,
        shape: str = "VM.Standard.A1.Flex",
        compartment_id: str | None = None,
    ) -> dict[str, Any]:
        """Discover Tenancy, ADs, Subnets, and top compatible Ubuntu images."""
        self._ensure_initialized()
        tenancy_id = self.get_tenancy_id()
        target_compartment = compartment_id or tenancy_id
        ads = self.list_availability_domains(tenancy_id)

        subnets_resp = self._network.list_subnets(compartment_id=target_compartment)
        subnets: list[dict[str, Any]] = []
        for s in subnets_resp.data:
            if getattr(s, "lifecycle_state", "") == "AVAILABLE":
                subnets.append(
                    {
                        "id": s.id,
                        "display_name": s.display_name,
                        "vcn_id": s.vcn_id,
                        "cidr_block": s.cidr_block,
                        "public_ip_allowed": not bool(
                            getattr(s, "prohibit_public_ip_on_vnic", False)
                        ),
                    }
                )

        images_resp = self._compute.list_images(
            compartment_id=target_compartment,
            operating_system="Canonical Ubuntu",
            shape=shape,
            sort_by="TIMECREATED",
            sort_order="DESC",
            limit=20,
        )
        images = [
            {
                "id": img.id,
                "display_name": img.display_name,
                "operating_system": img.operating_system,
                "operating_system_version": img.operating_system_version,
                "time_created": str(getattr(img, "time_created", "")),
            }
            for img in images_resp.data
            if getattr(img, "lifecycle_state", "AVAILABLE") == "AVAILABLE"
        ][:5]

        if not images:
            fallback_resp = self._compute.list_images(
                compartment_id=target_compartment,
                shape=shape,
                sort_by="TIMECREATED",
                sort_order="DESC",
                limit=10,
            )
            images = [
                {
                    "id": img.id,
                    "display_name": img.display_name,
                    "operating_system": img.operating_system,
                    "operating_system_version": img.operating_system_version,
                    "time_created": str(getattr(img, "time_created", "")),
                }
                for img in fallback_resp.data
                if getattr(img, "lifecycle_state", "AVAILABLE") == "AVAILABLE"
            ][:5]

        return {
            "tenancy_id": tenancy_id,
            "compartment_id": target_compartment,
            "region": self.region,
            "availability_domains": ads,
            "subnets": subnets,
            "images": images,
        }

    def preflight_check_target(
        self, target: InstanceConfig
    ) -> tuple[list[str], list[str]]:
        """Validate a single target's ADs, subnet, image (auto-resolving if requested), and SSH key."""
        self._ensure_initialized()
        warnings: list[str] = []

        resolve_ssh_public_key(target)

        available_ads = self.list_availability_domains(target.compartment_id)
        if not available_ads:
            raise RuntimeError("未能获取到任何可用区 (Availability Domain)")

        if target.availability_domains:
            invalid_ads = [ad for ad in target.availability_domains if ad not in available_ads]
            if invalid_ads:
                raise ValueError(
                    f"配置的可用区不存在于当前区域 ({self.region}): {invalid_ads}，"
                    f"可选值为: {available_ads}"
                )
            resolved_ads = list(target.availability_domains)
        else:
            resolved_ads = list(available_ads)

        subnet = self._network.get_subnet(subnet_id=target.subnet_id).data
        if target.assign_public_ip and bool(
            getattr(subnet, "prohibit_public_ip_on_vnic", False)
        ):
            warnings.append(
                f"子网 {subnet.display_name} 禁止分配公网 IP (prohibit_public_ip_on_vnic=True)，"
                "但配置中 assign_public_ip=true，开机可能失败或无法分配公网 IP！"
            )

        if not target.image_id and target.auto_select_image:
            target.image_id = self.resolve_latest_ubuntu_image(
                target.compartment_id, target.shape
            )
            logger.info("为目标 %s (%s) 自动选定镜像: %s", target.display_name, target.shape, target.image_id)

        self._compute.get_image(image_id=target.image_id)
        try:
            self._compute.get_image_shape_compatibility_entry(
                image_id=target.image_id,
                shape_name=target.shape,
            )
        except Exception as exc:
            raise ValueError(
                f"镜像 {target.image_id} 与规格 {target.shape} 不兼容: {exc}"
            ) from exc

        return resolved_ads, warnings

    def preflight_check(self, cfg: AppConfig) -> tuple[list[str], list[str]]:
        """Validate OCI credentials and target configs (backward-compatible signature)."""
        targets = cfg.effective_targets()
        all_warnings: list[str] = []
        first_ads: list[str] = []
        for idx, tgt in enumerate(targets):
            ads, warns = self.preflight_check_target(tgt)
            if idx == 0:
                first_ads = ads
            all_warnings.extend(warns)
        return first_ads, all_warnings

    def get_self_instance_id(self) -> str | None:
        """Read current OCI instance OCID via IMDSv2 (cached; returns None off-OCI)."""
        if self._self_instance_id is not _UNSET:
            return self._self_instance_id
        req = urllib.request.Request(
            "http://169.254.169.254/opc/v2/instance/id",
            headers={"Authorization": "Bearer Oracle"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                val = resp.read().decode("utf-8", errors="ignore").strip()
                if val.startswith("ocid1.instance."):
                    self._self_instance_id = val
                    return val
        except Exception:
            pass
        self._self_instance_id = None
        return None

    def get_self_instance_metadata(self) -> dict[str, Any] | None:
        """Read current OCI instance metadata via IMDSv2 (returns None off-OCI)."""
        req = urllib.request.Request(
            "http://169.254.169.254/opc/v2/instance/",
            headers={"Authorization": "Bearer Oracle"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            iid = str(data.get("id") or "")
            if not iid.startswith("ocid1.instance."):
                return None
            return {
                "id": iid,
                "display_name": str(data.get("displayName") or data.get("hostname") or ""),
                "shape": str(data.get("shape") or ""),
                "region": str(data.get("region") or data.get("canonicalRegionName") or ""),
                "compartment_id": str(data.get("compartmentId") or ""),
            }
        except Exception:
            return None

    def update_instance_tags(
        self, instance_id: str, snipe_tags: dict[str, str]
    ) -> bool:
        """Merge oci_snipe_* telemetry tags onto an instance without failing sniping."""
        try:
            self._ensure_initialized()
            if self._base_freeform_tags is None:
                inst = self._compute.get_instance(instance_id=instance_id).data
                existing = dict(getattr(inst, "freeform_tags", None) or {})
                self._base_freeform_tags = {
                    k: str(v) for k, v in existing.items() if not k.startswith("oci_snipe_")
                }
            merged = dict(self._base_freeform_tags)
            for k, v in snipe_tags.items():
                merged[str(k)] = str(v)[:200]
            details = self._oci.core.models.UpdateInstanceDetails(freeform_tags=merged)
            self._compute.update_instance(
                instance_id=instance_id,
                update_instance_details=details,
            )
            return True
        except Exception as exc:
            logger.warning("上报实例抢机状态标签失败（不影响抢机）: %s", exc)
            return False

    def get_instance_detail(self, instance_id: str) -> dict[str, Any]:
        """Fetch live instance details including freeform_tags and time_created."""
        self._ensure_initialized()
        item = self._compute.get_instance(instance_id=instance_id).data
        time_created = getattr(item, "time_created", None)
        return {
            "id": item.id,
            "display_name": item.display_name,
            "availability_domain": item.availability_domain,
            "shape": item.shape,
            "lifecycle_state": str(getattr(item, "lifecycle_state", "")).upper(),
            "time_created": time_created.isoformat() if hasattr(time_created, "isoformat") else str(time_created or ""),
            "freeform_tags": dict(getattr(item, "freeform_tags", None) or {}),
        }

    def list_active_instances(self, compartment_id: str) -> list[dict[str, Any]]:
        """List all non-terminated instances in a compartment."""
        self._ensure_initialized()
        resp = self._compute.list_instances(compartment_id=compartment_id)
        items: list[dict[str, Any]] = []
        for item in resp.data:
            state = str(getattr(item, "lifecycle_state", "")).upper()
            if state in INACTIVE_STATES:
                continue
            sc = getattr(item, "shape_config", None)
            tc = getattr(item, "time_created", None)
            items.append(
                {
                    "id": item.id,
                    "display_name": item.display_name,
                    "availability_domain": item.availability_domain,
                    "shape": item.shape,
                    "ocpus": float(getattr(sc, "ocpus", 0.0) or 0.0) if sc else 1.0,
                    "memory_in_gbs": float(getattr(sc, "memory_in_gbs", 0.0) or 0.0) if sc else 1.0,
                    "lifecycle_state": state,
                    "time_created": tc.isoformat() if hasattr(tc, "isoformat") else str(tc or ""),
                    "freeform_tags": dict(getattr(item, "freeform_tags", None) or {}),
                }
            )
        return items

    def list_boot_volumes(
        self, compartment_id: str, availability_domain: str
    ) -> list[dict[str, Any]]:
        """List non-terminated boot volumes in a compartment/AD."""
        self._ensure_initialized()
        resp = self._blockstorage.list_boot_volumes(
            availability_domain=availability_domain,
            compartment_id=compartment_id,
        )
        items: list[dict[str, Any]] = []
        for bv in resp.data:
            state = str(getattr(bv, "lifecycle_state", "")).upper()
            if state in INACTIVE_STATES:
                continue
            items.append(
                {
                    "id": bv.id,
                    "display_name": getattr(bv, "display_name", ""),
                    "size_in_gbs": int(getattr(bv, "size_in_gbs", 0) or 0),
                    "lifecycle_state": state,
                }
            )
        return items

    def list_boot_volume_attachments(
        self, compartment_id: str, availability_domain: str
    ) -> list[dict[str, Any]]:
        """List attached boot volume mappings (instance_id -> boot_volume_id)."""
        self._ensure_initialized()
        resp = self._compute.list_boot_volume_attachments(
            availability_domain=availability_domain,
            compartment_id=compartment_id,
        )
        items: list[dict[str, Any]] = []
        for att in resp.data:
            state = str(getattr(att, "lifecycle_state", "")).upper()
            if state != "ATTACHED":
                continue
            items.append(
                {
                    "instance_id": getattr(att, "instance_id", ""),
                    "boot_volume_id": getattr(att, "boot_volume_id", ""),
                    "lifecycle_state": state,
                }
            )
        return items

    def list_available_runner_shapes(
        self, compartment_id: str, availability_domain: str
    ) -> list[str]:
        """Return available cheap AMD shapes in priority order."""
        self._ensure_initialized()
        resp = self._compute.list_shapes(
            compartment_id=compartment_id,
            availability_domain=availability_domain,
        )
        available = {str(s.shape) for s in resp.data}
        return [s for s in RUNNER_SHAPE_PRIORITY if s in available]

    def terminate_instance(
        self, instance_id: str, preserve_boot_volume: bool = False
    ) -> None:
        """Terminate an instance; deletes boot volume by default to reclaim storage."""
        self._ensure_initialized()
        self._compute.terminate_instance(
            instance_id=instance_id,
            preserve_boot_volume=preserve_boot_volume,
        )

    def find_existing_instance(
        self, compartment_id: str, display_name: str
    ) -> dict[str, Any] | None:
        """Return first non-terminated instance matching display_name, or None."""
        self._ensure_initialized()
        resp = self._compute.list_instances(
            compartment_id=compartment_id,
            display_name=display_name,
        )
        for item in resp.data:
            state = str(getattr(item, "lifecycle_state", "")).upper()
            if state not in INACTIVE_STATES:
                return {
                    "id": item.id,
                    "display_name": item.display_name,
                    "availability_domain": item.availability_domain,
                    "shape": item.shape,
                    "lifecycle_state": state,
                }
        return None

    def launch_instance(
        self,
        cfg_or_target: AppConfig | InstanceConfig,
        availability_domain: str,
        ssh_public_key: str,
        user_data_b64: str | None = None,
    ) -> dict[str, Any]:
        """Call launch_instance strictly once with NoneRetryStrategy."""
        self._ensure_initialized()
        oci = self._oci
        models = oci.core.models
        if isinstance(cfg_or_target, AppConfig):
            inst = (
                cfg_or_target.targets[0]
                if cfg_or_target.targets
                else cfg_or_target.instance
            )
        else:
            inst = cfg_or_target

        shape_config = None
        if inst.shape.endswith(".Flex"):
            shape_config = models.LaunchInstanceShapeConfigDetails(
                ocpus=float(inst.ocpus),
                memory_in_gbs=float(inst.memory_in_gbs),
            )

        metadata: dict[str, str] = {}
        if ssh_public_key and ssh_public_key.strip():
            metadata["ssh_authorized_keys"] = ssh_public_key.strip()
        generated_password: str | None = None

        if user_data_b64:
            metadata["user_data"] = user_data_b64
        elif inst.login_mode in ("password", "both"):
            generated_password = inst.login_password or generate_strong_password(20)
            metadata["user_data"] = build_target_password_cloud_init(
                inst.login_user, generated_password
            )

        details = models.LaunchInstanceDetails(
            compartment_id=inst.compartment_id,
            availability_domain=availability_domain,
            display_name=inst.display_name,
            shape=inst.shape,
            shape_config=shape_config,
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=inst.subnet_id,
                assign_public_ip=bool(inst.assign_public_ip),
            ),
            source_details=models.InstanceSourceViaImageDetails(
                image_id=inst.image_id,
                boot_volume_size_in_gbs=int(inst.boot_volume_size_in_gbs),
            ),
            metadata=metadata,
        )

        # CRITICAL: disable hidden SDK retries to avoid bursting API calls
        resp = self._compute.launch_instance(
            details,
            retry_strategy=oci.retry.NoneRetryStrategy(),
        )
        data = resp.data
        result: dict[str, Any] = {
            "id": data.id,
            "display_name": data.display_name,
            "availability_domain": data.availability_domain,
            "shape": data.shape,
            "lifecycle_state": str(getattr(data, "lifecycle_state", "PROVISIONING")),
        }
        if generated_password:
            result["login_user"] = inst.login_user
            result["login_password"] = generated_password
        return result

    def wait_and_get_instance_ips(
        self,
        instance_id: str,
        compartment_id: str,
        timeout_seconds: int = 180,
    ) -> dict[str, Any]:
        """Poll instance until RUNNING and retrieve primary VNIC IPs without raising."""
        self._ensure_initialized()
        deadline = time.monotonic() + max(10, int(timeout_seconds))
        lifecycle_state = "UNKNOWN"
        public_ip: str | None = None
        private_ip: str | None = None

        while True:
            try:
                inst = self._compute.get_instance(instance_id=instance_id).data
                lifecycle_state = str(getattr(inst, "lifecycle_state", "UNKNOWN"))
                if lifecycle_state == "RUNNING":
                    break
                if lifecycle_state in {"TERMINATING", "TERMINATED"}:
                    return {
                        "lifecycle_state": lifecycle_state,
                        "public_ip": None,
                        "private_ip": None,
                    }
            except Exception as exc:
                logger.warning("查询实例状态失败（忽略并继续等待）: %s", exc)

            if time.monotonic() >= deadline:
                logger.warning("等待实例 %s 进入 RUNNING 超时", instance_id)
                break
            time.sleep(5)

        try:
            vnic_attachments = self._compute.list_vnic_attachments(
                compartment_id=compartment_id,
                instance_id=instance_id,
            ).data
            attached = [
                a for a in vnic_attachments if getattr(a, "lifecycle_state", "") == "ATTACHED"
            ]
            target_attachment = attached[0] if attached else (
                vnic_attachments[0] if vnic_attachments else None
            )
            if target_attachment and getattr(target_attachment, "vnic_id", None):
                vnic = self._network.get_vnic(vnic_id=target_attachment.vnic_id).data
                public_ip = getattr(vnic, "public_ip", None)
                private_ip = getattr(vnic, "private_ip", None)
        except Exception as exc:
            logger.warning("查询实例 VNIC/IP 失败（仍将发送成功通知）: %s", exc)

        return {
            "lifecycle_state": lifecycle_state,
            "public_ip": public_ip,
            "private_ip": private_ip,
        }

    def terminate_instance(
        self, instance_id: str, preserve_boot_volume: bool = False
    ) -> None:
        """Submit asynchronous TerminateInstance request to OCI control plane."""
        self._ensure_initialized()
        self._compute.terminate_instance(
            instance_id=instance_id,
            preserve_boot_volume=bool(preserve_boot_volume),
        )
