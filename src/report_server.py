"""Zero-dependency HTTP webhook receiver for jump-host status pushes."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .bot_store import AccountStore

logger = logging.getLogger(__name__)

MAX_REPORT_BODY_BYTES = 32768


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_report(raw: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
    def _int(val: Any) -> int:
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            return 0

    def _float(val: Any) -> float:
        try:
            return max(0.0, float(val))
        except (TypeError, ValueError):
            return 0.0

    def _clean_completed(items_raw: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if isinstance(items_raw, list):
            for item in items_raw[:5]:
                if isinstance(item, dict):
                    out.append(
                        {
                            "id": str(item.get("id", ""))[:128],
                            "display_name": str(item.get("display_name", ""))[:128],
                            "shape": str(item.get("shape", ""))[:64],
                            "ocpus": _float(item.get("ocpus")),
                            "memory_in_gbs": _float(item.get("memory_in_gbs")),
                            "boot_volume_size_in_gbs": _int(item.get("boot_volume_size_in_gbs")),
                            "public_ip": str(item.get("public_ip", "") or "")[:64],
                            "lifecycle_state": str(item.get("lifecycle_state", ""))[:32],
                        }
                    )
        return out

    def _clean_pending(items_raw: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if isinstance(items_raw, list):
            for item in items_raw[:5]:
                if isinstance(item, dict):
                    out.append(
                        {
                            "display_name": str(item.get("display_name", ""))[:128],
                            "shape": str(item.get("shape", ""))[:64],
                            "ocpus": _float(item.get("ocpus")),
                            "memory_in_gbs": _float(item.get("memory_in_gbs")),
                            "boot_volume_size_in_gbs": _int(item.get("boot_volume_size_in_gbs")),
                            "active": bool(item.get("active", False)),
                        }
                    )
        return out

    completed_clean = _clean_completed(
        raw.get("completed_targets") if raw.get("completed_targets") is not None else raw.get("created_instances")
    )
    pending_clean = _clean_pending(raw.get("pending_targets"))

    return {
        "runner_name": str(binding.get("runner_name") or raw.get("runner_name") or "")[:128],
        "instance_id": str(binding.get("instance_id") or "")[:128],
        "source": "push",
        "status": str(raw.get("status", "RUNNING"))[:32].upper(),
        "current_target": str(raw.get("current_target", ""))[:128],
        "total_attempts": _int(raw.get("total_attempts")),
        "target_attempts": _int(raw.get("target_attempts")),
        "rate_limit_hits": _int(raw.get("rate_limit_hits")),
        "done_progress": str(raw.get("done_progress", ""))[:32],
        "last_status": str(raw.get("last_status", ""))[:200],
        "started_at": str(raw.get("started_at", ""))[:64],
        "updated_at": str(raw.get("updated_at", ""))[:64],
        "received_at": _utc_now_iso(),
        "created_instances": completed_clean,
        "completed_targets": completed_clean,
        "pending_targets": pending_clean,
    }


class StatusReportServer:
    """Runs a background ThreadingHTTPServer receiving authenticated jump-host pushes."""

    def __init__(
        self,
        store: AccountStore,
        host: str = "0.0.0.0",
        port: int = 18765,
        path: str = "/report",
    ) -> None:
        self.store = store
        self.host = host
        self.port = int(port)
        self.path = "/" + path.strip("/")
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def actual_port(self) -> int:
        if self._server is None:
            return self.port
        return int(self._server.server_address[1])

    def start(self) -> None:
        if self._server is not None:
            return
        store = self.store
        report_path = self.path

        class _Handler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                data = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.split("?", 1)[0] == "/health":
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if self.path.split("?", 1)[0] != report_path:
                    self._send_json(404, {"error": "not_found"})
                    return

                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                token = auth[7:].strip()
                binding = store.resolve_report_token(token)
                if not binding:
                    self._send_json(401, {"error": "invalid_token"})
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"error": "bad_content_length"})
                    return
                if length <= 0 or length > MAX_REPORT_BODY_BYTES:
                    self._send_json(413, {"error": "payload_too_large"})
                    return

                body = self.rfile.read(length)
                try:
                    raw = json.loads(body.decode("utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("not an object")
                except Exception:
                    self._send_json(400, {"error": "invalid_json"})
                    return

                record = _sanitize_report(raw, binding)
                runner_key = binding.get("instance_id") or binding.get("runner_name") or "default"
                store.save_live_status(
                    binding["owner_id"],
                    binding["account_name"],
                    runner_key,
                    record,
                )
                self._send_json(200, {"ok": True})

            def log_message(self, format: str, *args: Any) -> None:
                logger.debug("report_server: " + format, *args)

        self._server = ThreadingHTTPServer((self.host, self.port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="oci-report-server", daemon=True
        )
        self._thread.start()
        logger.info(
            "状态上报接收服务已启动: http://%s:%d%s",
            self.host,
            self.actual_port,
            self.path,
        )

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
