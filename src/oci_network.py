"""OCI public network inspection and idempotent IPv4 all-traffic auto-configuration."""

from __future__ import annotations

import ipaddress
import logging
from typing import Any

logger = logging.getLogger(__name__)


def _pick_free_subnet_cidr(vcn_cidr: str, existing_cidrs: list[str]) -> str:
    """Choose the first non-overlapping /24 CIDR block inside vcn_cidr."""
    vcn_net = ipaddress.ip_network(vcn_cidr, strict=False)
    if vcn_net.prefixlen >= 24:
        return str(vcn_net)

    used = [ipaddress.ip_network(c, strict=False) for c in existing_cidrs if c]
    for candidate in vcn_net.subnets(new_prefix=24):
        if all(not candidate.overlaps(u) for u in used):
            return str(candidate)
    raise RuntimeError(f"VCN {vcn_cidr} 内没有可用的 /24 子网地址段")


def _list_available_subnets(net: Any, compartment_id: str) -> list[Any]:
    resp = net.list_subnets(compartment_id=compartment_id)
    return [s for s in resp.data if getattr(s, "lifecycle_state", "") == "AVAILABLE"]


def _get_enabled_igws(net: Any, compartment_id: str, vcn_id: str) -> list[Any]:
    resp = net.list_internet_gateways(compartment_id=compartment_id, vcn_id=vcn_id)
    return [
        g
        for g in resp.data
        if getattr(g, "lifecycle_state", "") == "AVAILABLE"
        and bool(getattr(g, "is_enabled", True))
    ]


def _has_igw_default_route(route_rules: list[Any], enabled_igw_ids: set[str]) -> bool:
    for rule in route_rules or []:
        if (
            str(getattr(rule, "destination", "")) == "0.0.0.0/0"
            and str(getattr(rule, "network_entity_id", "")) in enabled_igw_ids
        ):
            return True
    return False


def _has_ipv4_all_ingress(ingress_rules: list[Any]) -> bool:
    for r in ingress_rules or []:
        if (
            str(getattr(r, "protocol", "")).lower() == "all"
            and str(getattr(r, "source", "")) == "0.0.0.0/0"
        ):
            return True
    return False


def _has_ipv4_all_egress(egress_rules: list[Any]) -> bool:
    for r in egress_rules or []:
        if (
            str(getattr(r, "protocol", "")).lower() == "all"
            and str(getattr(r, "destination", "")) == "0.0.0.0/0"
        ):
            return True
    return False


def inspect_public_network(oci_client: Any, compartment_id: str) -> dict[str, Any]:
    """Read-only check of public subnet, 0.0.0.0/0 -> IGW route, and IPv4 all-traffic rules."""
    net, _ = oci_client.get_network_context()
    subnets = _list_available_subnets(net, compartment_id)
    public_subnet = next(
        (s for s in subnets if not bool(getattr(s, "prohibit_public_ip_on_vnic", False))),
        None,
    )

    if public_subnet is None:
        return {
            "ready": False,
            "subnet": None,
            "has_public_subnet": False,
            "has_igw_route": False,
            "has_ipv4_all_ingress": False,
            "has_ipv4_all_egress": False,
            "missing": [
                "公网子网/VCN",
                "0.0.0.0/0 -> IGW 路由",
                "IPv4 全流量入站/出站安全规则",
            ],
        }

    enabled_igws = _get_enabled_igws(net, compartment_id, public_subnet.vcn_id)
    enabled_igw_ids = {str(g.id) for g in enabled_igws}

    rt = net.get_route_table(public_subnet.route_table_id).data
    has_igw_route = _has_igw_default_route(list(rt.route_rules or []), enabled_igw_ids)

    has_ingress = False
    has_egress = False
    sl_ids = list(getattr(public_subnet, "security_list_ids", []) or [])
    for sl_id in sl_ids:
        sl = net.get_security_list(sl_id).data
        if not has_ingress and _has_ipv4_all_ingress(list(sl.ingress_security_rules or [])):
            has_ingress = True
        if not has_egress and _has_ipv4_all_egress(list(sl.egress_security_rules or [])):
            has_egress = True

    missing: list[str] = []
    if not has_igw_route:
        missing.append("0.0.0.0/0 -> IGW 路由")
    if not has_ingress:
        missing.append("IPv4 全流量入站放行 (0.0.0.0/0)")
    if not has_egress:
        missing.append("IPv4 全流量出站放行 (0.0.0.0/0)")

    return {
        "ready": has_igw_route and has_ingress and has_egress,
        "subnet": {
            "id": public_subnet.id,
            "display_name": public_subnet.display_name,
            "vcn_id": public_subnet.vcn_id,
            "cidr_block": public_subnet.cidr_block,
            "route_table_id": public_subnet.route_table_id,
            "security_list_ids": sl_ids,
            "public_ip_allowed": True,
        },
        "has_public_subnet": True,
        "has_igw_route": has_igw_route,
        "has_ipv4_all_ingress": has_ingress,
        "has_ipv4_all_egress": has_egress,
        "missing": missing,
    }


def ensure_public_network_ready(oci_client: Any, compartment_id: str) -> dict[str, Any]:
    """Idempotently ensure VCN, public subnet, IGW default route, and IPv4 all-traffic rules."""
    net, models = oci_client.get_network_context()
    actions: list[str] = []

    # 1. Ensure VCN and public subnet exist
    subnets = _list_available_subnets(net, compartment_id)
    public_subnet = next(
        (s for s in subnets if not bool(getattr(s, "prohibit_public_ip_on_vnic", False))),
        None,
    )

    if public_subnet is None:
        vcns_resp = net.list_vcns(compartment_id=compartment_id)
        vcn = next(
            (v for v in vcns_resp.data if getattr(v, "lifecycle_state", "") == "AVAILABLE"),
            None,
        )
        if vcn is None:
            vcn_details = models.CreateVcnDetails(
                cidr_block="10.0.0.0/16",
                compartment_id=compartment_id,
                display_name="oci-free-vcn",
                dns_label="ocifree",
            )
            vcn = net.create_vcn(vcn_details).data
            actions.append("创建 VCN (10.0.0.0/16)")
            logger.info("已创建 VCN: %s (%s)", vcn.display_name, vcn.id)

        existing_in_vcn = [
            s.cidr_block for s in subnets if getattr(s, "vcn_id", "") == vcn.id
        ]
        subnet_cidr = _pick_free_subnet_cidr(vcn.cidr_block, existing_in_vcn)
        subnet_details = models.CreateSubnetDetails(
            compartment_id=compartment_id,
            vcn_id=vcn.id,
            cidr_block=subnet_cidr,
            display_name="oci-free-public-subnet",
            prohibit_public_ip_on_vnic=False,
            route_table_id=vcn.default_route_table_id,
            security_list_ids=[vcn.default_security_list_id],
        )
        public_subnet = net.create_subnet(subnet_details).data
        actions.append(f"创建公网子网 ({subnet_cidr})")
        logger.info("已创建公网子网: %s (%s)", public_subnet.display_name, public_subnet.id)

    # 2. Ensure enabled Internet Gateway and 0.0.0.0/0 -> IGW route
    enabled_igws = _get_enabled_igws(net, compartment_id, public_subnet.vcn_id)
    if enabled_igws:
        igw = enabled_igws[0]
        enabled_igw_ids = {str(g.id) for g in enabled_igws}
    else:
        igw_details = models.CreateInternetGatewayDetails(
            compartment_id=compartment_id,
            vcn_id=public_subnet.vcn_id,
            display_name="oci-free-igw",
            is_enabled=True,
        )
        igw = net.create_internet_gateway(igw_details).data
        enabled_igw_ids = {str(igw.id)}
        actions.append("创建 Internet Gateway")
        logger.info("已创建 Internet Gateway: %s", igw.id)

    rt = net.get_route_table(public_subnet.route_table_id).data
    existing_routes = list(rt.route_rules or [])
    if not _has_igw_default_route(existing_routes, enabled_igw_ids):
        existing_routes.append(
            models.RouteRule(
                destination="0.0.0.0/0",
                destination_type="CIDR_BLOCK",
                network_entity_id=igw.id,
            )
        )
        net.update_route_table(
            public_subnet.route_table_id,
            models.UpdateRouteTableDetails(route_rules=existing_routes),
        )
        actions.append("添加默认路由 0.0.0.0/0 -> IGW")
        logger.info("已为路由表 %s 添加 0.0.0.0/0 -> %s", public_subnet.route_table_id, igw.id)

    # 3. Ensure IPv4 all-traffic ingress and egress rules on security list
    sl_ids = list(getattr(public_subnet, "security_list_ids", []) or [])
    if sl_ids:
        loaded_sls = [(sl_id, net.get_security_list(sl_id).data) for sl_id in sl_ids]
        has_ingress = any(
            _has_ipv4_all_ingress(list(sl.ingress_security_rules or []))
            for _, sl in loaded_sls
        )
        has_egress = any(
            _has_ipv4_all_egress(list(sl.egress_security_rules or []))
            for _, sl in loaded_sls
        )
        if not has_ingress or not has_egress:
            primary_sl_id, primary_sl = loaded_sls[0]
            new_ingress = list(primary_sl.ingress_security_rules or [])
            new_egress = list(primary_sl.egress_security_rules or [])
            if not has_ingress:
                new_ingress.append(
                    models.IngressSecurityRule(
                        protocol="all",
                        source="0.0.0.0/0",
                        source_type="CIDR_BLOCK",
                        is_stateless=False,
                        description="Allow all IPv4 ingress",
                    )
                )
                actions.append("放行 IPv4 全部入站流量 (0.0.0.0/0)")
            if not has_egress:
                new_egress.append(
                    models.EgressSecurityRule(
                        protocol="all",
                        destination="0.0.0.0/0",
                        destination_type="CIDR_BLOCK",
                        is_stateless=False,
                        description="Allow all IPv4 egress",
                    )
                )
                actions.append("放行 IPv4 全部出站流量 (0.0.0.0/0)")
            net.update_security_list(
                primary_sl_id,
                models.UpdateSecurityListDetails(
                    ingress_security_rules=new_ingress,
                    egress_security_rules=new_egress,
                ),
            )
            logger.info("已更新安全列表 %s 放行 IPv4 全流量", primary_sl_id)

    return {
        "subnet": {
            "id": public_subnet.id,
            "display_name": public_subnet.display_name,
            "vcn_id": public_subnet.vcn_id,
            "cidr_block": public_subnet.cidr_block,
            "public_ip_allowed": True,
        },
        "actions_taken": actions,
    }
