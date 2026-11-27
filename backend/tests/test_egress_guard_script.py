"""Host egress guard (PRD W2.2): backend/guard/egress-guard.sh.

The script runs against stub ``iptables``/``ip6tables`` binaries that keep
a per-family rule table in a JSON file, so every subcommand can be checked
without touching a real firewall. Also pins the compose service and the
image wiring the guard depends on.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "backend" / "guard" / "egress-guard.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")

STUB = r'''
import json, os, sys

BUILTIN = ("PREROUTING", "INPUT", "FORWARD", "OUTPUT", "POSTROUTING")
name = os.path.basename(sys.argv[0])
state_path = os.path.join(os.environ["STUB_DIR"], name + ".json")
args = sys.argv[1:]
with open(os.path.join(os.environ["STUB_DIR"], "calls.jsonl"), "a") as fh:
    fh.write(json.dumps([name] + args) + "\n")
fail_on = os.environ.get("STUB_FAIL_ON")
if fail_on and fail_on in " ".join(args):
    print("stub: simulated failure", file=sys.stderr)
    sys.exit(4)
try:
    state = json.load(open(state_path))
except FileNotFoundError:
    state = {}

table = "filter"
rest = []
i = 0
while i < len(args):
    if args[i] == "-w":
        i += 2
        continue
    if args[i] == "-t":
        table = args[i + 1]
        i += 2
        continue
    rest.append(args[i])
    i += 1
chains = state.setdefault(table, {c: {"builtin": True, "rules": []} for c in BUILTIN})

def err(msg, code=1):
    print("stub: " + msg, file=sys.stderr)
    sys.exit(code)

def save():
    json.dump(state, open(state_path, "w"))

def target_ok(spec):
    words = spec.split()
    if "-j" in words:
        target = words[words.index("-j") + 1]
        if target not in ("RETURN", "DROP", "ACCEPT") and target not in chains:
            err("target %s does not exist" % target, 2)

if "-h" in rest:
    # Extension help (`-m physdev -h`): the guard's physdev probe.
    if "physdev" in rest and os.environ.get("STUB_NO_PHYSDEV"):
        err("Couldn't load match `physdev'", 2)
    sys.exit(0)
op, rest = rest[0], rest[1:]
chain = rest[0] if rest else None
spec_words = rest[1:]
if op == "-S":
    names = [chain] if chain else list(chains)
    for n in names:
        if n not in chains:
            err("No chain/target/match by that name.")
        c = chains[n]
        print(("-P %s ACCEPT" % n) if c["builtin"] else ("-N %s" % n))
        for r in c["rules"]:
            # STUB_ALT_SAVE: print rules unlike the guard's specs, as some
            # iptables builds do, forcing the per-rule -C path.
            sep = "  " if os.environ.get("STUB_ALT_SAVE") and not c["builtin"] else " "
            print("-A %s%s%s" % (n, sep, r))
    sys.exit(0)
if op == "-N":
    if chain in chains:
        err("Chain already exists.")
    chains[chain] = {"builtin": False, "rules": []}
    save(); sys.exit(0)
if chain not in chains:
    err("No chain/target/match by that name.")
rules = chains[chain]["rules"]
if op == "-X":
    if chains[chain]["builtin"] or rules:
        err("Directory not empty.")
    for c in chains.values():
        if any(r.split()[-1] == chain for r in c["rules"]):
            err("Too many links.")
    del chains[chain]
elif op == "-F":
    rules.clear()
elif op == "-C":
    sys.exit(0 if " ".join(spec_words) in rules else 1)
elif op == "-A":
    target_ok(" ".join(spec_words))
    rules.append(" ".join(spec_words))
elif op == "-I":
    pos = 1
    if spec_words and spec_words[0].isdigit():
        pos, spec_words = int(spec_words[0]), spec_words[1:]
    if pos < 1 or pos > len(rules) + 1:
        err("Index of insertion too big.")
    target_ok(" ".join(spec_words))
    rules.insert(pos - 1, " ".join(spec_words))
elif op == "-D":
    if len(spec_words) == 1 and spec_words[0].isdigit():
        pos = int(spec_words[0])
        if pos < 1 or pos > len(rules):
            err("Index of deletion too big.")
        del rules[pos - 1]
    else:
        spec = " ".join(spec_words)
        if spec not in rules:
            err("Bad rule (does a matching rule exist in that chain?).")
        rules.remove(spec)
else:
    err("unsupported op " + op, 2)
save()
'''

DEFAULT_BLOCK = [
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "100.64.0.0/10",
    "168.63.129.16/32",
]


def dns_rules(iface: str, family: int = 4, servers=()) -> list[str]:
    if not servers:
        return [
            f"-i {iface} -p udp -m udp --dport 53 -j RETURN",
            f"-i {iface} -p tcp -m tcp --dport 53 -j RETURN",
        ]
    rules = []
    for server in servers:
        if (":" in server) != (family == 6):
            continue
        dst = f"{server}/{128 if family == 6 else 32}"
        rules += [
            f"-d {dst} -i {iface} -p udp -m udp --dport 53 -j RETURN",
            f"-d {dst} -i {iface} -p tcp -m tcp --dport 53 -j RETURN",
        ]
    return rules


def intra(iface: str, bridged: bool) -> str:
    if bridged:
        return f"-i {iface} -m physdev --physdev-is-bridged -j RETURN"
    return f"-i {iface} -o {iface} -j RETURN"


def v4_forward(
    iface: str, allow=(), dns=True, block=DEFAULT_BLOCK, bridged=True, servers=()
) -> list[str]:
    rules = [intra(iface, bridged)]
    rules += [f"-d {c} -i {iface} -m conntrack --ctstate INVALID -j DROP" for c in block]
    rules += [f"-i {iface} -m conntrack --ctstate NEW --ctorigdst {c} -j RETURN" for c in allow]
    if dns:
        rules += dns_rules(iface, 4, servers)
    rules += [f"-i {iface} -m conntrack --ctstate NEW --ctorigdst {c} -j DROP" for c in block]
    return rules


def input_rules(iface: str, dns=True, ports=(), family=4, servers=()) -> list[str]:
    rules = [f"-i {iface} -m conntrack --ctstate INVALID -j DROP"]
    if dns:
        rules += dns_rules(iface, family, servers)
    rules += [f"-i {iface} -p tcp -m tcp --dport {p} -j RETURN" for p in ports]
    rules.append(f"-i {iface} -m conntrack --ctstate NEW -j DROP")
    return rules


def v6_forward(iface: str, dns=True, bridged=True, servers=()) -> list[str]:
    rules = [intra(iface, bridged), f"-i {iface} -m conntrack --ctstate INVALID -j DROP"]
    if dns:
        rules += dns_rules(iface, 6, servers)
    rules.append(f"-i {iface} -m conntrack --ctstate NEW -j DROP")
    return rules


class Guard:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path / "stub"
        self.dir.mkdir()
        body = f"#!{sys.executable} -IS\n{STUB}"
        for name in ("iptables", "ip6tables"):
            path = self.dir / name
            path.write_text(body)
            path.chmod(0o755)
        self.env = {
            "PATH": f"{self.dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "STUB_DIR": str(self.dir),
            "HOME": str(tmp_path),
        }

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def state(self, family: str = "iptables") -> dict:
        path = self.dir / f"{family}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def rules(self, chain: str, family: str = "iptables", table: str = "mangle") -> list[str] | None:
        chains = self.state(family).get(table, {})
        return None if chain not in chains else chains[chain]["rules"]

    def calls(self) -> list[list[str]]:
        path = self.dir / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def reset_calls(self) -> None:
        (self.dir / "calls.jsonl").unlink(missing_ok=True)

    def stub(self, family: str, *args: str) -> None:
        subprocess.run(
            [str(self.dir / family), "-t", "mangle", *args],
            env={**self.env}, check=True, capture_output=True,
        )


@pytest.fixture
def guard(tmp_path: Path) -> Guard:
    return Guard(tmp_path)


MUTATING = {"-N", "-X", "-F", "-A", "-I", "-D"}


def mutations(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if MUTATING & set(c)]


# --- install: the rule set ------------------------------------------------


def test_install_builds_expected_ipv4_rules(guard: Guard) -> None:
    result = guard.run("install")
    assert result.returncode == 0, result.stderr
    assert guard.rules("EPHEMERAL-FWD") == v4_forward("eph+") + v4_forward("docker0")
    assert guard.rules("EPHEMERAL-IN") == input_rules("eph+") + input_rules("docker0")
    assert guard.rules("FORWARD")[0] == "-j EPHEMERAL-FWD"
    assert guard.rules("INPUT")[0] == "-j EPHEMERAL-IN"
    assert "rules (re)installed" in result.stderr


def test_install_never_touches_the_filter_table(guard: Guard) -> None:
    assert guard.run("install").returncode == 0
    for call in guard.calls():
        assert call[call.index("-t") + 1] == "mangle", call
        assert "-w" in call  # waits for the xtables lock


def test_install_builds_ipv6_rules_when_available(guard: Guard) -> None:
    assert guard.run("install").returncode == 0
    assert guard.rules("EPHEMERAL-FWD", "ip6tables") == v6_forward("eph+") + v6_forward("docker0")
    assert guard.rules("EPHEMERAL-IN", "ip6tables") == input_rules("eph+", family=6) + input_rules(
        "docker0", family=6
    )
    assert guard.rules("FORWARD", "ip6tables") == ["-j EPHEMERAL-FWD"]
    assert guard.rules("INPUT", "ip6tables") == ["-j EPHEMERAL-IN"]


def test_drops_only_new_or_invalid_packets(guard: Guard) -> None:
    guard.run("install")
    for rule in guard.rules("EPHEMERAL-FWD") + guard.rules("EPHEMERAL-IN"):
        if rule.endswith("-j DROP"):
            assert "--ctstate NEW" in rule or "--ctstate INVALID" in rule
    drops = [r for r in guard.rules("EPHEMERAL-FWD") if r.endswith("DROP")]
    # NEW is judged by the conntrack original destination; INVALID packets
    # have no conntrack entry, so they are matched by their destination.
    assert all("--ctorigdst" in r for r in drops if "NEW" in r)
    assert all(r.startswith("-d ") for r in drops if "INVALID" in r)
    # Bridged exemption first, then INVALID drops, exceptions, NEW drops.
    fwd = guard.rules("EPHEMERAL-FWD")
    order = [
        "-i eph+ -m physdev --physdev-is-bridged -j RETURN",
        "-d 10.0.0.0/8 -i eph+ -m conntrack --ctstate INVALID -j DROP",
        "-i eph+ -p udp -m udp --dport 53 -j RETURN",
        "-i eph+ -m conntrack --ctstate NEW --ctorigdst 10.0.0.0/8 -j DROP",
    ]
    assert [fwd.index(rule) for rule in order] == sorted(fwd.index(rule) for rule in order)


def test_routed_traffic_between_guarded_networks_is_not_exempt(guard: Guard) -> None:
    """L1 / W2.1 defense in depth: only bridged (same-bridge) frames are
    returned; eph-a -> eph-b is routed and must reach the drops."""
    guard.run("install")
    for family in ("iptables", "ip6tables"):
        fwd = guard.rules("EPHEMERAL-FWD", family)
        assert not any(" -o " in rule for rule in fwd)
        returns = [r for r in fwd if r.endswith("RETURN") and "--dport" not in r]
        assert returns == [
            "-i eph+ -m physdev --physdev-is-bridged -j RETURN",
            "-i docker0 -m physdev --physdev-is-bridged -j RETURN",
        ]


def test_invalid_packets_to_the_host_are_dropped_first(guard: Guard) -> None:
    guard.run("install")
    for family in ("iptables", "ip6tables"):
        rules = guard.rules("EPHEMERAL-IN", family)
        assert rules[0] == "-i eph+ -m conntrack --ctstate INVALID -j DROP"
        assert "-i docker0 -m conntrack --ctstate INVALID -j DROP" in rules


def test_physdev_unavailable_falls_back_with_a_log_line(guard: Guard) -> None:
    env = {"STUB_NO_PHYSDEV": "1"}
    result = guard.run("install", **env)
    assert result.returncode == 0, result.stderr
    assert "physdev match is unavailable" in result.stderr
    assert guard.rules("EPHEMERAL-FWD") == v4_forward("eph+", bridged=False) + v4_forward(
        "docker0", bridged=False
    )
    assert guard.rules("EPHEMERAL-FWD", "ip6tables") == v6_forward(
        "eph+", bridged=False
    ) + v6_forward("docker0", bridged=False)
    assert guard.run("check", **env).returncode == 0
    check = guard.run("check", **env)
    assert "physdev" not in check.stderr  # the healthcheck stays quiet
    # Once physdev is available again, the stricter rule replaces the fallback.
    assert guard.run("check").returncode == 1
    assert guard.run("install").returncode == 0
    assert guard.rules("EPHEMERAL-FWD") == v4_forward("eph+") + v4_forward("docker0")


def test_physdev_fallback_is_logged_once_by_the_run_loop(guard: Guard) -> None:
    proc = subprocess.Popen(
        [BASH, str(SCRIPT), "run"],
        env={**guard.env, "EPHEMERAL_GUARD_INTERVAL": "1", "STUB_NO_PHYSDEV": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(3.5)  # several install passes
        proc.send_signal(signal.SIGTERM)
        _, stderr = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert stderr.count("IPv4: the iptables physdev match is unavailable") == 1


def test_jump_is_inserted_above_existing_rules(guard: Guard) -> None:
    guard.stub("iptables", "-A", "FORWARD", "-j", "ACCEPT")
    guard.stub("iptables", "-A", "INPUT", "-j", "ACCEPT")
    assert guard.run("install").returncode == 0
    assert guard.rules("FORWARD") == ["-j EPHEMERAL-FWD", "-j ACCEPT"]
    assert guard.rules("INPUT") == ["-j EPHEMERAL-IN", "-j ACCEPT"]


# --- idempotence ------------------------------------------------------------


def test_second_install_changes_nothing(guard: Guard) -> None:
    assert guard.run("install").returncode == 0
    before = (guard.state("iptables"), guard.state("ip6tables"))
    guard.reset_calls()
    result = guard.run("install")
    assert result.returncode == 0
    assert mutations(guard.calls()) == []
    assert (guard.state("iptables"), guard.state("ip6tables")) == before
    assert "installed" not in result.stderr


def test_install_restores_a_deleted_rule_in_order(guard: Guard) -> None:
    guard.run("install")
    expected = guard.rules("EPHEMERAL-FWD")
    guard.stub("iptables", "-D", "EPHEMERAL-FWD", "3")
    assert guard.run("check").returncode == 1
    assert guard.run("install").returncode == 0
    assert guard.rules("EPHEMERAL-FWD") == expected
    assert guard.run("check").returncode == 0


def test_install_removes_stale_and_duplicate_rules(guard: Guard) -> None:
    guard.run("install", EPHEMERAL_GUARD_ALLOW_CIDRS="10.9.0.0/16")
    assert "-i eph+ -m conntrack --ctstate NEW --ctorigdst 10.9.0.0/16 -j RETURN" in guard.rules(
        "EPHEMERAL-FWD"
    )
    # The exception is dropped from the config: it must not linger.
    assert guard.run("check").returncode == 1
    assert guard.run("install").returncode == 0
    assert guard.rules("EPHEMERAL-FWD") == v4_forward("eph+") + v4_forward("docker0")
    guard.stub("iptables", "-A", "EPHEMERAL-IN", "-i", "eph+", "-j", "RETURN")
    assert guard.run("check").returncode == 1
    assert guard.run("install").returncode == 0
    assert guard.rules("EPHEMERAL-IN") == input_rules("eph+") + input_rules("docker0")


def test_install_moves_jump_back_to_the_top(guard: Guard) -> None:
    guard.run("install")
    guard.stub("iptables", "-I", "FORWARD", "1", "-j", "ACCEPT")
    guard.stub("iptables", "-A", "FORWARD", "-j", "EPHEMERAL-FWD")
    result = guard.run("check")
    assert result.returncode == 1
    assert "does not jump to EPHEMERAL-FWD first" in result.stdout
    assert guard.run("install").returncode == 0
    assert guard.rules("FORWARD") == ["-j EPHEMERAL-FWD", "-j ACCEPT"]


def test_check_falls_back_to_per_rule_checks(guard: Guard) -> None:
    alt = {"STUB_ALT_SAVE": "1"}
    assert guard.run("install", **alt).returncode == 0
    guard.reset_calls()
    assert guard.run("check", **alt).returncode == 0
    assert any("-C" in call for call in guard.calls())
    guard.reset_calls()
    assert guard.run("install", **alt).returncode == 0
    assert mutations(guard.calls()) == []
    guard.stub("iptables", "-D", "EPHEMERAL-IN", "1")
    guard.stub("iptables", "-A", "EPHEMERAL-IN", "-j", "RETURN")  # same count, wrong rule
    assert guard.run("check", **alt).returncode == 1
    assert guard.run("install", **alt).returncode == 0
    assert guard.rules("EPHEMERAL-IN") == input_rules("eph+") + input_rules("docker0")


def test_check_fast_path_needs_no_per_rule_calls(guard: Guard) -> None:
    guard.run("install")
    guard.reset_calls()
    assert guard.run("check").returncode == 0
    assert not any("-C" in call for call in guard.calls())


# --- check / status / purge ---------------------------------------------------


def test_check_fails_before_install_and_passes_after(guard: Guard) -> None:
    assert guard.run("check").returncode == 1
    guard.run("install")
    result = guard.run("check")
    assert result.returncode == 0
    assert "active" in result.stdout


def test_check_fails_when_a_jump_is_missing(guard: Guard) -> None:
    guard.run("install")
    guard.stub("ip6tables", "-D", "INPUT", "-j", "EPHEMERAL-IN")
    assert guard.run("check").returncode == 1


def test_check_uses_the_running_config(guard: Guard) -> None:
    guard.run("install")
    assert guard.run("check", EPHEMERAL_GUARD_ALLOW_DNS="false").returncode == 1


def test_purge_removes_everything(guard: Guard) -> None:
    guard.stub("iptables", "-A", "FORWARD", "-j", "ACCEPT")
    guard.run("install")
    guard.stub("iptables", "-A", "FORWARD", "-j", "EPHEMERAL-FWD")  # a duplicate jump
    result = guard.run("purge")
    assert result.returncode == 0, result.stderr
    for family in ("iptables", "ip6tables"):
        assert guard.rules("EPHEMERAL-FWD", family) is None
        assert guard.rules("EPHEMERAL-IN", family) is None
        assert not any("EPHEMERAL" in r for r in guard.rules("FORWARD", family) or [])
        assert not any("EPHEMERAL" in r for r in guard.rules("INPUT", family) or [])
    assert guard.rules("FORWARD") == ["-j ACCEPT"]  # foreign rules survive
    assert guard.run("check").returncode == 1
    assert guard.run("purge").returncode == 0  # idempotent on a clean host


def test_purge_reports_leftovers(guard: Guard) -> None:
    guard.run("install")
    result = guard.run("purge", STUB_FAIL_ON="-X EPHEMERAL-IN")
    assert result.returncode == 1
    assert "could not remove" in result.stderr


def test_status_words(guard: Guard) -> None:
    result = guard.run("status")
    assert (result.returncode, result.stdout.strip()) == (1, "absent")
    guard.run("install")
    result = guard.run("status")
    assert (result.returncode, result.stdout.strip()) == (0, "active")
    guard.stub("iptables", "-D", "FORWARD", "-j", "EPHEMERAL-FWD")
    result = guard.run("status")
    assert (result.returncode, result.stdout.strip()) == (1, "partial")


# --- configuration ------------------------------------------------------------


def test_env_overrides(guard: Guard) -> None:
    env = {
        "EPHEMERAL_GUARD_INTERFACES": "br-test",
        "EPHEMERAL_GUARD_BLOCK_CIDRS": "10.0.0.0/8 192.0.2.0/24",
        "EPHEMERAL_GUARD_ALLOW_CIDRS": "10.1.2.3/32",
        "EPHEMERAL_GUARD_ALLOW_DNS": "false",
        "EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS": "80 0443",
    }
    assert guard.run("install", **env).returncode == 0
    assert guard.rules("EPHEMERAL-FWD") == v4_forward(
        "br-test", allow=["10.1.2.3/32"], dns=False, block=["10.0.0.0/8", "192.0.2.0/24"]
    )
    assert guard.rules("EPHEMERAL-IN") == input_rules("br-test", dns=False, ports=["80", "443"])
    assert guard.rules("EPHEMERAL-FWD", "ip6tables") == v6_forward("br-test", dns=False)
    assert guard.rules("EPHEMERAL-IN", "ip6tables") == input_rules(
        "br-test", dns=False, ports=["80", "443"], family=6
    )
    assert guard.run("check", **env).returncode == 0
    assert guard.run("check").returncode == 1  # defaults differ


def test_dns_servers_restrict_port_53(guard: Guard) -> None:
    servers = ["192.168.1.53", "fd00::53"]
    env = {"EPHEMERAL_GUARD_DNS_SERVERS": " 192.168.1.53  FD00::53 "}
    assert guard.run("install", **env).returncode == 0
    assert guard.rules("EPHEMERAL-FWD") == v4_forward("eph+", servers=servers) + v4_forward(
        "docker0", servers=servers
    )
    assert guard.rules("EPHEMERAL-IN") == input_rules("eph+", servers=servers) + input_rules(
        "docker0", servers=servers
    )
    v6 = guard.rules("EPHEMERAL-FWD", "ip6tables")
    assert v6 == v6_forward("eph+", servers=servers) + v6_forward("docker0", servers=servers)
    assert "-d fd00::53/128 -i eph+ -p udp -m udp --dport 53 -j RETURN" in v6
    everything = guard.rules("EPHEMERAL-FWD") + guard.rules("EPHEMERAL-IN") + v6
    assert not any("--dport 53" in r and not r.startswith("-d ") for r in everything)
    assert guard.run("check", **env).returncode == 0
    assert guard.run("check").returncode == 1  # empty list = port 53 anywhere
    # A v4-only list leaves IPv6 without any DNS exception.
    assert guard.run("install", EPHEMERAL_GUARD_DNS_SERVERS="10.0.0.2").returncode == 0
    assert not any("--dport 53" in r for r in guard.rules("EPHEMERAL-FWD", "ip6tables"))


def test_dns_servers_are_ignored_when_dns_is_off(guard: Guard) -> None:
    env = {"EPHEMERAL_GUARD_DNS_SERVERS": "10.0.0.2", "EPHEMERAL_GUARD_ALLOW_DNS": "false"}
    assert guard.run("install", **env).returncode == 0
    assert not any("--dport 53" in r for r in guard.rules("EPHEMERAL-FWD"))


def test_build_bridge_is_covered_by_the_default_pattern(guard: Guard) -> None:
    """ephbuild0 (the guarded build network) matches eph+; an explicit
    non-hex bridge name is a valid interface too."""
    guard.run("install")
    assert guard.rules("EPHEMERAL-FWD")[0].startswith("-i eph+ ")
    env = {"EPHEMERAL_GUARD_INTERFACES": "ephbuild0 eph-custom docker0"}
    assert guard.run("install", **env).returncode == 0
    fwd = guard.rules("EPHEMERAL-FWD")
    assert fwd == v4_forward("ephbuild0") + v4_forward("eph-custom") + v4_forward("docker0")


def test_binary_override(guard: Guard, tmp_path: Path) -> None:
    other = tmp_path / "bin"
    other.mkdir()
    shutil.copy(guard.dir / "iptables", other / "iptables-nft")
    (other / "iptables-nft").chmod(0o755)
    result = guard.run("install", EPHEMERAL_GUARD_IPTABLES=str(other / "iptables-nft"))
    assert result.returncode == 0, result.stderr
    assert guard.rules("EPHEMERAL-FWD", "iptables-nft") is not None
    assert guard.rules("EPHEMERAL-FWD", "iptables") is None


def test_missing_ip6tables_is_skipped_with_a_log_line(guard: Guard) -> None:
    env = {"EPHEMERAL_GUARD_IP6TABLES": "/nonexistent/ip6tables"}
    result = guard.run("install", **env)
    assert result.returncode == 0, result.stderr
    assert "skipping IPv6 rules" in result.stderr
    assert guard.rules("EPHEMERAL-FWD") is not None
    assert guard.state("ip6tables") == {}
    assert guard.run("check", **env).returncode == 0
    assert guard.run("purge", **env).returncode == 0


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("EPHEMERAL_GUARD_INTERFACES", "eth0;reboot"),
        ("EPHEMERAL_GUARD_INTERFACES", "a-very-long-interface-name"),
        ("EPHEMERAL_GUARD_BLOCK_CIDRS", "10.0.0.0/33"),
        ("EPHEMERAL_GUARD_BLOCK_CIDRS", "300.0.0.0/8"),
        ("EPHEMERAL_GUARD_ALLOW_CIDRS", "example.com"),
        ("EPHEMERAL_GUARD_ALLOW_DNS", "maybe"),
        ("EPHEMERAL_GUARD_DNS_SERVERS", "10.0.0.2/32"),
        ("EPHEMERAL_GUARD_DNS_SERVERS", "dns.example.com"),
        ("EPHEMERAL_GUARD_DNS_SERVERS", "10.0.0.300"),
        ("EPHEMERAL_GUARD_DNS_SERVERS", "fd00:zz::1"),
        ("EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS", "70000"),
        ("EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS", "0"),
        ("EPHEMERAL_GUARD_INTERVAL", "0"),
        ("EPHEMERAL_GUARD_INTERVAL", "soon"),
    ],
)
def test_invalid_config_is_refused(guard: Guard, var: str, value: str) -> None:
    result = guard.run("install", **{var: value})
    assert result.returncode == 2
    assert "invalid configuration" in result.stderr
    assert mutations(guard.calls()) == []


def test_install_failure_exits_nonzero(guard: Guard) -> None:
    result = guard.run("install", STUB_FAIL_ON="-N EPHEMERAL-FWD")
    assert result.returncode == 1
    assert "failed to install" in result.stderr


def test_usage(guard: Guard) -> None:
    assert guard.run().returncode == 64
    assert guard.run("bogus").returncode == 64


# --- run loop ---------------------------------------------------------------


def test_run_installs_reensures_and_leaves_rules_on_sigterm(guard: Guard) -> None:
    proc = subprocess.Popen(
        [BASH, str(SCRIPT), "run"],
        env={**guard.env, "EPHEMERAL_GUARD_INTERVAL": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while guard.run("check").returncode != 0:
            assert time.monotonic() < deadline, "run never installed the rules"
            time.sleep(0.2)
        # Something wipes the chain; the loop puts it back.
        guard.stub("iptables", "-F", "EPHEMERAL-FWD")
        deadline = time.monotonic() + 20
        while guard.run("check").returncode != 0:
            assert time.monotonic() < deadline, "run never re-ensured the rules"
            time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        _, stderr = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0
    assert "left in place" in stderr
    assert guard.run("check").returncode == 0  # fail-safe: rules survive


def test_run_refuses_invalid_config(guard: Guard) -> None:
    result = guard.run("run", EPHEMERAL_GUARD_INTERVAL="-1")
    assert result.returncode == 2


# --- repo wiring ------------------------------------------------------------


def test_script_is_executable() -> None:
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    tracked = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-s", "backend/guard/egress-guard.sh"],
        capture_output=True, text=True, check=False,
    ).stdout
    if tracked:  # git mode must be 100755: COPY . . keeps it in the image
        assert tracked.startswith("100755"), tracked


def test_backend_image_installs_iptables() -> None:
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text()
    install = next(line for line in dockerfile.splitlines() if "apt-get install" in line)
    assert " iptables" in install
    dockerignore = (REPO_ROOT / "backend" / ".dockerignore").read_text().split()
    assert not any(entry.startswith("guard") for entry in dockerignore)


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())


def test_compose_egress_guard_service(compose: dict) -> None:
    svc = compose["services"]["egress-guard"]
    assert svc["image"] == (
        "${EPHEMERAL_IMAGE:-ghcr.io/jkerketta/ephemeral-backend}:${EPHEMERAL_VERSION:-0.1.0}"
    )
    assert "build" not in svc
    assert svc["container_name"] == "ephemeral-egress-guard"
    assert svc["network_mode"] == "host"
    assert svc["cap_drop"] == ["ALL"]
    assert sorted(svc["cap_add"]) == ["NET_ADMIN", "NET_RAW"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["read_only"] is True
    assert "/run" in svc["tmpfs"]
    assert svc["restart"] == "unless-stopped"
    assert svc["command"] == ["/app/guard/egress-guard.sh", "run"]
    assert svc["healthcheck"]["test"] == ["CMD", "/app/guard/egress-guard.sh", "check"]
    assert "volumes" not in svc  # no docker socket, no host files
    assert "profiles" not in svc  # always on
    env = "\n".join(svc["environment"])
    for var in (
        "EPHEMERAL_GUARD_INTERFACES",
        "EPHEMERAL_GUARD_BLOCK_CIDRS",
        "EPHEMERAL_GUARD_ALLOW_CIDRS",
        "EPHEMERAL_GUARD_ALLOW_DNS",
        "EPHEMERAL_GUARD_DNS_SERVERS",
        "EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS",
        "EPHEMERAL_GUARD_INTERVAL",
    ):
        assert f"{var}=${{{var}:-" in env


def test_compose_backend_gets_guard_settings(compose: dict) -> None:
    env = compose["services"]["ephemeral"]["environment"]
    for entry in (
        "EPHEMERAL_GUARD_CONTAINER=${EPHEMERAL_GUARD_CONTAINER:-ephemeral-egress-guard}",
        "EPHEMERAL_ALLOW_UNGUARDED=${EPHEMERAL_ALLOW_UNGUARDED:-false}",
        "EPHEMERAL_TRAEFIK_CONTAINER=${EPHEMERAL_TRAEFIK_CONTAINER:-traefik}",
    ):
        assert entry in env
