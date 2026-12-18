#!/usr/bin/env bash
# Start an exact multi-node spec. Flare starts rank 0 first for rendezvous.
# vLLM starts its headless ranks first. Every active rank is one GB10.
#
#   cluster/start-cluster.sh SPEC_ID [--spec-decode|--no-spec-decode]
#                            [--skip-preflight] [--skip-warmup] [--dry-run]
#
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"
SCRIPT_NAME=cluster
# shellcheck disable=SC1091
. "$REPO_DIR/scripts/lib.sh"

case "${1:-}" in -h|--help)
  echo 'usage: start-cluster.sh SPEC_ID [--spec-file FILE] [--override-file FILE] [--memory-estimate-file FILE] [--memory-estimate-id ID] [--placement-nodes LIST] [--launch-plan-id ID] [--replace] [--dry-run] [--skip-preflight] [--skip-warmup]'
  echo 'The spec fixes geometry and recipe; every selected node must be verified.'
  echo 'LIST names the nodes in role order, as scripts/up.sh resolved them; ID is the'
  echo 'launch plan up.sh checked: a launch whose own plan differs starts nothing.'
  exit 0 ;;
esac
MODEL_NAME="${1:?usage: cluster/start-cluster.sh SPEC_ID [options]}"
shift
unset PULSAR_MEMORY_ESTIMATE_JSON
MEMORY_ESTIMATE_FILE="" MEMORY_ESTIMATE_FROZEN="" MEMORY_ESTIMATE_ID=""
PLACEMENT_NODES="" EXPECTED_PLAN_ID=""
SPEC_MODE=auto
SKIP_PREFLIGHT=0
SKIP_WARMUP=0
DRY_RUN=0
REPLACE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --memory-estimate-file) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--memory-estimate-file requires a file" 2; MEMORY_ESTIMATE_FILE="$2"; shift ;;
    --memory-estimate-id) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--memory-estimate-id requires a digest" 2; MEMORY_ESTIMATE_ID="$2"; shift ;;
    --memory-estimate-frozen) [ "$#" -ge 2 ] && [ -n "$2" ] || die "internal memory estimate is missing" 2; MEMORY_ESTIMATE_FROZEN="$2"; shift ;;
    --accept-memory-warn) export PULSAR_ACCEPT_MEMORY_WARN=1 ;;
    --placement-nodes) [ "$#" -ge 2 ] && [ -n "$2" ] || die "--placement-nodes requires an ordered node list" 2; PLACEMENT_NODES="$2"; shift ;;
    --launch-plan-id) [ "$#" -ge 2 ] && [[ "$2" =~ ^[0-9a-f]{64}$ ]] || die "--launch-plan-id requires a launch plan ID" 2; EXPECTED_PLAN_ID="$2"; shift ;;
    --override-file) [ "$#" -ge 2 ] || die "--override-file requires a JSON file" 2; export PULSAR_OVERRIDE_FILE="$2"; shift ;;
    --spec-file) [ "$#" -ge 2 ] || die "--spec-file requires a file" 2; export PULSAR_SPEC_FILE="$2"; shift ;;
    --spec-decode) set_spec_decode_mode SPEC_MODE on ;;
    --no-spec-decode) set_spec_decode_mode SPEC_MODE off ;;
    --skip-preflight) SKIP_PREFLIGHT=1 ;;
    --skip-warmup) SKIP_WARMUP=1 ;;
    --dry-run) DRY_RUN=1 ;;
    --replace) REPLACE=1 ;;
    --force) refuse_removed_force_flag ;;
    --weight-source|--weight-mode)
      refuse_removed_weight_mode_flag
      ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
  shift
done

# Ctrl-C or a stop signal says what this launch left and removes nothing;
# stop removes a service after probing every rank. scripts/up.sh leaves the
# report to this script while it runs.
CLUSTER_PHASE=preparing LAUNCHING_RANK=0 CLUSTER_INTERRUPTED=0
HEALTH_INTERRUPT_HANDLER=cluster_interrupted
HEALTH_WAIT_STARTING=0 HEALTH_WAIT_SIGNAL="" HEALTH_WAIT_RESULT="" HEALTH_WAIT_PID=""
cluster_interrupted() {
  if [ "${HEALTH_WAIT_STARTING:-0}" = 1 ]; then HEALTH_WAIT_SIGNAL=$1; return; fi
  local detail=""
  local -a where=() noted=()
  # Read by the EXIT trap: an interruption reports and removes nothing.
  CLUSTER_INTERRUPTED=1
  trap - INT TERM HUP
  if [ -n "${HEALTH_WAIT_RESULT:-}" ]; then cancel_health_wait; fi
  load_progress_end
  case "$CLUSTER_PHASE" in
    preparing)
      if [ "${LAUNCH_AFTER_REPLACE:-0}" = 1 ]; then
        printf 'Interrupted before launch; nothing was started. %s\n' "$AFTER_REPLACE_NOTE" >&2 || true
      else
        printf 'Interrupted before launch; nothing was started.\n' >&2 || true
      fi ;;
    launching)
      where=(--node "$(role_name "$LAUNCHING_RANK")" --node-id "$(role_id "$LAUNCHING_RANK")"
             --rank "$LAUNCHING_RANK")
      detail="while this rank was starting; the cluster is incomplete and cannot serve" ;;
    loading)
      where=(--node "$(role_name 0)" --node-id "$(role_id 0)")
      detail="while the service was loading; it keeps loading on all $NODES ranks" ;;
    verifying)
      where=(--node "$(role_name 0)" --node-id "$(role_id 0)")
      detail="after the service became healthy, while every rank was being verified; it is running on all $NODES ranks" ;;
    replacing)
      detail="while --replace was removing the previous service; some of its containers may remain"
      noted=(--note "Nothing was started. To remove what remains of the previous service: {stop}") ;;
    removing)
      detail="while the failed launch's containers were being removed; some may remain"
      noted=(--note "Some may already be removed. To remove the rest: {stop}") ;;
  esac
  if [ -n "$detail" ]; then
    START_BLOCKER_SPEC="$MODEL_NAME" start_blocker start_interrupted ${where[@]+"${where[@]}"} \
      --service-id "${SERVICE_ID:-}" --detail "$detail" ${noted[@]+"${noted[@]}"} || true
  fi
  exit $((128 + $1))
}
trap 'cluster_interrupted 2' INT
trap 'cluster_interrupted 15' TERM
trap 'cluster_interrupted 1' HUP

acquire_model_library_lifecycle_lock shared
SERVING_ENGINE=vllm
load_conf "$MODEL_NAME"
if [ "$SERVING_ENGINE" = flare ]; then
  [[ "$REPLACE$SKIP_PREFLIGHT$SKIP_WARMUP" = 000 && "$SPEC_MODE" = auto &&
     -z "$MEMORY_ESTIMATE_FILE$MEMORY_ESTIMATE_FROZEN$MEMORY_ESTIMATE_ID" ]] \
    || usage_die "Flare requires all checks, the signed decoding settings and a separate stop."
fi
if [ -n "$MEMORY_ESTIMATE_FILE$MEMORY_ESTIMATE_FROZEN$MEMORY_ESTIMATE_ID" ]; then
  select_memory_estimate "$MEMORY_ESTIMATE_FILE" "$MEMORY_ESTIMATE_FROZEN" "$MEMORY_ESTIMATE_ID"
fi
require_spec_launch_admission "$MODEL_NAME"
acquire_model_library_hot_lock shared
[ "$(model_source_kind)" = hf ] \
  || die "non-HF model specs are not servable (ADR 0006)"
resolve_spec_decode "$SPEC_MODE"
SPEC_DECODE_STATE=$([ "$SPEC_DECODE_ENABLED" = 1 ] && printf on || printf off)
if [ "$NODES" -le 1 ]; then
  echo "spec ${MODEL_NAME:0:12} is a single-node spec; use ./pulsar start" >&2
  exit 1
fi
# One role-to-node map for the whole launch: role rank r runs on the node at
# saved position SERVING_NODE_INDEXES[r], the same resolution scripts/up.sh
# made from the same --placement-nodes (the default order without it).
resolve_serving_placement "" "$PLACEMENT_NODES" || die "confirmed serving placement is unavailable"
# Suggested start commands in records repeat the placement (start_blocker).
PLACEMENT_ARGS=()
[ -z "$PLACEMENT_NODES" ] || PLACEMENT_ARGS=(--placement-nodes "$PLACEMENT_NODES")
# role_index R, role_host R, role_name R, role_id R — the saved position of
# role rank R's node, its SSH host (empty when it is this machine, saved
# position 0, which local Docker serves), its hostname and its node ID.
role_index() { printf '%s' "${SERVING_NODE_INDEXES[$1]}"; }
role_host() { [ "${SERVING_NODE_INDEXES[$1]}" = 0 ] || printf '%s' "${CLUSTER_NODE_SSH_HOSTS[${SERVING_NODE_INDEXES[$1]}]}"; }
role_name() { human_node_name "${SERVING_NODE_INDEXES[$1]}"; }
role_id() { printf '%s' "${CLUSTER_NODE_IDS[${SERVING_NODE_INDEXES[$1]}]:-}"; }
# --replace removes the existing service by saved position, so it acts only on
# the default order; elsewhere the service is stopped first, then started.
for ((rank = 0; rank < NODES; rank++)); do
  [ "$REPLACE" != 1 ] || [ "${SERVING_NODE_INDEXES[$rank]}" = "$rank" ] \
    || die "--replace replaces a service on the default node order only; stop this spec's service first, then start it" 2
done
# docker_for_role R ARGS... — one docker command on role rank R's node.
docker_for_role() {
  local role="$1" host
  shift
  host=$(role_host "$role")
  if [ -z "$host" ]; then
    "$PULSAR_DOCKER" "$@"
  else
    "$PULSAR_SSH" "${PULSAR_SSH_OPTS[@]}" -- "$host" "$(shell_join_q docker "$@")"
  fi
}
require_profile_topology "$NODES" "$TOPOLOGY_CLASS" "$MIN_RAILS_PER_PAIR" \
  || exit 1

# require_expected_plan — the plan this launch built must be the one start
# checked; otherwise nothing is started.
require_expected_plan() {
  local actual
  [ -n "$EXPECTED_PLAN_ID" ] || return 0
  actual=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan_id"])' "$PLAN_FILE") \
    || die "the launch plan cannot be read; nothing was started"
  [ "$actual" = "$EXPECTED_PLAN_ID" ] \
    || die "the launch plan differs from the one start checked (${actual:0:12}, not ${EXPECTED_PLAN_ID:0:12}): its nodes or files changed since. Nothing was started. Next: rerun ./pulsar start"
}

LIBRARY_VIEW_HUB_PATH=""
LIBRARY_VIEW_CONTENT_DIGEST=""
LIBRARY_VIEW_TRANSPORT=""
LIBRARY_VIEW_INTEGRITY_SCHEME=""
resolve_library_hot_for_profile "$MODEL_NAME"
WEIGHT_OWNER_ID="${LIBRARY_VIEW_HOME_NODE_ID}"
WEIGHT_CONFIG_ID="${LIBRARY_VIEW_CONTENT_ID}"
runtime_model="$LIBRARY_VIEW_CONTAINER_MODEL_PATH"
log "exact spec: ${MODEL_NAME:0:12} · $NODES nodes · topology ${CLUSTER_TOPOLOGY_ID:0:12}"
log "model files: prepared copies · home=${WEIGHT_OWNER_ID:0:12} · identity=$LIBRARY_VIEW_IDENTITY_STATUS · revision=${LIBRARY_VIEW_REVISION:0:12}"
log "recipe is fixed by the selected spec"
if [ "$SKIP_PREFLIGHT" = 0 ] && [ "$SERVING_ENGINE" != flare ]; then
  preflight_flags=()
  [ -z "$PLACEMENT_NODES" ] || preflight_flags+=(--placement-nodes "$PLACEMENT_NODES")
  [ "$REPLACE" != 1 ] || preflight_flags+=(--replace)
  cluster/preflight.sh "$MODEL_NAME" "${preflight_flags[@]}" || {
    error_line "preflight failed — not starting (--skip-preflight overrides at your own risk)"
    exit 1
  }
fi

CONTAINER="$(container_name_for "$MODEL_NAME" "$NODES")"
MASTER_ADDR="${CLUSTER_NODE_CONTROL_IPS[$(role_index 0)]}"
PLAN_FILE=$(mktemp "${TMPDIR:-/tmp}/pulsar-launch-plan.XXXXXX")
# From the first docker run to the end of the health wait, any exit that is
# not an interruption (cluster_interrupted ran: it reports and removes
# nothing), whatever its status, and that did not
# already remove what this launch started removes it now: no rank is left
# running with nothing said.
CLUSTER_ABORTED=0
observation=""
# shellcheck disable=SC2317 # run by the EXIT trap
launch_exit() {
  local rc=$?
  rm -f "${PLAN_FILE:-}"
  [ -z "$observation" ] || rm -f -- "$observation"
  if [ "$rc" -ne 0 ] && [ "$CLUSTER_INTERRUPTED" = 0 ] && [ "$CLUSTER_ABORTED" = 0 ]; then
    # A failed Flare readiness check must also roll back an unexpected exit.
    if [ "$SERVING_ENGINE" = flare ] && [ "$CLUSTER_PHASE" = verifying ]; then CLUSTER_PHASE=loading; fi
    case "$CLUSTER_PHASE" in
      launching|loading)
        cluster_abort "the launch stopped unexpectedly (exit $rc)"
        failed_launch_record "$(launch_containers_left)" ;;
    esac
  fi
  # After the clean-up and record retirement above: a child that outlives this
  # launcher must not hold the service (hold_service_start_lock).
  [ -z "${SERVICE_START_LOCK_FD:-}" ] || flock -u "$SERVICE_START_LOCK_FD" 2>/dev/null || true
  return "$rc"
}
trap launch_exit EXIT
LAUNCH_ACTION=start
[ "$REPLACE" != 1 ] || LAUNCH_ACTION=replace
write_launch_plan_file "$PLAN_FILE" "$([ "$DRY_RUN" = 1 ] && echo dry-run || echo "$LAUNCH_ACTION")"
[ "$DRY_RUN" = 1 ] || require_expected_plan

# Load docker argv for one rank from the shared launch plan. _DOCKER_CMD is
# the output array. Bare docker is serialized to remote ranks; local rank 0
# replaces argv[0] with PULSAR_DOCKER immediately before execution.
build_docker_cmd() {
  local role_rank="${1:?rank required}"
  shift
  load_docker_argv_from_plan "$PLAN_FILE" "$role_rank" _DOCKER_CMD 1 "$DRY_RUN"
}

shell_join_q() {
  local output="" value
  for value in "$@"; do
    output+="$(printf '%q' "$value") "
  done
  printf '%s' "${output% }"
}

declare -A REMOTE_COMMANDS=()
declare -A REMOTE_REDACTED=()
for ((rank = 1; rank < NODES; rank++)); do
  build_docker_cmd "$rank" --node-rank "$rank" --headless
  REMOTE_COMMANDS["$rank"]="$(shell_join_q "${_DOCKER_CMD[@]}")"
  REMOTE_REDACTED["$rank"]="$(shell_join_q_redacted "${_DOCKER_CMD[@]}")"
done

build_docker_cmd 0 --node-rank 0
HEAD_CMD=("${_DOCKER_CMD[@]}")
_api_key="${VLLM_API_KEY:-${API_KEY:-}}"

if [ "$DRY_RUN" = 1 ]; then
  echo "RANKS"
  for ((rank = 1; rank < NODES; rank++)); do
    if [ -n "$(role_host "$rank")" ]; then
      echo "  rank $rank · ssh $(role_host "$rank") · ${CLUSTER_NODE_HOSTNAMES[$(role_index "$rank")]}"
    else
      echo "  rank $rank · local · ${CLUSTER_NODE_HOSTNAMES[$(role_index "$rank")]}"
    fi
    echo "    ${REMOTE_REDACTED[$rank]}"
  done
  if [ -n "$(role_host 0)" ]; then
    echo "  rank 0 · ssh $(role_host 0) · ${CLUSTER_NODE_HOSTNAMES[$(role_index 0)]}"
  else
    echo "  rank 0 · local · ${CLUSTER_NODE_HOSTNAMES[$(role_index 0)]}"
  fi
  echo "    $(shell_join_q_redacted "${HEAD_CMD[@]}")"
  if [ "$SERVING_ENGINE" = flare ]; then
    log "Flare requires an API key file on rank 0."
  elif [ -n "$_api_key" ]; then
    log "API key auth enabled on rank 0 (secret redacted)"
  else
    log "API open on rank 0 (no VLLM_API_KEY) — trusted lab network only"
  fi
  exit 0
fi

require_launch_image_check

declare -A TRACKED_CIDS=()

# Best-effort teardown by immutable IDs created by this invocation only.
cluster_abort() {
  local why="${1:-cluster start failed}" rank host
  CLUSTER_PHASE=removing CLUSTER_ABORTED=1
  error_line "$why — removing launch-tracked IDs only"
  # Rank 0 first, then the others; each on its own node, by the ID it returned.
  for rank in 0 $(seq $((NODES - 1)) -1 1); do
    [ -n "${TRACKED_CIDS[$rank]:-}" ] || continue
    host=$(role_host "$rank")
    if [ -z "$host" ]; then
      log "abort: remove rank $rank id=${TRACKED_CIDS[$rank]:0:12}" >&2
      remove_container_id_local "${TRACKED_CIDS[$rank]}"
    else
      log "abort: remove rank $rank id=${TRACKED_CIDS[$rank]:0:12} on $host" >&2
      remove_container_id_remote "$host" "${TRACKED_CIDS[$rank]}"
    fi
  done
}

# cluster_failure CODE RANK [start_blocker options...]
# Records a launch failure after cluster_abort. Removal failures are not
# reported by cluster_abort, so each rank's container is looked up by name: the
# record keeps its "removed" note only when every one is confirmed gone, and
# otherwise names the nodes left and suggests stop. An unobservable node is left.
cluster_failure() {
  local code="$1" rank="$2" left
  local -a cleanup=(--removed)
  shift 2
  left=$(launch_containers_left)
  [ -z "$left" ] || cleanup=(--unconfirmed "$left")
  START_BLOCKER_SPEC="$MODEL_NAME" start_blocker "$code" --node "$(role_name "$rank")" \
    --node-id "$(role_id "$rank")" --rank "$rank" --service-id "${SERVICE_ID:-}" "$@" "${cleanup[@]}"
  failed_launch_record "$left"
}

# launch_containers_left — the serving nodes, as "NAME (rank R)" joined by
# ", ", where this launch's container is not confirmed absent: still there,
# or a node that could not be observed. Empty when every one is gone.
launch_containers_left() {
  local other host index ids left=""
  for ((other = 0; other < NODES; other++)); do
    host=$(role_host "$other")
    if [[ $SERVING_ENGINE = flare && -n ${SAVED_PLAN_ID:-} ]]; then
      index=$(role_index "$other")
      # A renamed container can still carry the original plan label.
      if ! recorded_node_still "$index" "$(role_id "$other")" "$CLUSTER_TOPOLOGY_ID" ||
          ! ids=$(recorded_service_containers "$index" "label=${PULSAR_MANAGED_LABEL%managed}launch-plan=$SAVED_PLAN_ID") ||
          [ -n "$ids" ]; then
        left+="${left:+, }$(role_name "$other") (rank $other)"
        continue
      fi
    fi
    [ "$(container_state_exact "$CONTAINER" "$host")" = absent ] \
      || left+="${left:+, }$(role_name "$other") (rank $other)"
  done
  printf '%s' "$left"
}

# failed_launch_record LEFT — what a failed launch does with the service record
# it saved before its first docker run (SAVED_PLAN_ID, the plan it names). A
# record of the same service saved earlier, by a retry or before --replace, is
# that record: the same spec, saved cluster and nodes in role order, so the
# same container name on the same nodes. Every container of it confirmed gone
# on every node the record names (LEFT empty): the record is retired, unless
# it names another plan by now, and one line says which. A node not confirmed
# (LEFT names it) keeps the record, and one line says why and names the stop
# that clears it. Nothing is said before the record was saved.
failed_launch_record() {
  local left="$1" outcome stop
  [ -n "${SAVED_PLAN_ID:-}" ] || return 0
  stop="./pulsar stop $(spec_reference "$MODEL_NAME")"
  if [ -n "$left" ]; then
    log "The service record this start saved is kept, because removing its containers could not be confirmed on $left. Next: $stop, which removes what remains and retires the record."
  elif outcome=$(retire_recorded_plan "$SAVED_PLAN_ID"); then
    log "No container this start launched is left on its nodes; $(retired_words "$outcome" "")."
  else
    log "The service record this start saved could not be retired. Next: $stop"
  fi
}

# hold_service_start_lock — one launcher at a time per service: the same spec,
# saved cluster and nodes in role order, so the same record and container
# name. Taken without waiting and held until this launcher exits, it covers the
# container probe, --replace, the record save, every docker run, the health
# wait and a failed launch's removal and record retirement, so another Start of
# the service cannot save the same record, or retire it, in between. A second
# Start is refused before it probes or saves, and the line names the Start that
# holds the service. The exit trap (launch_exit) releases it last.
hold_service_start_lock() {
  local service_id lock_dir lock_path
  service_id=$(launch_plan_service_id "$PLAN_FILE")
  [[ "$service_id" =~ ^[0-9a-f]{64}$ ]] || die "the launch plan names no service; nothing was started"
  lock_dir="$PULSAR_MODEL_LIBRARY_DIR/start-locks"
  mkdir -p "$lock_dir" || die "cannot create the start lock directory: $lock_dir"
  lock_path="$lock_dir/$service_id.lock"
  exec {SERVICE_START_LOCK_FD}>"$lock_path" || die "cannot open the start lock: $lock_path"
  flock -x -n "$SERVICE_START_LOCK_FD" && return 0
  START_BLOCKER_SPEC="$MODEL_NAME" start_blocker start_in_progress
  die "$(_lock_busy_message "$lock_path" "another start of this service is running")"
}
hold_service_start_lock

existing=0
existing_nodes=()
# The serving nodes only: the other ranks first, then rank 0's node.
for rank in $(seq 1 $((NODES - 1))) 0; do
  host=$(role_host "$rank")
  probe_rc=0
  if [ -n "$host" ]; then
    container_ownership_inspect_remote "$host" "$CONTAINER" >/dev/null || probe_rc=$?
  else
    container_ownership_inspect_local "$CONTAINER" >/dev/null || probe_rc=$?
  fi
  case "$probe_rc" in
    0) existing=1
       if [ "$rank" = 0 ]; then existing_nodes=("$(role_name 0)" ${existing_nodes[@]+"${existing_nodes[@]}"})
       else existing_nodes+=("$(role_name "$rank")"); fi ;;
    3) ;;
    *) die "cannot inspect existing service on $(role_name "$rank") (rank $rank); refusing launch" ;;
  esac
done
if [ "$existing" = 1 ] && [ "$REPLACE" != 1 ]; then
  existing_hosts=$(printf '%s, ' "${existing_nodes[@]}"); existing_hosts="${existing_hosts%, }"
  if [ "$SERVING_ENGINE" = flare ]; then
    START_BLOCKER_SPEC="$MODEL_NAME" start_blocker service_exists --detail "container $CONTAINER on $existing_hosts" \
      --note "Stop the recorded Flare service before restarting."
    die "Flare cannot replace an existing service."
  fi
  START_BLOCKER_SPEC="$MODEL_NAME" start_blocker service_exists --detail "container $CONTAINER on $existing_hosts"
  die "service $CONTAINER already exists on $existing_hosts; inspect every rank, then pass --replace only with explicit replacement approval"
fi
# refuse_recorded_elsewhere HOSTS — one service_recorded_elsewhere blocker per
# line of HOSTS (another service of this spec), then the launch is refused.
refuse_recorded_elsewhere() {
  local hosts
  while IFS= read -r hosts; do
    [ -z "$hosts" ] || START_BLOCKER_SPEC="$MODEL_NAME" start_blocker service_recorded_elsewhere --detail "on $hosts"
  done <<<"$1"
  refuse_launch "a service of spec ${MODEL_NAME:0:12} is recorded on other nodes; a spec runs as one service, so nothing was started"
}
if [[ $REPLACE = 1 || $SERVING_ENGINE = flare ]]; then
  # Saving this launch's record would refuse it if another service of the spec
  # is recorded: ask the records first, read-only, so nothing is removed for
  # a launch that cannot start. The save asks again.
  check_rc=0
  elsewhere=$(python3 "$REPO_DIR/scripts/service_state.py" check-save --state-root "$PULSAR_MODEL_LIBRARY_DIR" \
    --plan "$PLAN_FILE") || check_rc=$?
  if [ "$check_rc" = 3 ]; then
    refuse_recorded_elsewhere "$elsewhere"
  elif [ "$check_rc" != 0 ]; then
    die "the saved service records prevent this launch; nothing was removed or started"
  fi
fi
if [ "$REPLACE" = 1 ]; then
  if [ -n "${_PULSAR_SETTINGS_JSON:-}" ]; then
    check_reviewed_replacement_ports "$(role_host 0)" "$PORT" "${MASTER_PORT:-29500}"
  fi
  log "removing existing stack-managed ranks (ownership required)"
  stale_rc=0
  # The service ID is the same for the service being replaced.
  SERVICE_ID=$(launch_plan_service_id "$PLAN_FILE")
  CLUSTER_PHASE=replacing
  remove_stack_owned_cluster "$MODEL_NAME" "$CONTAINER" "$NODES" || stale_rc=$?
  CLUSTER_PHASE=preparing
  if [ "$stale_rc" -eq 2 ]; then
    error_line "ownership not proven on every existing rank of $CONTAINER"
    log "No ambiguous rank was removed. Inspect labels or stop manually." >&2
    exit 1
  fi
  if [ "$stale_rc" -ne 0 ]; then
    error_line "failed while removing existing cluster ranks (rc=$stale_rc)"
    exit 1
  fi
  # shellcheck disable=SC2034 # read by start_blocker and refuse_launch in lib.sh
  [ "$existing" != 1 ] || LAUNCH_AFTER_REPLACE=1
fi

if [ "$SERVING_ENGINE" = flare ]; then
  # Force full SHA-256 verification of every prepared copy under the library
  # locks. Snapshot bytes divided by world size cannot estimate Flare's memory.
  PULSAR_OBSERVE_FULL=1 resolve_library_hot_for_profile "$MODEL_NAME"
else
  require_launch_memory_check
fi
# Rebuild from immediately rechecked files.
write_launch_plan_file "$PLAN_FILE" "$LAUNCH_ACTION"
require_expected_plan
if [ "$SERVING_ENGINE" = flare ]; then
  if ! bash "$REPO_DIR/scripts/flare-preflight.sh" "$PLAN_FILE" launch; then
    START_BLOCKER_SPEC="$MODEL_NAME" start_blocker preflight_failed --detail "Flare rank or package checks failed"
    die "Flare preflight failed. No service started."
  fi
fi
SERVICE_ID=$(launch_plan_service_id "$PLAN_FILE")
for ((rank = 1; rank < NODES; rank++)); do
  build_docker_cmd "$rank"
  REMOTE_COMMANDS["$rank"]="$(shell_join_q "${_DOCKER_CMD[@]}")"
done
build_docker_cmd 0
HEAD_CMD=("${_DOCKER_CMD[@]}")
first_host=$(role_host 0)
for cluster_port in "$PORT" "${FLARE_RENDEZVOUS_PORT:-${MASTER_PORT:-29500}}"; do
  port_rc=0
  port_free "$cluster_port" ${first_host:+"$first_host"} || port_rc=$?
  if [ "$port_rc" = 1 ]; then
    START_BLOCKER_SPEC="$MODEL_NAME" start_blocker port_in_use --node "$(role_name 0)" \
      --node-id "$(role_id 0)" --busy-port "$cluster_port" --detail "port $cluster_port"
    refuse_launch "port $cluster_port is unavailable on $(role_name 0) (rank 0); refusing launch"
  elif [ "$port_rc" != 0 ]; then
    START_BLOCKER_SPEC="$MODEL_NAME" start_blocker port_check_failed --node "$(role_name 0)" \
      --node-id "$(role_id 0)" --detail "port $cluster_port"
    refuse_launch "port $cluster_port could not be checked on $(role_name 0) (rank 0); refusing launch"
  fi
done

STARTUP_STARTED_NS=$(date +%s%N)
# Saving the record decides one service per spec under the record's own lock:
# another service of this spec recorded meanwhile refuses the launch here,
# before any docker run.
save_rc=0
elsewhere=$(persist_launch_plan_file "$PLAN_FILE") || save_rc=$?
if [ "$save_rc" = 3 ]; then
  refuse_recorded_elsewhere "$elsewhere"
elif [ "$save_rc" != 0 ]; then
  die "the launch record could not be saved; nothing was started"
fi
# The record now names this plan, whether this save made it or pointed a
# record of the same service at it; a failed launch retires it once its
# containers are confirmed gone (failed_launch_record).
SAVED_PLAN_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["plan_id"])' "$PLAN_FILE" 2>/dev/null) \
  || SAVED_PLAN_ID=""
STARTUP_STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)
CLUSTER_PHASE=launching
# launch_role R — docker run of role rank R on its node: local Docker when the
# node is this machine, the node's SSH otherwise. Rank 0's command carries the
# API key when the service requires one, as a one-node start on a remote node
# does; no command is printed. A failure removes what this launch started.
launch_role() {
  local role="$1" host raw_id=""
  local -a run=()
  LAUNCHING_RANK=$role
  host=$(role_host "$role")
  # Every rank's command was built before the first docker run; a rank's
  # shell-quoted command reads back as its argv.
  if [ "$role" = 0 ]; then run=("${HEAD_CMD[@]}"); else eval "run=(${REMOTE_COMMANDS[$role]})"; fi
  if [ -z "$host" ]; then
    log "starting rank $role locally"
    run[0]="$PULSAR_DOCKER"
    raw_id=$("${run[@]}") || raw_id="//failed"
  else
    log "starting rank $role on $host"
    raw_id=$("$PULSAR_SSH" "${PULSAR_SSH_OPTS[@]}" -- "$host" "$(shell_join_q "${run[@]}")") || raw_id="//failed"
  fi
  if [ "$raw_id" = //failed ]; then
    cluster_abort "rank $role docker run failed"
    cluster_failure container_start_failed "$role" \
      --note "Docker's error is shown above. The cluster's containers were removed."
    exit 1
  fi
  if ! TRACKED_CIDS["$role"]=$(parse_docker_run_container_id "$raw_id"); then
    unset "TRACKED_CIDS[$role]"
    error_line "rank $role docker run returned an invalid ID"
    if [ -n "$host" ]; then
      report_untracked_launch_container remote "$MODEL_NAME" "$role" "$CONTAINER" "$host"
    else
      report_untracked_launch_container local "$MODEL_NAME" "$role" "$CONTAINER"
    fi
    cluster_abort "rank $role docker run ID invalid"
    cluster_failure container_start_failed "$role" --detail "docker run returned an invalid container ID" \
      --note "The cluster's containers were removed."
    exit 1
  fi
  log "rank $role id=${TRACKED_CIDS[$role]:0:12}"
}
# Flare peers retry while rank zero binds its rendezvous listener. Never probe
# that port with an extra connection. It expects the Flare join protocol.
if [ "$SERVING_ENGINE" = flare ]; then launch_role 0; fi
for ((rank = 1; rank < NODES; rank++)); do
  launch_role "$rank"
done
if [ "$SERVING_ENGINE" != flare ]; then launch_role 0; fi
if [ -n "${_PULSAR_START_IDS_OUT:-}" ]; then
  # TRACKED_CIDS is associative. Its iteration order is not the placement.
  ordered_ids=()
  for ((rank=0; rank<NODES; rank++)); do ordered_ids+=("${TRACKED_CIDS[$rank]}"); done
  record_started_containers "${ordered_ids[@]}"
fi
CLUSTER_PHASE=loading
# Every rank's container exists; its references protect its files from here.
release_model_library_locks

WAIT_LIMIT="${WAIT_ATTEMPTS:-$((START_HEALTH_WAIT_SECONDS / 10))}"
# Health comes from the first node's own address: the loopback address only
# when that node is this machine, so another service listening here on the
# same port can never answer for it.
if [ "$SERVING_ENGINE" = flare ] || [ -n "$(role_host 0)" ]; then
  HEALTH_BASE="http://$(url_host "${CLUSTER_NODE_CONTROL_IPS[$(role_index 0)]}"):${PORT}"
else
  HEALTH_BASE="http://127.0.0.1:${PORT}"
fi
log "waiting for ${HEALTH_BASE}/health (cold load can take ~10 min;" \
  "up to $WAIT_LIMIT health checks, ${WAIT_SECONDS:-10} s apart)"
HEALTH_HOSTS=()
for ((rank=0; rank<NODES; rank++)); do HEALTH_HOSTS+=("$(role_host "$rank")"); done
wait_for_start_health "$HEALTH_BASE" "$WAIT_LIMIT" "${WAIT_SECONDS:-10}" cluster "${HEALTH_HOSTS[@]}" || {
  probe_status=$?
  cluster_abort "the launch stopped unexpectedly (health probe exit $probe_status)"
  cluster_failure health_probe_failed 0 --detail "probe exit $probe_status" --no-command --note "The cluster's containers were removed."
  exit 1
}
case "$HEALTH_OUTCOME" in
  healthy)
    CLUSTER_PHASE=verifying
    if [ "$SERVING_ENGINE" = flare ]; then
      # Verify the four containers before using the key. A busy or failed
      # observation cannot establish ownership.
      # Stop can interrupt loading. Reacquire the shared lifecycle lock for
      # the interval between observing these exact IDs and making the request.
      acquire_model_library_lifecycle_lock shared
      observation=$(mktemp "${TMPDIR:-/tmp}/pulsar-flare-observation.XXXXXXXX")
      if ! PULSAR_STATUS_CHECK=0 "$REPO_DIR/scripts/observe-serving.sh" "$MODEL_NAME" --json >"$observation" ||
          ! python3 -m scripts.flare_api "$PLAN_FILE" "$observation" \
              "${TRACKED_CIDS[0]}" "${TRACKED_CIDS[1]}" "${TRACKED_CIDS[2]}" "${TRACKED_CIDS[3]}"; then
        cluster_abort "Flare did not pass all-rank verification and API readiness"
        cluster_failure flare_readiness_failed 0 --no-command \
          --note "The tracked containers were removed."
        exit 1
      fi
      log "Flare verified all ranks, API authentication, the model and a test completion."
      exit 0
    fi
    STARTUP_HEALTHY_NS=$(date +%s%N)
    STARTUP_HEALTHY_AT=$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)
    STARTUP_ELAPSED=$(
      python3 -c \
        'import sys; print(f"{(int(sys.argv[2])-int(sys.argv[1]))/1e9:.3f}")' \
        "$STARTUP_STARTED_NS" "$STARTUP_HEALTHY_NS"
    )
    log "healthy · first-health=${STARTUP_ELAPSED}s."
    # Qualification/warmup belongs to the workbench; serving checks health only.
    # A busy model library defers this verification; it never aborts a healthy
    # cluster. PULSAR_LOCK_BUSY_EXIT marks that case apart from a mismatch.
    verify_rc=0
    verify_err=$(mktemp "${TMPDIR:-/tmp}/pulsar-verify.XXXXXX")
    PULSAR_LOCK_BUSY_EXIT=75 PULSAR_MODEL_LIBRARY_LOCK_TIMEOUT_SECONDS="${PULSAR_POST_START_LOCK_WAIT_SECONDS:-120}" \
      "$REPO_DIR/scripts/observe-serving.sh" "$MODEL_NAME" --json >/dev/null 2>"$verify_err" || verify_rc=$?
    case "$verify_rc" in
      0) ;;
      75)
        warn "all-rank verification was deferred because the model library is busy; run ./pulsar status ${MODEL_NAME:0:12} once it is free"
        sed -nE 's/^(\[[^]]+\] )?error: /  /p' "$verify_err" >&2
        ;;
      *)
        cat "$verify_err" >&2
        rm -f "$verify_err"
        cluster_abort "all-rank verification failed after health"
        failed_launch_record "$(launch_containers_left)"
        exit 1
        ;;
    esac
    rm -f "$verify_err"
    exit 0 ;;
  exited)
    rank=$HEALTH_RANK
    if [ "$SERVING_ENGINE" = flare ]; then
      cluster_abort "Flare rank $rank exited before readiness"
      cluster_failure container_exited "$rank" --no-command --note "The tracked containers were removed."
      exit 1
    fi
    error_line "the rank $rank container on $(role_name "$rank") exited before the service became healthy; last logs:"
    # Read once, before the clean-up removes the container, deep enough to
    # reach the engine's error above the API server's own traceback; the
    # last 80 lines are shown, as before.
    rank_log=$(mktemp "${TMPDIR:-/tmp}/pulsar-rank-log.XXXXXX")
    docker_for_role "$rank" logs --tail "${ENGINE_LOG_LINES:-400}" "$CONTAINER" >"$rank_log" 2>&1 || true
    tail -n 80 "$rank_log" >&2
    cluster_abort "rank $rank exited during health wait"
    cluster_failure container_exited "$rank" --no-command --note "The cluster's containers were removed; the logs are shown above."
    engine_memory_refusal "$(role_name "$rank") (rank $rank)" "$rank_log" || true
    rm -f "$rank_log"
    exit 1
    ;;
  absent)
    rank=$HEALTH_RANK
    error_line "the rank $rank container on $(role_name "$rank") was removed before the service became healthy"
    cluster_abort "rank $rank was removed during health wait"
    cluster_failure service_stopped "$rank"
    exit 1
    ;;
  timeout) ;;
  *) die "health probe returned an unknown outcome" ;;
esac

if [ "$SERVING_ENGINE" = flare ]; then
  cluster_abort "Flare timed out waiting for readiness"
  cluster_failure health_timeout 0 --no-command --note "The tracked containers were removed."
  exit 1
fi
error_line "timed out waiting for health. Rank 0 logs:"
# Each rank's log is read once, before the clean-up removes its container.
declare -a rank_logs=()
for ((rank = 0; rank < NODES; rank++)); do
  if [ "$rank" -gt 0 ]; then
    host=$(role_host "$rank")
    log "rank $rank logs (${host:-$(role_name "$rank")}):" >&2
  fi
  rank_logs[rank]=$(mktemp "${TMPDIR:-/tmp}/pulsar-rank-log.XXXXXX")
  docker_for_role "$rank" logs --tail "${ENGINE_LOG_LINES:-400}" "$CONTAINER" >"${rank_logs[rank]}" 2>&1 || true
  tail -n 120 "${rank_logs[rank]}" >&2
done
cluster_abort "health wait timed out"
cluster_failure health_timeout 0 --no-command --note "The cluster's containers were removed; the logs are shown above."
for ((rank = 0; rank < NODES; rank++)); do
  engine_memory_refusal "$(role_name "$rank") (rank $rank)" "${rank_logs[rank]}" && break
done
rm -f "${rank_logs[@]}"
exit 1
