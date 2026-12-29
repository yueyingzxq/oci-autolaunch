"""OCI API config parsing and PEM fingerprint verification utilities (jump-host side)."""

from __future__ import annotations

import hashlib

REQUIRED_OCI_KEYS = ("user", "fingerprint", "tenancy", "region")


def parse_oci_config_text(text: str) -> dict[str, str]:
    """Parse OCI [DEFAULT] config snippet into a dict and validate required fields."""
    values: dict[str, str] = {}
    in_default = False
    has_section_header = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            has_section_header = True
            in_default = line[1:-1].strip().upper() == "DEFAULT"
            continue
        if has_section_header and not in_default:
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "key_file":
                continue
            if "#" in v:
                v = v.split("#", 1)[0].strip()
            if k:
                values[k] = v

    missing = [k for k in REQUIRED_OCI_KEYS if not values.get(k)]
    if missing:
        raise ValueError(f"OCI 配置缺少必需字段: {', '.join(missing)}")
    return values


def verify_pem_matches_fingerprint(pem_bytes: bytes, expected_fingerprint: str) -> bool:
    """Verify an OCI API private key PEM matches the MD5 SPKI fingerprint in config."""
    try:
        from cryptography.hazmat.primitives import serialization
    except ImportError as exc:
        raise RuntimeError(
            "未安装 cryptography 库，请先执行: pip install -r requirements.txt"
        ) from exc

    key = serialization.load_pem_private_key(pem_bytes, password=None)
    der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    computed = ":".join(f"{b:02x}" for b in hashlib.md5(der).digest())
    return computed.lower() == expected_fingerprint.strip().lower()
