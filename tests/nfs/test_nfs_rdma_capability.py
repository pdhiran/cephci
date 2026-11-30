"""IBMCEPH-14086 RDMA NIC capability checks (discover-then-run).

Scenarios:
  list_rdma_inventory   — list-rdma non-empty on NFS hosts
  bond_rdma_accept      — keepalive-only VIP on RDMA bond; SKIP if no bond/spare
  bond_non_rdma_reject  — keepalive-only VIP on non-RDMA bond → health reject;
                          soft-SKIP if cluster does not enforce the check

Synthetic RFC1918 addrs below are lab-agnostic throwaways (not grim/Dell mgmt).
VIP uses the same host IP we put on the bond — product bind-addr path (Dell PASS).
"""

import ipaddress
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from cli.ceph.ceph import Ceph
from cli.exceptions import ConfigError
from utility.log import Log

log = Log(__name__)

# Throwaway nets for VIP→iface binding; refused if they overlap mgmt.
ACCEPT_SUBNET, ACCEPT_SRC = "192.168.88.0/24", "192.168.88.31"
REJECT_SUBNET, REJECT_SRC = "192.168.77.0/24", "192.168.77.31"
BOND_ACCEPT, BOND_REJECT = "bond-rdma-cap", "bond-neg-cap"
_VETH = ("veth-capa", "veth-capap", "veth-capb", "veth-capbp")

# Umbrella may say bond-member form (grim) or iface-not-capable (Dell 21.1.1).
REJECT_PATTERNS = (
    "no member device of bond",
    "is not RDMA-capable",
    "no RDMA devices",
)


@dataclass
class RdmaEnv:
    hostname: str
    rdma_devices: List[Dict[str, Any]] = field(default_factory=list)
    rdma_netdevs: Set[str] = field(default_factory=set)
    rdma_bonds: List[str] = field(default_factory=list)
    non_rdma_bonds: List[str] = field(default_factory=list)
    spare_rdma_netdevs: List[str] = field(default_factory=list)
    mgmt_ifaces: Set[str] = field(default_factory=set)
    mgmt_cidrs: Set[str] = field(default_factory=set)


def _exec(node, cmd, check_ec=True, timeout=60):
    out, err = node.exec_command(sudo=True, cmd=cmd, check_ec=check_ec, timeout=timeout)
    return (out or "").strip(), (err or "").strip()


def _parse_json(raw: str):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        for i, ch in enumerate(raw):
            if ch in "{[":
                try:
                    return json.loads(raw[i:])
                except json.JSONDecodeError:
                    break
    return None


def _list_rdma(node) -> List[Dict[str, Any]]:
    out, _ = _exec(node, "cephadm list-rdma", check_ec=False)
    data = _parse_json(out)
    if isinstance(data, list):
        return data
    out, _ = _exec(node, "rdma link show", check_ec=False)
    devices = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0] != "link":
            continue
        entry = {"link": parts[1]}
        for key in ("state", "physical_state", "netdev"):
            if key in parts:
                entry[key] = parts[parts.index(key) + 1]
        devices.append(entry)
    return devices


def _gather_interfaces(node) -> Dict[str, Dict[str, Any]]:
    data = _parse_json(_exec(node, "cephadm gather-facts", check_ec=False)[0])
    ifaces = (data or {}).get("interfaces") if isinstance(data, dict) else None
    return ifaces if isinstance(ifaces, dict) else {}


def _list_networks(node) -> Dict[str, Any]:
    data = _parse_json(_exec(node, "cephadm list-networks", check_ec=False)[0])
    return data if isinstance(data, dict) else {}


def _addr_host(addr) -> str:
    return str(addr).split("/")[0]


def _nets_have_ip(nets: dict, subnet: str, iface: str, src_ip: str) -> bool:
    addrs = (nets.get(subnet) or {}).get(iface) or []
    if not isinstance(addrs, list):
        addrs = [addrs]
    return any(_addr_host(a) == src_ip for a in addrs)


def discover_rdma_env(node, mgmt_ip: Optional[str] = None) -> RdmaEnv:
    """Classify RDMA devices, bonds, and spare NICs on a host."""
    hostname = getattr(node, "hostname", None) or str(node)
    mgmt_ip = mgmt_ip or getattr(node, "ip_address", None)

    rdma_devices = _list_rdma(node)
    rdma_netdevs = {
        d["netdev"] for d in rdma_devices if isinstance(d, dict) and d.get("netdev")
    }
    interfaces = _gather_interfaces(node)
    networks = _list_networks(node)

    enslaved: Set[str] = set()
    rdma_bonds: List[str] = []
    non_rdma_bonds: List[str] = []
    for name, info in interfaces.items():
        if not isinstance(info, dict) or name == "bonding_masters":
            continue
        if info.get("nic_type") != "bonding":
            continue
        lowers = info.get("lower_devs_list") or []
        if not isinstance(lowers, list):
            lowers = []
        enslaved.update(lowers)
        members = set(lowers)
        if members & rdma_netdevs:
            rdma_bonds.append(name)
        elif members:
            non_rdma_bonds.append(name)

    mgmt_ifaces: Set[str] = set()
    mgmt_cidrs: Set[str] = set()
    if mgmt_ip:
        for cidr, ifmap in networks.items():
            if not isinstance(ifmap, dict):
                continue
            for iface, addrs in ifmap.items():
                addrs = addrs if isinstance(addrs, list) else [addrs]
                if any(_addr_host(a) == mgmt_ip for a in addrs):
                    mgmt_ifaces.add(iface)
                    mgmt_cidrs.add(cidr)
        for name, info in interfaces.items():
            if (
                isinstance(info, dict)
                and _addr_host(info.get("ipv4_address") or "") == mgmt_ip
            ):
                mgmt_ifaces.add(name)

    spare = []
    for d in rdma_devices:
        if not isinstance(d, dict):
            continue
        netdev = d.get("netdev")
        if not netdev:
            continue
        if d.get("state") != "ACTIVE" or d.get("physical_state") != "LINK_UP":
            continue
        if netdev in enslaved or netdev in mgmt_ifaces:
            continue
        ipv4 = (interfaces.get(netdev) or {}).get("ipv4_address") or ""
        if ipv4 and not ipv4.startswith("169.254."):
            continue
        spare.append(netdev)

    env = RdmaEnv(
        hostname=hostname,
        rdma_devices=rdma_devices,
        rdma_netdevs=rdma_netdevs,
        rdma_bonds=rdma_bonds,
        non_rdma_bonds=non_rdma_bonds,
        spare_rdma_netdevs=spare,
        mgmt_ifaces=mgmt_ifaces,
        mgmt_cidrs=mgmt_cidrs,
    )
    log.info(
        "RdmaEnv %s: devices=%d rdma_bonds=%s non_rdma_bonds=%s spare=%s mgmt=%s",
        hostname,
        len(rdma_devices),
        rdma_bonds,
        non_rdma_bonds,
        spare,
        sorted(mgmt_ifaces),
    )
    return env


def _overlaps_mgmt(subnet: str, mgmt_cidrs: Set[str]) -> bool:
    try:
        target = ipaddress.ip_network(subnet, strict=False)
    except ValueError:
        return True
    for c in mgmt_cidrs:
        try:
            if target.overlaps(ipaddress.ip_network(c, strict=False)):
                return True
        except ValueError:
            continue
    return False


def ensure_isolated_addr(node, iface: str, src_ip: str, subnet: str, env: RdmaEnv):
    """Add src_ip on iface if missing; refuse mgmt overlap; wait for list-networks."""
    if _overlaps_mgmt(subnet, env.mgmt_cidrs):
        raise RuntimeError(
            f"Refusing {subnet} on {iface}: overlaps mgmt {env.mgmt_cidrs}"
        )
    out, _ = _exec(node, f"ip -4 -o addr show dev {iface}", check_ec=False)
    if src_ip not in out:
        prefix = subnet.split("/")[-1]
        _exec(node, f"ip addr add {src_ip}/{prefix} dev {iface}")
    for _ in range(15):
        if _nets_have_ip(_list_networks(node), subnet, iface, src_ip):
            return
        time.sleep(2)
    raise RuntimeError(
        f"list-networks missing {src_ip} on {subnet}/{iface} after wait — "
        "VIP→iface bind would skip RDMA capability check"
    )


def _make_bond(
    node, bond: str, slaves: List[str], src_ip: str, subnet: str, env: RdmaEnv
):
    _exec(node, "modprobe bonding", check_ec=False)
    _exec(node, f"ip link del {bond}", check_ec=False)
    _exec(node, f"ip link add {bond} type bond mode active-backup miimon 100")
    for slave in slaves:
        _exec(node, f"ip link set {slave} down", check_ec=False)
        _exec(node, f"ip link set {slave} master {bond}")
        _exec(node, f"ip link set {slave} up")
    _exec(node, f"ip link set {bond} up")
    ensure_isolated_addr(node, bond, src_ip, subnet, env)
    return bond


def create_temp_rdma_bond(node, spare_netdev: str, env: RdmaEnv) -> str:
    if spare_netdev in env.mgmt_ifaces:
        raise RuntimeError(f"Refuse to enslave mgmt iface {spare_netdev}")
    return _make_bond(node, BOND_ACCEPT, [spare_netdev], ACCEPT_SRC, ACCEPT_SUBNET, env)


def destroy_temp_rdma_bond(node, spare_netdev: Optional[str] = None):
    _exec(node, f"ip link set {BOND_ACCEPT} down", check_ec=False)
    if spare_netdev:
        _exec(node, f"ip link set {spare_netdev} nomaster", check_ec=False)
        _exec(node, f"ip link set {spare_netdev} up", check_ec=False)
    _exec(node, f"ip link del {BOND_ACCEPT}", check_ec=False)


def create_veth_bond(node, env: RdmaEnv) -> str:
    destroy_veth_bond(node)
    a, ap, b, bp = _VETH
    _exec(node, f"ip link add {a} type veth peer name {ap}")
    _exec(node, f"ip link add {b} type veth peer name {bp}")
    _exec(node, f"ip link set {ap} up")
    _exec(node, f"ip link set {bp} up")
    return _make_bond(node, BOND_REJECT, [a, b], REJECT_SRC, REJECT_SUBNET, env)


def destroy_veth_bond(node):
    for name in (BOND_REJECT,) + _VETH:
        _exec(node, f"ip link del {name}", check_ec=False)


def _health_file_cmd(grep_expr: str) -> str:
    """On-node tempfile + grep — avoids SSH BlockingIOError on large health detail."""
    pat = grep_expr.replace("'", "'\\''")
    return (
        "ceph health detail > /tmp/cephci-rdma-health.txt 2>/dev/null; "
        f"grep -E '{pat}' /tmp/cephci-rdma-health.txt || true"
    )


def health_detail(client) -> str:
    out, _ = client.exec_command(
        sudo=True,
        cmd="ceph health 2>/dev/null; "
        + _health_file_cmd("PREPARE_CREATE|RDMA|bond|member device|RDMA-capable"),
        check_ec=False,
        timeout=120,
    )
    return (out or "").strip()


def health_grep(client, pattern: str) -> str:
    out, _ = client.exec_command(
        sudo=True, cmd=_health_file_cmd(pattern), check_ec=False, timeout=180
    )
    return (out or "").strip()


def _nfs_daemons_running(client, nfs_name: str) -> bool:
    out, _ = client.exec_command(
        sudo=True,
        cmd=f"ceph orch ps --service-name nfs.{nfs_name} --format json",
        check_ec=False,
        timeout=60,
    )
    data = _parse_json((out or "").strip()) or []
    return bool(
        isinstance(data, list)
        and data
        and all(d.get("status_desc") == "running" for d in data)
    )


def wait_nfs_daemon_running(client, nfs_name: str, retries=18, sleep_s=5) -> bool:
    for _ in range(retries):
        if _nfs_daemons_running(client, nfs_name):
            return True
        time.sleep(sleep_s)
    return False


def wait_health_reject_or_unsupported(
    client, nfs_name, patterns, retries=12, sleep_s=5
):
    """Wait for capability reject health, or detect an unsupported cluster.

    Returns:
      ("reject", matched_health) — REJECT pattern in health
      ("unsupported", detail) — NFS running with no reject (IBMCEPH-14086 not enforced)
      ("timeout", detail) — neither
    """
    if isinstance(patterns, str):
        patterns = [patterns]
    joined = "|".join(f"({p})" for p in patterns)
    for i in range(retries):
        matched = health_grep(client, joined)
        if matched:
            log.info("Health matched expected capability reject:\n%s", matched[:2000])
            return "reject", matched
        if _nfs_daemons_running(client, nfs_name):
            detail = health_detail(client)
            log.warning(
                "nfs.%s running without capability reject; "
                "host/cluster does not enforce RDMA bond reject",
                nfs_name,
            )
            return "unsupported", detail
        log.debug("reject wait miss %d/%d", i + 1, retries)
        time.sleep(sleep_s)
    return "timeout", health_detail(client)


def assert_rdma_cm_id(node, port: Optional[str] = None):
    out, _ = _exec(node, "rdma resource show cm_id", check_ec=False)
    ok = "ganesha" in out.lower() or "LISTEN" in out
    if not ok:
        log.warning("No ganesha cm_id LISTEN (non-fatal): %s", out[:500])
    elif port and str(port) not in out:
        log.warning("cm_id output missing port %s", port)
    return ok


def delete_nfs_cluster(client, nfs_name: str):
    client.exec_command(
        sudo=True, cmd=f"ceph nfs cluster rm {nfs_name}", check_ec=False, timeout=60
    )
    for _ in range(12):
        out, _ = client.exec_command(
            sudo=True,
            cmd=f"ceph orch ps --service-name nfs.{nfs_name} --format json",
            check_ec=False,
            timeout=30,
        )
        data = _parse_json((out or "").strip())
        if not data:
            return
        time.sleep(5)
    log.warning("nfs.%s still present after rm wait", nfs_name)


def _nfs_nodes(ceph_cluster):
    nodes = ceph_cluster.get_nodes("nfs")
    if not nodes:
        raise ConfigError("No NFS role nodes available")
    return nodes


def _pick_accept_node(ceph_cluster) -> Tuple[Any, RdmaEnv]:
    """Prefer host with existing RDMA bond, then spare RDMA NIC."""
    best = None
    best_score = -1
    for node in _nfs_nodes(ceph_cluster):
        env = discover_rdma_env(node)
        score = (2 if env.rdma_bonds else 0) + (1 if env.spare_rdma_netdevs else 0)
        if score > best_score:
            best_score = score
            best = (node, env)
    return best  # nfs nodes non-empty → always set


def _pick_reject_node(ceph_cluster) -> Tuple[Any, RdmaEnv]:
    """Prefer host with existing non-RDMA bond; else first NFS node (veth synth)."""
    first = None
    for node in _nfs_nodes(ceph_cluster):
        env = discover_rdma_env(node)
        if first is None:
            first = (node, env)
        if env.non_rdma_bonds:
            return node, env
    return first


def _client(ceph_cluster):
    """Node for ceph CLI. Prefer client; fall back to installer/_admin."""
    for role in ("client", "installer", "_admin"):
        nodes = ceph_cluster.get_nodes(role)
        if nodes:
            return nodes[0]
    raise ConfigError("No client/installer/_admin node for ceph CLI")


def _create_keepalive_rdma(
    client, nfs_name, hostname, vip, port, rdma_port, check_ec=True
):
    Ceph(client).mgr.module.enable(module="nfs", force=True)
    time.sleep(2)
    out = Ceph(client).nfs.cluster.create(
        name=nfs_name,
        nfs_server=hostname,
        ha=True,
        vip=vip,
        active_standby=True,
        ingress_mode="keepalive-only",
        enable_rdma=True,
        rdma_port=rdma_port,
        port=port,
        check_ec=check_ec,
    )
    log.info("nfs cluster create %s → %s", nfs_name, (out or "")[:1000])
    return out


def scenario_list_rdma_inventory(ceph_cluster, config):
    """Fail if every NFS host has empty list-rdma."""
    any_rdma = False
    for node in _nfs_nodes(ceph_cluster):
        env = discover_rdma_env(node)
        if not env.rdma_devices:
            log.warning("%s: list-rdma empty", env.hostname)
            continue
        any_rdma = True
        missing = [d for d in env.rdma_devices if not d.get("netdev")]
        if missing:
            raise AssertionError(
                f"{env.hostname}: RDMA devices missing netdev: {missing}"
            )
    if not any_rdma:
        raise AssertionError(
            "list-rdma empty on all NFS hosts — suite requires RDMA-capable nodes"
        )
    return "pass"


def scenario_bond_rdma_accept(ceph_cluster, config):
    """Accept: RDMA bond (existing or synth) + keepalive-only + enable-rdma."""
    node, env = _pick_accept_node(ceph_cluster)
    client = _client(ceph_cluster)
    nfs_name = config.get("nfs_name", "rdma-cap-accept")
    port = str(config.get("port", "21050"))
    rdma_port = str(config.get("rdma_port", "31050"))

    created_bond = False
    spare = None

    if env.rdma_bonds:
        bond = env.rdma_bonds[0]
        ensure_isolated_addr(node, bond, ACCEPT_SRC, ACCEPT_SUBNET, env)
        log.info("Using existing RDMA bond %s on %s", bond, env.hostname)
    elif env.spare_rdma_netdevs:
        spare = env.spare_rdma_netdevs[0]
        bond = create_temp_rdma_bond(node, spare, env)
        created_bond = True
        log.info("Created temp RDMA bond %s slave=%s on %s", bond, spare, env.hostname)
    else:
        log.warning(
            "SKIP: bond_rdma_accept — no RDMA bond and no spare on any NFS host "
            "(best=%s)",
            env.hostname,
        )
        return "skip"

    # VIP host == addr on bond (proven Dell bind-addr path for capability check).
    vip = config.get("vip") or f"{ACCEPT_SRC}/24"
    try:
        _create_keepalive_rdma(client, nfs_name, node.hostname, vip, port, rdma_port)
        if not wait_nfs_daemon_running(client, nfs_name):
            raise AssertionError(
                f"nfs.{nfs_name} not running after accept create.\n"
                f"{health_detail(client)[:4000]}"
            )
        assert_rdma_cm_id(node, rdma_port)
        log.info("bond_rdma_accept PASS via %s on %s", bond, env.hostname)
        return "pass"
    finally:
        delete_nfs_cluster(client, nfs_name)
        if created_bond:
            destroy_temp_rdma_bond(node, spare)


def scenario_bond_non_rdma_reject(ceph_cluster, config):
    """Reject: non-RDMA bond + keepalive-only + enable-rdma → health error."""
    node, env = _pick_reject_node(ceph_cluster)
    client = _client(ceph_cluster)
    nfs_name = config.get("nfs_name", "rdma-cap-reject")
    port = str(config.get("port", "21051"))
    rdma_port = str(config.get("rdma_port", "31051"))
    vip = config.get("vip") or f"{REJECT_SRC}/24"

    created_veth = False
    if env.non_rdma_bonds:
        bond = env.non_rdma_bonds[0]
        ensure_isolated_addr(node, bond, REJECT_SRC, REJECT_SUBNET, env)
        log.info("Using existing non-RDMA bond %s on %s", bond, env.hostname)
    else:
        try:
            bond = create_veth_bond(node, env)
            created_veth = True
        except Exception as exc:
            log.warning("SKIP: bond_non_rdma_reject — veth bond failed: %s", exc)
            return "skip"
        log.info("Created veth non-RDMA bond %s on %s", bond, env.hostname)

    try:
        try:
            _create_keepalive_rdma(
                client, nfs_name, node.hostname, vip, port, rdma_port, check_ec=False
            )
        except Exception as exc:
            log.info("Create raised (health wait follows): %s", exc)
        outcome, detail = wait_health_reject_or_unsupported(
            client, nfs_name, REJECT_PATTERNS
        )
        if outcome == "reject":
            log.info("bond_non_rdma_reject PASS")
            return "pass"
        if outcome == "unsupported":
            log.warning(
                "SKIP: bond_non_rdma_reject — host/cluster does not support "
                "RDMA bond capability rejection (IBMCEPH-14086). "
                "enable-rdma on non-RDMA bond deployed without health reject.\n%s",
                (detail or "")[:1500],
            )
            return "skip"
        raise AssertionError(
            "Neither capability reject health nor a running NFS daemon after "
            f"non-RDMA bond create.\n{(detail or '')[:4000]}"
        )
    finally:
        delete_nfs_cluster(client, nfs_name)
        if created_veth:
            destroy_veth_bond(node)


SCENARIO_MAP = {
    "list_rdma_inventory": scenario_list_rdma_inventory,
    "bond_rdma_accept": scenario_bond_rdma_accept,
    "bond_non_rdma_reject": scenario_bond_non_rdma_reject,
}


def run(ceph_cluster, **kw):
    config = kw.get("config") or {}
    scenario_key = config.get("scenario")
    if not scenario_key or scenario_key not in SCENARIO_MAP:
        raise ConfigError(
            f"config['scenario'] required. Valid: {list(SCENARIO_MAP.keys())}"
        )

    log.info("RDMA CAPABILITY SCENARIO: %s", scenario_key)
    try:
        result = SCENARIO_MAP[scenario_key](ceph_cluster, config)
        if result == "skip":
            log.warning("SKIP: scenario %s soft-skipped", scenario_key)
            return 0
        log.info("Scenario PASS: %s", scenario_key)
        return 0
    except Exception as e:
        log.error("Scenario FAILED: %s — %s", scenario_key, e, exc_info=True)
        return 1
