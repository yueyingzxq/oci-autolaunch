"""Unit tests for OCI Auto Launcher (runs without oci SDK installed)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config import (  # noqa: E402
    AppConfig,
    InstanceConfig,
    RateLimitConfig,
    RuntimeConfig,
    TelegramConfig,
    validate_config,
)
from src.launcher import EXIT_FATAL_STOP, EXIT_SUCCESS, LauncherService  # noqa: E402
from src.oci_errors import ErrorAction, classify_error  # noqa: E402
from src.telegram_notifier import TelegramNotifier  # noqa: E402


class FakeOciError(Exception):
    def __init__(self, status: int | None, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _make_config(tmp_dir: str, **rl_overrides) -> AppConfig:
    rl_kwargs = {
        "min_interval_seconds": 75,
        "max_interval_seconds": 115,
        "too_many_requests_base_backoff_seconds": 300,
        "too_many_requests_max_backoff_seconds": 1200,
        "max_consecutive_429_before_pause": 3,
        "transient_error_backoff_seconds": 180,
        "max_consecutive_unknown_errors": 3,
        "heartbeat_interval_hours": 0,
        "wait_for_public_ip_timeout_seconds": 60,
    }
    rl_kwargs.update(rl_overrides)
    return AppConfig(
        instance=InstanceConfig(
            display_name="test-arm",
            compartment_id="ocid1.tenancy.oc1..test",
            availability_domains=["AD-1", "AD-2"],
            subnet_id="ocid1.subnet.oc1..test",
            image_id="ocid1.image.oc1..test",
            shape="VM.Standard.A1.Flex",
            ocpus=4,
            memory_in_gbs=24,
            boot_volume_size_in_gbs=50,
            ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey user@host",
        ),
        rate_limit=RateLimitConfig(**rl_kwargs),
        telegram=TelegramConfig(
            enabled=True,
            bot_token="123:ABC",
            chat_id="999999",
        ),
        runtime=RuntimeConfig(
            state_dir=str(Path(tmp_dir) / "state"),
            log_file=str(Path(tmp_dir) / "logs" / "launcher.log"),
            stop_if_instance_exists=True,
        ),
    )


class TestClassifyError(unittest.TestCase):
    def test_out_of_host_capacity(self) -> None:
        err = FakeOciError(500, "InternalError", "Out of host capacity.")
        res = classify_error(err)
        self.assertEqual(res.action, ErrorAction.RETRY_CAPACITY)

    def test_too_many_requests(self) -> None:
        err = FakeOciError(429, "TooManyRequests", "Too many requests for the user")
        res = classify_error(err)
        self.assertEqual(res.action, ErrorAction.BACKOFF_RATE_LIMIT)

    def test_fatal_errors(self) -> None:
        for exc in (
            FakeOciError(401, "NotAuthenticated", "Auth failed"),
            FakeOciError(403, "NotAuthorizedOrNotFound", "Forbidden"),
            FakeOciError(404, "NotAuthorizedOrNotFound", "Not found"),
            FakeOciError(400, "LimitExceeded", "Service limit exceeded"),
        ):
            res = classify_error(exc)
            self.assertEqual(res.action, ErrorAction.STOP_FATAL)

    def test_transient_503(self) -> None:
        err = FakeOciError(503, "ServiceUnavailable", "Try again later")
        res = classify_error(err)
        self.assertEqual(res.action, ErrorAction.RETRY_TRANSIENT)
        self.assertEqual(res.reason, "transient_network_or_gateway")

    def test_unknown_500(self) -> None:
        err = FakeOciError(500, "InternalError", "Unexpected database issue")
        res = classify_error(err)
        self.assertEqual(res.action, ErrorAction.RETRY_TRANSIENT)
        self.assertEqual(res.reason, "unknown_server_error")


class TestValidateConfig(unittest.TestCase):
    def test_valid_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp)
            self.assertEqual(validate_config(cfg), [])

    def test_rejects_unsafe_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp, min_interval_seconds=10, max_interval_seconds=20)
            errors = validate_config(cfg)
            self.assertTrue(any("min_interval_seconds" in e for e in errors))

    def test_rejects_small_boot_volume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp)
            cfg.instance.boot_volume_size_in_gbs = 40
            errors = validate_config(cfg)
            self.assertTrue(any("boot_volume_size_in_gbs" in e for e in errors))

    def test_rejects_missing_ssh_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp)
            cfg.instance.ssh_public_key = ""
            cfg.instance.ssh_public_key_file = str(Path(tmp) / "missing.pub")
            errors = validate_config(cfg)
            self.assertTrue(any("SSH" in e for e in errors))


class TestTelegramNotifier(unittest.TestCase):
    def test_html_escape_and_payload(self) -> None:
        notifier = TelegramNotifier(
            enabled=True, bot_token="tok", chat_id="42", api_base="https://api.telegram.org"
        )
        captured: dict = {}

        class DummyResp:
            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return DummyResp()

        with patch("src.telegram_notifier.urllib.request.urlopen", side_effect=fake_urlopen):
            ok = notifier.notify_fatal_error("<Limit>", "bad <tag> & detail")

        self.assertTrue(ok)
        self.assertEqual(captured["url"], "https://api.telegram.org/bottok/sendMessage")
        self.assertEqual(captured["body"]["parse_mode"], "HTML")
        self.assertIn("&lt;Limit&gt;", captured["body"]["text"])
        self.assertIn("&lt;tag&gt; &amp; detail", captured["body"]["text"])


class TestLauncherService(unittest.TestCase):
    def test_capacity_retries_across_ads_then_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1", "AD-2"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = [
                FakeOciError(500, "InternalError", "Out of host capacity."),
                FakeOciError(500, "InternalError", "Out of host capacity."),
                {
                    "id": "ocid1.instance.oc1..new",
                    "display_name": "test-arm",
                    "availability_domain": "AD-1",
                    "shape": "VM.Standard.A1.Flex",
                    "lifecycle_state": "PROVISIONING",
                },
            ]
            oci_client.wait_and_get_instance_ips.return_value = {
                "lifecycle_state": "RUNNING",
                "public_ip": "1.2.3.4",
                "private_ip": "10.0.0.2",
            }
            notifier = MagicMock()
            sleeps: list[float] = []
            ticks = iter([0.0, 10.0, 20.0, 30.0])

            svc = LauncherService(
                cfg=cfg,
                oci_client=oci_client,
                notifier=notifier,
                sleep_fn=sleeps.append,
                clock_fn=lambda: next(ticks, 30.0),
                rng_fn=lambda lo, hi: 90.0,
            )
            rc = svc.run()

            self.assertEqual(rc, EXIT_SUCCESS)
            self.assertEqual(sleeps, [90.0, 90.0])
            called_ads = [c.args[1] for c in oci_client.launch_instance.call_args_list]
            self.assertEqual(called_ads, ["AD-1", "AD-2", "AD-1"])
            completed = json.loads((Path(tmp) / "state" / "completed.json").read_text("utf-8"))
            self.assertEqual(completed["status"], "created")
            self.assertEqual(completed["instance"]["public_ip"], "1.2.3.4")
            notifier.notify_started.assert_called_once()
            notifier.notify_success.assert_called_once()

    def test_existing_completed_sentinel_skips_oci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp)
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "completed.json").write_text('{"status": "created"}', encoding="utf-8")

            oci_client = MagicMock()
            notifier = MagicMock()
            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier)
            rc = svc.run()

            self.assertEqual(rc, EXIT_SUCCESS)
            oci_client.preflight_check.assert_not_called()
            oci_client.launch_instance.assert_not_called()

    def test_existing_active_instance_stops_without_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = {
                "id": "ocid1.instance.oc1..existing",
                "display_name": "test-arm",
                "availability_domain": "AD-1",
                "shape": "VM.Standard.A1.Flex",
                "lifecycle_state": "RUNNING",
            }
            oci_client.wait_and_get_instance_ips.return_value = {
                "lifecycle_state": "RUNNING",
                "public_ip": "5.6.7.8",
                "private_ip": "10.0.0.9",
            }
            notifier = MagicMock()
            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier)
            rc = svc.run()

            self.assertEqual(rc, EXIT_SUCCESS)
            oci_client.launch_instance.assert_not_called()
            notifier.notify_already_exists.assert_called_once()
            self.assertTrue((Path(tmp) / "state" / "completed.json").is_file())

    def test_fatal_error_exits_2_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = FakeOciError(
                400, "LimitExceeded", "Quota exhausted"
            )
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=lambda _: None
            )
            rc = svc.run()

            self.assertEqual(rc, EXIT_FATAL_STOP)
            notifier.notify_fatal_error.assert_called_once()
            self.assertFalse((Path(tmp) / "state" / "completed.json").is_file())

    def test_consecutive_429_exponential_backoff_and_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(
                tmp,
                too_many_requests_base_backoff_seconds=300,
                too_many_requests_max_backoff_seconds=1200,
                max_consecutive_429_before_pause=3,
            )
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = [
                FakeOciError(429, "TooManyRequests", "rate limit 1"),
                FakeOciError(429, "TooManyRequests", "rate limit 2"),
                FakeOciError(429, "TooManyRequests", "rate limit 3"),
                {
                    "id": "ocid1.instance.oc1..ok",
                    "display_name": "test-arm",
                    "availability_domain": "AD-1",
                    "shape": "VM.Standard.A1.Flex",
                    "lifecycle_state": "PROVISIONING",
                },
            ]
            oci_client.wait_and_get_instance_ips.return_value = {
                "lifecycle_state": "RUNNING",
                "public_ip": "9.9.9.9",
                "private_ip": "10.0.0.3",
            }
            notifier = MagicMock()
            sleeps: list[float] = []
            svc = LauncherService(
                cfg=cfg,
                oci_client=oci_client,
                notifier=notifier,
                sleep_fn=sleeps.append,
                rng_fn=lambda lo, hi: 0.0,
            )
            rc = svc.run()

            self.assertEqual(rc, EXIT_SUCCESS)
            self.assertEqual(sleeps, [300.0, 600.0, 1200.0])
            notifier.notify_rate_limited.assert_called_once_with(3, 1200.0)

    def test_repeated_unknown_500_escalates_to_fatal_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(tmp, max_consecutive_unknown_errors=3)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = FakeOciError(
                500, "InternalError", "Weird backend error"
            )
            notifier = MagicMock()
            sleeps: list[float] = []
            svc = LauncherService(
                cfg=cfg,
                oci_client=oci_client,
                notifier=notifier,
                sleep_fn=sleeps.append,
            )
            rc = svc.run()

            self.assertEqual(rc, EXIT_FATAL_STOP)
            self.assertEqual(oci_client.launch_instance.call_count, 3)
            self.assertEqual(sleeps, [180.0, 180.0])
            notifier.notify_fatal_error.assert_called_once()


if __name__ == "__main__":
    unittest.main()
