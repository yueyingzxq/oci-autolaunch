"""Zero-OCI multi-user isolated node & authorization store for the pure-monitor Telegram Bot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OWNER_ID_RE = re.compile(r"^[0-9]{1,20}$")
NODE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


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


def validate_owner_id(owner_id: int | str) -> str:
    cleaned = str(owner_id).strip()
    if not OWNER_ID_RE.match(cleaned):
        raise ValueError(f"非法的用户 ID: {owner_id}")
    return cleaned


def validate_node_name(name: str) -> str:
    cleaned = name.strip()
    if not NODE_NAME_RE.match(cleaned):
        raise ValueError("节点别名只能包含字母、数字、下划线或连字符，长度 1~32 位")
    return cleaned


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


class NodeStore:
    """Stores strictly monitor metadata & SHA-256 hashed node tokens. Never stores OCI credentials."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.users_dir = self.data_dir / "users"
        self.users_file = self.data_dir / "users.json"
        self.tokens_file = self.data_dir / "node_tokens.json"
        self.users_dir.mkdir(parents=True, exist_ok=True)
        _chmod_safe(self.data_dir, 0o700)
        _chmod_safe(self.users_dir, 0o700)

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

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

    # --- Token registry ---
    def _load_tokens(self) -> dict[str, dict[str, Any]]:
        if not self.tokens_file.is_file():
            return {}
        try:
            data = json.loads(self.tokens_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _revoke_node_tokens(self, owner_id: str, node_name: str) -> int:
        tokens = self._load_tokens()
        kept: dict[str, dict[str, Any]] = {}
        removed = 0
        for th, rec in tokens.items():
            if rec.get("owner_id") == owner_id and rec.get("node_name") == node_name:
                removed += 1
            else:
                kept[th] = rec
        if removed:
            _atomic_write_json(self.tokens_file, kept)
            _chmod_safe(self.tokens_file, 0o600)
        return removed

    def _register_token(self, token: str, owner_id: str, node_name: str) -> None:
        tokens = self._load_tokens()
        tokens[self._hash_token(token)] = {
            "owner_id": owner_id,
            "node_name": node_name,
            "created_at": _utc_now_iso(),
        }
        _atomic_write_json(self.tokens_file, tokens)
        _chmod_safe(self.tokens_file, 0o600)

    def resolve_token(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        return self._load_tokens().get(self._hash_token(token))

    # --- Per-user isolated node paths ---
    def _user_nodes_dir(self, owner_id: int | str) -> Path:
        uid = validate_owner_id(owner_id)
        nd = (self.users_dir / uid / "nodes").resolve()
        if self.users_dir not in nd.parents:
            raise ValueError("非法用户目录路径")
        return nd

    def _node_file(self, owner_id: int | str, node_name: str) -> Path:
        nd = self._user_nodes_dir(owner_id)
        safe = validate_node_name(node_name)
        fp = (nd / f"{safe}.json").resolve()
        if nd not in fp.parents:
            raise ValueError("非法节点路径")
        return fp

    # --- Node CRUD ---
    def create_node(
        self, owner_id: int | str, node_name: str, token: str
    ) -> dict[str, Any]:
        uid = validate_owner_id(owner_id)
        safe_name = validate_node_name(node_name)
        fp = self._node_file(uid, safe_name)
        if fp.exists():
            raise ValueError(f"节点 {safe_name} 已存在，请换一个别名或先移除旧节点")

        fp.parent.mkdir(parents=True, exist_ok=True)
        _chmod_safe(fp.parent.parent, 0o700)
        _chmod_safe(fp.parent, 0o700)

        record = {
            "owner_id": uid,
            "node_name": safe_name,
            "created_at": _utc_now_iso(),
            "status": "PENDING_SETUP",
            "current_target": "",
            "total_attempts": 0,
            "target_attempts": 0,
            "arm_attempts": 0,
            "amd_attempts": 0,
            "rate_limit_hits": 0,
            "done_progress": "",
            "last_status": "",
            "started_at": "",
            "account_created_at": "",
            "updated_at": "",
            "received_at": "",
            "completed_targets": [],
            "pending_targets": [],
            "offline_alerted": False,
        }
        _atomic_write_json(fp, record)
        _chmod_safe(fp, 0o600)
        self._register_token(token, uid, safe_name)
        return record

    def rotate_node_token(
        self, owner_id: int | str, node_name: str, new_token: str
    ) -> dict[str, Any]:
        uid = validate_owner_id(owner_id)
        safe_name = validate_node_name(node_name)
        node = self.get_node(uid, safe_name)
        self._revoke_node_tokens(uid, safe_name)
        self._register_token(new_token, uid, safe_name)
        return node

    def get_node(self, owner_id: int | str, node_name: str) -> dict[str, Any]:
        fp = self._node_file(owner_id, node_name)
        if not fp.is_file():
            raise FileNotFoundError(f"节点不存在: {node_name}")
        return json.loads(fp.read_text(encoding="utf-8"))

    def list_nodes(self, owner_id: int | str) -> list[dict[str, Any]]:
        nd = self._user_nodes_dir(owner_id)
        if not nd.is_dir():
            return []
        results: list[dict[str, Any]] = []
        for fp in sorted(nd.glob("*.json")):
            try:
                results.append(json.loads(fp.read_text(encoding="utf-8")))
            except Exception:
                continue
        return results

    def count_user_nodes(self, owner_id: int | str) -> int:
        try:
            return len(self.list_nodes(owner_id))
        except ValueError:
            return 0

    def delete_node(self, owner_id: int | str, node_name: str) -> bool:
        uid = validate_owner_id(owner_id)
        safe_name = validate_node_name(node_name)
        fp = self._node_file(uid, safe_name)
        self._revoke_node_tokens(uid, safe_name)
        if not fp.exists():
            return False
        fp.unlink()
        return True

    def update_node_report(
        self,
        owner_id: int | str,
        node_name: str,
        report_data: dict[str, Any],
    ) -> dict[str, Any]:
        uid = validate_owner_id(owner_id)
        safe_name = validate_node_name(node_name)
        fp = self._node_file(uid, safe_name)
        try:
            node = json.loads(fp.read_text(encoding="utf-8")) if fp.is_file() else {}
        except Exception:
            node = {}

        node.update(
            {
                "owner_id": uid,
                "node_name": safe_name,
                "created_at": node.get("created_at") or _utc_now_iso(),
                "status": report_data.get("status", "RUNNING"),
                "current_target": report_data.get("current_target", ""),
                "total_attempts": int(report_data.get("total_attempts", 0) or 0),
                "target_attempts": int(report_data.get("target_attempts", 0) or 0),
                "arm_attempts": int(report_data.get("arm_attempts", 0) or 0),
                "amd_attempts": int(report_data.get("amd_attempts", 0) or 0),
                "rate_limit_hits": int(report_data.get("rate_limit_hits", 0) or 0),
                "done_progress": report_data.get("done_progress", ""),
                "last_status": report_data.get("last_status", ""),
                "started_at": report_data.get("started_at") or node.get("started_at", ""),
                "account_created_at": report_data.get("account_created_at") or node.get("account_created_at", ""),
                "updated_at": report_data.get("updated_at", ""),
                "received_at": report_data.get("received_at") or _utc_now_iso(),
                "completed_targets": list(report_data.get("completed_targets") or []),
                "pending_targets": list(report_data.get("pending_targets") or []),
                "offline_alerted": False,
            }
        )
        _atomic_write_json(fp, node)
        _chmod_safe(fp, 0o600)
        return node

    def find_stale_running_nodes(
        self,
        offline_minutes: float,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        now = now_utc or _utc_now()
        stale: list[dict[str, Any]] = []
        if not self.users_dir.is_dir():
            return stale
        for user_dir in self.users_dir.iterdir():
            nd = user_dir / "nodes"
            if not nd.is_dir():
                continue
            for fp in nd.glob("*.json"):
                try:
                    node = json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if node.get("status") not in ("RUNNING", "RATE_LIMITED"):
                    continue
                if node.get("offline_alerted"):
                    continue
                recv = _parse_iso_utc(node.get("received_at"))
                if not recv:
                    continue
                age_minutes = (now - recv).total_seconds() / 60.0
                if age_minutes >= offline_minutes:
                    node["age_minutes"] = age_minutes
                    stale.append(node)
        return stale

    def mark_offline_alerted(self, owner_id: int | str, node_name: str) -> None:
        fp = self._node_file(owner_id, node_name)
        if not fp.is_file():
            return
        node = json.loads(fp.read_text(encoding="utf-8"))
        node["offline_alerted"] = True
        _atomic_write_json(fp, node)
        _chmod_safe(fp, 0o600)
