#!/usr/bin/env bash
# Optional host-level LAN / metadata isolation for crawler containers on sd-crawl.
# Requires root privileges on a Linux Docker host using iptables.
set -euo pipefail

BRIDGE_IF="${SD_CRAWL_BRIDGE:-br-sd-crawl}"
GATEWAY_PORT="${SD_GATEWAY_PORT:-9000}"
REDIS_PORT="${SD_REDIS_PORT:-6379}"
DEDUPE_PORT="${SD_DEDUPE_PORT:-6380}"
ACTION="install"
DRY_RUN=0

usage() {
  cat <<EOF
Usage: $0 [--install | --remove] [--dry-run]

Blocks crawler containers on bridge '${BRIDGE_IF}' from reaching private,
loopback, link-local and cloud metadata ranges, and services on this host.
DNS and the agent gateway/Redis/dedupe proxy on the same bridge stay reachable.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install|install)
      ACTION="install"
      shift
      ;;
    --remove|remove)
      ACTION="remove"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

run_ipt() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "+ iptables $*"
  else
    iptables "$@"
  fi
}

run_ip6t() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "+ ip6tables $*"
  elif command -v ip6tables >/dev/null 2>&1; then
    ip6tables "$@"
  fi
}

BLOCKED_V4=(
  "0.0.0.0/8"
  "10.0.0.0/8"
  "172.16.0.0/12"
  "192.168.0.0/16"
  "127.0.0.0/8"
  "169.254.0.0/16"
  "100.64.0.0/10"
)

BLOCKED_V6=(
  "fc00::/7"
  "fe80::/10"
)

CHAIN="SD_CRAWL_EGRESS"
# Packets to an address of the host itself skip DOCKER-USER and arrive in INPUT.
HOST_CHAIN="SD_CRAWL_HOST"

remove_rules() {
  run_ipt -D DOCKER-USER -i "$BRIDGE_IF" -j "$CHAIN" 2>/dev/null || true
  run_ipt -F "$CHAIN" 2>/dev/null || true
  run_ipt -X "$CHAIN" 2>/dev/null || true

  run_ipt -D INPUT -i "$BRIDGE_IF" -j "$HOST_CHAIN" 2>/dev/null || true
  run_ipt -F "$HOST_CHAIN" 2>/dev/null || true
  run_ipt -X "$HOST_CHAIN" 2>/dev/null || true

  run_ip6t -D DOCKER-USER -i "$BRIDGE_IF" -j "$CHAIN" 2>/dev/null || true
  run_ip6t -F "$CHAIN" 2>/dev/null || true
  run_ip6t -X "$CHAIN" 2>/dev/null || true
  run_ip6t -D INPUT -i "$BRIDGE_IF" -j "$HOST_CHAIN" 2>/dev/null || true
  run_ip6t -F "$HOST_CHAIN" 2>/dev/null || true
  run_ip6t -X "$HOST_CHAIN" 2>/dev/null || true
}

# Usage: install_host_chain run_ipt|run_ip6t
install_host_chain() {
  "$1" -N "$HOST_CHAIN"
  "$1" -A "$HOST_CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  "$1" -A "$HOST_CHAIN" -p udp --dport 53 -j RETURN
  "$1" -A "$HOST_CHAIN" -p tcp --dport 53 -j RETURN
  "$1" -A "$HOST_CHAIN" -j DROP
  "$1" -I INPUT 1 -i "$BRIDGE_IF" -j "$HOST_CHAIN"
}

install_rules() {
  remove_rules

  run_ipt -N "$CHAIN"
  run_ipt -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  # The agent gateway, slot Redis and dedupe proxy, only on the crawl bridge itself. Without
  # -o the same ports would be open on every LAN host.
  run_ipt -A "$CHAIN" -o "$BRIDGE_IF" -p tcp --dport "$GATEWAY_PORT" -j RETURN
  run_ipt -A "$CHAIN" -o "$BRIDGE_IF" -p tcp --dport "$REDIS_PORT" -j RETURN
  run_ipt -A "$CHAIN" -o "$BRIDGE_IF" -p tcp --dport "$DEDUPE_PORT" -j RETURN
  # Docker's embedded DNS forwards queries from the container's own network
  # namespace, so a resolver on the LAN must stay reachable.
  run_ipt -A "$CHAIN" -p udp --dport 53 -j RETURN
  run_ipt -A "$CHAIN" -p tcp --dport 53 -j RETURN
  # Block LAN, loopback, CGNAT, link-local, and cloud metadata IPs
  for cidr in "${BLOCKED_V4[@]}"; do
    run_ipt -A "$CHAIN" -d "$cidr" -j DROP
  done
  run_ipt -A "$CHAIN" -j RETURN
  run_ipt -I DOCKER-USER 1 -i "$BRIDGE_IF" -j "$CHAIN"
  install_host_chain run_ipt

  if command -v ip6tables >/dev/null 2>&1 || [[ "$DRY_RUN" -eq 1 ]]; then
    run_ip6t -N "$CHAIN"
    run_ip6t -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
    run_ip6t -A "$CHAIN" -p udp --dport 53 -j RETURN
    run_ip6t -A "$CHAIN" -p tcp --dport 53 -j RETURN
    for cidr in "${BLOCKED_V6[@]}"; do
      run_ip6t -A "$CHAIN" -d "$cidr" -j DROP
    done
    run_ip6t -A "$CHAIN" -j RETURN
    run_ip6t -I DOCKER-USER 1 -i "$BRIDGE_IF" -j "$CHAIN"
    install_host_chain run_ip6t
  fi
}

if [[ "$ACTION" == "remove" ]]; then
  remove_rules
  echo "Removed Star Dream crawler isolation rules for ${BRIDGE_IF}."
else
  install_rules
  echo "Installed Star Dream crawler isolation rules for ${BRIDGE_IF}."
fi
