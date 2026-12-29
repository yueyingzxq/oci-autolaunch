"""Zero-dependency HTTP server receiving node telemetry pushes and in-memory Telegram relays."""

from __future__ import annotations

import base64
import json
import logging
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .bot_store import NodeStore

logger = logging.getLogger(__name__)

MAX_REPORT_BODY_BYTES = 32768
MAX_NOTIFY_BODY_BYTES = 131072


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_report(raw: dict[str, Any]) -> dict[str, Any]:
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
                            "attempts": _int(item.get("attempts")),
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
                            "attempts": _int(item.get("attempts")),
                        }
                    )
        return out

    completed_clean = _clean_completed(
        raw.get("completed_targets")
        if raw.get("completed_targets") is not None
        else raw.get("created_instances")
    )
    pending_clean = _clean_pending(raw.get("pending_targets"))

    arm_attempts = _int(raw.get("arm_attempts"))
    amd_attempts = _int(raw.get("amd_attempts"))
    if raw.get("arm_attempts") is None and raw.get("amd_attempts") is None:
        for item in completed_clean + pending_clean:
            cnt = _int(item.get("attempts"))
            sh = str(item.get("shape", "") or "").upper()
            if ".A1." in sh or ".A2." in sh or "ARM" in sh:
                arm_attempts += cnt
            elif sh:
                amd_attempts += cnt

    return {
        "status": str(raw.get("status", "RUNNING"))[:32].upper(),
        "current_target": str(raw.get("current_target", ""))[:128],
        "total_attempts": _int(raw.get("total_attempts")),
        "target_attempts": _int(raw.get("target_attempts")),
        "arm_attempts": arm_attempts,
        "amd_attempts": amd_attempts,
        "rate_limit_hits": _int(raw.get("rate_limit_hits")),
        "done_progress": str(raw.get("done_progress", ""))[:32],
        "last_status": str(raw.get("last_status", ""))[:200],
        "started_at": str(raw.get("started_at", ""))[:64],
        "account_created_at": str(raw.get("account_created_at", "") or "")[:64],
        "updated_at": str(raw.get("updated_at", ""))[:64],
        "received_at": _utc_now_iso(),
        "completed_targets": completed_clean,
        "pending_targets": pending_clean,
    }


class StatusReportServer:
    """Background ThreadingHTTPServer handling /health, /api/report, and /api/notify."""

    def __init__(
        self,
        store: NodeStore,
        host: str = "127.0.0.1",
        port: int = 18765,
        notify_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.store = store
        self.host = host
        self.port = int(port)
        self.notify_callback = notify_callback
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
        notify_cb = self.notify_callback

        class _Handler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                data = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _auth_binding(self) -> dict[str, Any] | None:
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    self._send_json(401, {"error": "unauthorized"})
                    return None
                token = auth[7:].strip()
                binding = store.resolve_token(token)
                if not binding:
                    self._send_json(401, {"error": "invalid_token"})
                    return None
                return binding

            def _read_json(self, max_bytes: int) -> dict[str, Any] | None:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"error": "bad_content_length"})
                    return None
                if length <= 0 or length > max_bytes:
                    self._send_json(413, {"error": "payload_too_large"})
                    return None
                body = self.rfile.read(length)
                try:
                    raw = json.loads(body.decode("utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("not an object")
                    return raw
                except Exception:
                    self._send_json(400, {"error": "invalid_json"})
                    return None

            def do_GET(self) -> None:  # noqa: N802
                if self.path.split("?", 1)[0] == "/health":
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                route = self.path.split("?", 1)[0]
                if route in ("/api/report", "/report"):
                    binding = self._auth_binding()
                    if not binding:
                        return
                    raw = self._read_json(MAX_REPORT_BODY_BYTES)
                    if raw is None:
                        return
                    record = _sanitize_report(raw)
                    store.update_node_report(
                        binding["owner_id"], binding["node_name"], record
                    )
                    self._send_json(200, {"ok": True})
                    return

                if route == "/api/notify":
                    binding = self._auth_binding()
                    if not binding:
                        return
                    raw = self._read_json(MAX_NOTIFY_BODY_BYTES)
                    if raw is None:
                        return

                    # Forward strictly in memory (never persist passwords or SSH keys!)
                    event_payload: dict[str, Any] = {
                        "owner_id": int(binding["owner_id"]),
                        "node_name": binding["node_name"],
                        "event": str(raw.get("event", "text"))[:40],
                        "text": str(raw.get("text", "")),
                    }
                    doc_raw = raw.get("document")
                    if isinstance(doc_raw, dict) and doc_raw.get("content_b64"):
                        try:
                            doc_bytes = base64.b64decode(doc_raw["content_b64"], validate=True)
                        except Exception:
                            self._send_json(400, {"error": "invalid_document_b64"})
                            return
                        event_payload["document"] = {
                            "filename": str(doc_raw.get("filename", "key.pem"))[:128],
                            "bytes": doc_bytes,
                            "caption": str(doc_raw.get("caption", ""))[:1024],
                        }

                    if notify_cb is not None:
                        try:
                            notify_cb(event_payload)
                        except Exception as exc:
                            logger.error("转发通知回调失败: %s", exc)
                            self._send_json(500, {"error": "relay_failed"})
                            return
                    self._send_json(200, {"ok": True})
                    return

                self._send_json(404, {"error": "not_found"})

            def log_message(self, format: str, *args: Any) -> None:
                logger.debug("report_server: " + format, *args)

        self._server = ThreadingHTTPServer((self.host, self.port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="oci-report-server", daemon=True
        )
        self._thread.start()
        logger.info(
            "纯监控接收/中转服务已启动: http://%s:%d (GET /health, POST /api/report, POST /api/notify)",
            self.host,
            self.actual_port,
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
