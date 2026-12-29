"""Configuration loading and validation for OCI Auto Launcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .presets import validate_free_tier_targets

VALID_SSH_KEY_PREFIXES = ("ssh-", "ecdsa-", "sk-")
VALID_LOGIN_MODES = ("ssh_key", "password", "both")
MIN_ALLOWED_INTERVAL_SECONDS = 30


@dataclass
class OciConfig:
    config_file: str = "~/.oci/config"
    profile: str = "DEFAULT"


@dataclass
class InstanceConfig:
    display_name: str = "oci-arm-free"
    compartment_id: str = ""
    availability_domains: list[str] = field(default_factory=list)
    subnet_id: str = ""
    image_id: str = ""
    auto_select_image: bool = False
    shape: str = "VM.Standard.A1.Flex"
    ocpus: float = 4.0
    memory_in_gbs: float = 24.0
    boot_volume_size_in_gbs: int = 50
    assign_public_ip: bool = True
    ssh_public_key_file: str = "~/.ssh/oci_vm_ed25519.pub"
    ssh_public_key: str = ""
    login_mode: str = "ssh_key"
    login_user: str = "ubuntu"
    login_password: str = ""
    ssh_private_key_file: str = ""


@dataclass
class RateLimitConfig:
    min_interval_seconds: int = 75
    max_interval_seconds: int = 115
    too_many_requests_base_backoff_seconds: int = 300
    too_many_requests_max_backoff_seconds: int = 3600
    max_consecutive_429_before_pause: int = 5
    transient_error_backoff_seconds: int = 180
    max_consecutive_unknown_errors: int = 5
    heartbeat_interval_hours: float = 24.0
    wait_for_public_ip_timeout_seconds: int = 180


@dataclass
class TelegramConfig:
    enabled: bool = True
    bot_token: str = ""
    chat_id: str = ""
    api_base: str = "https://api.telegram.org"


@dataclass
class RuntimeConfig:
    state_dir: str = "./state"
    log_file: str = "./logs/launcher.log"
    stop_if_instance_exists: bool = True
    self_terminate_on_complete: bool = False
    self_terminate_preserve_boot_volume: bool = False
    self_terminate_delay_seconds: int = 10
    self_terminate_oci_config_file: str = ""
    self_terminate_oci_profile: str = "DEFAULT"
    self_terminate_on_trial_expiry: bool = False
    trial_expiry_max_days: float = 29.5
    trial_expiry_buffer_hours: float = 12.0
    trial_expiry_min_credit: float = 5.0
    trial_expiry_check_interval_hours: float = 6.0


@dataclass
class ReportConfig:
    bot_url: str = ""
    webhook_url: str = ""
    token: str = ""
    node_name: str = ""
    runner_name: str = ""
    heartbeat_push_minutes: float = 30.0
    enable_oci_tags: bool = False
    report_every_attempts: int = 1

    @property
    def resolved_report_url(self) -> str:
        if self.bot_url:
            return f"{self.bot_url.rstrip('/')}/api/report"
        return self.webhook_url.strip()

    @property
    def resolved_bot_url(self) -> str:
        if self.bot_url:
            return self.bot_url.rstrip("/")
        url = self.webhook_url.strip().rstrip("/")
        for suffix in ("/api/report", "/report"):
            if url.endswith(suffix):
                return url[: -len(suffix)]
        return url


@dataclass
class AppConfig:
    oci: OciConfig = field(default_factory=OciConfig)
    instance: InstanceConfig = field(default_factory=InstanceConfig)
    targets: list[InstanceConfig] = field(default_factory=list)
    enforce_free_tier_limits: bool = False
    account_label: str = ""
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    report: ReportConfig = field(default_factory=ReportConfig)
    config_path: str = ""

    def effective_targets(self) -> list[InstanceConfig]:
        """Return queued target list if configured, otherwise [self.instance]."""
        return list(self.targets) if self.targets else [self.instance]


def _expand_path(raw: str, base_dir: Path | None = None) -> str:
    if not raw:
        return ""
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute() and base_dir is not None:
        return str((base_dir / expanded).resolve())
    return str(expanded)


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    val = data.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"配置项 '{key}' 必须是映射/对象")
    return val


def _parse_instance_config(
    raw: dict[str, Any],
    defaults: InstanceConfig | None = None,
) -> InstanceConfig:
    base = defaults or InstanceConfig()
    ads_raw = raw.get("availability_domains")
    if ads_raw is None:
        ads = list(base.availability_domains)
    elif isinstance(ads_raw, str):
        ads = [ads_raw.strip()] if ads_raw.strip() else []
    else:
        ads = [str(a).strip() for a in ads_raw if str(a).strip()]

    ssh_key_file_raw = raw.get("ssh_public_key_file")
    if ssh_key_file_raw is None:
        ssh_key_file = base.ssh_public_key_file
    else:
        ssh_key_file = _expand_path(str(ssh_key_file_raw))

    ssh_priv_raw = raw.get("ssh_private_key_file")
    if ssh_priv_raw is None:
        ssh_priv_file = base.ssh_private_key_file
    else:
        ssh_priv_file = _expand_path(str(ssh_priv_raw))

    return InstanceConfig(
        display_name=str(raw.get("display_name", base.display_name)).strip(),
        compartment_id=str(raw.get("compartment_id", base.compartment_id)).strip(),
        availability_domains=ads,
        subnet_id=str(raw.get("subnet_id", base.subnet_id)).strip(),
        image_id=str(raw.get("image_id", "" if "shape" in raw and defaults is not None else base.image_id)).strip(),
        auto_select_image=bool(raw.get("auto_select_image", base.auto_select_image)),
        shape=str(raw.get("shape", base.shape)).strip(),
        ocpus=float(raw.get("ocpus", base.ocpus)),
        memory_in_gbs=float(raw.get("memory_in_gbs", base.memory_in_gbs)),
        boot_volume_size_in_gbs=int(
            raw.get("boot_volume_size_in_gbs", base.boot_volume_size_in_gbs)
        ),
        assign_public_ip=bool(raw.get("assign_public_ip", base.assign_public_ip)),
        ssh_public_key_file=ssh_key_file,
        ssh_public_key=str(raw.get("ssh_public_key", base.ssh_public_key)).strip(),
        login_mode=str(raw.get("login_mode", base.login_mode)).strip().lower() or "ssh_key",
        login_user=str(raw.get("login_user", base.login_user)).strip() or "ubuntu",
        login_password=str(raw.get("login_password", base.login_password)),
        ssh_private_key_file=ssh_priv_file,
    )


def load_config(path: str) -> AppConfig:
    """Load YAML configuration from disk into an AppConfig instance."""
    cfg_path = Path(path).expanduser().resolve()
    if not cfg_path.is_file():
        raise FileNotFoundError(f"找不到配置文件: {cfg_path}")

    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ValueError("配置文件根节点必须是 YAML 映射")

    base_dir = cfg_path.parent
    oci_raw = _section(raw, "oci")
    inst_raw = _section(raw, "instance")
    rl_raw = _section(raw, "rate_limit")
    tg_raw = _section(raw, "telegram")
    rt_raw = _section(raw, "runtime")
    rep_raw = _section(raw, "report")

    oci_cfg = OciConfig(
        config_file=_expand_path(str(oci_raw.get("config_file", "~/.oci/config"))),
        profile=str(oci_raw.get("profile", "DEFAULT")).strip() or "DEFAULT",
    )

    inst_cfg = _parse_instance_config(inst_raw)

    targets: list[InstanceConfig] = []
    targets_raw = raw.get("targets")
    if targets_raw is not None:
        if not isinstance(targets_raw, list):
            raise ValueError("配置项 'targets' 必须是列表")
        for item in targets_raw:
            if not isinstance(item, dict):
                raise ValueError("targets 中的每一项必须是映射/对象")
            targets.append(_parse_instance_config(item, defaults=inst_cfg))

    rl_cfg = RateLimitConfig(
        min_interval_seconds=int(rl_raw.get("min_interval_seconds", 75)),
        max_interval_seconds=int(rl_raw.get("max_interval_seconds", 115)),
        too_many_requests_base_backoff_seconds=int(
            rl_raw.get("too_many_requests_base_backoff_seconds", 300)
        ),
        too_many_requests_max_backoff_seconds=int(
            rl_raw.get("too_many_requests_max_backoff_seconds", 3600)
        ),
        max_consecutive_429_before_pause=int(
            rl_raw.get("max_consecutive_429_before_pause", 5)
        ),
        transient_error_backoff_seconds=int(
            rl_raw.get("transient_error_backoff_seconds", 180)
        ),
        max_consecutive_unknown_errors=int(
            rl_raw.get("max_consecutive_unknown_errors", 5)
        ),
        heartbeat_interval_hours=float(rl_raw.get("heartbeat_interval_hours", 24)),
        wait_for_public_ip_timeout_seconds=int(
            rl_raw.get("wait_for_public_ip_timeout_seconds", 180)
        ),
    )

    tg_cfg = TelegramConfig(
        enabled=bool(tg_raw.get("enabled", True)),
        bot_token=str(tg_raw.get("bot_token", "")).strip(),
        chat_id=str(tg_raw.get("chat_id", "")).strip(),
        api_base=str(tg_raw.get("api_base", "https://api.telegram.org")).strip().rstrip("/"),
    )

    rt_cfg = RuntimeConfig(
        state_dir=_expand_path(str(rt_raw.get("state_dir", "./state")), base_dir=base_dir),
        log_file=_expand_path(str(rt_raw.get("log_file", "./logs/launcher.log")), base_dir=base_dir),
        stop_if_instance_exists=bool(rt_raw.get("stop_if_instance_exists", True)),
        self_terminate_on_complete=bool(rt_raw.get("self_terminate_on_complete", False)),
        self_terminate_preserve_boot_volume=bool(
            rt_raw.get("self_terminate_preserve_boot_volume", False)
        ),
        self_terminate_delay_seconds=max(
            0, int(rt_raw.get("self_terminate_delay_seconds", 10))
        ),
        self_terminate_oci_config_file=(
            _expand_path(
                str(rt_raw.get("self_terminate_oci_config_file", "") or "").strip(),
                base_dir=base_dir,
            )
            if str(rt_raw.get("self_terminate_oci_config_file", "") or "").strip()
            else ""
        ),
        self_terminate_oci_profile=(
            str(rt_raw.get("self_terminate_oci_profile", "DEFAULT") or "DEFAULT").strip()
        ),
        self_terminate_on_trial_expiry=bool(
            rt_raw.get("self_terminate_on_trial_expiry", False)
        ),
        trial_expiry_max_days=max(
            1.0, min(29.9, float(rt_raw.get("trial_expiry_max_days", 29.5)))
        ),
        trial_expiry_buffer_hours=max(
            0.0, float(rt_raw.get("trial_expiry_buffer_hours", 12.0))
        ),
        trial_expiry_min_credit=max(
            0.0, float(rt_raw.get("trial_expiry_min_credit", 5.0))
        ),
        trial_expiry_check_interval_hours=max(
            0.5, float(rt_raw.get("trial_expiry_check_interval_hours", 6.0))
        ),
    )

    raw_bot_url = str(rep_raw.get("bot_url", "") or "").strip().rstrip("/")
    raw_webhook = str(rep_raw.get("webhook_url", "") or "").strip()
    if not raw_bot_url and raw_webhook:
        norm = raw_webhook.rstrip("/")
        for suffix in ("/api/report", "/report"):
            if norm.endswith(suffix):
                raw_bot_url = norm[: -len(suffix)]
                break
        else:
            raw_bot_url = norm
    node_name = str(
        rep_raw.get("node_name") or rep_raw.get("runner_name") or ""
    ).strip()

    rep_cfg = ReportConfig(
        bot_url=raw_bot_url,
        webhook_url=raw_webhook,
        token=str(rep_raw.get("token", "")).strip(),
        node_name=node_name,
        runner_name=node_name,
        heartbeat_push_minutes=float(rep_raw.get("heartbeat_push_minutes", 30.0)),
        enable_oci_tags=bool(rep_raw.get("enable_oci_tags", False)),
        report_every_attempts=max(0, int(rep_raw.get("report_every_attempts", 1))),
    )

    return AppConfig(
        oci=oci_cfg,
        instance=inst_cfg,
        targets=targets,
        enforce_free_tier_limits=bool(raw.get("enforce_free_tier_limits", False)),
        account_label=str(raw.get("account_label", "")).strip(),
        rate_limit=rl_cfg,
        telegram=tg_cfg,
        runtime=rt_cfg,
        report=rep_cfg,
        config_path=str(cfg_path),
    )


def resolve_ssh_public_key(cfg: InstanceConfig) -> str:
    """Return a validated SSH public key string from inline config or key file."""
    key = (cfg.ssh_public_key or "").strip()
    if not key:
        if not cfg.ssh_public_key_file:
            raise ValueError("未配置 ssh_public_key 或 ssh_public_key_file")
        key_path = Path(cfg.ssh_public_key_file).expanduser()
        if not key_path.is_file():
            raise FileNotFoundError(f"SSH 公钥文件不存在: {key_path}")
        key = key_path.read_text(encoding="utf-8").strip()

    if not key:
        raise ValueError("SSH 公钥内容为空")

    first_line = key.splitlines()[0].strip()
    if not first_line.startswith(VALID_SSH_KEY_PREFIXES):
        raise ValueError(
            "SSH 公钥格式无效，需以 ssh- / ecdsa- / sk- 开头（请勿填写私钥文件）"
        )
    return first_line


def _validate_single_target(
    inst: InstanceConfig,
    prefix: str,
    require_instance_ids: bool,
) -> list[str]:
    errors: list[str] = []
    if inst.boot_volume_size_in_gbs < 50:
        errors.append(
            f"{prefix}.boot_volume_size_in_gbs ({inst.boot_volume_size_in_gbs}) 不能小于 50 GB"
        )
    if not inst.shape:
        errors.append(f"{prefix}.shape 不能为空")
    elif inst.shape.endswith(".Flex"):
        if inst.ocpus <= 0:
            errors.append(f"Flex 规格的 {prefix}.ocpus 必须大于 0")
        if inst.memory_in_gbs <= 0:
            errors.append(f"Flex 规格的 {prefix}.memory_in_gbs 必须大于 0")

    if inst.login_mode not in VALID_LOGIN_MODES:
        errors.append(
            f"{prefix}.login_mode ({inst.login_mode}) 无效，可选值: {', '.join(VALID_LOGIN_MODES)}"
        )

    if require_instance_ids:
        if not inst.display_name:
            errors.append(f"{prefix}.display_name 不能为空")
        if not inst.compartment_id:
            errors.append(f"{prefix}.compartment_id 不能为空（可先运行 --discover 获取）")
        if not inst.subnet_id:
            errors.append(f"{prefix}.subnet_id 不能为空（可先运行 --discover 获取）")
        if not inst.image_id and not inst.auto_select_image:
            errors.append(f"{prefix}.image_id 不能为空（可先运行 --discover 获取）")
        try:
            resolve_ssh_public_key(inst)
        except Exception as exc:
            errors.append(f"{prefix} SSH 公钥无效: {exc}")

    return errors


def validate_config(cfg: AppConfig, require_instance_ids: bool = True) -> list[str]:
    """Validate configuration and return a list of human-readable error strings."""
    errors: list[str] = []
    rl = cfg.rate_limit

    if rl.min_interval_seconds < MIN_ALLOWED_INTERVAL_SECONDS:
        errors.append(
            f"rate_limit.min_interval_seconds ({rl.min_interval_seconds}) 过小，"
            f"为防止触发风控，硬性下限为 {MIN_ALLOWED_INTERVAL_SECONDS} 秒"
        )
    if rl.max_interval_seconds < rl.min_interval_seconds:
        errors.append(
            "rate_limit.max_interval_seconds 必须大于或等于 min_interval_seconds"
        )
    if rl.too_many_requests_base_backoff_seconds <= 0:
        errors.append("rate_limit.too_many_requests_base_backoff_seconds 必须大于 0")
    if rl.too_many_requests_max_backoff_seconds < rl.too_many_requests_base_backoff_seconds:
        errors.append(
            "rate_limit.too_many_requests_max_backoff_seconds 必须大于或等于 base_backoff_seconds"
        )
    if rl.max_consecutive_429_before_pause < 1:
        errors.append("rate_limit.max_consecutive_429_before_pause 必须至少为 1")
    if rl.transient_error_backoff_seconds < 10:
        errors.append("rate_limit.transient_error_backoff_seconds 建议至少为 10 秒")
    if rl.max_consecutive_unknown_errors < 1:
        errors.append("rate_limit.max_consecutive_unknown_errors 必须至少为 1")
    if rl.heartbeat_interval_hours < 0:
        errors.append("rate_limit.heartbeat_interval_hours 不能为负数")
    if rl.wait_for_public_ip_timeout_seconds < 10:
        errors.append("rate_limit.wait_for_public_ip_timeout_seconds 必须至少为 10 秒")

    targets = cfg.effective_targets()
    if cfg.targets:
        for i, tgt in enumerate(targets, start=1):
            errors.extend(
                _validate_single_target(tgt, f"targets[{i - 1}]", require_instance_ids)
            )
    else:
        errors.extend(
            _validate_single_target(cfg.instance, "instance", require_instance_ids)
        )

    if cfg.enforce_free_tier_limits:
        errors.extend(validate_free_tier_targets(targets))

    if (
        (
            cfg.runtime.self_terminate_on_complete
            or cfg.runtime.self_terminate_on_trial_expiry
        )
        and cfg.runtime.self_terminate_oci_config_file
        and not Path(cfg.runtime.self_terminate_oci_config_file).expanduser().is_file()
    ):
        errors.append(
            "runtime.self_terminate_oci_config_file 不存在: "
            f"{cfg.runtime.self_terminate_oci_config_file}"
        )

    has_relay = bool(cfg.report.resolved_bot_url and cfg.report.token)
    if cfg.telegram.enabled:
        if not cfg.telegram.bot_token:
            errors.append("telegram.enabled=true 时 telegram.bot_token 不能为空")
        if not cfg.telegram.chat_id:
            errors.append("telegram.enabled=true 时 telegram.chat_id 不能为空")
    elif not has_relay:
        # Allow running with neither telegram nor relay if user explicitly disables notifications
        pass

    return errors
