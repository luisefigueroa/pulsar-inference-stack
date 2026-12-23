#!/usr/bin/env bash
# Enroll and verify topology-bound SSH identities for control and RoCE endpoints.
set -euo pipefail
# shellcheck disable=SC2034 # consumed by lib.sh diagnostics
SCRIPT_NAME=topology-ssh-trust
# shellcheck disable=SC1091
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"

MANIFEST_TOOL="$REPO_DIR/scripts/topology_manifest.py"
TRUST_TOOL="$REPO_DIR/scripts/topology_ssh_trust.py"
PROBE_TOOL="$REPO_DIR/scripts/probe-node.py"

usage() {
  python3 "$REPO_DIR/scripts/terminal_format.py" <<'EOF'
usage:
  pulsar ssh-trust enroll [--yes] [--accept-key-change]
  pulsar ssh-trust check [--json]

Enroll records each confirmed node's SSH host keys in topology schema 2. The
ceremony uses the operator's existing OpenSSH trust on the exact saved control
IP, verifies machine identity, then proves the same key and node identity on
every confirmed RoCE endpoint.

A key change is refused by default. After verifying a legitimate rotation out
of band and updating normal OpenSSH known_hosts, rerun with
--accept-key-change. No option bypasses normal SSH host-key verification.
EOF
}

safe_alias() {
  case "${1:-}" in
    ""|local|-*|*[!A-Za-z0-9._+-]*) return 1 ;;
    *) return 0 ;;
  esac
}

enrollment_ssh_options() {
  ENROLLMENT_SSH_OPTS=(
    -o BatchMode=yes
    -o "ConnectTimeout=${PULSAR_SSH_CONNECT_TIMEOUT}"
    -o ConnectionAttempts=1
    -o AddressFamily=inet
    -o CanonicalizeHostname=no
    -o CheckHostIP=no
    -o ProxyCommand=none
    -o ProxyJump=none
    -o StrictHostKeyChecking=yes
    -o UpdateHostKeys=no
    -o VerifyHostKeyDNS=no
  )
}

declare -a COLLECTED_PROBE_FILES=()
TRUST_TMPDIR=""

cleanup_trust_tmpdir() {
  [ -n "$TRUST_TMPDIR" ] || return 0
  [ -d "$TRUST_TMPDIR" ] || return 0
  rm -rf -- "$TRUST_TMPDIR"
}

collect_and_check_idle() {
  local tmpdir="$1" rows kind rank _node_id hostname alias control_ip _rest
  local probe_file remote_command running remote_query host_key_alias
  COLLECTED_PROBE_FILES=()

  rows=$(python3 "$MANIFEST_TOOL" rows "$CLUSTER_TOPOLOGY_FILE") \
    || topology_review_failure "$?" "confirmed topology is invalid"
  enrollment_ssh_options
  while IFS=$'\t' read -r kind rank _node_id hostname alias control_ip _rest; do
    [ "$kind" = NODE ] || continue
    probe_file="$tmpdir/probe-rank-${rank}.json"
    if [ "$rank" = 0 ]; then
      python3 "$PROBE_TOOL" --local --ssh-host local \
        --include-ssh-host-keys >"$probe_file" \
        || topology_review_failure "$?" "rank 0 identity probe failed"
      running=$("$PULSAR_DOCKER" ps -q \
          --filter "label=${PULSAR_MANAGED_LABEL}=true" 2>/dev/null) \
        || topology_review_failure "$?" "cannot query rank 0 Docker before topology trust rewrite"
    else
      safe_alias "$alias" \
        || die "rank $rank SSH host must be a plain alias before enrollment"
      host_key_alias="$alias"
      remote_command="python3 - --ssh-host $(printf '%q' "$alias") --include-ssh-host-keys"
      "$PULSAR_SSH" "${ENROLLMENT_SSH_OPTS[@]}" \
          -o "HostName=$control_ip" -o "HostKeyAlias=$host_key_alias" \
          -- "$alias" "$remote_command" <"$PROBE_TOOL" >"$probe_file" \
        || topology_review_failure "$?" "rank $rank identity probe failed on saved control IP $control_ip; verify normal OpenSSH trust first"
      printf -v remote_query 'docker ps -q --filter %q' \
        "label=${PULSAR_MANAGED_LABEL}=true"
      running=$("$PULSAR_SSH" "${ENROLLMENT_SSH_OPTS[@]}" \
          -o "HostName=$control_ip" -o "HostKeyAlias=$host_key_alias" \
          -- "$alias" "$remote_query" </dev/null 2>/dev/null) \
        || topology_review_failure "$?" "cannot query rank $rank Docker on saved control IP $control_ip"
    fi
    if [ -n "$running" ]; then
      die "rank $rank ($hostname) has running stack-managed containers; stop them before enrollment"
    fi
    COLLECTED_PROBE_FILES+=("$probe_file")
  done <<<"$rows"

  [ "${#COLLECTED_PROBE_FILES[@]}" -gt 0 ] \
    || die "confirmed topology has no nodes"
}

cmd_check() {
  local json=0
  local -a args=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --json) json=1 ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown check option: $1" ;;
    esac
    shift
  done
  load_cluster_topology >/dev/null || topology_review_failure "$?" "trusted topology/config is unavailable"
  require_topology_ssh_trust \
    || die "topology-bound SSH identity is not enrolled"
  args=(
    check
    --topology "$CLUSTER_TOPOLOGY_FILE"
    --ssh-config "$CLUSTER_SSH_CONFIG_FILE"
    --probe "$PROBE_TOOL"
    --ssh-bin "$PULSAR_SSH"
  )
  [ "$json" = 0 ] || args+=(--json)
  exec python3 "$TRUST_TOOL" "${args[@]}"
}

# topology_id_of FILE: the saved document's topology_id, or nothing.
topology_id_of() {
  python3 -c 'import json,sys
d=json.load(open(sys.argv[1])); print((d.get("topology") or d).get("topology_id") or "")' "$1" 2>/dev/null || topology_review_failure "$?"
}

trust_state() {
  python3 "$REPO_DIR/scripts/setup_steps.py" trust-state "${1:-$CLUSTER_TOPOLOGY_FILE}" "${2:-$CLUSTER_SSH_CONFIG_FILE}"
}

check_trust_state() {
  local current
  current=$(trust_state "${@:2}") || return $?
  [ "$current" = "$1" ] || die "membership or SSH configuration changed. Review the identities again."
}

cmd_enroll() {
  local yes=0 accept_key_change=0 tmpdir staged_topology staged_config
  local reviewed="" candidate="" question="Record these SSH identities?"
  local -a review=()
  local -a probe_files=() enroll_args=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --yes|-y) yes=1 ;;
      --accept-key-change) accept_key_change=1 ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown enroll option: $1" ;;
    esac
    shift
  done

  if [ "$yes" = 0 ]; then
    # The confirmation draws with Gum; check before probing any node.
    . "$REPO_DIR/scripts/ui.sh"
    gum_available \
      || die "SSH enrollment asks for confirmation in an interactive terminal with Gum; to enroll without the question, use: pulsar ssh-trust enroll --yes"
  fi

  require_cmd python3 "$PULSAR_SSH" "$PULSAR_DOCKER"
  [ -f "$CLUSTER_TOPOLOGY_FILE" ] \
    || die "confirmed topology is missing; run ./pulsar topology setup"
  [ -r "$PROBE_TOOL" ] || die "missing node probe: $PROBE_TOOL"
  [ -x "$MANIFEST_TOOL" ] || die "missing topology helper: $MANIFEST_TOOL"
  [ -x "$TRUST_TOOL" ] || die "missing SSH trust helper: $TRUST_TOOL"

  TRUST_TMPDIR=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-ssh-trust.XXXXXX")
  tmpdir="$TRUST_TMPDIR"
  trap cleanup_trust_tmpdir EXIT
  if [[ $yes = 0 && ( ${PULSAR_MENU_PARENT:-} = Home || ${PULSAR_MENU_PARENT:-} = "Home › "* ) ]]; then
    reviewed=$(trust_state) || return $?
    [ -n "$reviewed" ] || die "cannot verify membership and SSH configuration"
  fi
  collect_and_check_idle "$tmpdir"
  probe_files=("${COLLECTED_PROBE_FILES[@]}")

  staged_topology="$tmpdir/topology.json"
  staged_config="$tmpdir/ssh-config"
  enroll_args=(enroll-ssh-trust)
  [ "$accept_key_change" = 0 ] \
    || enroll_args+=(--accept-key-change)
  enroll_args+=("$CLUSTER_TOPOLOGY_FILE" "${probe_files[@]}")
  python3 "$MANIFEST_TOOL" "${enroll_args[@]}" >"$staged_topology" \
    || topology_review_failure "$?" "SSH trust enrollment candidate was rejected"
  python3 "$MANIFEST_TOOL" render-ssh-config "$staged_topology" \
    --topology-path "$staged_topology" >"$staged_config"

  if [ -n "$reviewed" ]; then
    check_trust_state "$reviewed" || return $?
    candidate=$(trust_state "$staged_topology" "$staged_config") || return $?
    [ -n "$candidate" ] || die "cannot verify the proposed SSH identities"
    review=(python3 "$REPO_DIR/scripts/setup_steps.py" identities "$CLUSTER_TOPOLOGY_FILE" "$staged_topology")
  else
    python3 "$MANIFEST_TOOL" trust-diff "$CLUSTER_TOPOLOGY_FILE" "$staged_topology"
  fi
  echo
  log "verifying exact control and RoCE endpoints before write"
  python3 "$TRUST_TOOL" check \
    --topology "$staged_topology" \
    --ssh-config "$staged_config" \
    --probe "$PROBE_TOOL" \
    --ssh-bin "$PULSAR_SSH" \
    || topology_review_failure "$?" "one or more exact topology endpoints failed identity verification"

  echo
  print_hanging "  Effect    " \
    "Saves confirmed SSH identities and endpoint configuration. If topology identity changes, prepare the selected model again before serving."
  if [ "$yes" = 0 ]; then
    if [ -n "$reviewed" ]; then
      _UI_PAGER_LINES=0 page_output "" "${review[@]}" || return $?
      # With a zero line limit, empty output or a failed pager did not
      # give the operator a scrollable list of fingerprints.
      [ "$PAGE_OUTPUT_IN_PLACE" = 0 ] || die "cannot show the SSH fingerprints for review"
      question=$("${review[@]}" --question) || return $?
      [ -n "$question" ] || die "cannot show the SSH identity confirmation"
    fi
    if confirm "$question" no; then
      :
    else
      local confirmation_rc=$?
      log "not enrolled"
      keep_interrupt "$confirmation_rc" || return 130
      return 0
    fi
  fi

  if [ -n "$reviewed" ]; then
    acquire_model_library_lifecycle_lock exclusive
    check_trust_state "$reviewed" || return $?
    check_trust_state "$candidate" "$staged_topology" "$staged_config" || return $?
  fi
  require_topology_rewrite_idle "$CLUSTER_TOPOLOGY_FILE" || topology_review_failure "$?" "existing cluster is not idle"
  require_topology_rewrite_idle "$staged_topology" || topology_review_failure "$?" "proposed cluster is not idle"

  local topology_id_before topology_id_after
  topology_id_before=$(topology_id_of "$CLUSTER_TOPOLOGY_FILE")
  topology_id_after=$(topology_id_of "$staged_topology")
  if [ -n "$reviewed" ]; then
    check_trust_state "$reviewed" || return $?
    check_trust_state "$candidate" "$staged_topology" "$staged_config" || return $?
  fi
  python3 "$MANIFEST_TOOL" write-trust-bundle \
    "$staged_topology" "$CLUSTER_TOPOLOGY_FILE" "$CLUSTER_SSH_CONFIG_FILE"
  log "topology-bound SSH identity enrolled"
  # Enrollment changes the topology_id but not the nodes: an unchanged
  # changes-noticed record stays current. Tests write only where
  # PULSAR_CLUSTER_CHANGES_FILE points; this never fails enrollment.
  if [ -n "$topology_id_before" ] && [ -n "$topology_id_after" ] \
      && { [ "${PULSAR_SELFTEST:-0}" != 1 ] || [ -n "${PULSAR_CLUSTER_CHANGES_FILE:-}" ]; }; then
    python3 "$REPO_DIR/scripts/saved_observations.py" carry-cluster-changes --repo-root "$REPO_DIR" \
      --from "$topology_id_before" --to "$topology_id_after" >&2 || true
  fi
  python3 "$TRUST_TOOL" check \
    --topology "$CLUSTER_TOPOLOGY_FILE" \
    --ssh-config "$CLUSTER_SSH_CONFIG_FILE" \
    --probe "$PROBE_TOOL" \
    --ssh-bin "$PULSAR_SSH"
  log "next: pulsar topology check; model preparation and launch remain separate actions"
  print_hanging "  Next      " "./pulsar"
}

command_name="${1:-}"
[ -n "$command_name" ] || { usage; exit 2; }
shift
case "$command_name" in
  enroll) cmd_enroll "$@" ;;
  check) cmd_check "$@" ;;
  -h|--help|help) usage ;;
  *) die "unknown command: $command_name" ;;
esac
