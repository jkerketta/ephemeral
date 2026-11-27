#!/usr/bin/env bash
# Ephemeral egress guard (PRD W2.2): host firewall rules that stop preview
# containers and BuildKit RUN steps from reaching the host, the LAN and
# cloud metadata, while replies and the public internet keep working.
#
#   egress-guard.sh run      install, then re-ensure every EPHEMERAL_GUARD_INTERVAL s;
#                            SIGTERM exits and LEAVES the rules in place (fail-safe)
#   egress-guard.sh install  ensure the rules once
#   egress-guard.sh check    exit 0 only if every rule and jump is in place (healthcheck)
#   egress-guard.sh status   print active | partial | absent
#   egress-guard.sh purge    remove every chain and jump this guard created
#
# Runs in the backend image with host networking and NET_ADMIN (see the
# egress-guard service in docker-compose.yml). Linux hosts only; under
# Docker Desktop the rules land in its VM and are best effort.
#
# Design:
# - Dedicated chains EPHEMERAL-FWD / EPHEMERAL-IN in the *mangle* table,
#   jumped from rule 1 of mangle FORWARD / INPUT. mangle hooks run before
#   filter (priority -150 vs 0) and a DROP in any base chain is final, so
#   nothing Docker (iptables-legacy, iptables-nft or native nftables), ufw
#   or firewalld puts in the filter table can bypass these rules. Docker
#   <= 27 inserts per-network ACCEPT rules at the top of filter FORWARD on
#   every network create, which would shadow a filter-table guard.
#   REJECT is not allowed in mangle, so blocked attempts are DROPped
#   (they time out instead of failing fast).
# - Only NEW connections are matched, against the conntrack ORIGINAL
#   destination (--ctorigdst): replies pass, and a hairpin to the host's
#   public IP that Docker DNATs to Traefik is judged by the public IP.
# - Only *bridged* traffic (L2, between ports of one guarded bridge,
#   `-m physdev --physdev-is-bridged`) is returned untouched. Routed
#   traffic between two guarded networks (eph-a -> eph-b) is not, so it
#   hits the drops below as well as Docker's isolation chains (defense in
#   depth for W2.1). physdev needs br_netfilter, which Docker loads;
#   without br_netfilter bridged frames never reach iptables at all. If
#   the physdev match is unavailable the guard falls back to
#   `-i <if> -o <if> -j RETURN` (also exempts routed eph-a -> eph-b,
#   because <if> is a wildcard) and logs it.
# - INVALID packets (no conntrack entry, e.g. forged mid-stream TCP) are
#   dropped too: forwarded ones to the blocked CIDRs (matched with -d, as
#   INVALID packets have no conntrack original destination), and every
#   INVALID packet from a guarded interface to the host.
# - Interfaces are iptables -i patterns, so "eph+" covers every bridge
#   whose name starts with "eph" (preview networks, ephbuild0, ...);
#   nothing here assumes a particular suffix.
# - Idempotent: a chain whose rules or rule count differ from the
#   expected set is rebuilt by inserting the full set on top and then
#   trimming the stale tail, so a config change never leaves an old
#   exception behind and no moment has fewer rules than the new set.
#
# Environment (defaults in brackets):
#   EPHEMERAL_GUARD_INTERFACES      ["eph+ docker0"] guarded interfaces (iptables -i syntax)
#   EPHEMERAL_GUARD_BLOCK_CIDRS     [RFC 1918, link-local, CGNAT, Azure wireserver]
#   EPHEMERAL_GUARD_ALLOW_CIDRS     [""] forwarded destinations allowed before the drops
#   EPHEMERAL_GUARD_ALLOW_DNS       [true] allow udp/tcp 53 (LAN resolvers)
#   EPHEMERAL_GUARD_DNS_SERVERS     [""] space-separated resolver IPs (IPv4 or IPv6).
#                                    Set: port 53 is allowed only to these. Empty:
#                                    port 53 is allowed to ANY address, which keeps
#                                    LAN/host resolvers working without config but
#                                    also lets PR code reach any LAN host that
#                                    listens on 53 (and tunnel data over DNS).
#   EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS [""] host TCP ports previews may open
#                                    (e.g. "80 443" for a hairpin via docker-proxy)
#   EPHEMERAL_GUARD_INTERVAL        [30] seconds between re-ensures in `run`
#   EPHEMERAL_GUARD_IPTABLES        [iptables]  EPHEMERAL_GUARD_IP6TABLES [ip6tables]

set -uo pipefail
set -f # rule specs are word-split on purpose; never glob them

TABLE="mangle"
FWD_CHAIN="EPHEMERAL-FWD"
IN_CHAIN="EPHEMERAL-IN"
DEFAULT_INTERFACES="eph+ docker0"
DEFAULT_BLOCK_CIDRS="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10 168.63.129.16/32"

IPT4="${EPHEMERAL_GUARD_IPTABLES:-iptables}"
IPT6="${EPHEMERAL_GUARD_IP6TABLES:-ip6tables}"

declare -a RULES=()
CHANGED=0
BRIDGED=1
PHYSDEV_NOTED=" "

log() { printf '%s egress-guard: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }

die_config() {
  log "invalid configuration: $*"
  exit 2
}

# --- configuration ----------------------------------------------------------

valid_ip6() {
  [[ "$1" =~ ^[0-9a-f]{0,4}(:[0-9a-f]{0,4}){2,7}$ && "$1" == *:*:* ]]
}

valid_cidr4() {
  local value="$1" addr prefix o1 o2 o3 o4
  [[ "${value}" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})(/([0-9]{1,2}))?$ ]] || return 1
  o1="${BASH_REMATCH[1]}" o2="${BASH_REMATCH[2]}" o3="${BASH_REMATCH[3]}" o4="${BASH_REMATCH[4]}"
  prefix="${BASH_REMATCH[6]:-32}"
  for addr in "${o1}" "${o2}" "${o3}" "${o4}"; do
    ((10#${addr} <= 255)) || return 1
  done
  ((10#${prefix} <= 32))
}

load_config() {
  local item
  INTERFACES="${EPHEMERAL_GUARD_INTERFACES:-${DEFAULT_INTERFACES}}"
  BLOCK_CIDRS="${EPHEMERAL_GUARD_BLOCK_CIDRS:-${DEFAULT_BLOCK_CIDRS}}"
  ALLOW_CIDRS="${EPHEMERAL_GUARD_ALLOW_CIDRS:-}"
  HOST_TCP_PORTS="${EPHEMERAL_GUARD_ALLOW_HOST_TCP_PORTS:-}"
  DNS_SERVERS="$(printf '%s' "${EPHEMERAL_GUARD_DNS_SERVERS:-}" | tr '[:upper:]' '[:lower:]')"
  INTERVAL="${EPHEMERAL_GUARD_INTERVAL:-30}"
  case "$(printf '%s' "${EPHEMERAL_GUARD_ALLOW_DNS:-true}" | tr '[:upper:]' '[:lower:]')" in
    true | 1 | yes | on) ALLOW_DNS=1 ;;
    false | 0 | no | off) ALLOW_DNS=0 ;;
    *) die_config "EPHEMERAL_GUARD_ALLOW_DNS=${EPHEMERAL_GUARD_ALLOW_DNS} (use true or false)" ;;
  esac
  [[ -n "${INTERFACES// /}" ]] || die_config "EPHEMERAL_GUARD_INTERFACES is empty"
  for item in ${INTERFACES}; do
    [[ "${item}" =~ ^[A-Za-z0-9_.-]{1,15}\+?$ ]] || die_config "interface '${item}'"
  done
  for item in ${BLOCK_CIDRS} ${ALLOW_CIDRS}; do
    valid_cidr4 "${item}" || die_config "IPv4 CIDR '${item}'"
  done
  for item in ${DNS_SERVERS}; do
    if [[ "${item}" == */* ]] || ! { valid_cidr4 "${item}" || valid_ip6 "${item}"; }; then
      die_config "DNS server '${item}' (plain IPv4 or IPv6 address, no prefix)"
    fi
  done
  for item in ${HOST_TCP_PORTS}; do
    if ! [[ "${item}" =~ ^[0-9]{1,5}$ ]] || ((10#${item} < 1 || 10#${item} > 65535)); then
      die_config "TCP port '${item}'"
    fi
  done
  if ! [[ "${INTERVAL}" =~ ^[0-9]{1,5}$ ]] || ((10#${INTERVAL} < 1)); then
    die_config "EPHEMERAL_GUARD_INTERVAL=${INTERVAL} (whole seconds >= 1)"
  fi
}

# --- expected rule set -------------------------------------------------------

# dns_rules <4|6> <iface>: append the port-53 exceptions for one interface.
dns_rules() {
  local family="$1" iface="$2" server proto
  [[ "${ALLOW_DNS}" == 1 ]] || return 0
  if [[ -z "${DNS_SERVERS// /}" ]]; then
    for proto in udp tcp; do
      RULES+=("-i ${iface} -p ${proto} -m ${proto} --dport 53 -j RETURN")
    done
    return 0
  fi
  for server in ${DNS_SERVERS}; do
    if [[ "${family}" == 4 && "${server}" != *:* ]]; then
      server="${server}/32"
    elif [[ "${family}" == 6 && "${server}" == *:* ]]; then
      server="${server}/128"
    else
      continue
    fi
    for proto in udp tcp; do
      RULES+=("-d ${server} -i ${iface} -p ${proto} -m ${proto} --dport 53 -j RETURN")
    done
  done
}

# expected_rules <4|6> <chain>: fill RULES with the chain's rule specs, in
# order (iptables save syntax: -d before -i). BRIDGED picks the intra-
# network exemption (see the header).
expected_rules() {
  local family="$1" chain="$2" iface cidr port
  RULES=()
  for iface in ${INTERFACES}; do
    if [[ "${chain}" == "${FWD_CHAIN}" ]]; then
      if ((BRIDGED)); then
        RULES+=("-i ${iface} -m physdev --physdev-is-bridged -j RETURN")
      else
        RULES+=("-i ${iface} -o ${iface} -j RETURN")
      fi
      if [[ "${family}" == 4 ]]; then
        for cidr in ${BLOCK_CIDRS}; do
          RULES+=("-d ${cidr} -i ${iface} -m conntrack --ctstate INVALID -j DROP")
        done
        for cidr in ${ALLOW_CIDRS}; do
          RULES+=("-i ${iface} -m conntrack --ctstate NEW --ctorigdst ${cidr} -j RETURN")
        done
      else
        RULES+=("-i ${iface} -m conntrack --ctstate INVALID -j DROP")
      fi
    else
      RULES+=("-i ${iface} -m conntrack --ctstate INVALID -j DROP")
    fi
    dns_rules "${family}" "${iface}"
    if [[ "${chain}" == "${IN_CHAIN}" ]]; then
      for port in ${HOST_TCP_PORTS}; do
        RULES+=("-i ${iface} -p tcp -m tcp --dport $((10#${port})) -j RETURN")
      done
      RULES+=("-i ${iface} -m conntrack --ctstate NEW -j DROP")
    elif [[ "${family}" == 4 ]]; then
      for cidr in ${BLOCK_CIDRS}; do
        RULES+=("-i ${iface} -m conntrack --ctstate NEW --ctorigdst ${cidr} -j DROP")
      done
    else
      # IPv6: previews and builds get no forwarded IPv6 at all.
      RULES+=("-i ${iface} -m conntrack --ctstate NEW -j DROP")
    fi
  done
}

# --- iptables helpers --------------------------------------------------------

ipt() {
  # ipt <binary> <args...>
  local bin="$1"
  shift
  "${bin}" -w 5 -t "${TABLE}" "$@"
}

chain_exists() { ipt "$1" -S "$2" >/dev/null 2>&1; }

rule_count() {
  local count=0 line
  while IFS= read -r line; do
    [[ "${line}" == "-A "* ]] && count=$((count + 1))
  done < <(ipt "$1" -S "$2" 2>/dev/null)
  printf '%s\n' "${count}"
}

# chain_ok <bin> <chain>: RULES are all present and nothing else is.
chain_ok() {
  local bin="$1" chain="$2" spec listing line count=0 exact=1
  listing="$(ipt "${bin}" -S "${chain}" 2>/dev/null)" || return 1
  while IFS= read -r line; do
    [[ "${line}" == "-A "* ]] || continue
    # Fast path: the listing is exactly our specs, in order (the specs are
    # written in iptables' own save syntax).
    if ((count >= ${#RULES[@]})) || [[ "${line}" != "-A ${chain} ${RULES[count]}" ]]; then
      exact=0
    fi
    count=$((count + 1))
  done < <(printf '%s\n' "${listing}")
  ((count == ${#RULES[@]})) || return 1
  ((exact)) && return 0
  # Slow path: the backend prints rules differently; ask it per rule.
  for spec in "${RULES[@]}"; do
    # shellcheck disable=SC2086 # spec is a word list
    ipt "${bin}" -C "${chain}" ${spec} >/dev/null 2>&1 || return 1
  done
}

# jump_first <bin> <base> <chain>: the base chain's first rule jumps to chain.
jump_first() {
  local line index=0
  while IFS= read -r line; do
    # Line 0 is the policy (-P); line 1 is rule number 1.
    if ((index == 1)); then
      [[ "${line}" == "-A $2 -j $3" ]]
      return
    fi
    index=$((index + 1))
  done < <(ipt "$1" -S "$2" 2>/dev/null)
  return 1
}

has_jump() {
  local line
  while IFS= read -r line; do
    [[ "${line}" == "-A $2 -j $3" ]] && return 0
  done < <(ipt "$1" -S "$2" 2>/dev/null)
  return 1
}

ensure_chain() {
  # ensure_chain <bin> <base> <chain>; RULES holds the expected set.
  local bin="$1" base="$2" chain="$3" spec position count line
  local -a extra=()
  if ! chain_exists "${bin}" "${chain}"; then
    ipt "${bin}" -N "${chain}" || return 1
    CHANGED=1
  fi
  if ! chain_ok "${bin}" "${chain}"; then
    position=1
    for spec in "${RULES[@]}"; do
      # shellcheck disable=SC2086 # spec is a word list
      ipt "${bin}" -I "${chain}" "${position}" ${spec} || return 1
      position=$((position + 1))
    done
    count="$(rule_count "${bin}" "${chain}")"
    while ((count > ${#RULES[@]})); do
      ipt "${bin}" -D "${chain}" "$((${#RULES[@]} + 1))" || return 1
      count=$((count - 1))
    done
    CHANGED=1
  fi
  if ! jump_first "${bin}" "${base}" "${chain}"; then
    ipt "${bin}" -I "${base}" 1 -j "${chain}" || return 1
    position=0
    while IFS= read -r line; do
      if ((position > 1)) && [[ "${line}" == "-A ${base} -j ${chain}" ]]; then
        extra=("${position}" "${extra[@]}") # highest rule number first
      fi
      position=$((position + 1))
    done < <(ipt "${bin}" -S "${base}" 2>/dev/null)
    for position in "${extra[@]}"; do
      ipt "${bin}" -D "${base}" "${position}" || return 1
    done
    CHANGED=1
  fi
}

# physdev_mode <family> <bin> <log?>: set BRIDGED from whether this
# iptables build has the physdev match; log the fallback once per family.
physdev_mode() {
  BRIDGED=1
  ipt "$2" -m physdev -h >/dev/null 2>&1 && return 0
  BRIDGED=0
  if [[ "$3" == log && "${PHYSDEV_NOTED}" != *" $1 "* ]]; then
    log "IPv$1: the iptables physdev match is unavailable (${2}); falling back to exempting all traffic in and out of the same guarded interface pattern, which includes routed traffic between guarded networks"
    PHYSDEV_NOTED="${PHYSDEV_NOTED}$1 "
  fi
}

v6_available() { ipt "${IPT6}" -S FORWARD >/dev/null 2>&1; }

# families: print the iptables binaries to manage ("4 <bin>" / "6 <bin>").
families() {
  printf '4 %s\n' "${IPT4}"
  if v6_available; then
    printf '6 %s\n' "${IPT6}"
  fi
}

# --- subcommands ---------------------------------------------------------------

V6_NOTED=""

cmd_install() {
  local family bin base chain failed=0
  load_config
  CHANGED=0
  if ! v6_available && [[ -z "${V6_NOTED}" ]]; then
    log "ip6tables (${IPT6}) is not usable; skipping IPv6 rules"
    V6_NOTED=1
  fi
  while read -r family bin; do
    physdev_mode "${family}" "${bin}" log
    for base in FORWARD INPUT; do
      chain="${FWD_CHAIN}"
      [[ "${base}" == INPUT ]] && chain="${IN_CHAIN}"
      expected_rules "${family}" "${chain}"
      if ! ensure_chain "${bin}" "${base}" "${chain}"; then
        log "failed to install IPv${family} ${TABLE} ${chain} with ${bin}"
        failed=1
      fi
    done
  done < <(families)
  if ((failed)); then
    return 1
  fi
  if ((CHANGED)); then
    log "rules (re)installed: table=${TABLE} interfaces='${INTERFACES}' block='${BLOCK_CIDRS}' allow='${ALLOW_CIDRS}' dns=${ALLOW_DNS} dns_servers='${DNS_SERVERS}' bridged_only=${BRIDGED} host_tcp='${HOST_TCP_PORTS}' ipv6=$(v6_available && echo yes || echo no)"
  fi
}

cmd_check() {
  local family bin base chain
  load_config
  while read -r family bin; do
    physdev_mode "${family}" "${bin}" quiet
    for base in FORWARD INPUT; do
      chain="${FWD_CHAIN}"
      [[ "${base}" == INPUT ]] && chain="${IN_CHAIN}"
      expected_rules "${family}" "${chain}"
      if ! chain_ok "${bin}" "${chain}"; then
        echo "egress guard: IPv${family} ${TABLE} ${chain} is missing or differs from the expected rules"
        return 1
      fi
      if ! jump_first "${bin}" "${base}" "${chain}"; then
        echo "egress guard: IPv${family} ${TABLE} ${base} does not jump to ${chain} first"
        return 1
      fi
    done
  done < <(families)
  echo "egress guard: active"
}

cmd_status() {
  local family bin base chain any=0
  if cmd_check >/dev/null; then
    echo active
    return 0
  fi
  while read -r family bin; do
    for base in FORWARD INPUT; do
      chain="${FWD_CHAIN}"
      [[ "${base}" == INPUT ]] && chain="${IN_CHAIN}"
      if chain_exists "${bin}" "${chain}" || has_jump "${bin}" "${base}" "${chain}"; then
        any=1
      fi
    done
  done < <(families)
  if ((any)); then echo partial; else echo absent; fi
  return 1
}

cmd_purge() {
  local family bin base chain left=0
  while read -r family bin; do
    for base in FORWARD INPUT; do
      chain="${FWD_CHAIN}"
      [[ "${base}" == INPUT ]] && chain="${IN_CHAIN}"
      while ipt "${bin}" -D "${base}" -j "${chain}" >/dev/null 2>&1; do :; done
      if chain_exists "${bin}" "${chain}"; then
        ipt "${bin}" -F "${chain}" && ipt "${bin}" -X "${chain}"
      fi
      if chain_exists "${bin}" "${chain}" || has_jump "${bin}" "${base}" "${chain}"; then
        log "could not remove IPv${family} ${TABLE} ${chain}"
        left=1
      fi
    done
  done < <(families)
  if ((left)); then
    return 1
  fi
  log "rules purged (${TABLE} ${FWD_CHAIN}/${IN_CHAIN} and their jumps)"
}

cmd_run() {
  load_config
  # The handler only sets a flag: running commands inside a trap that
  # interrupts a command substitution or a pipeline is fragile across bash
  # versions. The loop checks the flag after every step.
  STOPPING=0
  trap 'STOPPING=1' TERM INT
  log "starting (interval ${INTERVAL}s)"
  while ((!STOPPING)); do
    cmd_install || log "install failed; retrying in ${INTERVAL}s"
    ((STOPPING)) && break
    sleep "${INTERVAL}" &
    wait $! || true
  done
  log "stopping; rules are left in place (fail-safe)"
  exit 0
}

usage() {
  echo "usage: $0 run|install|check|status|purge" >&2
  exit 64
}

main() {
  case "${1:-}" in
    run) cmd_run ;;
    install) cmd_install ;;
    check) cmd_check ;;
    status) cmd_status ;;
    purge) cmd_purge ;;
    *) usage ;;
  esac
}

main "$@"
