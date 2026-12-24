"""Multi-user isolated credential, authorization, and runner-VM store for the Telegram Bot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OWNER_ID_RE = re.compile(r"^[0-9]{1,20}$")
ACCOUNT_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
REQUIRED_OCI_KEYS = ("user", "fingerprint", "tenancy", "region")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_owner_id(owner_id: int | str) -> str:
    cleaned = str(owner_id).strip()
    if not OWNER_ID_RE.match(cleaned):
        raise ValueError(f"非法的用户 ID: {owner_id}")
    return cleaned


def validate_account_name(name: str) -> str:
    cleaned = name.strip()
    if not ACCOUNT_NAME_RE.match(cleaned):
        raise ValueError(
            "账号别名只能包含字母、数字、下划线或连字符，长度 1~32 位"
        )
    return cleaned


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
            "未安装 cryptography 库，请先执行: pip install -r requirements-bot.txt"
        ) from exc

    key = serialization.load_pem_private_key(pem_bytes, password=None)
    der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    computed = ":".join(f"{b:02x}" for b in hashlib.md5(der).digest())
    return computed.lower() == expected_fingerprint.strip().lower()


def _chmod_safe(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _atomic_write_json(path: Path, data: Any) -> None:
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


class AccountStore:
    """Manages per-user isolated directories under <data_dir>/users/<owner_id>/accounts/<name>/."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.users_dir = self.data_dir / "users"
        self.users_file = self.data_dir / "users.json"
        self.tokens_file = self.data_dir / "report_tokens.json"
        self.users_dir.mkdir(parents=True, exist_ok=True)
        _chmod_safe(self.data_dir, 0o700)
        _chmod_safe(self.users_dir, 0o700)

    # --- Dynamic user authorization ---
    def list_granted_users(self) -> dict[str, dict[str, Any]]:
        if not self.users_file.is_file():
            return {}
        try:
            data = json.loads(self.users_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def grant_user(
        self, user_id: int | str, granted_by: int | str, label: str = ""
    ) -> dict[str, Any]:
        uid = validate_owner_id(user_id)
        by = validate_owner_id(granted_by)
        users = self.list_granted_users()
        entry = {
            "user_id": int(uid),
            "label": label.strip(),
            "granted_by": int(by),
            "granted_at": _utc_now_iso(),
        }
        users[uid] = entry
        _atomic_write_json(self.users_file, users)
        _chmod_safe(self.users_file, 0o600)
        return entry

    def revoke_user(self, user_id: int | str) -> bool:
        uid = validate_owner_id(user_id)
        users = self.list_granted_users()
        if uid not in users:
            return False
        del users[uid]
        _atomic_write_json(self.users_file, users)
        _chmod_safe(self.users_file, 0o600)
        return True

    def is_user_authorized(
        self,
        user_id: int | str,
        admin_ids: set[int],
        static_allowed_ids: set[int],
    ) -> bool:
        try:
            uid_str = validate_owner_id(user_id)
        except ValueError:
            return False
        uid_int = int(uid_str)
        if uid_int in admin_ids or uid_int in static_allowed_ids:
            return True
        return uid_str in self.list_granted_users()

    # --- Per-user isolated paths ---
    def _user_accounts_dir(self, owner_id: int | str) -> Path:
        uid = validate_owner_id(owner_id)
        acc_root = (self.users_dir / uid / "accounts").resolve()
        if self.users_dir not in acc_root.parents:
            raise ValueError("非法用户目录路径")
        return acc_root

    def _account_dir(self, owner_id: int | str, name: str) -> Path:
        acc_root = self._user_accounts_dir(owner_id)
        safe = validate_account_name(name)
        acc_dir = (acc_root / safe).resolve()
        if acc_root not in acc_dir.parents:
            raise ValueError("非法账号路径")
        return acc_dir

    # --- Account CRUD ---
    def save_account(
        self,
        owner_id: int | str,
        name: str,
        oci_config_text: str,
        pem_bytes: bytes,
        verify_fingerprint: bool = True,
    ) -> dict[str, Any]:
        uid = validate_owner_id(owner_id)
        safe_name = validate_account_name(name)
        parsed = parse_oci_config_text(oci_config_text)
        if verify_fingerprint and not verify_pem_matches_fingerprint(
            pem_bytes, parsed["fingerprint"]
        ):
            raise ValueError("API 私钥 (.pem) 与配置中的 fingerprint 不匹配！")

        acc_dir = self._account_dir(uid, safe_name)
        acc_dir.mkdir(parents=True, exist_ok=True)
        _chmod_safe(acc_dir.parent.parent, 0o700)
        _chmod_safe(acc_dir.parent, 0o700)
        _chmod_safe(acc_dir, 0o700)

        pem_path = acc_dir / "api_key.pem"
        pem_path.write_bytes(pem_bytes)
        _chmod_safe(pem_path, 0o600)

        norm_cfg = (
            "[DEFAULT]\n"
            f"user={parsed['user']}\n"
            f"fingerprint={parsed['fingerprint']}\n"
            f"tenancy={parsed['tenancy']}\n"
            f"region={parsed['region']}\n"
            f"key_file={pem_path}\n"
        )
        cfg_path = acc_dir / "oci_config"
        cfg_path.write_text(norm_cfg, encoding="utf-8")
        _chmod_safe(cfg_path, 0o600)

        meta = {
            "owner_id": uid,
            "name": safe_name,
            "region": parsed["region"],
            "tenancy": parsed["tenancy"],
            "user": parsed["user"],
            "fingerprint": parsed["fingerprint"],
            "created_at": _utc_now_iso(),
        }
        _atomic_write_json(acc_dir / "meta.json", meta)
        runners_path = acc_dir / "runners.json"
        if not runners_path.exists():
            _atomic_write_json(runners_path, [])
        return meta

    def get_account(self, owner_id: int | str, name: str) -> dict[str, Any]:
        acc_dir = self._account_dir(owner_id, name)
        meta_path = acc_dir / "meta.json"
        cfg_path = acc_dir / "oci_config"
        pem_path = acc_dir / "api_key.pem"
        if not meta_path.is_file() or not cfg_path.is_file() or not pem_path.is_file():
            raise FileNotFoundError(f"账号不存在或文件不完整: {name}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return {
            **meta,
            "dir": str(acc_dir),
            "oci_config_path": str(cfg_path),
            "oci_config_text": cfg_path.read_text(encoding="utf-8"),
            "pem_path": str(pem_path),
            "pem_text": pem_path.read_text(encoding="utf-8"),
        }

    def list_accounts(self, owner_id: int | str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        acc_root = self._user_accounts_dir(owner_id)
        if not acc_root.is_dir():
            return results
        for child in sorted(acc_root.iterdir()):
            meta_path = child / "meta.json"
            if child.is_dir() and meta_path.is_file():
                try:
                    results.append(json.loads(meta_path.read_text(encoding="utf-8")))
                except Exception:
                    continue
        return results

    def count_user_accounts(self, owner_id: int | str) -> int:
        try:
            return len(self.list_accounts(owner_id))
        except ValueError:
            return 0

    def delete_account(self, owner_id: int | str, name: str) -> bool:
        acc_dir = self._account_dir(owner_id, name)
        if not acc_dir.exists():
            return False
        self.revoke_runner_tokens(owner_id, name)
        shutil.rmtree(acc_dir)
        return True

    # --- Push report token registry (SHA-256 hashed) & local live status ---
    def _load_tokens(self) -> dict[str, dict[str, Any]]:
        if not self.tokens_file.is_file():
            return {}
        try:
            data = json.loads(self.tokens_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def register_report_token(
        self,
        token: str,
        owner_id: int | str,
        account_name: str,
        runner_name: str,
        instance_id: str = "",
    ) -> None:
        uid = validate_owner_id(owner_id)
        safe_acc = validate_account_name(account_name)
        tokens = self._load_tokens()
        tokens[self._hash_token(token)] = {
            "owner_id": uid,
            "account_name": safe_acc,
            "runner_name": runner_name,
            "instance_id": instance_id,
            "created_at": _utc_now_iso(),
        }
        _atomic_write_json(self.tokens_file, tokens)
        _chmod_safe(self.tokens_file, 0o600)

    def resolve_report_token(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        return self._load_tokens().get(self._hash_token(token))

    def revoke_runner_tokens(
        self,
        owner_id: int | str,
        account_name: str,
        instance_id: str = "",
        runner_name: str = "",
    ) -> int:
        uid = validate_owner_id(owner_id)
        safe_acc = validate_account_name(account_name)
        tokens = self._load_tokens()
        kept: dict[str, dict[str, Any]] = {}
        removed = 0
        for th, rec in tokens.items():
            same_acc = rec.get("owner_id") == uid and rec.get("account_name") == safe_acc
            match_runner = (
                (not instance_id and not runner_name)
                or (instance_id and rec.get("instance_id") == instance_id)
                or (runner_name and rec.get("runner_name") == runner_name)
            )
            if same_acc and match_runner:
                removed += 1
            else:
                kept[th] = rec
        if removed:
            _atomic_write_json(self.tokens_file, kept)
            _chmod_safe(self.tokens_file, 0o600)
        return removed

    def save_live_status(
        self,
        owner_id: int | str,
        account_name: str,
        runner_key: str,
        payload: dict[str, Any],
    ) -> None:
        acc_dir = self._account_dir(owner_id, account_name)
        status_path = acc_dir / "live_status.json"
        data: dict[str, Any] = {}
        if status_path.is_file():
            try:
                loaded = json.loads(status_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        data[str(runner_key)] = payload
        _atomic_write_json(status_path, data)
        _chmod_safe(status_path, 0o600)

    def get_live_statuses(
        self, owner_id: int | str, account_name: str
    ) -> dict[str, dict[str, Any]]:
        acc_dir = self._account_dir(owner_id, account_name)
        status_path = acc_dir / "live_status.json"
        if not status_path.is_file():
            return {}
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}

    # --- Runner tracking ---
    def add_runner(
        self, owner_id: int | str, account_name: str, record: dict[str, Any]
    ) -> None:
        uid = validate_owner_id(owner_id)
        acc_dir = self._account_dir(uid, account_name)
        runners_path = acc_dir / "runners.json"
        runners: list[dict[str, Any]] = []
        if runners_path.is_file():
            runners = json.loads(runners_path.read_text(encoding="utf-8"))
        entry = {
            **record,
            "owner_id": uid,
            "account_name": account_name,
            "recorded_at": record.get("recorded_at") or _utc_now_iso(),
            "status": record.get("status") or "ACTIVE",
        }
        runners.append(entry)
        _atomic_write_json(runners_path, runners)

    def list_runners(
        self, owner_id: int | str, account_name: str | None = None
    ) -> list[dict[str, Any]]:
        if account_name:
            acc_dir = self._account_dir(owner_id, account_name)
            runners_path = acc_dir / "runners.json"
            if not runners_path.is_file():
                return []
            return json.loads(runners_path.read_text(encoding="utf-8"))

        all_runners: list[dict[str, Any]] = []
        for acc in self.list_accounts(owner_id):
            all_runners.extend(self.list_runners(owner_id, acc["name"]))
        return all_runners

    def mark_runner_terminated(
        self, owner_id: int | str, account_name: str, instance_id: str
    ) -> bool:
        acc_dir = self._account_dir(owner_id, account_name)
        runners_path = acc_dir / "runners.json"
        if not runners_path.is_file():
            return False
        runners = json.loads(runners_path.read_text(encoding="utf-8"))
        updated = False
        for r in runners:
            if r.get("instance_id") == instance_id:
                r["status"] = "TERMINATED"
                r["terminated_at"] = _utc_now_iso()
                updated = True
        if updated:
            _atomic_write_json(runners_path, runners)
            self.revoke_runner_tokens(owner_id, account_name, instance_id=instance_id)
        return updated
