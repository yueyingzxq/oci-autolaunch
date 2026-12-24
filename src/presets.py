"""Always Free preset plans and quota validation rules for OCI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

ARM_SHAPE = "VM.Standard.A1.Flex"
AMD_FREE_SHAPE = "VM.Standard.E2.1.Micro"
FREE_SHAPES = {ARM_SHAPE, AMD_FREE_SHAPE}

MAX_FREE_INSTANCES = 2
MAX_FREE_ARM_OCPUS = 4.0
MAX_FREE_ARM_MEMORY_GB = 24.0
MAX_FREE_AMD_MICRO_COUNT = 2
MAX_FREE_STORAGE_GB = 200
MIN_BOOT_VOLUME_GB = 50


@dataclass(frozen=True)
class TargetSpec:
    display_name: str
    shape: str
    ocpus: float
    memory_in_gbs: float
    boot_volume_size_in_gbs: int


@dataclass(frozen=True)
class PresetPlan:
    key: str
    title: str
    description: str
    targets: tuple[TargetSpec, ...]


PRESETS: dict[str, PresetPlan] = {
    "arm_amd_default": PresetPlan(
        key="arm_amd_default",
        title="1×ARM(4C24G 150G) + 1×AMD(1C1G 50G)",
        description="默认推荐：打满 4C24G ARM + 1 台 AMD Micro，总盘 200GB。",
        targets=(
            TargetSpec("oci-arm-free", ARM_SHAPE, 4.0, 24.0, 150),
            TargetSpec("oci-amd-free", AMD_FREE_SHAPE, 1.0, 1.0, 50),
        ),
    ),
    "arm_only": PresetPlan(
        key="arm_only",
        title="1×ARM(4C24G 200G)",
        description="单台满配 ARM 实例，独享 200GB 启动卷。",
        targets=(
            TargetSpec("oci-arm-free", ARM_SHAPE, 4.0, 24.0, 200),
        ),
    ),
    "two_arm": PresetPlan(
        key="two_arm",
        title="2×ARM(2C12G 100G ×2)",
        description="拆分为两台均衡配置的 ARM 实例，总计 4C24G / 200GB。",
        targets=(
            TargetSpec("oci-arm-1", ARM_SHAPE, 2.0, 12.0, 100),
            TargetSpec("oci-arm-2", ARM_SHAPE, 2.0, 12.0, 100),
        ),
    ),
    "two_amd": PresetPlan(
        key="two_amd",
        title="2×AMD Micro(1C1G 50G ×2)",
        description="两台免费 AMD Micro 实例，总盘 100GB（剩余 100GB 可后用）。",
        targets=(
            TargetSpec("oci-amd-1", AMD_FREE_SHAPE, 1.0, 1.0, 50),
            TargetSpec("oci-amd-2", AMD_FREE_SHAPE, 1.0, 1.0, 50),
        ),
    ),
}


def get_preset(key: str) -> PresetPlan:
    if key not in PRESETS:
        raise ValueError(f"未知的预设方案: {key}（可选: {', '.join(PRESETS.keys())}）")
    return PRESETS[key]


def _get_attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def compute_remaining_targets(
    preset_targets: Sequence[TargetSpec],
    existing_free_instances: Sequence[Any],
) -> tuple[list[TargetSpec], list[str]]:
    """Filter out preset slots already fulfilled by existing Always Free instances.

    Returns (remaining_targets, skipped_notes).
    """
    available = list(existing_free_instances)
    consumed: set[int] = set()
    remaining: list[TargetSpec] = []
    skipped: list[str] = []

    for tgt in preset_targets:
        matched_idx: int | None = None
        for idx, inst in enumerate(available):
            if idx in consumed:
                continue
            shape = str(_get_attr(inst, "shape", ""))
            if shape != tgt.shape:
                continue
            if shape == AMD_FREE_SHAPE:
                matched_idx = idx
                break
            if shape == ARM_SHAPE:
                ocpus = float(_get_attr(inst, "ocpus", 0.0) or 0.0)
                mem = float(_get_attr(inst, "memory_in_gbs", 0.0) or 0.0)
                if ocpus + 1e-6 >= tgt.ocpus and mem + 1e-6 >= tgt.memory_in_gbs:
                    matched_idx = idx
                    break

        if matched_idx is not None:
            consumed.add(matched_idx)
            inst_name = str(_get_attr(available[matched_idx], "display_name", tgt.display_name))
            skipped.append(f"跳过 {tgt.display_name} ({tgt.shape})：已有免费实例 {inst_name}")
        else:
            remaining.append(tgt)

    return remaining, skipped


def validate_free_tier_targets(
    targets: Sequence[Any],
    existing_free_instances: Sequence[Any] | None = None,
    existing_free_storage_gb: int = 0,
) -> list[str]:
    """Validate planned Always Free targets against account-wide limits."""
    errors: list[str] = []
    existing = list(existing_free_instances or [])

    if not targets:
        errors.append("目标实例列表不能为空")
        return errors

    seen_names: set[str] = set()
    total_arm_ocpus = 0.0
    total_arm_mem = 0.0
    total_amd_count = 0
    planned_storage = 0

    for inst in existing:
        shape = str(_get_attr(inst, "shape", ""))
        if shape == ARM_SHAPE:
            total_arm_ocpus += float(_get_attr(inst, "ocpus", 0.0) or 0.0)
            total_arm_mem += float(_get_attr(inst, "memory_in_gbs", 0.0) or 0.0)
        elif shape == AMD_FREE_SHAPE:
            total_amd_count += 1

    for idx, t in enumerate(targets, start=1):
        name = str(_get_attr(t, "display_name", "")).strip()
        shape = str(_get_attr(t, "shape", "")).strip()
        ocpus = float(_get_attr(t, "ocpus", 0.0) or 0.0)
        mem = float(_get_attr(t, "memory_in_gbs", 0.0) or 0.0)
        disk = int(_get_attr(t, "boot_volume_size_in_gbs", 0) or 0)

        label = name or f"目标#{idx}"
        if name:
            if name in seen_names:
                errors.append(f"存在重复的目标实例名称: {name}")
            seen_names.add(name)

        if shape not in FREE_SHAPES:
            errors.append(
                f"{label} 使用了非 Always Free 规格 ({shape})，仅允许: {', '.join(sorted(FREE_SHAPES))}"
            )

        if disk < MIN_BOOT_VOLUME_GB:
            errors.append(
                f"{label} 启动卷大小 ({disk} GB) 不能小于 {MIN_BOOT_VOLUME_GB} GB"
            )
        planned_storage += disk

        if shape == ARM_SHAPE:
            if ocpus <= 0 or mem <= 0:
                errors.append(f"{label} 的 ARM OCPU/内存必须大于 0")
            total_arm_ocpus += ocpus
            total_arm_mem += mem
        elif shape == AMD_FREE_SHAPE:
            total_amd_count += 1

    total_count = len(existing) + len(targets)
    if total_count > MAX_FREE_INSTANCES:
        errors.append(
            f"免费实例总数超限: 已有 {len(existing)} 台 + 计划 {len(targets)} 台 = {total_count} 台"
            f"（上限 {MAX_FREE_INSTANCES} 台）"
        )

    if total_arm_ocpus > MAX_FREE_ARM_OCPUS + 1e-6:
        errors.append(
            f"ARM OCPU 总额超限: {total_arm_ocpus:g} > {MAX_FREE_ARM_OCPUS:g}"
        )
    if total_arm_mem > MAX_FREE_ARM_MEMORY_GB + 1e-6:
        errors.append(
            f"ARM 内存总额超限: {total_arm_mem:g} GB > {MAX_FREE_ARM_MEMORY_GB:g} GB"
        )
    if total_amd_count > MAX_FREE_AMD_MICRO_COUNT:
        errors.append(
            f"AMD Micro 总数超限: {total_amd_count} > {MAX_FREE_AMD_MICRO_COUNT}"
        )

    total_storage = int(existing_free_storage_gb) + planned_storage
    if total_storage > MAX_FREE_STORAGE_GB:
        errors.append(
            f"免费启动卷总存储超限: 已有 {int(existing_free_storage_gb)} GB + 计划 {planned_storage} GB = {total_storage} GB"
            f"（上限 {MAX_FREE_STORAGE_GB} GB）"
        )

    return errors
