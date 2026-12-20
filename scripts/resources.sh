#!/usr/bin/env bash
# Read-only node/container sampling, including the interval before model launch.
set -euo pipefail
SCRIPT_NAME=resources
PLACEMENT_NODES=""
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
. "$REPO_DIR/scripts/model-library-common.sh"
# Only command-line inputs can enable an edit, even inside a launcher shell.
unset PULSAR_OVERRIDE_FILE PULSAR_EFFECTIVE_SPEC_ID _PULSAR_MODE_REVIEW
unset _PULSAR_SETTINGS_JSON _PULSAR_SETTINGS_ID _PULSAR_SETTINGS_PROFILE _PULSAR_REVIEW_RESULT
SERVICE_ID="" SPEC_FILE="" NODE_SELECTOR="" INTERVAL=0.25 OVERRIDE_FILE=""
SETTINGS_FILE="" SETTINGS_ID=""
while [ $# -gt 0 ]; do
  case "$1" in
    --settings-file)
      [[ -z $SETTINGS_FILE && -n ${2:-} && $2 != -* ]] || usage_die "supply one --settings-file FILE"
      SETTINGS_FILE="$2"; shift ;;
    --settings-id)
      [[ -z $SETTINGS_ID && ${2:-} =~ ^[0-9a-f]{64}$ ]] || usage_die "supply one --settings-id digest"
      SETTINGS_ID="$2"; shift ;;
    --placement-nodes)
      [[ -z $PLACEMENT_NODES && -n ${2:-} && $2 != -* ]] || usage_die "supply one --placement-nodes list"
      PLACEMENT_NODES="$2"; shift ;;
    --service-id|--spec-file|--node|--interval|--override-file)
      case "${2:-}" in ""|-*) usage_die "$1 requires a value" ;; esac
      case "$1" in
        --service-id) [ -z "$SERVICE_ID" ] || usage_die 'supply one --service-id'; SERVICE_ID="$2" ;;
        --spec-file) [ -z "$SPEC_FILE" ] || usage_die 'supply one --spec-file'; SPEC_FILE="$2" ;;
        --node) [ -z "$NODE_SELECTOR" ] || usage_die 'supply one --node'; NODE_SELECTOR="$2" ;;
        --interval) INTERVAL="$2" ;;
        --override-file) [ -z "$OVERRIDE_FILE" ] || usage_die 'supply one --override-file'; OVERRIDE_FILE="$2" ;;
      esac
      shift ;;
    --jsonl) ;;
    --help|-h)
      python3 "$REPO_DIR/scripts/terminal_format.py" <<'HELP'
usage: pulsar resources --service-id ID [--interval SECONDS] --jsonl
       pulsar resources --spec-file FILE
         [--node NODE |
          --placement-nodes LIST]
         [--settings-file FILE
          --settings-id ID |
          --override-file FILE]
         [--interval SECONDS] --jsonl

Sample confirmed nodes before launch or observe a recorded service.
For launch settings, use the file and settings ID from the Start dry run.
Container metrics wait for the matching owned recipe.
HELP
      exit 0 ;;
    *) usage_die "unknown argument: $1" ;;
  esac
  shift
done
[ -n "$SERVICE_ID" ] || [ -n "$SPEC_FILE" ] || usage_die 'select a service with --service-id or a spec with --spec-file'
[ -z "$SERVICE_ID" ] || [ -z "$SPEC_FILE$OVERRIDE_FILE$NODE_SELECTOR$PLACEMENT_NODES$SETTINGS_FILE$SETTINGS_ID" ] || usage_die 'service and spec selectors are exclusive'
if [ -n "$SETTINGS_FILE$SETTINGS_ID" ]; then
  [ -n "$SETTINGS_FILE" ] && [ -n "$SETTINGS_ID" ] || usage_die 'supply both --settings-file and --settings-id from the Start dry run'
  [ -z "$OVERRIDE_FILE" ] || usage_die 'choose --settings-file or --override-file'
fi
python3 - "$INTERVAL" <<'PY' || usage_die "--interval must be a number of seconds from 0.1 to 60"
import math,sys
try: value=float(sys.argv[1])
except ValueError: raise SystemExit(1)
if not math.isfinite(value) or not 0.1<=value<=60: raise SystemExit(1)
PY
work=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-resources.XXXXXX")
declare -a pids=()
stop_samplers() {
  local pid
  for pid in "${pids[@]}"; do
    # A child can still be waiting to call setsid when interrupted.
    if ! kill -TERM -- "-$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
      kill -TERM -- "-$pid" 2>/dev/null || true
    fi
  done
  for pid in "${pids[@]}"; do wait "$pid" 2>/dev/null || true; done
}
cleanup() {
  stop_samplers
  rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [ -n "$SERVICE_ID" ]; then
  python3 "$REPO_DIR/scripts/service_state.py" locate --state-root "$PULSAR_MODEL_LIBRARY_DIR" --service-id "$SERVICE_ID" >"$work/context.json"
  load_cluster_topology || die 'confirmed topology required'
  mapfile -t locator < <(python3 - "$work/context.json" <<'PY'
import json,sys
plan=json.load(open(sys.argv[1]))
print(plan['topology_id']);print(plan['container_name'])
for rank in plan['ranks']: print(rank['node_id'])
PY
)
  [ "$CLUSTER_TOPOLOGY_ID" = "${locator[0]}" ] || die 'confirmed service topology differs'
  for ((rank=0;rank<${#locator[@]}-2;rank++)); do
    index=$(model_physical_rank "${locator[$((rank+2))]}")
    if [ "$index" = 0 ]; then
      "$PULSAR_DOCKER" inspect --format '{{json .}}' "${locator[1]}" >"$work/container-$rank.json"
    else
      command=$(shell_join_q docker inspect --format '{{json .}}' "${locator[1]}")
      ssh_node "$index" "$command" >"$work/container-$rank.json"
    fi
  done
  python3 "$REPO_DIR/scripts/service_state.py" actual --state-root "$PULSAR_MODEL_LIBRARY_DIR" --plan "$work/context.json" --observations "$work" >"$work/actual.json"
  mv "$work/actual.json" "$work/context.json"
  python3 - "$work/context.json" <<'PY'
import json,sys
from pathlib import Path
p=Path(sys.argv[1]);value=json.loads(p.read_text())
for rank in value['ranks']: rank['rank_label']='single' if len(value['ranks'])==1 else str(rank['rank'])
p.write_text(json.dumps(value))
PY
else
  if [ -n "$SETTINGS_FILE" ]; then
    _PULSAR_SETTINGS_JSON=$(python3 -m scripts.launch_review freeze "$SETTINGS_FILE") || usage_die "cannot read --settings-file"
    export _PULSAR_SETTINGS_JSON _PULSAR_SETTINGS_ID="$SETTINGS_ID"
  fi
  [ -z "$OVERRIDE_FILE" ] || export PULSAR_OVERRIDE_FILE="$OVERRIDE_FILE"
  export PULSAR_SPEC_FILE="$SPEC_FILE"
  NAME=$(python3 - "$SPEC_FILE" <<'PY'
import sys
from release_spec.serving import load_spec
print(load_spec(sys.argv[1])['spec_id'])
PY
)
  load_conf "$NAME"
  require_spec_platform_admission "$NAME"
  load_cluster_topology || die 'confirmed topology required'
  if [ "$NODES" = 1 ]; then
    [ -z "$PLACEMENT_NODES" ] || usage_die "--placement-nodes requires a multi-node spec"
    NODE_SELECTOR=$(spec_overlay_node_selector "$NODE_SELECTOR")
    resolve_single_node_placement "$NODE_SELECTOR" || die 'confirmed placement required'
    indexes=("$SINGLE_NODE_INDEX")
  else
    resolve_serving_placement "$NODE_SELECTOR" "$PLACEMENT_NODES" || die 'confirmed placement required' 2
    require_profile_topology "$NODES" "$TOPOLOGY_CLASS" "$MIN_RAILS_PER_PAIR" || die 'confirmed recipe geometry unavailable'
    indexes=("${SERVING_NODE_INDEXES[@]}")
  fi
  node_ids=()
  for index in "${indexes[@]}"; do node_ids+=("${CLUSTER_NODE_IDS[$index]}"); done
  if [ -n "$SETTINGS_FILE" ]; then
    # Reuse Start's binding of the effective recipe, site and ordered nodes.
    _PULSAR_REVIEW_RESULT="$work/review.json" python3 -m scripts.launch_review bind \
      "$CONF_PATH" "$CLUSTER_TOPOLOGY_ID" "$PORT" "$SERVED_NAME" \
      "${FLARE_RENDEZVOUS_PORT:-${MASTER_PORT:-29500}}" "${node_ids[@]}" >/dev/null || die "launch settings review failed"
    unset _PULSAR_SETTINGS_JSON _PULSAR_SETTINGS_ID _PULSAR_SETTINGS_PROFILE
  fi
  python3 - "$work/context.json" "$NAME" "$PULSAR_EFFECTIVE_SPEC_ID" "$CLUSTER_TOPOLOGY_ID" "$(container_name_for "$NAME" "$NODES")" "${node_ids[@]}" <<'PY'
import json,sys
from pathlib import Path
from scripts.container_runtime import service_identifier
path,selected,effective,topology,name,*nodes=sys.argv[1:]
Path(path).write_text(json.dumps(dict(schema_version=1,kind='pulsar-resource-context',selected_spec_id=selected,
    spec_id=effective,topology_id=topology,container_name=name,service_id=service_identifier(selected,topology,nodes),
    ranks=[dict(rank=i,rank_label='single' if len(nodes)==1 else str(i),node_id=node) for i,node in enumerate(nodes)])))
PY
fi
python3 - "$work/context.json" "$INTERVAL" "$SETTINGS_ID" <<'PY'
import json,sys
value=json.load(open(sys.argv[1]))
header=dict(schema_version=1,kind='pulsar-resource-stream',service_id=value['service_id'],
    spec_id=value['spec_id'],ranks=[r['rank_label'] for r in value['ranks']],interval_seconds=sys.argv[2])
if sys.argv[3]:
    header.update(selected_spec_id=value['selected_spec_id'],settings_id=sys.argv[3])
print(json.dumps(header),flush=True)
PY
count=$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["ranks"]))' "$work/context.json")
# Defer interruptions until the new child's PID is recorded.
interrupted=0
trap 'interrupted=130' INT
trap 'interrupted=143' TERM
token=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
for ((rank=0;rank<count;rank++)); do
  setsid bash "$REPO_DIR/scripts/resource-rank.sh" "$work/context.json" "$rank" "$INTERVAL" "$token" "$work/relay.lock" &
  pids+=("$!")
  [ "$interrupted" = 0 ] || exit "$interrupted"
done
trap 'exit 130' INT
trap 'exit 143' TERM
[ "$interrupted" = 0 ] || exit "$interrupted"
# Samplers run until stopped, so one ending on its own fails the stream: name
# it. wait -n (bash 4.3) reaps the first to end; it is the one no longer alive.
wait -n "${pids[@]}" || true
ended_rank=""
for ((rank=0;rank<count;rank++)); do
  kill -0 "${pids[$rank]}" 2>/dev/null || { ended_rank=$rank; break; }
done
# The other samplers stop before the error record, so it is the stream's last row.
stop_samplers
if [ -z "$ended_rank" ]; then
  python3 "$REPO_DIR/scripts/resource_relay.py" --lock "$work/relay.lock" --error sampler_ended
  error_line "a resource sampler ended; the stream stopped"
  exit 1
fi
mapfile -t ended < <(python3 -c 'import json,sys; r=json.load(open(sys.argv[1]))["ranks"][int(sys.argv[2])]; print(r["rank_label"]); print(r["node_id"])' "$work/context.json" "$ended_rank")
python3 "$REPO_DIR/scripts/resource_relay.py" --lock "$work/relay.lock" --rank "${ended[0]}" --error sampler_ended
where="${ended[1]}"
if index=$(model_physical_rank "${ended[1]}" 2>/dev/null); then where=$(human_node_name "$index"); fi
what="rank ${ended[0]} on $where"; [ "${ended[0]}" != single ] || what="$where"
error_line "the resource sampler for $what ended; the stream stopped"
exit 1
