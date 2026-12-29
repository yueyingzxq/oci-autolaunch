"""Tests for Zero-Trust Pure-Monitor Bot, relay notifier, setup wizard, presets, network, and billing."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot  # noqa: E402
from setup_wizard import build_node_config_dict  # noqa: E402
from src.bot_store import NodeStore  # noqa: E402
from src.config import (  # noqa: E402
    AppConfig,
    InstanceConfig,
    RateLimitConfig,
    ReportConfig,
    RuntimeConfig,
    TelegramConfig,
    load_config,
    validate_config,
)
from src.launcher import EXIT_SUCCESS, LauncherService  # noqa: E402
from src.oci_auth_utils import (  # noqa: E402
    parse_oci_config_text,
    verify_pem_matches_fingerprint,
)
from src.oci_billing import check_trial_credit_eligibility  # noqa: E402
from src.oci_network import (  # noqa: E402
    ensure_public_network_ready,
    inspect_public_network,
)
from src.presets import (  # noqa: E402
    AMD_FREE_SHAPE,
    ARM_SHAPE,
    PRESETS,
    TargetSpec,
    compute_remaining_targets,
    validate_free_tier_targets,
)
from src.relay_notifier import BotRelayNotifier  # noqa: E402
from src.report_server import StatusReportServer  # noqa: E402


class FakeCapErr(Exception):
    status = 500
    code = "InternalError"
    message = "Out of host capacity."


def _generate_test_rsa_pem_and_fp() -> tuple[bytes, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    der = priv.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    fp = ":".join(f"{b:02x}" for b in hashlib.md5(der).digest())
    return pem, fp


def _make_fake_models():
    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    return SimpleNamespace(
        CreateVcnDetails=_Obj,
        CreateSubnetDetails=_Obj,
        CreateInternetGatewayDetails=_Obj,
        RouteRule=_Obj,
        UpdateRouteTableDetails=_Obj,
        IngressSecurityRule=_Obj,
        EgressSecurityRule=_Obj,
        UpdateSecurityListDetails=_Obj,
    )


class TestPresetsAndQuotaGuard(unittest.TestCase):
    def test_all_presets_valid(self) -> None:
        for key, plan in PRESETS.items():
            self.assertEqual(validate_free_tier_targets(plan.targets), [], key)

    def test_quota_violations_rejected(self) -> None:
        self.assertTrue(
            any(
                "总数超限" in e
                for e in validate_free_tier_targets(
                    [
                        TargetSpec("a1", AMD_FREE_SHAPE, 1, 1, 50),
                        TargetSpec("a2", AMD_FREE_SHAPE, 1, 1, 50),
                        TargetSpec("a3", ARM_SHAPE, 1, 6, 50),
                    ]
                )
            )
        )
        self.assertTrue(
            any(
                "总存储超限" in e
                for e in validate_free_tier_targets(
                    [
                        TargetSpec("arm", ARM_SHAPE, 4, 24, 150),
                        TargetSpec("amd", AMD_FREE_SHAPE, 1, 1, 100),
                    ]
                )
            )
        )
        self.assertTrue(
            any(
                "OCPU" in e
                for e in validate_free_tier_targets(
                    [
                        TargetSpec("a1", ARM_SHAPE, 3, 18, 100),
                        TargetSpec("a2", ARM_SHAPE, 2, 12, 100),
                    ]
                )
            )
        )
        self.assertTrue(
            any(
                "非 Always Free" in e
                for e in validate_free_tier_targets(
                    [TargetSpec("paid", "VM.Standard.E4.Flex", 1, 1, 50)]
                )
            )
        )

    def test_compute_remaining_targets(self) -> None:
        existing = [{"display_name": "my-amd", "shape": AMD_FREE_SHAPE, "ocpus": 1, "memory_in_gbs": 1}]
        rem, skipped = compute_remaining_targets(PRESETS["arm_amd_default"].targets, existing)
        self.assertEqual([t.shape for t in rem], [ARM_SHAPE])
        self.assertEqual(len(skipped), 1)


class TestOciNetwork(unittest.TestCase):
    def _wrap(self, net: MagicMock) -> MagicMock:
        client = MagicMock()
        client.get_network_context.return_value = (net, _make_fake_models())
        return client

    def test_brand_new_creates_full_ipv4_network(self) -> None:
        net = MagicMock()
        net.list_subnets.return_value = SimpleNamespace(data=[])
        net.list_vcns.return_value = SimpleNamespace(data=[])
        net.create_vcn.return_value = SimpleNamespace(
            data=SimpleNamespace(
                id="ocid1.vcn..1",
                display_name="oci-free-vcn",
                cidr_block="10.0.0.0/16",
                default_route_table_id="ocid1.rt..1",
                default_security_list_id="ocid1.sl..1",
            )
        )
        net.create_subnet.return_value = SimpleNamespace(
            data=SimpleNamespace(
                id="ocid1.subnet..1",
                display_name="oci-free-public-subnet",
                vcn_id="ocid1.vcn..1",
                cidr_block="10.0.0.0/24",
                route_table_id="ocid1.rt..1",
                security_list_ids=["ocid1.sl..1"],
                prohibit_public_ip_on_vnic=False,
            )
        )
        net.list_internet_gateways.return_value = SimpleNamespace(data=[])
        net.create_internet_gateway.return_value = SimpleNamespace(
            data=SimpleNamespace(id="ocid1.igw..1", is_enabled=True)
        )
        net.get_route_table.return_value = SimpleNamespace(data=SimpleNamespace(route_rules=[]))
        net.get_security_list.return_value = SimpleNamespace(
            data=SimpleNamespace(ingress_security_rules=[], egress_security_rules=[])
        )
        client = self._wrap(net)
        self.assertFalse(inspect_public_network(client, "t")["ready"])
        res = ensure_public_network_ready(client, "t")
        self.assertEqual(res["subnet"]["id"], "ocid1.subnet..1")
        net.update_route_table.assert_called_once()
        net.update_security_list.assert_called_once()

    def test_existing_ready_network_is_noop(self) -> None:
        net = MagicMock()
        subnet = SimpleNamespace(
            id="ocid1.subnet..pub",
            display_name="pub",
            vcn_id="vcn1",
            cidr_block="10.0.0.0/24",
            route_table_id="rt1",
            security_list_ids=["sl1"],
            prohibit_public_ip_on_vnic=False,
            lifecycle_state="AVAILABLE",
        )
        net.list_subnets.return_value = SimpleNamespace(data=[subnet])
        net.list_internet_gateways.return_value = SimpleNamespace(
            data=[SimpleNamespace(id="igw1", lifecycle_state="AVAILABLE", is_enabled=True)]
        )
        net.get_route_table.return_value = SimpleNamespace(
            data=SimpleNamespace(route_rules=[SimpleNamespace(destination="0.0.0.0/0", network_entity_id="igw1")])
        )
        net.get_security_list.return_value = SimpleNamespace(
            data=SimpleNamespace(
                ingress_security_rules=[SimpleNamespace(protocol="all", source="0.0.0.0/0")],
                egress_security_rules=[SimpleNamespace(protocol="all", destination="0.0.0.0/0")],
            )
        )
        client = self._wrap(net)
        self.assertTrue(inspect_public_network(client, "t")["ready"])
        self.assertEqual(ensure_public_network_ready(client, "t")["actions_taken"], [])
        net.update_route_table.assert_not_called()
        net.update_security_list.assert_not_called()


class TestOciBillingAndAuthUtils(unittest.TestCase):
    def test_auth_utils(self) -> None:
        pem, fp = _generate_test_rsa_pem_and_fp()
        self.assertTrue(verify_pem_matches_fingerprint(pem, fp))
        self.assertFalse(verify_pem_matches_fingerprint(pem, "00:11:22"))
        cfg = (
            "[DEFAULT]\n"
            "user=ocid1.user.oc1..fakeuser\n"
            f"fingerprint={fp}\n"
            "tenancy=ocid1.tenancy.oc1..faketenancy\n"
            "region=ap-tokyo-1\n"
            "key_file=<path to your private keyfile> # TODO\n"
        )
        parsed = parse_oci_config_text(cfg)
        self.assertEqual(parsed["user"], "ocid1.user.oc1..fakeuser")
        self.assertEqual(parsed["fingerprint"], fp)
        self.assertEqual(parsed["tenancy"], "ocid1.tenancy.oc1..faketenancy")
        self.assertEqual(parsed["region"], "ap-tokyo-1")
        self.assertNotIn("key_file", parsed)

    def test_read_multiline_config_auto_stops_on_key_file_or_single_blank(self) -> None:
        from unittest.mock import patch
        from setup_wizard import _read_multiline_config

        # Case 1: stops immediately after key_file= once all 4 required keys are seen (no blank line needed)
        inputs_with_key_file = iter(
            [
                "",
                "[DEFAULT]",
                "user=ocid1.user.oc1..fakeuser",
                "fingerprint=aa:bb:cc:dd",
                "tenancy=ocid1.tenancy.oc1..faketenancy",
                "region=ap-singapore-1",
                "key_file=<path to your private keyfile> # TODO",
                "should_not_be_read=1",
            ]
        )
        with patch("builtins.input", side_effect=lambda: next(inputs_with_key_file)):
            raw = _read_multiline_config()
        parsed = parse_oci_config_text(raw)
        self.assertEqual(parsed["region"], "ap-singapore-1")
        self.assertNotIn("key_file", parsed)
        self.assertNotIn("should_not_be_read", raw)

        # Case 2: still stops cleanly on a single blank line when key_file= is omitted
        inputs_without_key_file = iter(
            [
                "[DEFAULT]",
                "user=ocid1.user.oc1..fakeuser",
                "fingerprint=aa:bb:cc:dd",
                "tenancy=ocid1.tenancy.oc1..faketenancy",
                "region=ap-tokyo-1",
                "",
                "should_not_be_read=2",
            ]
        )
        with patch("builtins.input", side_effect=lambda: next(inputs_without_key_file)):
            raw2 = _read_multiline_config()
        parsed2 = parse_oci_config_text(raw2)
        self.assertEqual(parsed2["region"], "ap-tokyo-1")
        self.assertNotIn("should_not_be_read", raw2)

    def test_read_pem_text_auto_stops_on_end_marker(self) -> None:
        from unittest.mock import patch
        from setup_wizard import _read_pem_text

        for begin, end in (
            ("-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"),
            ("-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----"),
        ):
            inputs = iter([begin, "MIIFakeBody==", end, "SHOULD_NOT_BE_READ"])
            with patch("builtins.input", side_effect=lambda: next(inputs)):
                pem_text = _read_pem_text()
            self.assertIn(begin, pem_text)
            self.assertIn(end, pem_text)
            self.assertNotIn("SHOULD_NOT_BE_READ", pem_text)

    def test_billing_credit_and_30d_fallback(self) -> None:
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        cfg = {"tenancy": "t", "user": "u", "region": "ap-tokyo-1"}

        sub = MagicMock()
        sub.list_subscribed_services.return_value = SimpleNamespace(
            data=[SimpleNamespace(available_amount="250.0", currency=SimpleNamespace(iso_code="USD"), time_end=now + timedelta(days=15))]
        )
        c1 = MagicMock()
        c1.get_raw_config_and_oci.return_value = (cfg, SimpleNamespace(onesubscription=SimpleNamespace(SubscribedServiceClient=lambda _: sub), identity=SimpleNamespace(IdentityClient=lambda _: MagicMock())))
        self.assertTrue(check_trial_credit_eligibility(c1, now_utc=now)["eligible"])

        sub_fail = MagicMock()
        sub_fail.list_subscribed_services.side_effect = RuntimeError("404")
        id_old = MagicMock()
        id_old.get_compartment.return_value = SimpleNamespace(data=SimpleNamespace(time_created=now - timedelta(days=40)))
        id_old.get_user.return_value = SimpleNamespace(data=SimpleNamespace(time_created=now - timedelta(days=40)))
        c2 = MagicMock()
        c2.get_raw_config_and_oci.return_value = (cfg, SimpleNamespace(onesubscription=SimpleNamespace(SubscribedServiceClient=lambda _: sub_fail), identity=SimpleNamespace(IdentityClient=lambda _: id_old)))
        self.assertFalse(check_trial_credit_eligibility(c2, now_utc=now)["eligible"])


class TestNodeStoreMultiUser(unittest.TestCase):
    def test_isolation_token_rotation_revocation_and_offline_detection(self) -> None:
        now = datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = NodeStore(tmp)
            with self.assertRaises(ValueError):
                store.create_node("../1", "n1", "tok")
            with self.assertRaises(ValueError):
                store.create_node(1001, "../bad", "tok")

            store.create_node(1001, "tokyo1", "tok_u1_a")
            store.create_node(2002, "tokyo1", "tok_u2_a")
            self.assertEqual(store.resolve_token("tok_u1_a")["owner_id"], "1001")
            self.assertEqual(store.resolve_token("tok_u2_a")["owner_id"], "2002")

            # Token rotation invalidates old token
            store.rotate_node_token(1001, "tokyo1", "tok_u1_b")
            self.assertIsNone(store.resolve_token("tok_u1_a"))
            self.assertEqual(store.resolve_token("tok_u1_b")["owner_id"], "1001")

            # Stale running node detection
            store.update_node_report(
                1001,
                "tokyo1",
                {
                    "status": "RUNNING",
                    "total_attempts": 10,
                    "received_at": (now - timedelta(minutes=90)).isoformat(),
                },
            )
            stale = store.find_stale_running_nodes(75.0, now_utc=now)
            self.assertEqual([n["node_name"] for n in stale], ["tokyo1"])
            store.mark_offline_alerted(1001, "tokyo1")
            self.assertEqual(store.find_stale_running_nodes(75.0, now_utc=now), [])

            # Dynamic auth
            self.assertFalse(store.is_user_authorized(2002, admin_ids={999}, static_allowed_ids=set()))
            store.grant_user(2002, granted_by=999, label="friend")
            self.assertTrue(store.is_user_authorized(2002, admin_ids={999}, static_allowed_ids=set()))
            self.assertTrue(store.revoke_user(2002))
            self.assertFalse(store.is_user_authorized(2002, admin_ids={999}, static_allowed_ids=set()))

            # Delete revokes token strictly for that user
            self.assertTrue(store.delete_node(1001, "tokyo1"))
            self.assertIsNone(store.resolve_token("tok_u1_b"))
            self.assertEqual(store.resolve_token("tok_u2_a")["owner_id"], "2002")


class TestReportServerAndRelay(unittest.TestCase):
    def test_end_to_end_relay_silent_heartbeat_and_no_secret_on_disk(self) -> None:
        relayed_events: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            store = NodeStore(Path(tmp) / "bot_data")
            token = "agent_secret_token_999"
            store.create_node(1001, "tokyo1", token)

            srv = StatusReportServer(
                store=store,
                host="127.0.0.1",
                port=0,
                notify_callback=relayed_events.append,
            )
            srv.start()
            try:
                base = f"http://127.0.0.1:{srv.actual_port}"
                # Health check
                with urllib.request.urlopen(f"{base}/health", timeout=5) as r:
                    self.assertEqual(r.status, 200)

                # Unauthorized rejected
                for path in ("/api/report", "/api/notify"):
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=b"{}",
                        headers={"Content-Type": "application/json", "Authorization": "Bearer bad"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 401)

                # Setup jump host config in relay mode (NO Telegram Bot Token on jump host!)
                priv_key = Path(tmp) / "oci_target_ed25519"
                priv_key.write_text("TOP_SECRET_SSH_PRIVATE_KEY_BODY", encoding="utf-8")

                cfg = AppConfig(
                    account_label="tokyo1",
                    instance=InstanceConfig(
                        display_name="oci-arm-free",
                        compartment_id="ocid1.tenancy..t",
                        availability_domains=["AD-1"],
                        subnet_id="ocid1.subnet..s",
                        image_id="ocid1.image..i",
                        shape=ARM_SHAPE,
                        ocpus=4,
                        memory_in_gbs=24,
                        boot_volume_size_in_gbs=150,
                        ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
                        ssh_private_key_file=str(priv_key),
                        login_mode="both",
                    ),
                    rate_limit=RateLimitConfig(heartbeat_interval_hours=24),
                    telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
                    report=ReportConfig(
                        bot_url=base,
                        token=token,
                        node_name="tokyo1",
                        heartbeat_push_minutes=30.0,
                        enable_oci_tags=False,
                    ),
                    runtime=RuntimeConfig(
                        state_dir=str(Path(tmp) / "runner_state"),
                        log_file=str(Path(tmp) / "runner_logs" / "l.log"),
                    ),
                )
                self.assertEqual(validate_config(cfg), [])

                relay = BotRelayNotifier(bot_url=base, token=token, node_name="tokyo1")
                oci_client = MagicMock()
                oci_client.preflight_check.return_value = (["AD-1"], [])
                oci_client.find_existing_instance.return_value = None
                oci_client.launch_instance.side_effect = [
                    FakeCapErr(),
                    FakeCapErr(),
                    FakeCapErr(),
                    {
                        "id": "ocid1.inst..arm1",
                        "display_name": "oci-arm-free",
                        "availability_domain": "AD-1",
                        "shape": ARM_SHAPE,
                        "lifecycle_state": "PROVISIONING",
                        "login_user": "ubuntu",
                        "login_password": "UltraSecretPassword!1",
                    },
                ]
                oci_client.wait_and_get_instance_ips.return_value = {
                    "lifecycle_state": "RUNNING",
                    "public_ip": "198.51.100.7",
                    "private_ip": "10.0.0.2",
                }
                # Advance clock by only 2 minutes per retry (< 30 min silent push interval)
                ticks = iter([0.0, 120.0, 240.0, 360.0, 480.0, 600.0, 720.0])
                svc = LauncherService(
                    cfg=cfg,
                    oci_client=oci_client,
                    notifier=relay,
                    sleep_fn=lambda _: None,
                    clock_fn=lambda: next(ticks, 800.0),
                )
                self.assertEqual(svc.run(), EXIT_SUCCESS)

                # Relay received: started, target_success (with password), document (with private key)
                events = [e["event"] for e in relayed_events]
                self.assertIn("started", events)
                self.assertIn("target_success", events)
                self.assertIn("document", events)
                doc_evt = next(e for e in relayed_events if e["event"] == "document")
                self.assertEqual(doc_evt["document"]["bytes"], b"TOP_SECRET_SSH_PRIVATE_KEY_BODY")
                succ_evt = next(e for e in relayed_events if e["event"] == "target_success")
                self.assertIn("UltraSecretPassword!1", succ_evt["text"])

                # CRITICAL: Verify neither private key nor password was written to Bot disk!
                bot_data_text = "".join(
                    p.read_text(encoding="utf-8", errors="ignore")
                    for p in (Path(tmp) / "bot_data").rglob("*")
                    if p.is_file()
                )
                self.assertNotIn("TOP_SECRET_SSH_PRIVATE_KEY_BODY", bot_data_text)
                self.assertNotIn("UltraSecretPassword!1", bot_data_text)

                # Verify Bot status card renders completed spec & IP cleanly
                node = store.get_node(1001, "tokyo1")
                self.assertEqual(node["status"], "COMPLETED")
                self.assertEqual(node["total_attempts"], 4)
                card = bot._format_node_card(node, detailed=True)
                self.assertIn("已完成 (1)", card)
                self.assertIn("ARM (4C/24G/150G盘)", card)
                self.assertIn("198.51.100.7", card)

                # Token revocation blocks further pushes
                store.delete_node(1001, "tokyo1")
                revoked_req = urllib.request.Request(
                    f"{base}/api/report",
                    data=b'{"status":"RUNNING"}',
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(revoked_req, timeout=5)
                self.assertEqual(ctx2.exception.code, 401)
            finally:
                srv.stop()


class TestSetupWizardHelpers(unittest.TestCase):
    def test_build_node_config_roundtrip_yaml(self) -> None:
        cfg_dict = build_node_config_dict(
            node_name="tokyo1",
            compartment_id="ocid1.tenancy..t",
            subnet_id="ocid1.subnet..s",
            availability_domains=["AD-1"],
            targets=PRESETS["arm_amd_default"].targets,
            login_mode="both",
            bot_url="https://oci.example.com",
            token="tok123",
        )
        self.assertFalse(cfg_dict["telegram"]["enabled"])
        self.assertEqual(cfg_dict["report"]["bot_url"], "https://oci.example.com")
        self.assertEqual(cfg_dict["report"]["heartbeat_push_minutes"], 30.0)
        self.assertEqual(cfg_dict["report"]["report_every_attempts"], 1)
        self.assertEqual(cfg_dict["rate_limit"]["heartbeat_interval_hours"], 24.0)
        self.assertTrue(cfg_dict["enforce_free_tier_limits"])

        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.yaml"
            p.write_text(yaml.safe_dump(cfg_dict, allow_unicode=True, sort_keys=False), encoding="utf-8")
            loaded = load_config(str(p))
            self.assertEqual(loaded.report.resolved_report_url, "https://oci.example.com/api/report")
            self.assertEqual(loaded.report.report_every_attempts, 1)
            self.assertEqual(len(loaded.effective_targets()), 2)

    def test_single_item_targets_list_passes_target_with_resolved_image(self) -> None:
        import yaml
        from src.oci_client import OciClientWrapper

        with tempfile.TemporaryDirectory() as tmp:
            pub = Path(tmp) / "id.pub"
            pub.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host", encoding="utf-8")
            cfg_dict = build_node_config_dict(
                node_name="arm-relaunch",
                compartment_id="ocid1.tenancy..t",
                subnet_id="ocid1.subnet..s",
                availability_domains=["AD-1"],
                targets=[TargetSpec("oci-arm-free", ARM_SHAPE, 4, 24, 150)],
                login_mode="ssh_key",
                ssh_public_key_file=str(pub),
                ssh_private_key_file=str(Path(tmp) / "missing.key"),
            )
            cfg_dict["runtime"]["state_dir"] = str(Path(tmp) / "state")
            cfg_dict["runtime"]["log_file"] = str(Path(tmp) / "logs" / "l.log")
            p = Path(tmp) / "config.yaml"
            p.write_text(yaml.safe_dump(cfg_dict, allow_unicode=True, sort_keys=False), encoding="utf-8")
            cfg = load_config(str(p))

            self.assertEqual(cfg.instance.image_id, "")
            self.assertEqual(len(cfg.targets), 1)
            self.assertEqual(cfg.targets[0].boot_volume_size_in_gbs, 150)

            seen_args: list[object] = []

            def _fake_preflight(c: AppConfig):
                # Mirrors OciClientWrapper.preflight_check resolving image on c.targets[0]
                c.targets[0].image_id = "ocid1.image..resolved_arm"
                return ["AD-1"], []

            def _fake_launch(arg, ad, ssh_key):
                seen_args.append(arg)
                return {
                    "id": "ocid1.instance..arm_ok",
                    "display_name": "oci-arm-free",
                    "availability_domain": ad,
                    "shape": ARM_SHAPE,
                    "lifecycle_state": "PROVISIONING",
                }

            oci_client = MagicMock()
            oci_client.preflight_check.side_effect = _fake_preflight
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = _fake_launch
            oci_client.wait_and_get_instance_ips.return_value = {
                "lifecycle_state": "RUNNING",
                "public_ip": "198.51.100.55",
            }
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=oci_client,
                notifier=notifier,
                sleep_fn=lambda _: None,
                clock_fn=lambda: 100.0,
            )
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            self.assertEqual(len(seen_args), 1)
            self.assertIs(seen_args[0], cfg.targets[0])
            self.assertEqual(seen_args[0].image_id, "ocid1.image..resolved_arm")
            self.assertEqual(seen_args[0].boot_volume_size_in_gbs, 150)

            # Defense-in-depth: OciClientWrapper.launch_instance also reads cfg.targets[0] if passed AppConfig
            wrapper = OciClientWrapper("~/.oci/config", "DEFAULT")
            captured_details: list[object] = []

            class _ModelObj:
                def __init__(self, **kw):
                    self.__dict__.update(kw)

            wrapper._oci = SimpleNamespace(
                core=SimpleNamespace(
                    models=SimpleNamespace(
                        LaunchInstanceShapeConfigDetails=_ModelObj,
                        CreateVnicDetails=_ModelObj,
                        InstanceSourceViaImageDetails=_ModelObj,
                        LaunchInstanceDetails=_ModelObj,
                    )
                ),
                retry=SimpleNamespace(NoneRetryStrategy=lambda: None),
            )
            wrapper._compute = MagicMock()

            def _capture_launch(details, retry_strategy=None):
                captured_details.append(details)
                return SimpleNamespace(
                    data=SimpleNamespace(
                        id="ocid1.instance..arm_ok2",
                        display_name="oci-arm-free",
                        availability_domain="AD-1",
                        shape=ARM_SHAPE,
                        lifecycle_state="PROVISIONING",
                    )
                )

            wrapper._compute.launch_instance.side_effect = _capture_launch
            wrapper.launch_instance(cfg, "AD-1", "ssh-ed25519 AAAA test@host")
            self.assertEqual(captured_details[0].source_details.image_id, "ocid1.image..resolved_arm")
            self.assertEqual(captured_details[0].source_details.boot_volume_size_in_gbs, 150)

    def test_realtime_silent_report_and_freshness_label(self) -> None:
        token = "tok_realtime_123456"
        relayed_events: list[dict] = []
        observed_attempts: list[int] = []

        with tempfile.TemporaryDirectory() as tmp:
            store = NodeStore(Path(tmp) / "bot_data")
            store.create_node(1002, "sg1", token)
            orig_update = store.update_node_report

            def _capture_update(owner_id: int, node_name: str, payload: dict):
                observed_attempts.append(int(payload.get("total_attempts", 0) or 0))
                return orig_update(owner_id, node_name, payload)

            store.update_node_report = _capture_update  # type: ignore[method-assign]
            srv = StatusReportServer(
                store=store,
                host="127.0.0.1",
                port=0,
                notify_callback=relayed_events.append,
            )
            srv.start()
            try:
                base = f"http://127.0.0.1:{srv.actual_port}"
                cfg = AppConfig(
                    account_label="sg1",
                    instance=InstanceConfig(
                        display_name="oci-arm-free",
                        compartment_id="ocid1.tenancy..t",
                        availability_domains=["AD-1"],
                        subnet_id="ocid1.subnet..s",
                        image_id="ocid1.image..i",
                        shape=ARM_SHAPE,
                        ocpus=4,
                        memory_in_gbs=24,
                        boot_volume_size_in_gbs=150,
                        ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
                        login_mode="ssh_key",
                    ),
                    rate_limit=RateLimitConfig(heartbeat_interval_hours=24),
                    telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
                    report=ReportConfig(
                        bot_url=base,
                        token=token,
                        node_name="sg1",
                        heartbeat_push_minutes=30.0,
                        enable_oci_tags=False,
                    ),
                    runtime=RuntimeConfig(
                        state_dir=str(Path(tmp) / "runner_state"),
                        log_file=str(Path(tmp) / "runner_logs" / "l.log"),
                    ),
                )
                self.assertEqual(cfg.report.report_every_attempts, 1)

                relay = BotRelayNotifier(bot_url=base, token=token, node_name="sg1")
                oci_client = MagicMock()
                oci_client.preflight_check.return_value = (["AD-1"], [])
                oci_client.find_existing_instance.return_value = None
                oci_client.launch_instance.side_effect = [
                    FakeCapErr(),
                    FakeCapErr(),
                    FakeCapErr(),
                    {
                        "id": "ocid1.inst..arm2",
                        "display_name": "oci-arm-free",
                        "availability_domain": "AD-1",
                        "shape": ARM_SHAPE,
                        "lifecycle_state": "PROVISIONING",
                    },
                ]
                oci_client.wait_and_get_instance_ips.return_value = {
                    "lifecycle_state": "RUNNING",
                    "public_ip": "203.0.113.9",
                    "private_ip": "10.0.0.9",
                }
                # Only 60s between attempts (< 30 min fallback), yet every attempt reports silently
                ticks = iter([0.0, 60.0, 120.0, 180.0, 240.0, 300.0, 360.0])
                svc = LauncherService(
                    cfg=cfg,
                    oci_client=oci_client,
                    notifier=relay,
                    sleep_fn=lambda _: None,
                    clock_fn=lambda: next(ticks, 400.0),
                )
                self.assertEqual(svc.run(), EXIT_SUCCESS)

                # Silent cache received startup (0) plus every attempt (1, 2, 3, 4)
                self.assertEqual(observed_attempts, [0, 1, 2, 3, 4])
                # No Telegram heartbeat/progress spam during retries
                events = [e["event"] for e in relayed_events]
                self.assertNotIn("heartbeat", events)
                self.assertEqual(events.count("started"), 1)
                self.assertEqual(events.count("target_success"), 1)

                # Verify second-level vs minute-level freshness label
                now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
                node_fresh = {
                    "node_name": "sg1",
                    "status": "RUNNING",
                    "total_attempts": 3,
                    "target_attempts": 3,
                    "received_at": (now - timedelta(seconds=25)).isoformat(),
                    "started_at": (now - timedelta(minutes=5)).isoformat(),
                }
                card_sec = bot._format_node_card(node_fresh, detailed=True, now_utc=now)
                self.assertIn("更新于 25 秒前", card_sec)

                node_min = dict(node_fresh, received_at=(now - timedelta(minutes=5)).isoformat())
                card_min = bot._format_node_card(node_min, detailed=True, now_utc=now)
                self.assertIn("更新于 5 分钟前", card_min)
            finally:
                srv.stop()


class TestRoundRobinMultiTarget(unittest.TestCase):
    def _build_cfg(self, tmp: str, bot_url: str = "", token: str = "") -> AppConfig:
        arm = InstanceConfig(
            display_name="oci-arm-free",
            compartment_id="ocid1.tenancy..t",
            availability_domains=["AD-1"],
            subnet_id="ocid1.subnet..s",
            image_id="ocid1.image..arm",
            shape=ARM_SHAPE,
            ocpus=4,
            memory_in_gbs=24,
            boot_volume_size_in_gbs=150,
            ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
            login_mode="ssh_key",
        )
        amd = InstanceConfig(
            display_name="oci-amd-free",
            compartment_id="ocid1.tenancy..t",
            availability_domains=["AD-1"],
            subnet_id="ocid1.subnet..s",
            image_id="ocid1.image..amd",
            shape=AMD_FREE_SHAPE,
            ocpus=1,
            memory_in_gbs=1,
            boot_volume_size_in_gbs=50,
            ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
            login_mode="ssh_key",
        )
        return AppConfig(
            account_label="rr-acct",
            instance=arm,
            targets=[arm, amd],
            rate_limit=RateLimitConfig(
                min_interval_seconds=75,
                max_interval_seconds=115,
                too_many_requests_base_backoff_seconds=300,
                too_many_requests_max_backoff_seconds=3600,
                heartbeat_interval_hours=24,
            ),
            telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
            report=ReportConfig(
                bot_url=bot_url,
                token=token,
                node_name="rr-acct",
                enable_oci_tags=False,
            ),
            runtime=RuntimeConfig(
                state_dir=str(Path(tmp) / "state"),
                log_file=str(Path(tmp) / "logs" / "launcher.log"),
            ),
        )

    def test_round_robin_alternates_with_conservative_interval_and_removes_completed(self) -> None:
        launch_order: list[str] = []
        sleeps: list[float] = []
        seq = [
            FakeCapErr(),
            FakeCapErr(),
            FakeCapErr(),
            {"id": "ocid1.inst..amd1", "display_name": "oci-amd-free", "availability_domain": "AD-1", "shape": AMD_FREE_SHAPE, "lifecycle_state": "PROVISIONING"},
            FakeCapErr(),
            {"id": "ocid1.inst..arm1", "display_name": "oci-arm-free", "availability_domain": "AD-1", "shape": ARM_SHAPE, "lifecycle_state": "PROVISIONING"},
        ]

        def _fake_launch(target, ad, ssh_key):
            launch_order.append(target.display_name)
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._build_cfg(tmp)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = _fake_launch
            oci_client.wait_and_get_instance_ips.return_value = {
                "lifecycle_state": "RUNNING",
                "public_ip": "198.51.100.10",
                "private_ip": "10.0.0.10",
            }
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=oci_client,
                notifier=notifier,
                sleep_fn=sleeps.append,
                clock_fn=lambda: 100.0,
            )
            self.assertEqual(svc.run(), EXIT_SUCCESS)

            # Exact alternation until AMD succeeds, then 100% focus on ARM
            self.assertEqual(
                launch_order,
                [
                    "oci-arm-free",
                    "oci-amd-free",
                    "oci-arm-free",
                    "oci-amd-free",
                    "oci-arm-free",
                    "oci-arm-free",
                ],
            )
            # Capacity retries (0, 1, 2, 4) strictly within 75~115s; index 3 is post-AMD switch sleep (<=30s)
            for idx in (0, 1, 2, 4):
                self.assertGreaterEqual(sleeps[idx], 75.0)
                self.assertLessEqual(sleeps[idx], 115.0)
            self.assertEqual(sleeps[3], 30.0)
            self.assertEqual(notifier.notify_success.call_count, 2)
            notifier.notify_all_completed.assert_called_once()

            completed_json = json.loads((Path(tmp) / "state" / "completed.json").read_text(encoding="utf-8"))
            self.assertTrue(completed_json["all_completed"])
            self.assertEqual(set(completed_json["completed_targets"].keys()), {"oci-arm-free", "oci-amd-free"})

    def test_round_robin_shares_account_level_429_backoff_and_reports_pending_attempts(self) -> None:
        class Fake429(Exception):
            status = 429
            code = "TooManyRequests"
            message = "Rate limit exceeded"

        launch_order: list[str] = []
        sleeps: list[float] = []
        seq = [
            Fake429(),  # ARM -> consecutive_429 = 1 -> >=300s
            Fake429(),  # AMD -> consecutive_429 = 2 -> >=600s (shared across targets!)
            FakeCapErr(),  # ARM -> resets consecutive_429
            {"id": "ocid1.inst..amd2", "display_name": "oci-amd-free", "availability_domain": "AD-1", "shape": AMD_FREE_SHAPE, "lifecycle_state": "PROVISIONING"},
            {"id": "ocid1.inst..arm2", "display_name": "oci-arm-free", "availability_domain": "AD-1", "shape": ARM_SHAPE, "lifecycle_state": "PROVISIONING"},
        ]

        def _fake_launch(target, ad, ssh_key):
            launch_order.append(target.display_name)
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with tempfile.TemporaryDirectory() as tmp:
            token = "tok_rr_report_123456"
            store = NodeStore(Path(tmp) / "bot_data")
            store.create_node(1003, "rr-acct", token)
            srv = StatusReportServer(store=store, host="127.0.0.1", port=0)
            srv.start()
            try:
                base = f"http://127.0.0.1:{srv.actual_port}"
                cfg = self._build_cfg(tmp, bot_url=base, token=token)
                oci_client = MagicMock()
                oci_client.preflight_check.return_value = (["AD-1"], [])
                oci_client.find_existing_instance.return_value = None
                oci_client.launch_instance.side_effect = _fake_launch
                oci_client.wait_and_get_instance_ips.return_value = {
                    "lifecycle_state": "RUNNING",
                    "public_ip": "198.51.100.11",
                    "private_ip": "10.0.0.11",
                }
                notifier = MagicMock()
                svc = LauncherService(
                    cfg=cfg,
                    oci_client=oci_client,
                    notifier=notifier,
                    sleep_fn=sleeps.append,
                    clock_fn=lambda: 100.0,
                )
                self.assertEqual(svc.run(), EXIT_SUCCESS)

                self.assertEqual(
                    launch_order,
                    ["oci-arm-free", "oci-amd-free", "oci-arm-free", "oci-amd-free", "oci-arm-free"],
                )
                self.assertGreaterEqual(sleeps[0], 300.0)
                self.assertGreaterEqual(sleeps[1], 600.0)
                self.assertGreaterEqual(sleeps[2], 75.0)
                self.assertLessEqual(sleeps[2], 115.0)

                # Verify explicit arm_attempts / amd_attempts recorded during round-robin run
                live_node = store.get_node(1003, "rr-acct")
                self.assertEqual(live_node["arm_attempts"], 3)
                self.assertEqual(live_node["amd_attempts"], 2)
                live_card = bot._format_node_card(live_node, detailed=True)
                self.assertIn("ARM <b>3</b> 次 / AMD <b>2</b> 次", live_card)
                self.assertIn("共 3 次", live_card)
                self.assertIn("共 2 次", live_card)

                # Verify StatusReportServer derives arm/amd counts for older jump hosts omitting top-level fields
                req = urllib.request.Request(
                    f"{base}/api/report",
                    data=json.dumps(
                        {
                            "status": "RUNNING",
                            "current_target": "oci-arm-free",
                            "total_attempts": 5,
                            "target_attempts": 3,
                            "pending_targets": [
                                {"display_name": "oci-arm-free", "shape": ARM_SHAPE, "ocpus": 4, "memory_in_gbs": 24, "boot_volume_size_in_gbs": 150, "active": True, "attempts": 3},
                                {"display_name": "oci-amd-free", "shape": AMD_FREE_SHAPE, "ocpus": 1, "memory_in_gbs": 1, "boot_volume_size_in_gbs": 50, "active": False, "attempts": 2},
                            ],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                node = store.get_node(1003, "rr-acct")
                self.assertEqual(node["arm_attempts"], 3)
                self.assertEqual(node["amd_attempts"], 2)
                card = bot._format_node_card(node, detailed=True)
                self.assertIn("ARM <b>3</b> 次 / AMD <b>2</b> 次", card)
                self.assertIn("已试 3 次", card)
                self.assertIn("已试 2 次", card)
            finally:
                srv.stop()


class TestJumpHostSelfTermination(unittest.TestCase):
    def _make_cfg(self, tmp: str, *, enabled: bool = True, multi: bool = True, delay: int = 10) -> AppConfig:
        arm = InstanceConfig(
            display_name="oci-arm-free",
            compartment_id="ocid1.tenancy..t",
            availability_domains=["AD-1"],
            subnet_id="ocid1.subnet..s",
            image_id="ocid1.image..arm",
            shape=ARM_SHAPE,
            ocpus=4,
            memory_in_gbs=24,
            boot_volume_size_in_gbs=150,
            ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
            login_mode="ssh_key",
        )
        amd = InstanceConfig(
            display_name="oci-amd-free",
            compartment_id="ocid1.tenancy..t",
            availability_domains=["AD-1"],
            subnet_id="ocid1.subnet..s",
            image_id="ocid1.image..amd",
            shape=AMD_FREE_SHAPE,
            ocpus=1,
            memory_in_gbs=1,
            boot_volume_size_in_gbs=50,
            ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
            login_mode="ssh_key",
        )
        return AppConfig(
            account_label="st-acct",
            instance=arm,
            targets=[arm, amd] if multi else [],
            rate_limit=RateLimitConfig(heartbeat_interval_hours=24),
            telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
            report=ReportConfig(enable_oci_tags=False),
            runtime=RuntimeConfig(
                state_dir=str(Path(tmp) / "state"),
                log_file=str(Path(tmp) / "logs" / "launcher.log"),
                self_terminate_on_complete=enabled,
                self_terminate_preserve_boot_volume=False,
                self_terminate_delay_seconds=delay,
            ),
        )

    def test_self_terminate_multi_target_runs_strictly_after_all_notifications(self) -> None:
        events: list[str] = []
        sleeps: list[float] = []
        self_id = "ocid1.instance.oc1.ap-singapore-1.runnerpaid"

        with tempfile.TemporaryDirectory() as tmp:
            priv_key = Path(tmp) / "target.key"
            priv_key.write_text("KEY_CONTENT", encoding="utf-8")
            cfg = self._make_cfg(tmp, enabled=True, multi=True, delay=10)
            for t in cfg.effective_targets():
                t.ssh_private_key_file = str(priv_key)

            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.get_self_instance_id.return_value = self_id
            oci_client.get_instance_detail.return_value = {
                "id": self_id,
                "display_name": "oci-jump-paid",
                "shape": "VM.Standard.E4.Flex",
            }
            oci_client.launch_instance.side_effect = [
                {"id": "ocid1.instance..arm1", "display_name": "oci-arm-free", "availability_domain": "AD-1", "shape": ARM_SHAPE, "lifecycle_state": "PROVISIONING"},
                {"id": "ocid1.instance..amd1", "display_name": "oci-amd-free", "availability_domain": "AD-1", "shape": AMD_FREE_SHAPE, "lifecycle_state": "PROVISIONING"},
            ]
            oci_client.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.20"}
            oci_client.terminate_instance.side_effect = lambda iid, preserve_boot_volume=False: events.append(
                f"terminate:{iid}:{preserve_boot_volume}"
            )

            notifier = MagicMock()
            notifier.notify_success.side_effect = lambda *a, **kw: events.append("notify_success")
            notifier.send_document.side_effect = lambda *a, **kw: (events.append("send_document"), True)[1]
            notifier.notify_all_completed.side_effect = lambda *a, **kw: events.append("notify_all_completed")

            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=sleeps.append, clock_fn=lambda: 100.0)
            self.assertEqual(svc.run(), EXIT_SUCCESS)

            term_entry = f"terminate:{self_id}:False"
            self.assertIn(term_entry, events)
            term_idx = events.index(term_entry)
            self.assertGreater(term_idx, events.index("notify_all_completed"))
            self.assertEqual(events.count("notify_success"), 2)
            self.assertEqual(events.count("send_document"), 2)
            self.assertEqual(sleeps[-1], 10.0)

    def test_self_terminate_single_target_runs_after_key_delivery(self) -> None:
        events: list[str] = []
        self_id = "ocid1.instance.oc1.ap-tokyo-1.runnerpaid"

        with tempfile.TemporaryDirectory() as tmp:
            priv_key = Path(tmp) / "target.key"
            priv_key.write_text("KEY_CONTENT", encoding="utf-8")
            cfg = self._make_cfg(tmp, enabled=True, multi=False, delay=0)
            cfg.instance.ssh_private_key_file = str(priv_key)

            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.get_self_instance_id.return_value = self_id
            oci_client.get_instance_detail.return_value = {
                "id": self_id,
                "display_name": "oci-jump-paid",
                "shape": "VM.Standard.E4.Flex",
            }
            oci_client.launch_instance.return_value = {
                "id": "ocid1.instance..arm1",
                "display_name": "oci-arm-free",
                "availability_domain": "AD-1",
                "shape": ARM_SHAPE,
                "lifecycle_state": "PROVISIONING",
            }
            oci_client.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.21"}
            oci_client.terminate_instance.side_effect = lambda iid, preserve_boot_volume=False: events.append("terminate")

            notifier = MagicMock()
            notifier.notify_success.side_effect = lambda *a, **kw: events.append("notify_success")
            notifier.send_document.side_effect = lambda *a, **kw: (events.append("send_document"), True)[1]

            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=lambda _: None, clock_fn=lambda: 100.0)
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            self.assertEqual(events, ["notify_success", "send_document", "terminate"])

    def test_self_terminate_blocks_free_shapes(self) -> None:
        for free_shape in (ARM_SHAPE, AMD_FREE_SHAPE):
            with tempfile.TemporaryDirectory() as tmp:
                cfg = self._make_cfg(tmp, enabled=True, multi=False, delay=0)
                oci_client = MagicMock()
                oci_client.preflight_check.return_value = (["AD-1"], [])
                oci_client.find_existing_instance.return_value = None
                oci_client.get_self_instance_id.return_value = "ocid1.instance.oc1..freevm"
                oci_client.get_instance_detail.return_value = {
                    "id": "ocid1.instance.oc1..freevm",
                    "display_name": "my-free-vm",
                    "shape": free_shape,
                }
                oci_client.launch_instance.return_value = {
                    "id": "ocid1.instance..target",
                    "display_name": "oci-arm-free",
                    "availability_domain": "AD-1",
                    "shape": ARM_SHAPE,
                    "lifecycle_state": "PROVISIONING",
                }
                oci_client.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.22"}
                notifier = MagicMock()
                svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=lambda _: None, clock_fn=lambda: 100.0)
                self.assertEqual(svc.run(), EXIT_SUCCESS)
                oci_client.terminate_instance.assert_not_called()
                self.assertTrue(any("安全保护拦截" in str(c) for c in notifier.send_message.call_args_list))

    def test_self_terminate_blocks_if_self_id_matches_target_id(self) -> None:
        shared_id = "ocid1.instance.oc1..sameid"
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(tmp, enabled=True, multi=False, delay=0)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.get_self_instance_id.return_value = shared_id
            oci_client.get_instance_detail.return_value = {"id": shared_id, "display_name": "x", "shape": "VM.Standard.E4.Flex"}
            oci_client.launch_instance.return_value = {
                "id": shared_id,
                "display_name": "oci-arm-free",
                "availability_domain": "AD-1",
                "shape": ARM_SHAPE,
                "lifecycle_state": "PROVISIONING",
            }
            oci_client.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.23"}
            notifier = MagicMock()
            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=lambda _: None, clock_fn=lambda: 100.0)
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            oci_client.terminate_instance.assert_not_called()
            self.assertTrue(any("重复" in str(c) for c in notifier.send_message.call_args_list))

    def test_self_terminate_disabled_by_default_and_handles_api_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(tmp, enabled=False, multi=False, delay=0)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.return_value = {
                "id": "ocid1.instance..t1",
                "display_name": "oci-arm-free",
                "availability_domain": "AD-1",
                "shape": ARM_SHAPE,
                "lifecycle_state": "PROVISIONING",
            }
            oci_client.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.24"}
            notifier = MagicMock()
            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=lambda _: None, clock_fn=lambda: 100.0)
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            oci_client.terminate_instance.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(tmp, enabled=True, multi=False, delay=0)
            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.get_self_instance_id.return_value = "ocid1.instance.oc1..paiderr"
            oci_client.get_instance_detail.return_value = {"id": "ocid1.instance.oc1..paiderr", "display_name": "jump-err", "shape": "VM.Standard.E4.Flex"}
            oci_client.launch_instance.return_value = {
                "id": "ocid1.instance..t2",
                "display_name": "oci-arm-free",
                "availability_domain": "AD-1",
                "shape": ARM_SHAPE,
                "lifecycle_state": "PROVISIONING",
            }
            oci_client.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.25"}
            oci_client.terminate_instance.side_effect = RuntimeError("API timeout")
            notifier = MagicMock()
            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=lambda _: None, clock_fn=lambda: 100.0)
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            self.assertTrue(any("自动销毁临时跳板机失败" in str(c) for c in notifier.send_message.call_args_list))

    def test_cross_account_self_terminate_uses_host_client_and_blocks_free_shape(self) -> None:
        self_id = "ocid1.instance.oc1.ap-tokyo-1.acctbjumphost"
        factory_calls: list[tuple[str, str]] = []

        # 1. Happy path: Account B paid jump host terminates cleanly via Account B client
        with tempfile.TemporaryDirectory() as tmp:
            host_cfg_path = Path(tmp) / "config_host"
            host_cfg_path.write_text("[DEFAULT]\n", encoding="utf-8")
            cfg = self._make_cfg(tmp, enabled=True, multi=False, delay=0)
            cfg.runtime.self_terminate_oci_config_file = str(host_cfg_path)
            cfg.runtime.self_terminate_oci_profile = "DEFAULT"
            self.assertEqual(validate_config(cfg), [])

            acct_a = MagicMock()
            acct_a.preflight_check.return_value = (["AD-1"], [])
            acct_a.find_existing_instance.return_value = None
            acct_a.get_self_instance_id.return_value = self_id
            acct_a.launch_instance.return_value = {
                "id": "ocid1.instance..accta_target",
                "display_name": "oci-arm-free",
                "availability_domain": "AD-1",
                "shape": ARM_SHAPE,
                "lifecycle_state": "PROVISIONING",
            }
            acct_a.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.30"}

            acct_b = MagicMock()
            acct_b.get_instance_detail.return_value = {
                "id": self_id,
                "display_name": "acctb-jump-paid",
                "shape": "VM.Standard.E4.Flex",
            }

            def _factory(path: str, profile: str):
                factory_calls.append((path, profile))
                return acct_b

            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=acct_a,
                notifier=notifier,
                sleep_fn=lambda _: None,
                clock_fn=lambda: 100.0,
                host_oci_client_factory=_factory,
            )
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            self.assertEqual(factory_calls, [(str(host_cfg_path), "DEFAULT")])
            acct_a.terminate_instance.assert_not_called()
            acct_b.terminate_instance.assert_called_once_with(self_id, preserve_boot_volume=False)
            self.assertTrue(any("跨账号跳板机凭证" in str(c) for c in notifier.send_message.call_args_list))

        # 2. Safety guard: Account B free shape blocks termination
        with tempfile.TemporaryDirectory() as tmp:
            host_cfg_path = Path(tmp) / "config_host"
            host_cfg_path.write_text("[DEFAULT]\n", encoding="utf-8")
            cfg = self._make_cfg(tmp, enabled=True, multi=False, delay=0)
            cfg.runtime.self_terminate_oci_config_file = str(host_cfg_path)
            acct_a = MagicMock()
            acct_a.preflight_check.return_value = (["AD-1"], [])
            acct_a.find_existing_instance.return_value = None
            acct_a.get_self_instance_id.return_value = self_id
            acct_a.launch_instance.return_value = {
                "id": "ocid1.instance..accta_target2",
                "display_name": "oci-arm-free",
                "availability_domain": "AD-1",
                "shape": ARM_SHAPE,
                "lifecycle_state": "PROVISIONING",
            }
            acct_a.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.31"}
            acct_b = MagicMock()
            acct_b.get_instance_detail.return_value = {
                "id": self_id,
                "display_name": "acctb-free-vm",
                "shape": AMD_FREE_SHAPE,
            }
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=acct_a,
                notifier=notifier,
                sleep_fn=lambda _: None,
                clock_fn=lambda: 100.0,
                host_oci_client_factory=lambda p, pr: acct_b,
            )
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            acct_b.terminate_instance.assert_not_called()
            self.assertTrue(any("安全保护拦截" in str(c) for c in notifier.send_message.call_args_list))

    def test_cross_account_config_roundtrip_and_missing_file_validation(self) -> None:
        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            host_cfg_path = Path(tmp) / "config_host"
            cfg_dict = build_node_config_dict(
                node_name="acctA",
                compartment_id="ocid1.tenancy..t",
                subnet_id="ocid1.subnet..s",
                availability_domains=["AD-1"],
                targets=PRESETS["arm_amd_default"].targets,
                login_mode="ssh_key",
                self_terminate_on_complete=True,
                self_terminate_oci_config_file=str(host_cfg_path),
            )
            p = Path(tmp) / "config.yaml"
            p.write_text(yaml.safe_dump(cfg_dict, allow_unicode=True, sort_keys=False), encoding="utf-8")
            loaded = load_config(str(p))
            self.assertEqual(loaded.runtime.self_terminate_oci_config_file, str(host_cfg_path))
            # Missing host config file must fail validation when self_terminate_on_complete=True
            errs = validate_config(loaded, require_instance_ids=False)
            self.assertTrue(any("self_terminate_oci_config_file" in e for e in errs))
            host_cfg_path.write_text("[DEFAULT]\n", encoding="utf-8")
            self.assertFalse(any("self_terminate_oci_config_file" in e for e in validate_config(loaded, require_instance_ids=False)))


class TestTrialExpirySafetyNet(unittest.TestCase):
    def _mock_billing_client(
        self,
        *,
        created_at: datetime | None = None,
        credit_remaining: float | None = None,
        time_end: datetime | None = None,
        self_id: str = "ocid1.instance.oc1..jump",
        shape: str = "VM.Standard.E4.Flex",
    ) -> MagicMock:
        c = MagicMock()
        c.preflight_check.return_value = (["AD-1"], [])
        c.find_existing_instance.return_value = None
        c.get_self_instance_id.return_value = self_id
        c.get_instance_detail.return_value = {
            "id": self_id,
            "display_name": "jump-host",
            "shape": shape,
        }
        cfg_dict = {"tenancy": "ocid1.tenancy..t", "user": "ocid1.user..u", "region": "ap-tokyo-1"}

        sub = MagicMock()
        if credit_remaining is not None:
            sub.list_subscribed_services.return_value = SimpleNamespace(
                data=[
                    SimpleNamespace(
                        available_amount=str(credit_remaining),
                        currency=SimpleNamespace(iso_code="USD"),
                        time_end=time_end,
                    )
                ]
            )
        else:
            sub.list_subscribed_services.side_effect = RuntimeError("no onesub")

        idc = MagicMock()
        if created_at is not None:
            idc.get_compartment.return_value = SimpleNamespace(data=SimpleNamespace(time_created=created_at))
            idc.get_user.return_value = SimpleNamespace(data=SimpleNamespace(time_created=created_at))
        else:
            idc.get_compartment.side_effect = RuntimeError("no id")
            idc.get_user.side_effect = RuntimeError("no id")

        c.get_raw_config_and_oci.return_value = (
            cfg_dict,
            SimpleNamespace(
                onesubscription=SimpleNamespace(SubscribedServiceClient=lambda _: sub),
                identity=SimpleNamespace(IdentityClient=lambda _: idc),
            ),
        )
        return c

    def test_evaluate_trial_expiry_deadline_cases(self) -> None:
        from src.oci_billing import evaluate_trial_expiry_deadline

        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        # Day 29.0 -> False, 12h left until 29.5
        v1 = evaluate_trial_expiry_deadline(
            {"source": "account_age", "account_created_at": (now - timedelta(days=29.0)).isoformat()},
            now_utc=now,
        )
        self.assertFalse(v1["should_terminate"])
        self.assertAlmostEqual(v1["hours_remaining"], 12.0, places=1)

        # Day 29.5 -> True
        v2 = evaluate_trial_expiry_deadline(
            {"source": "account_age", "account_created_at": (now - timedelta(days=29.5)).isoformat()},
            now_utc=now,
        )
        self.assertTrue(v2["should_terminate"])

        # credit_api: time_end within 12h -> True
        v3 = evaluate_trial_expiry_deadline(
            {
                "source": "credit_api",
                "credit_remaining": 100.0,
                "currency": "USD",
                "time_end": (now + timedelta(hours=10)).isoformat(),
            },
            now_utc=now,
        )
        self.assertTrue(v3["should_terminate"])

        # credit_api: balance <= min_credit -> True
        v4 = evaluate_trial_expiry_deadline(
            {
                "source": "credit_api",
                "credit_remaining": 4.5,
                "currency": "USD",
                "time_end": (now + timedelta(days=10)).isoformat(),
            },
            now_utc=now,
        )
        self.assertTrue(v4["should_terminate"])

        # unknown -> never terminates
        v5 = evaluate_trial_expiry_deadline({"source": "unknown"}, now_utc=now)
        self.assertFalse(v5["should_terminate"])

    def test_same_account_day_29_6_triggers_auto_destruct_before_launch(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                account_label="trial-exp",
                instance=InstanceConfig(
                    display_name="oci-arm-free",
                    compartment_id="ocid1.tenancy..t",
                    availability_domains=["AD-1"],
                    subnet_id="ocid1.subnet..s",
                    image_id="ocid1.image..i",
                    shape=ARM_SHAPE,
                    ocpus=4,
                    memory_in_gbs=24,
                    boot_volume_size_in_gbs=150,
                    ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
                ),
                rate_limit=RateLimitConfig(heartbeat_interval_hours=24),
                telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
                report=ReportConfig(enable_oci_tags=False),
                runtime=RuntimeConfig(
                    state_dir=str(Path(tmp) / "state"),
                    log_file=str(Path(tmp) / "logs" / "l.log"),
                    self_terminate_on_complete=True,
                    self_terminate_on_trial_expiry=True,
                    self_terminate_delay_seconds=0,
                    trial_expiry_max_days=29.5,
                ),
            )
            client = self._mock_billing_client(created_at=now - timedelta(days=29.6))
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=client,
                notifier=notifier,
                sleep_fn=lambda _: None,
                clock_fn=lambda: 100.0,
                utc_now_fn=lambda: now,
            )
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            client.launch_instance.assert_not_called()
            client.terminate_instance.assert_called_once_with(
                "ocid1.instance.oc1..jump", preserve_boot_volume=False
            )
            self.assertTrue(any("防扣费兜底自毁" in str(c) for c in notifier.send_message.call_args_list))

    def test_cross_account_uses_host_account_age_not_expired_target_age(self) -> None:
        base_now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        now_box = [base_now]
        with tempfile.TemporaryDirectory() as tmp:
            host_cfg_path = Path(tmp) / "config_host"
            host_cfg_path.write_text("[DEFAULT]\n", encoding="utf-8")
            cfg = AppConfig(
                account_label="expired-target",
                instance=InstanceConfig(
                    display_name="oci-arm-free",
                    compartment_id="ocid1.tenancy..t",
                    availability_domains=["AD-1"],
                    subnet_id="ocid1.subnet..s",
                    image_id="ocid1.image..i",
                    shape=ARM_SHAPE,
                    ocpus=4,
                    memory_in_gbs=24,
                    boot_volume_size_in_gbs=150,
                    ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
                ),
                rate_limit=RateLimitConfig(heartbeat_interval_hours=24),
                telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
                report=ReportConfig(enable_oci_tags=False),
                runtime=RuntimeConfig(
                    state_dir=str(Path(tmp) / "state"),
                    log_file=str(Path(tmp) / "logs" / "l.log"),
                    self_terminate_on_complete=True,
                    self_terminate_on_trial_expiry=True,
                    self_terminate_delay_seconds=0,
                    self_terminate_oci_config_file=str(host_cfg_path),
                    trial_expiry_max_days=29.5,
                    trial_expiry_check_interval_hours=6.0,
                ),
            )
            # Target account is 60 days old (expired), host account is only 10 days old initially!
            target_client = self._mock_billing_client(
                created_at=base_now - timedelta(days=60),
                self_id="ocid1.instance.oc1..hostpaid",
            )
            host_client = self._mock_billing_client(
                created_at=base_now - timedelta(days=10),
                self_id="ocid1.instance.oc1..hostpaid",
                shape="VM.Standard.E4.Flex",
            )

            # First attempt returns capacity error and advances UTC clock past host's 29.5-day mark
            def _launch(*args, **kwargs):
                now_box[0] = base_now + timedelta(days=20)
                raise FakeCapErr()

            target_client.launch_instance.side_effect = _launch
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=target_client,
                notifier=notifier,
                sleep_fn=lambda _: None,
                clock_fn=lambda: 100.0,
                host_oci_client_factory=lambda p, pr: host_client,
                utc_now_fn=lambda: now_box[0],
            )
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            # Attempt 1 proceeded (did NOT falsely expire on target's 60-day age),
            # then attempt 2 detected host reached Day 30 and destroyed HOST VM via host_client!
            self.assertEqual(target_client.launch_instance.call_count, 1)
            target_client.terminate_instance.assert_not_called()
            host_client.terminate_instance.assert_called_once_with(
                "ocid1.instance.oc1..hostpaid", preserve_boot_volume=False
            )

    def test_trial_expiry_still_blocks_free_shape_jump_host(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                account_label="free-exp",
                instance=InstanceConfig(
                    display_name="oci-arm-free",
                    compartment_id="ocid1.tenancy..t",
                    availability_domains=["AD-1"],
                    subnet_id="ocid1.subnet..s",
                    image_id="ocid1.image..i",
                    shape=ARM_SHAPE,
                    ocpus=4,
                    memory_in_gbs=24,
                    boot_volume_size_in_gbs=150,
                    ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
                ),
                rate_limit=RateLimitConfig(heartbeat_interval_hours=24),
                telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
                report=ReportConfig(enable_oci_tags=False),
                runtime=RuntimeConfig(
                    state_dir=str(Path(tmp) / "state"),
                    log_file=str(Path(tmp) / "logs" / "l.log"),
                    self_terminate_on_trial_expiry=True,
                    self_terminate_delay_seconds=0,
                    trial_expiry_max_days=29.5,
                ),
            )
            client = self._mock_billing_client(
                created_at=now - timedelta(days=29.7),
                shape=ARM_SHAPE,
            )
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=client,
                notifier=notifier,
                sleep_fn=lambda _: None,
                clock_fn=lambda: 100.0,
                utc_now_fn=lambda: now,
            )
            self.assertEqual(svc.run(), EXIT_SUCCESS)
            client.terminate_instance.assert_not_called()
            self.assertTrue(any("安全保护拦截" in str(c) for c in notifier.send_message.call_args_list))

    def test_account_age_in_notifications_and_status_card(self) -> None:
        from src.oci_billing import format_account_age, get_account_created_at_iso
        from src.telegram_notifier import TelegramNotifier

        now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        created = now - timedelta(days=12.4)
        age_str = format_account_age(created.isoformat(), now_utc=now)
        self.assertIn("12.4 天", age_str)
        self.assertIn("2026-12-17", age_str)
        self.assertEqual(format_account_age(""), "")

        billing_client = self._mock_billing_client(created_at=created)
        self.assertEqual(get_account_created_at_iso(billing_client), created.isoformat())

        # Check TelegramNotifier & BotRelayNotifier include 账号年龄 line
        for notifier in (
            TelegramNotifier(enabled=False, bot_token="", chat_id=""),
            BotRelayNotifier(bot_url="http://127.0.0.1:9", token="t", node_name="n"),
        ):
            captured: list[str] = []
            notifier.send_message = lambda text, *a, **kw: (captured.append(text), True)[1]  # type: ignore[method-assign]
            cfg_dummy = AppConfig(
                account_label="n",
                instance=InstanceConfig(display_name="arm", shape=ARM_SHAPE, ocpus=4, memory_in_gbs=24, boot_volume_size_in_gbs=150),
            )
            notifier.notify_started(cfg_dummy, ["AD-1"], account_age=age_str)
            notifier.notify_success({"display_name": "arm", "id": "i1", "shape": ARM_SHAPE}, 3, 100.0, account_label="n", account_age=age_str)
            notifier.notify_heartbeat(10, 86400.0, 0, "ok", account_label="n", account_age=age_str)
            notifier.notify_all_completed([{"instance": {"display_name": "arm", "shape": ARM_SHAPE, "public_ip": "1.2.3.4"}}], account_label="n", account_age=age_str)
            self.assertEqual(len(captured), 4)
            for msg in captured:
                self.assertIn("账号年龄:", msg)
                self.assertIn("12.4 天", msg)

        # End-to-end: LauncherService -> StatusReportServer -> Bot card renders account age
        with tempfile.TemporaryDirectory() as tmp:
            token = "tok_age_e2e_123456"
            relayed: list[dict] = []
            store = NodeStore(Path(tmp) / "bot_data")
            store.create_node(1004, "age-node", token)
            srv = StatusReportServer(store=store, host="127.0.0.1", port=0, notify_callback=relayed.append)
            srv.start()
            try:
                base = f"http://127.0.0.1:{srv.actual_port}"
                cfg = AppConfig(
                    account_label="age-node",
                    instance=InstanceConfig(
                        display_name="oci-arm-free",
                        compartment_id="ocid1.tenancy..t",
                        availability_domains=["AD-1"],
                        subnet_id="ocid1.subnet..s",
                        image_id="ocid1.image..i",
                        shape=ARM_SHAPE,
                        ocpus=4,
                        memory_in_gbs=24,
                        boot_volume_size_in_gbs=150,
                        ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
                    ),
                    rate_limit=RateLimitConfig(heartbeat_interval_hours=24),
                    telegram=TelegramConfig(enabled=False, bot_token="", chat_id=""),
                    report=ReportConfig(bot_url=base, token=token, node_name="age-node", enable_oci_tags=False),
                    runtime=RuntimeConfig(state_dir=str(Path(tmp) / "state"), log_file=str(Path(tmp) / "logs" / "l.log")),
                )
                client = self._mock_billing_client(created_at=created)
                client.launch_instance.return_value = {
                    "id": "ocid1.instance..arm_age",
                    "display_name": "oci-arm-free",
                    "availability_domain": "AD-1",
                    "shape": ARM_SHAPE,
                    "lifecycle_state": "PROVISIONING",
                }
                client.wait_and_get_instance_ips.return_value = {"lifecycle_state": "RUNNING", "public_ip": "198.51.100.40"}
                relay = BotRelayNotifier(bot_url=base, token=token, node_name="age-node")
                svc = LauncherService(cfg=cfg, oci_client=client, notifier=relay, sleep_fn=lambda _: None, clock_fn=lambda: 100.0, utc_now_fn=lambda: now)
                self.assertEqual(svc.run(), EXIT_SUCCESS)

                started_evt = next(e for e in relayed if e["event"] == "started")
                succ_evt = next(e for e in relayed if e["event"] == "target_success")
                self.assertIn("12.4 天", started_evt["text"])
                self.assertIn("12.4 天", succ_evt["text"])

                node = store.get_node(1004, "age-node")
                card = bot._format_node_card(node, detailed=True, now_utc=now)
                self.assertIn("账号年龄: <b>12.4</b> 天（创建于 2026-12-17）", card)
            finally:
                srv.stop()


class TestBotCommandsAndScripts(unittest.TestCase):
    def test_register_bot_commands_role_based_and_fault_tolerant(self) -> None:
        import asyncio

        calls: list[tuple[list[tuple[str, str]], object]] = []

        class _Cmd:
            def __init__(self, command: str, description: str) -> None:
                self.command = command
                self.description = description

        class _ChatScope:
            def __init__(self, chat_id: int) -> None:
                self.kind = "chat"
                self.chat_id = chat_id

        class _FakeBot:
            async def set_my_commands(self, commands, scope=None) -> None:
                if getattr(scope, "chat_id", None) == 222:
                    raise RuntimeError("chat not found")
                calls.append(([(c.command, c.description) for c in commands], scope))

        default_scope = SimpleNamespace(kind="default")
        private_scope = SimpleNamespace(kind="private")

        asyncio.run(
            bot.register_bot_commands(
                _FakeBot(),
                {333, 222, 111},
                command_cls=_Cmd,
                default_scope=default_scope,
                private_scope=private_scope,
                chat_scope_cls=_ChatScope,
            )
        )

        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0][1], default_scope)
        self.assertEqual(calls[0][0], list(bot.USER_BOT_COMMANDS))
        self.assertEqual(calls[1][1], private_scope)
        self.assertEqual(calls[1][0], list(bot.USER_BOT_COMMANDS))

        expected_admin = list(bot.USER_BOT_COMMANDS + bot.ADMIN_EXTRA_COMMANDS)
        admin_chat_ids = [getattr(c[1], "chat_id") for c in calls[2:]]
        self.assertEqual(admin_chat_ids, [111, 333])
        self.assertEqual(calls[2][0], expected_admin)
        self.assertEqual(calls[3][0], expected_admin)

    def test_deploy_scripts_use_lf_line_endings(self) -> None:
        deploy_dir = PROJECT_ROOT / "deploy"
        files = sorted(list(deploy_dir.glob("*.sh")) + list(deploy_dir.glob("*.service")))
        self.assertGreater(len(files), 0)
        for fp in files:
            raw = fp.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"{fp.name} contains CRLF line endings")

    def test_deploy_scripts_exclude_needrestart_and_relax_start_limit(self) -> None:
        deploy_dir = PROJECT_ROOT / "deploy"
        svc_text = (deploy_dir / "oci-launcher.service").read_text(encoding="utf-8")
        self.assertIn("StartLimitIntervalSec=600", svc_text)
        self.assertIn("StartLimitBurst=10", svc_text)
        for name in ("quick_setup.sh", "install.sh"):
            text = (deploy_dir / name).read_text(encoding="utf-8")
            self.assertIn("99-oci-launcher.conf", text, name)
            self.assertIn("override_rc", text, name)
        for name in ("install_bot.sh", "update_bot.sh"):
            text = (deploy_dir / name).read_text(encoding="utf-8")
            self.assertIn("99-oci-bot.conf", text, name)
            self.assertIn("override_rc", text, name)


if __name__ == "__main__":
    unittest.main()
