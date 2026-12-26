"""Unit tests for presets, quota guard, OCI network auto-config, cloud-init, multi-target launcher, and multi-user Bot."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.bot_runner_mgr import RunnerManager  # noqa: E402
from src.bot_store import (  # noqa: E402
    AccountStore,
    parse_oci_config_text,
    verify_pem_matches_fingerprint,
)
from src.cloud_init import (  # noqa: E402
    OCI_MAX_USER_DATA_BASE64_BYTES,
    generate_runner_cloud_init,
)
from src.config import (  # noqa: E402
    AppConfig,
    InstanceConfig,
    RateLimitConfig,
    ReportConfig,
    RuntimeConfig,
    TelegramConfig,
    validate_config,
)
from src.launcher import EXIT_SUCCESS, LauncherService  # noqa: E402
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
    validate_free_tier_targets,
)
from src.telegram_notifier import TelegramNotifier  # noqa: E402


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
    def test_all_presets_are_valid(self) -> None:
        for key, plan in PRESETS.items():
            errors = validate_free_tier_targets(plan.targets)
            self.assertEqual(errors, [], f"Preset {key} failed validation: {errors}")

    def test_rejects_too_many_instances(self) -> None:
        targets = [
            TargetSpec("a1", AMD_FREE_SHAPE, 1, 1, 50),
            TargetSpec("a2", AMD_FREE_SHAPE, 1, 1, 50),
            TargetSpec("a3", ARM_SHAPE, 1, 6, 50),
        ]
        errors = validate_free_tier_targets(targets)
        self.assertTrue(any("总数超限" in e for e in errors))

    def test_rejects_storage_over_200gb(self) -> None:
        targets = [
            TargetSpec("arm1", ARM_SHAPE, 4, 24, 150),
            TargetSpec("amd1", AMD_FREE_SHAPE, 1, 1, 100),
        ]
        errors = validate_free_tier_targets(targets)
        self.assertTrue(any("总存储超限" in e for e in errors))

    def test_rejects_arm_over_4c24g(self) -> None:
        targets = [
            TargetSpec("arm1", ARM_SHAPE, 3, 18, 100),
            TargetSpec("arm2", ARM_SHAPE, 2, 12, 100),
        ]
        errors = validate_free_tier_targets(targets)
        self.assertTrue(any("OCPU" in e for e in errors))
        self.assertTrue(any("内存" in e for e in errors))

    def test_rejects_non_free_shape(self) -> None:
        targets = [TargetSpec("paid1", "VM.Standard.E4.Flex", 1, 1, 50)]
        errors = validate_free_tier_targets(targets)
        self.assertTrue(any("非 Always Free" in e for e in errors))

    def test_rejects_existing_plus_planned_exceeding_2(self) -> None:
        existing = [{"shape": ARM_SHAPE, "ocpus": 2, "memory_in_gbs": 12}]
        errors = validate_free_tier_targets(
            PRESETS["arm_amd_default"].targets,
            existing_free_instances=existing,
            existing_free_storage_gb=50,
        )
        self.assertTrue(any("总数超限" in e for e in errors))


class TestOciNetwork(unittest.TestCase):
    def _wrap(self, net: MagicMock) -> MagicMock:
        client = MagicMock()
        client.get_network_context.return_value = (net, _make_fake_models())
        return client

    def test_brand_new_account_creates_full_network(self) -> None:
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

        status = inspect_public_network(client, "ocid1.tenancy..t")
        self.assertFalse(status["ready"])
        self.assertFalse(status["has_public_subnet"])

        res = ensure_public_network_ready(client, "ocid1.tenancy..t")
        self.assertEqual(res["subnet"]["id"], "ocid1.subnet..1")
        net.create_vcn.assert_called_once()
        net.create_subnet.assert_called_once()
        net.create_internet_gateway.assert_called_once()
        net.update_route_table.assert_called_once()
        net.update_security_list.assert_called_once()
        rt_rules = net.update_route_table.call_args.args[1].route_rules
        self.assertEqual(rt_rules[0].destination, "0.0.0.0/0")
        self.assertEqual(rt_rules[0].network_entity_id, "ocid1.igw..1")
        sl_details = net.update_security_list.call_args.args[1]
        self.assertEqual(sl_details.ingress_security_rules[0].protocol, "all")
        self.assertEqual(sl_details.ingress_security_rules[0].source, "0.0.0.0/0")
        self.assertEqual(sl_details.egress_security_rules[0].protocol, "all")
        self.assertEqual(sl_details.egress_security_rules[0].destination, "0.0.0.0/0")

    def test_existing_subnet_preserves_rules_and_adds_missing_only(self) -> None:
        net = MagicMock()
        subnet = SimpleNamespace(
            id="ocid1.subnet..pub",
            display_name="pub-sub",
            vcn_id="ocid1.vcn..1",
            cidr_block="10.0.0.0/24",
            route_table_id="ocid1.rt..1",
            security_list_ids=["ocid1.sl..1"],
            prohibit_public_ip_on_vnic=False,
            lifecycle_state="AVAILABLE",
        )
        net.list_subnets.return_value = SimpleNamespace(data=[subnet])
        net.list_internet_gateways.return_value = SimpleNamespace(
            data=[SimpleNamespace(id="ocid1.igw..1", lifecycle_state="AVAILABLE", is_enabled=True)]
        )
        old_route = SimpleNamespace(destination="10.1.0.0/16", network_entity_id="ocid1.drg..1")
        net.get_route_table.return_value = SimpleNamespace(data=SimpleNamespace(route_rules=[old_route]))
        old_ssh = SimpleNamespace(protocol="6", source="0.0.0.0/0")
        all_egress = SimpleNamespace(protocol="all", destination="0.0.0.0/0")
        net.get_security_list.return_value = SimpleNamespace(
            data=SimpleNamespace(ingress_security_rules=[old_ssh], egress_security_rules=[all_egress])
        )
        client = self._wrap(net)

        res = ensure_public_network_ready(client, "ocid1.tenancy..t")
        net.create_vcn.assert_not_called()
        net.create_subnet.assert_not_called()
        net.create_internet_gateway.assert_not_called()
        rt_rules = net.update_route_table.call_args.args[1].route_rules
        self.assertEqual(len(rt_rules), 2)
        sl_details = net.update_security_list.call_args.args[1]
        self.assertEqual(len(sl_details.ingress_security_rules), 2)
        self.assertEqual(len(sl_details.egress_security_rules), 1)
        self.assertIn("添加默认路由 0.0.0.0/0 -> IGW", res["actions_taken"])
        self.assertIn("放行 IPv4 全部入站流量 (0.0.0.0/0)", res["actions_taken"])

    def test_fully_ready_network_is_idempotent_noop(self) -> None:
        net = MagicMock()
        subnet = SimpleNamespace(
            id="ocid1.subnet..pub",
            display_name="pub-sub",
            vcn_id="ocid1.vcn..1",
            cidr_block="10.0.0.0/24",
            route_table_id="ocid1.rt..1",
            security_list_ids=["ocid1.sl..1"],
            prohibit_public_ip_on_vnic=False,
            lifecycle_state="AVAILABLE",
        )
        net.list_subnets.return_value = SimpleNamespace(data=[subnet])
        net.list_internet_gateways.return_value = SimpleNamespace(
            data=[SimpleNamespace(id="ocid1.igw..1", lifecycle_state="AVAILABLE", is_enabled=True)]
        )
        net.get_route_table.return_value = SimpleNamespace(
            data=SimpleNamespace(
                route_rules=[SimpleNamespace(destination="0.0.0.0/0", network_entity_id="ocid1.igw..1")]
            )
        )
        net.get_security_list.return_value = SimpleNamespace(
            data=SimpleNamespace(
                ingress_security_rules=[SimpleNamespace(protocol="all", source="0.0.0.0/0")],
                egress_security_rules=[SimpleNamespace(protocol="all", destination="0.0.0.0/0")],
            )
        )
        client = self._wrap(net)

        status = inspect_public_network(client, "ocid1.tenancy..t")
        self.assertTrue(status["ready"])
        res = ensure_public_network_ready(client, "ocid1.tenancy..t")
        self.assertEqual(res["actions_taken"], [])
        net.update_route_table.assert_not_called()
        net.update_security_list.assert_not_called()


class TestCloudInitPackager(unittest.TestCase):
    def test_cloud_init_under_32kb_and_contains_expected_sections(self) -> None:
        pem, fp = _generate_test_rsa_pem_and_fp()
        oci_cfg = (
            "[DEFAULT]\n"
            "user=ocid1.user.oc1..u\n"
            f"fingerprint={fp}\n"
            "tenancy=ocid1.tenancy.oc1..t\n"
            "region=ap-tokyo-1\n"
            "key_file=<TODO>\n"
        )
        script, b64 = generate_runner_cloud_init(
            project_root=PROJECT_ROOT,
            account_label="tokyo1",
            oci_config_text=oci_cfg,
            oci_api_key_pem=pem.decode("utf-8"),
            compartment_id="ocid1.tenancy.oc1..t",
            subnet_id="ocid1.subnet.oc1..s",
            availability_domains=["Uglf:AP-TOKYO-1-AD-1"],
            telegram_bot_token="123:TOKEN",
            telegram_chat_id="-100123",
            preset_key="arm_amd_default",
            login_mode="both",
        )
        self.assertLessEqual(len(b64), OCI_MAX_USER_DATA_BASE64_BYTES)
        self.assertLess(len(b64), 8000)
        decoded = gzip.decompress(base64.b64decode(b64)).decode("utf-8")
        self.assertEqual(decoded, script)
        self.assertIn("curl -fsSL", script)
        self.assertIn("oci-autolaunch/archive/refs/heads/main.tar.gz", script)
        self.assertIn("trap notify_err ERR", script)
        self.assertIn("oci-launcher.service", script)
        self.assertIn("config.yaml", script)
        self.assertIn("/home/ubuntu/.oci/oci_api_key.pem", script)


class TestAccountStoreMultiUser(unittest.TestCase):
    def test_rejects_invalid_owner_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            cfg = "[DEFAULT]\nuser=a\nfingerprint=b\ntenancy=c\nregion=r"
            with self.assertRaises(ValueError):
                store.save_account("../1001", "acc1", cfg, b"x")
            with self.assertRaises(ValueError):
                store.save_account(1001, "../evil", cfg, b"x")

    def test_user_isolation_and_dynamic_authorization(self) -> None:
        pem1, fp1 = _generate_test_rsa_pem_and_fp()
        pem2, fp2 = _generate_test_rsa_pem_and_fp()
        self.assertTrue(verify_pem_matches_fingerprint(pem1, fp1))
        self.assertFalse(verify_pem_matches_fingerprint(pem1, "00:11:22:33"))

        cfg1 = (
            "[DEFAULT]\nuser=ocid1.user..1\n"
            f"fingerprint={fp1}\ntenancy=ocid1.tenancy..1\nregion=ap-tokyo-1\nkey_file=<TODO> # c\n"
        )
        cfg2 = (
            "[DEFAULT]\nuser=ocid1.user..2\n"
            f"fingerprint={fp2}\ntenancy=ocid1.tenancy..2\nregion=us-ashburn-1\n"
        )
        self.assertEqual(parse_oci_config_text(cfg1)["region"], "ap-tokyo-1")

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            # Both users can independently save an account named "tokyo1"
            store.save_account(1001, "tokyo1", cfg1, pem1)
            store.save_account(2002, "tokyo1", cfg2, pem2)

            self.assertEqual(store.get_account(1001, "tokyo1")["region"], "ap-tokyo-1")
            self.assertEqual(store.get_account(2002, "tokyo1")["region"], "us-ashburn-1")

            store.add_runner(1001, "tokyo1", {"instance_id": "ocid1.instance..u1", "display_name": "r1"})
            store.add_runner(2002, "tokyo1", {"instance_id": "ocid1.instance..u2", "display_name": "r2"})
            self.assertEqual([r["instance_id"] for r in store.list_runners(1001)], ["ocid1.instance..u1"])
            self.assertEqual([r["instance_id"] for r in store.list_runners(2002)], ["ocid1.instance..u2"])

            # Deleting user 1001's account does NOT affect user 2002
            self.assertTrue(store.delete_account(1001, "tokyo1"))
            self.assertEqual(store.list_accounts(1001), [])
            self.assertEqual(len(store.list_accounts(2002)), 1)

            # Dynamic authorization
            self.assertTrue(store.is_user_authorized(999, admin_ids={999}, static_allowed_ids=set()))
            self.assertFalse(store.is_user_authorized(2002, admin_ids={999}, static_allowed_ids=set()))
            store.grant_user(2002, granted_by=999, label="friend")
            self.assertTrue(store.is_user_authorized(2002, admin_ids={999}, static_allowed_ids=set()))
            self.assertEqual(store.list_granted_users()["2002"]["label"], "friend")
            self.assertTrue(store.revoke_user(2002))
            self.assertFalse(store.is_user_authorized(2002, admin_ids={999}, static_allowed_ids=set()))


class TestTelegramDelivery(unittest.TestCase):
    def test_send_document_multipart_and_password_spoiler(self) -> None:
        notifier = TelegramNotifier(enabled=True, bot_token="tok", chat_id="-99")
        captured: list[dict] = []

        class DummyResp:
            def read(self) -> bytes:
                return json.dumps({"ok": True}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=15):
            captured.append({"url": req.full_url, "data": req.data, "headers": dict(req.header_items())})
            return DummyResp()

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "id_ed25519"
            key_file.write_text("SECRET_KEY_CONTENT", encoding="utf-8")
            with patch("src.telegram_notifier.urllib.request.urlopen", side_effect=fake_urlopen):
                ok_doc = notifier.send_document(str(key_file), filename="vm.key", caption="key")
                ok_msg = notifier.notify_success(
                    {
                        "id": "ocid1.instance..1",
                        "display_name": "oci-arm-free",
                        "shape": ARM_SHAPE,
                        "availability_domain": "AD-1",
                        "lifecycle_state": "RUNNING",
                        "public_ip": "1.2.3.4",
                        "private_ip": "10.0.0.2",
                    },
                    attempts=2,
                    elapsed_seconds=120,
                    account_label="tokyo1",
                    login_info={"user": "ubuntu", "password": "Str0ng<Pw>!"},
                    target_index=1,
                    total_targets=2,
                )

        self.assertTrue(ok_doc)
        self.assertTrue(ok_msg)
        self.assertTrue(captured[0]["url"].endswith("/sendDocument"))
        self.assertIn(b"SECRET_KEY_CONTENT", captured[0]["data"])
        msg_body = json.loads(captured[1]["data"].decode("utf-8"))
        self.assertIn("<tg-spoiler>", msg_body["text"])
        self.assertIn("Str0ng&lt;Pw&gt;!", msg_body["text"])
        self.assertIn("(1/2)", msg_body["text"])


class TestMultiTargetLauncher(unittest.TestCase):
    def _build_multi_cfg(self, tmp: str, priv_key_path: str) -> AppConfig:
        base_kwargs = {
            "compartment_id": "ocid1.tenancy.oc1..t",
            "availability_domains": ["AD-1"],
            "subnet_id": "ocid1.subnet.oc1..s",
            "auto_select_image": True,
            "ssh_public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
            "ssh_private_key_file": priv_key_path,
            "login_mode": "both",
        }
        return AppConfig(
            account_label="tokyo1",
            enforce_free_tier_limits=True,
            targets=[
                InstanceConfig(
                    display_name="oci-arm-free",
                    shape=ARM_SHAPE,
                    ocpus=4,
                    memory_in_gbs=24,
                    boot_volume_size_in_gbs=150,
                    **base_kwargs,
                ),
                InstanceConfig(
                    display_name="oci-amd-free",
                    shape=AMD_FREE_SHAPE,
                    ocpus=1,
                    memory_in_gbs=1,
                    boot_volume_size_in_gbs=50,
                    **base_kwargs,
                ),
            ],
            rate_limit=RateLimitConfig(heartbeat_interval_hours=0),
            telegram=TelegramConfig(enabled=True, bot_token="tok", chat_id="-99"),
            runtime=RuntimeConfig(
                state_dir=str(Path(tmp) / "state"),
                log_file=str(Path(tmp) / "logs" / "launcher.log"),
            ),
        )

    def test_sequential_two_targets_and_resume_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv_key = Path(tmp) / "id_ed25519"
            priv_key.write_text("PRIV_DATA", encoding="utf-8")
            cfg = self._build_multi_cfg(tmp, str(priv_key))
            self.assertEqual(validate_config(cfg), [])

            oci_client = MagicMock()
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = [
                {
                    "id": "ocid1.instance..arm",
                    "display_name": "oci-arm-free",
                    "availability_domain": "AD-1",
                    "shape": ARM_SHAPE,
                    "lifecycle_state": "PROVISIONING",
                    "login_user": "ubuntu",
                    "login_password": "Pw1",
                },
                {
                    "id": "ocid1.instance..amd",
                    "display_name": "oci-amd-free",
                    "availability_domain": "AD-1",
                    "shape": AMD_FREE_SHAPE,
                    "lifecycle_state": "PROVISIONING",
                    "login_user": "ubuntu",
                    "login_password": "Pw2",
                },
            ]
            oci_client.wait_and_get_instance_ips.side_effect = [
                {"lifecycle_state": "RUNNING", "public_ip": "1.1.1.1", "private_ip": "10.0.0.1"},
                {"lifecycle_state": "RUNNING", "public_ip": "2.2.2.2", "private_ip": "10.0.0.2"},
            ]
            notifier = MagicMock()
            svc = LauncherService(cfg=cfg, oci_client=oci_client, notifier=notifier, sleep_fn=lambda _: None)
            rc = svc.run()

            self.assertEqual(rc, EXIT_SUCCESS)
            self.assertEqual(oci_client.launch_instance.call_count, 2)
            self.assertEqual(notifier.notify_success.call_count, 2)
            self.assertEqual(notifier.send_document.call_count, 2)
            notifier.notify_all_completed.assert_called_once()
            completed = json.loads((Path(tmp) / "state" / "completed.json").read_text("utf-8"))
            self.assertTrue(completed["all_completed"])
            self.assertNotIn("Pw1", json.dumps(completed))
            self.assertNotIn("Pw2", json.dumps(completed))


class TestOciBilling(unittest.TestCase):
    def _mock_client(self, oci_mod):
        cfg = {"tenancy": "ocid1.tenancy..t", "user": "ocid1.user..u", "region": "ap-tokyo-1"}
        c = MagicMock()
        c.get_raw_config_and_oci.return_value = (cfg, oci_mod)
        return c

    def test_credit_api_positive_balance(self) -> None:
        now = datetime(2026, 12, 24, tzinfo=timezone.utc)
        svc_rec = SimpleNamespace(
            available_amount="280.50",
            currency=SimpleNamespace(iso_code="USD"),
            time_end=now + timedelta(days=20),
        )
        sub_client = MagicMock()
        sub_client.list_subscribed_services.return_value = SimpleNamespace(data=[svc_rec])
        oci_mod = SimpleNamespace(
            onesubscription=SimpleNamespace(SubscribedServiceClient=lambda cfg: sub_client),
            identity=SimpleNamespace(IdentityClient=lambda cfg: MagicMock()),
        )
        res = check_trial_credit_eligibility(self._mock_client(oci_mod), now_utc=now)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["source"], "credit_api")
        self.assertAlmostEqual(res["credit_remaining"], 280.5)

    def test_credit_api_zero_or_expired_blocks(self) -> None:
        now = datetime(2026, 12, 24, tzinfo=timezone.utc)
        svc_rec = SimpleNamespace(
            available_amount="0",
            currency=SimpleNamespace(iso_code="USD"),
            time_end=now + timedelta(days=10),
        )
        sub_client = MagicMock()
        sub_client.list_subscribed_services.return_value = SimpleNamespace(data=[svc_rec])
        oci_mod = SimpleNamespace(
            onesubscription=SimpleNamespace(SubscribedServiceClient=lambda cfg: sub_client),
            identity=SimpleNamespace(IdentityClient=lambda cfg: MagicMock()),
        )
        res = check_trial_credit_eligibility(self._mock_client(oci_mod), now_utc=now)
        self.assertFalse(res["eligible"])
        self.assertEqual(res["source"], "credit_api")

    def test_fallback_account_age_within_30_days(self) -> None:
        now = datetime(2026, 12, 24, tzinfo=timezone.utc)
        sub_client = MagicMock()
        sub_client.list_subscribed_services.side_effect = RuntimeError("404 not found")
        id_client = MagicMock()
        id_client.get_compartment.return_value = SimpleNamespace(
            data=SimpleNamespace(time_created=now - timedelta(days=5))
        )
        id_client.get_user.return_value = SimpleNamespace(
            data=SimpleNamespace(time_created=now - timedelta(days=5))
        )
        oci_mod = SimpleNamespace(
            onesubscription=SimpleNamespace(SubscribedServiceClient=lambda cfg: sub_client),
            identity=SimpleNamespace(IdentityClient=lambda cfg: id_client),
        )
        res = check_trial_credit_eligibility(self._mock_client(oci_mod), now_utc=now)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["source"], "account_age")
        self.assertAlmostEqual(res["trial_days_remaining"], 25.0, places=1)

    def test_fallback_account_age_over_30_days_blocks(self) -> None:
        now = datetime(2026, 12, 24, tzinfo=timezone.utc)
        sub_client = MagicMock()
        sub_client.list_subscribed_services.side_effect = RuntimeError("403 forbidden")
        id_client = MagicMock()
        id_client.get_compartment.return_value = SimpleNamespace(
            data=SimpleNamespace(time_created=now - timedelta(days=35))
        )
        id_client.get_user.return_value = SimpleNamespace(
            data=SimpleNamespace(time_created=now - timedelta(days=35))
        )
        oci_mod = SimpleNamespace(
            onesubscription=SimpleNamespace(SubscribedServiceClient=lambda cfg: sub_client),
            identity=SimpleNamespace(IdentityClient=lambda cfg: id_client),
        )
        res = check_trial_credit_eligibility(self._mock_client(oci_mod), now_utc=now)
        self.assertFalse(res["eligible"])
        self.assertIn("30 天试用期", res["error"])


class TestRunnerManager(unittest.TestCase):
    def _make_oci_mod_with_age(self, age_days: float):
        now = datetime.now(timezone.utc)
        sub_client = MagicMock()
        sub_client.list_subscribed_services.side_effect = RuntimeError("unavailable")
        id_client = MagicMock()
        id_client.get_compartment.return_value = SimpleNamespace(
            data=SimpleNamespace(time_created=now - timedelta(days=age_days))
        )
        id_client.get_user.return_value = SimpleNamespace(
            data=SimpleNamespace(time_created=now - timedelta(days=age_days))
        )
        return SimpleNamespace(
            onesubscription=SimpleNamespace(SubscribedServiceClient=lambda cfg: sub_client),
            identity=SimpleNamespace(IdentityClient=lambda cfg: id_client),
        )

    def test_paid_vm_47gb_does_not_block_free_200gb_plan(self) -> None:
        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg_text = (
            "[DEFAULT]\nuser=ocid1.user..u\n"
            f"fingerprint={fp}\ntenancy=ocid1.tenancy..t\nregion=ap-tokyo-1\n"
        )
        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = (
            {"tenancy": "ocid1.tenancy..t", "user": "ocid1.user..u", "region": "ap-tokyo-1"},
            self._make_oci_mod_with_age(1),
        )
        fake_client.list_availability_domains.return_value = ["Uglf:AP-TOKYO-1-AD-1"]
        fake_client.discover_resources.return_value = {
            "region": "ap-tokyo-1",
            "availability_domains": ["Uglf:AP-TOKYO-1-AD-1"],
            "subnets": [],
        }
        fake_client.list_active_instances.return_value = [
            {
                "id": "ocid1.instance..paid",
                "display_name": "instance-manual-amd",
                "shape": "VM.Standard.E4.Flex",
                "ocpus": 1,
                "memory_in_gbs": 1,
            }
        ]
        fake_client.list_boot_volumes.return_value = [
            {"id": "ocid1.bv..paid", "size_in_gbs": 47}
        ]
        fake_client.list_boot_volume_attachments.return_value = [
            {"instance_id": "ocid1.instance..paid", "boot_volume_id": "ocid1.bv..paid"}
        ]
        fake_client.list_available_runner_shapes.return_value = ["VM.Standard.E4.Flex"]
        net = MagicMock()
        net.list_subnets.return_value = SimpleNamespace(data=[])
        fake_client.get_network_context.return_value = (net, _make_fake_models())

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg_text, pem)
            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=lambda _: fake_client)

            quota = mgr.check_account_free_quota(1001, "tokyo1", "arm_amd_default")
            self.assertTrue(quota["ok"], f"Unexpected errors: {quota['errors']}")
            self.assertEqual(quota["existing_free_storage_gb"], 0)
            self.assertEqual(quota["existing_paid_storage_gb"], 47)
            self.assertEqual(len(quota["effective_targets"]), 2)

    def test_existing_amd_free_auto_skips_amd_and_snipes_arm_only(self) -> None:
        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg_text = (
            "[DEFAULT]\nuser=ocid1.user..u\n"
            f"fingerprint={fp}\ntenancy=ocid1.tenancy..t\nregion=ap-tokyo-1\n"
        )
        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = (
            {"tenancy": "ocid1.tenancy..t", "user": "ocid1.user..u", "region": "ap-tokyo-1"},
            self._make_oci_mod_with_age(2),
        )
        fake_client.list_availability_domains.return_value = ["AD-1"]
        fake_client.discover_resources.return_value = {
            "region": "ap-tokyo-1",
            "availability_domains": ["AD-1"],
            "subnets": [],
        }
        fake_client.list_active_instances.return_value = [
            {"id": "ocid1.inst..amd", "display_name": "my-amd", "shape": AMD_FREE_SHAPE, "ocpus": 1, "memory_in_gbs": 1},
            {"id": "ocid1.inst..paid", "display_name": "jump", "shape": "VM.Standard.E4.Flex", "ocpus": 1, "memory_in_gbs": 1},
        ]
        fake_client.list_boot_volumes.return_value = [
            {"id": "bv-amd", "size_in_gbs": 50},
            {"id": "bv-paid", "size_in_gbs": 47},
        ]
        fake_client.list_boot_volume_attachments.return_value = [
            {"instance_id": "ocid1.inst..amd", "boot_volume_id": "bv-amd"},
            {"instance_id": "ocid1.inst..paid", "boot_volume_id": "bv-paid"},
        ]
        fake_client.list_available_runner_shapes.return_value = ["VM.Standard.E4.Flex"]
        net = MagicMock()
        net.list_subnets.return_value = SimpleNamespace(data=[])
        fake_client.get_network_context.return_value = (net, _make_fake_models())

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg_text, pem)
            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=lambda _: fake_client)

            quota = mgr.check_account_free_quota(1001, "tokyo1", "arm_amd_default")
            self.assertTrue(quota["ok"], f"Unexpected errors: {quota['errors']}")
            self.assertEqual([t.shape for t in quota["effective_targets"]], [ARM_SHAPE])
            self.assertEqual(quota["existing_free_storage_gb"], 50)
            self.assertEqual(quota["existing_paid_storage_gb"], 47)

    def test_full_free_capacity_or_expired_30d_blocks(self) -> None:
        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg_text = (
            "[DEFAULT]\nuser=ocid1.user..u\n"
            f"fingerprint={fp}\ntenancy=ocid1.tenancy..t\nregion=ap-tokyo-1\n"
        )
        fake_client = MagicMock()
        fake_client.list_availability_domains.return_value = ["AD-1"]
        fake_client.discover_resources.return_value = {
            "region": "ap-tokyo-1",
            "availability_domains": ["AD-1"],
            "subnets": [],
        }
        fake_client.list_available_runner_shapes.return_value = ["VM.Standard.E4.Flex"]
        net = MagicMock()
        net.list_subnets.return_value = SimpleNamespace(data=[])
        fake_client.get_network_context.return_value = (net, _make_fake_models())

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg_text, pem)
            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=lambda _: fake_client)

            # Case A: Already full free capacity
            fake_client.get_raw_config_and_oci.return_value = (
                {"tenancy": "ocid1.tenancy..t", "user": "ocid1.user..u", "region": "ap-tokyo-1"},
                self._make_oci_mod_with_age(3),
            )
            fake_client.list_active_instances.return_value = [
                {"id": "i1", "display_name": "arm", "shape": ARM_SHAPE, "ocpus": 4, "memory_in_gbs": 24},
                {"id": "i2", "display_name": "amd", "shape": AMD_FREE_SHAPE, "ocpus": 1, "memory_in_gbs": 1},
            ]
            fake_client.list_boot_volumes.return_value = [
                {"id": "b1", "size_in_gbs": 150},
                {"id": "b2", "size_in_gbs": 50},
            ]
            fake_client.list_boot_volume_attachments.return_value = [
                {"instance_id": "i1", "boot_volume_id": "b1"},
                {"instance_id": "i2", "boot_volume_id": "b2"},
            ]
            q_full = mgr.check_account_free_quota(1001, "tokyo1", "arm_amd_default")
            self.assertFalse(q_full["ok"])
            self.assertTrue(any("已满配" in e for e in q_full["errors"]))

            # Case B: Empty account older than 30 days
            fake_client.get_raw_config_and_oci.return_value = (
                {"tenancy": "ocid1.tenancy..t", "user": "ocid1.user..u", "region": "ap-tokyo-1"},
                self._make_oci_mod_with_age(45),
            )
            fake_client.list_active_instances.return_value = []
            fake_client.list_boot_volumes.return_value = []
            fake_client.list_boot_volume_attachments.return_value = []
            q_old = mgr.check_account_free_quota(1001, "tokyo1", "arm_amd_default")
            self.assertFalse(q_old["ok"])
            self.assertTrue(any("30 天试用期" in e for e in q_old["errors"]))

    def test_launch_prepares_network_and_terminates_isolated_runner(self) -> None:
        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg_text = (
            "[DEFAULT]\n"
            "user=ocid1.user.oc1..u\n"
            f"fingerprint={fp}\n"
            "tenancy=ocid1.tenancy.oc1..t\n"
            "region=ap-tokyo-1\n"
        )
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
                id="ocid1.subnet..auto",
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

        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = (
            {"tenancy": "ocid1.tenancy..t", "user": "ocid1.user..u", "region": "ap-tokyo-1"},
            self._make_oci_mod_with_age(1),
        )
        fake_client.get_network_context.return_value = (net, _make_fake_models())
        fake_client.list_availability_domains.return_value = ["Uglf:AP-TOKYO-1-AD-1"]
        fake_client.discover_resources.return_value = {
            "region": "ap-tokyo-1",
            "availability_domains": ["Uglf:AP-TOKYO-1-AD-1"],
            "subnets": [],
        }
        fake_client.list_active_instances.return_value = []
        fake_client.list_boot_volumes.return_value = []
        fake_client.list_boot_volume_attachments.return_value = []
        fake_client.list_available_runner_shapes.return_value = ["VM.Standard.E4.Flex"]
        fake_client.resolve_latest_ubuntu_image.return_value = "ocid1.image..amd"
        fake_client.launch_instance.return_value = {
            "id": "ocid1.instance..runner1",
            "display_name": "oci-runner-tokyo1-test",
            "availability_domain": "Uglf:AP-TOKYO-1-AD-1",
            "shape": "VM.Standard.E4.Flex",
            "lifecycle_state": "PROVISIONING",
        }

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg_text, pem)
            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=lambda _: fake_client)

            # Read-only quota check succeeds even before subnet exists
            quota = mgr.check_account_free_quota(1001, "tokyo1", "arm_amd_default")
            self.assertTrue(quota["ok"])
            self.assertFalse(quota["network"]["ready"])
            net.create_vcn.assert_not_called()

            # Launch auto-creates network, route, IPv4 all-traffic rules, and runner
            rec = mgr.launch_runner_for_account(
                owner_id=1001,
                account_name="tokyo1",
                preset_key="arm_amd_default",
                login_mode="ssh_key",
                telegram_bot_token="tok",
                telegram_chat_id="1001",
            )
            self.assertEqual(rec["instance_id"], "ocid1.instance..runner1")
            self.assertLessEqual(rec["cloud_init_b64_bytes"], OCI_MAX_USER_DATA_BASE64_BYTES)
            self.assertTrue(len(rec["network_actions"]) >= 4)
            net.create_vcn.assert_called_once()
            net.update_security_list.assert_called_once()

            mgr.terminate_runner(1001, "tokyo1", "ocid1.instance..runner1")
            fake_client.terminate_instance.assert_called_once_with(
                "ocid1.instance..runner1", preserve_boot_volume=False
            )
            self.assertEqual(store.list_runners(1001, "tokyo1")[0]["status"], "TERMINATED")


class TestSnipeStatusTracking(unittest.TestCase):
    def test_launcher_reports_tags_and_resumes_stats(self) -> None:
        from src.oci_errors import ClassifiedError, ErrorAction

        class FakeCapErr(Exception):
            status = 500
            code = "InternalError"
            message = "Out of host capacity."

        with tempfile.TemporaryDirectory() as tmp:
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
                ),
                rate_limit=RateLimitConfig(heartbeat_interval_hours=0),
                telegram=TelegramConfig(enabled=True, bot_token="tok", chat_id="1001"),
                runtime=RuntimeConfig(
                    state_dir=str(Path(tmp) / "state"),
                    log_file=str(Path(tmp) / "logs" / "launcher.log"),
                ),
                report=ReportConfig(enable_oci_tags=True, report_every_attempts=2),
            )
            # Pre-seed stats.json with 10 previous attempts to verify resume
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "stats.json").write_text(
                json.dumps({"total_attempts": 10, "total_429": 1, "target_attempts": {"oci-arm-free": 10}}),
                encoding="utf-8",
            )

            oci_client = MagicMock()
            oci_client.get_self_instance_id.return_value = "ocid1.instance.oc1.ap-tokyo-1.runner"
            oci_client.preflight_check.return_value = (["AD-1"], [])
            oci_client.find_existing_instance.return_value = None
            oci_client.launch_instance.side_effect = [
                FakeCapErr(),
                FakeCapErr(),
                {
                    "id": "ocid1.instance..arm",
                    "display_name": "oci-arm-free",
                    "availability_domain": "AD-1",
                    "shape": ARM_SHAPE,
                    "lifecycle_state": "PROVISIONING",
                },
            ]
            oci_client.wait_and_get_instance_ips.return_value = {
                "lifecycle_state": "RUNNING",
                "public_ip": "1.2.3.4",
                "private_ip": "10.0.0.2",
            }
            notifier = MagicMock()
            svc = LauncherService(
                cfg=cfg,
                oci_client=oci_client,
                notifier=notifier,
                sleep_fn=lambda _: None,
                report_tags_every=2,
            )
            rc = svc.run()
            self.assertEqual(rc, EXIT_SUCCESS)

            # Should have reported startup + completion (attempts went 10 -> 13)
            self.assertGreaterEqual(oci_client.update_instance_tags.call_count, 2)
            last_tags = oci_client.update_instance_tags.call_args.args[1]
            self.assertEqual(last_tags["oci_snipe_status"], "COMPLETED")
            self.assertEqual(last_tags["oci_snipe_attempts"], "13")
            self.assertEqual(last_tags["oci_snipe_target_attempts"], "13")
            self.assertEqual(last_tags["oci_snipe_done"], "1/1")
            self.assertEqual(last_tags["oci_snipe_429"], "1")

            stats_on_disk = json.loads((state_dir / "stats.json").read_text("utf-8"))
            self.assertEqual(stats_on_disk["total_attempts"], 13)

    def test_get_account_and_all_sniping_statuses(self) -> None:
        now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        pem1, fp1 = _generate_test_rsa_pem_and_fp()
        pem2, fp2 = _generate_test_rsa_pem_and_fp()
        cfg1 = f"[DEFAULT]\nuser=u1\nfingerprint={fp1}\ntenancy=t1\nregion=ap-tokyo-1\n"
        cfg2 = f"[DEFAULT]\nuser=u2\nfingerprint={fp2}\ntenancy=t2\nregion=us-ashburn-1\n"

        c1 = MagicMock()
        c1.list_active_instances.return_value = [
            {
                "id": "ocid1.instance..r1",
                "display_name": "oci-runner-tokyo1",
                "shape": "VM.Standard.E4.Flex",
                "lifecycle_state": "RUNNING",
                "freeform_tags": {
                    "oci_snipe_status": "RUNNING",
                    "oci_snipe_target": "oci-arm-free",
                    "oci_snipe_attempts": "48",
                    "oci_snipe_target_attempts": "30",
                    "oci_snipe_429": "2",
                    "oci_snipe_done": "1/2",
                    "oci_snipe_last_err": "out_of_host_capacity",
                    "oci_snipe_started_at": (now - timedelta(hours=2)).isoformat(),
                    "oci_snipe_updated_at": (now - timedelta(minutes=3)).isoformat(),
                },
            },
            {
                "id": "ocid1.instance..amd",
                "display_name": "oci-amd-free",
                "shape": AMD_FREE_SHAPE,
                "lifecycle_state": "RUNNING",
                "freeform_tags": {},
            },
        ]
        c1.get_instance_detail.return_value = {"lifecycle_state": "TERMINATED"}

        c2 = MagicMock()
        c2.list_active_instances.side_effect = RuntimeError("temporary 401")

        def factory(cfg_path: str):
            return c1 if "tokyo1" in cfg_path else c2

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg1, pem1)
            store.save_account(1001, "ashburn1", cfg2, pem2)
            store.add_runner(1001, "tokyo1", {"instance_id": "ocid1.instance..r1", "display_name": "oci-runner-tokyo1", "preset_key": "arm_amd_default"})
            store.add_runner(1001, "tokyo1", {"instance_id": "ocid1.instance..gone", "display_name": "old-runner", "preset_key": "arm_only"})

            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=factory)
            st = mgr.get_account_snipe_status(1001, "tokyo1", now_utc=now)

            self.assertEqual(len(st["active_runners"]), 1)
            r = st["active_runners"][0]
            self.assertEqual(r["total_attempts"], 48)
            self.assertEqual(r["target_attempts"], 30)
            self.assertEqual(r["rate_limit_hits"], 2)
            self.assertEqual(r["done_progress"], "1/2")
            self.assertEqual(r["current_target"], "oci-arm-free")
            self.assertAlmostEqual(r["stale_minutes"], 3.0, places=1)
            self.assertEqual(len(st["free_instances"]), 1)

            # Terminated runner should have been auto-healed in store
            runners_after = {x["instance_id"]: x["status"] for x in store.list_runners(1001, "tokyo1")}
            self.assertEqual(runners_after["ocid1.instance..gone"], "TERMINATED")

            # Batch query isolates c2 error while returning c1 live data
            all_st = mgr.get_all_sniping_statuses(1001, now_utc=now)
            by_acc = {x["account_name"]: x for x in all_st}
            self.assertIn("tokyo1", by_acc)
            self.assertIn("ashburn1", by_acc)
            self.assertIn("401", by_acc["ashburn1"]["error"])


class TestOciAuditFallback(unittest.TestCase):
    def _ev(self, event_type: str, ev_time: datetime, resource_name: str, status: str = "", message: str = ""):
        return SimpleNamespace(
            event_type=event_type,
            event_time=ev_time,
            data=SimpleNamespace(
                event_name="LaunchInstance",
                resource_name=resource_name,
                response=SimpleNamespace(status=status, message=message),
                request=None,
            ),
        )

    def test_deduplicates_begin_end_paginates_and_excludes_runner(self) -> None:
        from src.oci_audit import query_audit_launch_stats

        now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        start = now - timedelta(hours=2)

        page1 = SimpleNamespace(
            data=[
                # Runner creation itself (status=200 right at start_time, even with empty resource_name) -> MUST be excluded
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", start + timedelta(seconds=5), "", "200", "OK"),
                # Attempt 1: begin (500, empty resource_name) + no .end -> MUST count once
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", start + timedelta(minutes=5), "", "500", "Out of host capacity."),
                # Attempt 2: 429
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", start + timedelta(minutes=20), "oci-arm-free", "429", "TooManyRequests"),
                # Async .end event -> MUST be ignored so nothing is double-counted
                self._ev("com.oraclecloud.computeApi.LaunchInstance.end", start + timedelta(minutes=22), "oci-runner-acc-1", "200", "OK"),
            ],
            headers={"opc-next-page": "page2"},
        )
        page2 = SimpleNamespace(
            data=[
                # Attempt 3: 500 with empty resource_name
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", now - timedelta(minutes=4), "", "500", "Out of host capacity."),
                # Unrelated event -> ignored
                SimpleNamespace(event_type="com.oraclecloud.virtualNetwork.GetSubnet", event_time=now, data=SimpleNamespace()),
            ],
            headers={},
        )
        audit_client = MagicMock()
        audit_client.list_events.side_effect = [page1, page2]
        oci_mod = SimpleNamespace(audit=SimpleNamespace(AuditClient=lambda cfg: audit_client))
        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = ({"tenancy": "t1"}, oci_mod)

        res = query_audit_launch_stats(
            fake_client,
            "t1",
            start_time=start,
            now_utc=now,
            exclude_display_names={"oci-runner-acc-1"},
            default_target="arm_amd_default",
        )
        self.assertTrue(res["has_telemetry"])
        self.assertEqual(res["telemetry_source"], "audit")
        self.assertEqual(res["total_attempts"], 3)
        self.assertEqual(res["rate_limit_hits"], 1)
        self.assertEqual(res["capacity_errors"], 2)
        self.assertEqual(res["current_target"], "oci-arm-free")
        self.assertEqual(res["snipe_status"], "RUNNING")
        self.assertAlmostEqual(res["stale_minutes"], 4.0, places=1)
        self.assertAlmostEqual(res["uptime_seconds"], 7200.0, places=1)
        self.assertEqual(audit_client.list_events.call_count, 2)

    def test_runner_manager_uses_audit_only_when_tags_missing(self) -> None:
        now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg = f"[DEFAULT]\nuser=u1\nfingerprint={fp}\ntenancy=t1\nregion=ap-tokyo-1\n"

        # Case 1: Legacy runner without tags -> calls Audit API (real .begin event format)
        audit_client = MagicMock()
        audit_client.list_events.return_value = SimpleNamespace(
            data=[
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", now - timedelta(minutes=5), "", "500", "Out of host capacity."),
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", now - timedelta(minutes=3), "", "500", "Out of host capacity."),
            ],
            headers={},
        )
        oci_mod = SimpleNamespace(audit=SimpleNamespace(AuditClient=lambda cfg: audit_client))
        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = ({"tenancy": "t1"}, oci_mod)
        fake_client.list_active_instances.return_value = [
            {
                "id": "ocid1.inst..legacy",
                "display_name": "oci-runner-legacy",
                "shape": "VM.Standard.E4.Flex",
                "lifecycle_state": "RUNNING",
                "time_created": (now - timedelta(hours=3)).isoformat(),
                "freeform_tags": {},
            }
        ]

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg, pem)
            store.add_runner(
                1001,
                "tokyo1",
                {
                    "instance_id": "ocid1.inst..legacy",
                    "display_name": "oci-runner-legacy",
                    "preset_key": "arm_amd_default",
                },
            )
            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=lambda _: fake_client)

            st = mgr.get_account_snipe_status(1001, "tokyo1", now_utc=now)
            r = st["active_runners"][0]
            self.assertTrue(r["has_telemetry"])
            self.assertEqual(r["telemetry_source"], "audit")
            self.assertEqual(r["total_attempts"], 2)
            self.assertEqual(r["current_target"], "arm_amd_default")
            self.assertEqual(audit_client.list_events.call_count, 1)

            # Case 2: Tagged runner -> skips Audit API
            audit_client.list_events.reset_mock()
            fake_client.list_active_instances.return_value[0]["freeform_tags"] = {
                "oci_snipe_status": "RUNNING",
                "oci_snipe_attempts": "99",
            }
            st2 = mgr.get_account_snipe_status(1001, "tokyo1", now_utc=now)
            self.assertEqual(st2["active_runners"][0]["telemetry_source"], "tags")
            self.assertEqual(st2["active_runners"][0]["total_attempts"], 99)
            audit_client.list_events.assert_not_called()

    def test_chunks_48h_audit_window_uses_next_page_and_caches_locally(self) -> None:
        from src.oci_audit import query_audit_launch_stats

        now = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
        start = now - timedelta(hours=40)

        # Simulate 2 chunks (newest-first): chunk1 (last 24h) has 2 pages via resp.next_page; chunk2 (older 16h) has 1 page
        c1_p1 = SimpleNamespace(
            data=[
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", now - timedelta(minutes=10), "", "500", "Out of host capacity."),
            ],
            next_page="tok_p2",
            headers={},
        )
        c1_p2 = SimpleNamespace(
            data=[
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", now - timedelta(hours=12), "", "429", "TooManyRequests"),
            ],
            next_page=None,
            headers={},
        )
        c2_p1 = SimpleNamespace(
            data=[
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", start + timedelta(hours=1), "", "500", "Out of host capacity."),
            ],
            next_page=None,
            headers={},
        )
        audit_client = MagicMock()
        audit_client.list_events.side_effect = [c1_p1, c1_p2, c2_p1]
        oci_mod = SimpleNamespace(audit=SimpleNamespace(AuditClient=lambda cfg: audit_client))
        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = ({"tenancy": "t1"}, oci_mod)

        res = query_audit_launch_stats(
            fake_client, "t1", start_time=start, now_utc=now, default_target="arm_amd_default"
        )
        self.assertEqual(res["total_attempts"], 3)
        self.assertEqual(res["rate_limit_hits"], 1)
        self.assertEqual(audit_client.list_events.call_count, 3)
        # Ensure microseconds stripped on every call
        for call in audit_client.list_events.call_args_list:
            self.assertEqual(call.kwargs["start_time"].microsecond, 0)
            self.assertEqual(call.kwargs["end_time"].microsecond, 0)

        # Verify sync_legacy_runners_oci writes live_status.json and local queries read it with 0 OCI calls
        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg = f"[DEFAULT]\nuser=u1\nfingerprint={fp}\ntenancy=t1\nregion=ap-tokyo-1\n"
        audit_client.list_events.side_effect = [c1_p1, c1_p2, c2_p1]
        fake_client.list_active_instances.return_value = [
            {
                "id": "ocid1.inst..old1",
                "display_name": "oci-runner-old1",
                "shape": "VM.Standard.E4.Flex",
                "lifecycle_state": "RUNNING",
                "time_created": start.isoformat(),
                "freeform_tags": {},
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg, pem)
            store.add_runner(
                1001,
                "tokyo1",
                {
                    "instance_id": "ocid1.inst..old1",
                    "display_name": "oci-runner-old1",
                    "preset_key": "arm_amd_default",
                    "push_enabled": False,
                },
            )
            factory = MagicMock(return_value=fake_client)
            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=factory)

            synced = mgr.sync_legacy_runners_oci(1001, now_utc=now)
            self.assertEqual(len(synced), 1)
            self.assertEqual(synced[0]["active_runners"][0]["total_attempts"], 3)

            # Now local status MUST return cached count with ZERO additional OCI calls
            factory.reset_mock()
            local = mgr.get_all_local_statuses(1001, now_utc=now)
            factory.assert_not_called()
            lr = local[0]["active_runners"][0]
            self.assertTrue(lr["has_telemetry"])
            self.assertEqual(lr["telemetry_source"], "audit_cached")
            self.assertEqual(lr["total_attempts"], 3)
            self.assertEqual(lr["rate_limit_hits"], 1)

    def test_timeout_budget_stops_pagination_and_returns_partial_stats(self) -> None:
        from src.oci_audit import query_audit_launch_stats

        now = datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc)
        start = now - timedelta(hours=40)

        p1 = SimpleNamespace(
            data=[
                self._ev("com.oraclecloud.computeApi.LaunchInstance.begin", now - timedelta(minutes=5), "", "500", "Out of host capacity."),
            ],
            next_page="infinite_next",
            headers={},
        )
        audit_client = MagicMock()
        audit_client.list_events.return_value = p1
        oci_mod = SimpleNamespace(audit=SimpleNamespace(AuditClient=lambda cfg: audit_client))
        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = ({"tenancy": "t1"}, oci_mod)

        # Fake monotonic clock: 0.0 (deadline=15), 0.1 (outer loop), 0.2 (inner loop before p1), then 20.0 (after p1)
        ticks = iter([0.0, 0.1, 0.2, 20.0])
        with patch("src.oci_audit.time.monotonic", side_effect=lambda: next(ticks, 20.0)):
            res = query_audit_launch_stats(
                fake_client, "t1", start_time=start, now_utc=now, timeout_seconds=15.0
            )
        self.assertTrue(res["has_telemetry"])
        self.assertEqual(res["total_attempts"], 1)
        self.assertIn("限时15s", res["audit_window_note"])
        self.assertEqual(audit_client.list_events.call_count, 1)


class TestProgressBreakdown(unittest.TestCase):
    def test_multi_target_push_includes_completed_and_pending_specs(self) -> None:
        import urllib.request

        from src.report_server import StatusReportServer

        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg_text = f"[DEFAULT]\nuser=u1\nfingerprint={fp}\ntenancy=t1\nregion=ap-tokyo-1\n"

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg_text, pem)
            store.add_runner(
                1001,
                "tokyo1",
                {
                    "instance_id": "ocid1.inst..m1",
                    "display_name": "oci-runner-m1",
                    "shape": "VM.Standard.E4.Flex",
                    "preset_key": "arm_amd_default",
                    "push_enabled": True,
                },
            )
            token = "prog_tok_987654"
            store.register_report_token(
                token=token,
                owner_id=1001,
                account_name="tokyo1",
                runner_name="oci-runner-m1",
                instance_id="ocid1.inst..m1",
            )
            srv = StatusReportServer(store=store, host="127.0.0.1", port=0)
            srv.start()
            try:
                base_kwargs = {
                    "compartment_id": "ocid1.tenancy..t",
                    "availability_domains": ["AD-1"],
                    "subnet_id": "ocid1.subnet..s",
                    "auto_select_image": True,
                    "ssh_public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@host",
                }
                cfg = AppConfig(
                    account_label="tokyo1",
                    targets=[
                        InstanceConfig(
                            display_name="oci-amd-free",
                            shape=AMD_FREE_SHAPE,
                            ocpus=1,
                            memory_in_gbs=1,
                            boot_volume_size_in_gbs=50,
                            **base_kwargs,
                        ),
                        InstanceConfig(
                            display_name="oci-arm-free",
                            shape=ARM_SHAPE,
                            ocpus=4,
                            memory_in_gbs=24,
                            boot_volume_size_in_gbs=150,
                            **base_kwargs,
                        ),
                    ],
                    rate_limit=RateLimitConfig(heartbeat_interval_hours=0),
                    telegram=TelegramConfig(enabled=True, bot_token="tok", chat_id="1001"),
                    runtime=RuntimeConfig(
                        state_dir=str(Path(tmp) / "r_state"),
                        log_file=str(Path(tmp) / "r_logs" / "launcher.log"),
                    ),
                    report=ReportConfig(
                        webhook_url=f"http://127.0.0.1:{srv.actual_port}/report",
                        token=token,
                        runner_name="oci-runner-m1",
                        enable_oci_tags=False,
                        report_every_attempts=1,
                    ),
                )
                oci_client = MagicMock()
                oci_client.preflight_check.return_value = (["AD-1"], [])
                oci_client.find_existing_instance.return_value = None
                oci_client.launch_instance.side_effect = [
                    {
                        "id": "ocid1.inst..amd",
                        "display_name": "oci-amd-free",
                        "availability_domain": "AD-1",
                        "shape": AMD_FREE_SHAPE,
                        "lifecycle_state": "PROVISIONING",
                    },
                    RuntimeError("stop after first"),
                ]
                oci_client.wait_and_get_instance_ips.return_value = {
                    "lifecycle_state": "RUNNING",
                    "public_ip": "203.0.113.10",
                    "private_ip": "10.0.0.5",
                }
                svc = LauncherService(
                    cfg=cfg, oci_client=oci_client, notifier=MagicMock(), sleep_fn=lambda _: None
                )
                try:
                    svc.run()
                except Exception:
                    pass

                # Read local zero-OCI status after AMD finished and ARM is still pending
                client_factory = MagicMock()
                mgr = RunnerManager(store, PROJECT_ROOT, client_factory=client_factory)
                st = mgr.get_local_account_status(1001, "tokyo1")
                client_factory.assert_not_called()

                r = st["active_runners"][0]
                self.assertEqual(len(r["completed_targets"]), 1)
                self.assertEqual(r["completed_targets"][0]["display_name"], "oci-amd-free")
                self.assertEqual(r["completed_targets"][0]["public_ip"], "203.0.113.10")
                self.assertEqual(r["completed_targets"][0]["boot_volume_size_in_gbs"], 50)
                self.assertEqual(len(r["pending_targets"]), 1)
                self.assertEqual(r["pending_targets"][0]["display_name"], "oci-arm-free")
                self.assertEqual(r["pending_targets"][0]["ocpus"], 4.0)
                self.assertEqual(r["pending_targets"][0]["memory_in_gbs"], 24.0)
                self.assertEqual(r["pending_targets"][0]["boot_volume_size_in_gbs"], 150)
                self.assertTrue(r["pending_targets"][0]["active"])

                import bot

                card = bot._format_account_status_card(st, detailed=True)
                self.assertIn("已完成 (1)", card)
                self.assertIn("AMD Micro (1C/1G/50G盘)", card)
                self.assertIn("203.0.113.10", card)
                self.assertIn("未完成 (1)", card)
                self.assertIn("ARM (4C/24G/150G盘)", card)
                self.assertIn("[抢机中]", card)
            finally:
                srv.stop()

    def test_legacy_runner_computes_completed_and_pending_from_preset(self) -> None:
        now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg = f"[DEFAULT]\nuser=u1\nfingerprint={fp}\ntenancy=t1\nregion=ap-singapore-1\n"

        audit_client = MagicMock()
        audit_client.list_events.return_value = SimpleNamespace(
            data=[
                SimpleNamespace(
                    event_type="com.oraclecloud.computeApi.LaunchInstance.begin",
                    event_time=now - timedelta(minutes=5),
                    data=SimpleNamespace(
                        event_name="LaunchInstance",
                        resource_name="",
                        response=SimpleNamespace(status="500", message="Out of host capacity."),
                        request=None,
                    ),
                )
            ],
            next_page=None,
            headers={},
        )
        oci_mod = SimpleNamespace(audit=SimpleNamespace(AuditClient=lambda c: audit_client))
        fake_client = MagicMock()
        fake_client.get_raw_config_and_oci.return_value = ({"tenancy": "t1"}, oci_mod)
        fake_client.list_active_instances.return_value = [
            {
                "id": "ocid1.inst..old_sg",
                "display_name": "oci-runner-sg",
                "shape": "VM.Standard.E4.Flex",
                "lifecycle_state": "RUNNING",
                "time_created": (now - timedelta(hours=10)).isoformat(),
                "freeform_tags": {},
            },
            {
                "id": "ocid1.inst..amd_done",
                "display_name": "oci-amd-free",
                "shape": AMD_FREE_SHAPE,
                "ocpus": 1,
                "memory_in_gbs": 1,
                "lifecycle_state": "RUNNING",
                "freeform_tags": {},
            },
        ]

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "sg1", cfg, pem)
            store.add_runner(
                1001,
                "sg1",
                {
                    "instance_id": "ocid1.inst..old_sg",
                    "display_name": "oci-runner-sg",
                    "preset_key": "arm_amd_default",
                    "push_enabled": False,
                },
            )
            mgr = RunnerManager(store, PROJECT_ROOT, client_factory=lambda _: fake_client)
            synced = mgr.get_account_snipe_status(1001, "sg1", now_utc=now)
            r = synced["active_runners"][0]
            self.assertEqual([c["display_name"] for c in r["completed_targets"]], ["oci-amd-free"])
            self.assertEqual([p["display_name"] for p in r["pending_targets"]], ["oci-arm-free"])

            # Local cache read also retains completed + pending specs
            local = mgr.get_local_account_status(1001, "sg1", now_utc=now)
            lr = local["active_runners"][0]
            self.assertEqual([c["display_name"] for c in lr["completed_targets"]], ["oci-amd-free"])
            self.assertEqual([p["display_name"] for p in lr["pending_targets"]], ["oci-arm-free"])


class TestPushReportZeroOciCorrelation(unittest.TestCase):
    def test_webhook_push_zero_oci_calls_and_token_revocation(self) -> None:
        import urllib.error
        import urllib.request

        from src.report_server import StatusReportServer

        pem, fp = _generate_test_rsa_pem_and_fp()
        cfg_text = f"[DEFAULT]\nuser=u1\nfingerprint={fp}\ntenancy=t1\nregion=ap-tokyo-1\n"

        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(tmp)
            store.save_account(1001, "tokyo1", cfg_text, pem)
            store.add_runner(
                1001,
                "tokyo1",
                {
                    "instance_id": "ocid1.inst..push1",
                    "display_name": "oci-runner-tokyo1-push",
                    "shape": "VM.Standard.E4.Flex",
                    "preset_key": "arm_amd_default",
                    "push_enabled": True,
                },
            )
            token = "test_secret_token_123456"
            store.register_report_token(
                token=token,
                owner_id=1001,
                account_name="tokyo1",
                runner_name="oci-runner-tokyo1-push",
                instance_id="ocid1.inst..push1",
            )

            srv = StatusReportServer(store=store, host="127.0.0.1", port=0)
            srv.start()
            try:
                base = f"http://127.0.0.1:{srv.actual_port}"
                # 1. /health returns 200
                with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

                # 2. Unauthorized POST /report returns 401
                bad_req = urllib.request.Request(
                    f"{base}/report",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                # 3. LauncherService pushes live status to webhook and NEVER writes OCI tags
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
                    ),
                    rate_limit=RateLimitConfig(heartbeat_interval_hours=0),
                    telegram=TelegramConfig(enabled=True, bot_token="tok", chat_id="1001"),
                    runtime=RuntimeConfig(
                        state_dir=str(Path(tmp) / "runner_state"),
                        log_file=str(Path(tmp) / "runner_logs" / "launcher.log"),
                    ),
                    report=ReportConfig(
                        webhook_url=f"{base}/report",
                        token=token,
                        runner_name="oci-runner-tokyo1-push",
                        enable_oci_tags=False,
                        report_every_attempts=1,
                    ),
                )
                oci_client = MagicMock()
                oci_client.preflight_check.return_value = (["AD-1"], [])
                oci_client.find_existing_instance.return_value = None
                oci_client.launch_instance.return_value = {
                    "id": "ocid1.instance..arm_new",
                    "display_name": "oci-arm-free",
                    "availability_domain": "AD-1",
                    "shape": ARM_SHAPE,
                    "lifecycle_state": "PROVISIONING",
                }
                oci_client.wait_and_get_instance_ips.return_value = {
                    "lifecycle_state": "RUNNING",
                    "public_ip": "1.2.3.4",
                    "private_ip": "10.0.0.2",
                }
                svc = LauncherService(
                    cfg=cfg, oci_client=oci_client, notifier=MagicMock(), sleep_fn=lambda _: None
                )
                self.assertEqual(svc.run(), EXIT_SUCCESS)
                oci_client.update_instance_tags.assert_not_called()

                # 4. Local status query returns full stats with ZERO OCI client instantiations
                client_factory = MagicMock()
                mgr = RunnerManager(store, PROJECT_ROOT, client_factory=client_factory)
                st_all = mgr.get_all_local_statuses(1001)
                self.assertEqual(len(st_all), 1)
                r = st_all[0]["active_runners"][0]
                self.assertTrue(r["has_telemetry"])
                self.assertEqual(r["telemetry_source"], "push")
                self.assertEqual(r["snipe_status"], "COMPLETED")
                self.assertEqual(r["total_attempts"], 1)
                self.assertEqual(st_all[0]["free_instances"][0]["public_ip"], "1.2.3.4")
                client_factory.assert_not_called()

                # 5. Revoking runner revokes its token immediately (401)
                store.mark_runner_terminated(1001, "tokyo1", "ocid1.inst..push1")
                revoked_req = urllib.request.Request(
                    f"{base}/report",
                    data=b'{"status":"RUNNING"}',
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(revoked_req, timeout=5)
                self.assertEqual(ctx2.exception.code, 401)
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
