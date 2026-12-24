#!/usr/bin/env bash
# Internal TUI stop. Preview has no lock. Apply receives a fingerprint, never
# a list to sweep. Only a fresh match under the lifecycle lock emits steps.
set -euo pipefail
# An executed menu action enters the request store before taking its lock.
# A sourced call shares its caller's lifecycle context and functions.
if [[ ${1:-} = apply && ${BASH_SOURCE[0]} = "$0" ]]; then
  shift
  exec python3 "$(dirname "${BASH_SOURCE[0]}")/controller_jobs.py" _menu reviewed-stop "$@"
fi
[ "$#" -gt 0 ] || exit 2
# shellcheck source=lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

# This process owns the lock. Never trust a caller's descriptor number or
# try to reacquire a lock a parent menu claims it holds.
[ -z "${PULSAR_MODEL_LIBRARY_LOCK_FD:-}" ] || die "Stop refused. The caller already holds the lifecycle lock." 75
lock_path="${PULSAR_MODEL_LIBRARY_LOCK_FILE:-$PULSAR_MODEL_LIBRARY_DIR/lifecycle.lock}"
if [ -e "$lock_path" ] && guarded_controller_holds_lock "$lock_path"; then
  die "Stop refused. A guarded trial is active. Check its output directory and run ID before using ./pulsar guarded stop --output-dir DIR --run-id ID." 75
fi

mode=$1
shift
approved=()
case "$mode" in
  preview) ;;
  apply|reviewed-apply)
    if [[ $mode = reviewed-apply && ${1:-} = --targets-fd ]]; then
      [[ ${2:-} =~ ^[0-9]+$ ]] || exit 2
      approved+=(--targets-fd "$2")
      shift 2
    fi
    [[ ${1:-} =~ ^[a-f0-9]{64}$ ]] || die "Stop requires a reviewed service selection."
    approved+=(--approved "$1")
    shift
    # A timeout here precedes every removal. Distinguish it from a
    # failure after a container command has started.
    PULSAR_LOCK_BUSY_EXIT=75 acquire_model_library_lifecycle_lock exclusive ;;
  *) exit 2 ;;
esac
load_cluster_topology || die "Stop requires a saved cluster."
topology=$CLUSTER_TOPOLOGY_ID
members=("${CLUSTER_NODE_IDS[@]}")
args=(--state-root "$PULSAR_MODEL_LIBRARY_DIR" --topology "$topology")
if [[ ${1:-} = --reference || ${1:-} = --blocked-plan ]]; then
  [ -s "${2:-}" ] || die "The original selection is unavailable. Review the plan again." 3
  args+=("$1" "$2")
  shift 2
fi
if [ "${1:-}" = --discovery ]; then
  [ -n "${2:-}" ] || exit 2
  args+=("$1" "$2")
  shift 2
fi
[ "$#" -gt 0 ] || exit 2
for node in "${members[@]}"; do args+=(--node "$node"); done

# No saved menu inventory here. A failed command with some output must
# still prevent any use of that output.
rc=0 result=""
inventory=$("$REPO_DIR/pulsar" inventory --json) || {
  [ "$?" != 130 ] || exit 130
  die "Nothing was stopped. Check cluster health and refresh the service list." 3
}
result=$(python3 -m scripts.stop_review "${args[@]}" "${approved[@]}" -- "$@" <<<"$inventory") || rc=$?
[ "$rc" -ne 130 ] || exit 130
if [[ $rc != 0 || -z $result ]]; then
  # The review already identified the reason and any specific recovery.
  die "Nothing was stopped." 3
fi
if [ "$mode" = preview ]; then
  printf '%s\n' "$result"
  exit 0
fi

# Check every target with the same ownership test as a direct stop before
# the first removal. A replacement must never inherit a previous approval.
while IFS=$'\t' read -r step index id spec; do
  [[ $step = remove || $step = check ]] || continue
  recorded_node_still "$index" "${members[$index]}" "$topology" \
    && node_role=$(single_node_key_for_index "$index") \
    && meta=$(container_ownership_inspect_on_node "$index" "$id" </dev/null) \
    && container_all_candidate_is_safe "$meta" "$node_role" \
    && fields=$(container_ownership_fields "$meta") || {
      [ "$?" != 130 ] || exit 130
      die "Ownership changed for service [${spec:0:12}]. Nothing was stopped. Review again." 3
    }
  IFS=$'\t' read -r actual _ _ selected _ <<<"$fields"
  [[ $actual = "$id" && $selected = "$spec" ]] \
    || die "The service changed. Nothing was stopped. Review again." 3
done <<<"$result"

storage_overview_changed service
trap 'storage_overview_changed service' EXIT
removed=0
while IFS=$'\t' read -r step index id spec reviewed_ids; do
  case "$step" in
    check) continue ;;
    stop-flare)
      stop_recorded_service "$spec" "$id" "" "$reviewed_ids" </dev/null || exit $?
      removed=$((removed + index)) ;;
    remove)
      rc=0
      if recorded_node_still "$index" "${members[$index]}" "$topology"; then
        remove_safe_managed_id_on_node "$index" "$id" required </dev/null || rc=$?
      else
        rc=1
      fi
      if [ "$rc" != 0 ]; then
        error_line "Removed $removed container(s). The result for [${spec:0:12}] on $(human_node_name "$index") is uncertain. Inspect the services before retrying."
        [ "$rc" -ne 130 ] || exit 130
        exit 1
      fi
      removed=$((removed + 1))
      log "Removed container ${id:0:12} of service [${spec:0:12}] on $(human_node_name "$index")." ;;
    retire)
      retired=$(retire_recorded_plan "$id") && [ "$retired" != other ] || {
        [ "$?" != 130 ] || exit 130
        die "Removed $removed container(s). Check the launch record of service [${spec:0:12}] before retrying."
      } ;;
    *) die "Unexpected stop step. Inspect the services before retrying." ;;
  esac
done <<<"$result"
log "Stopped the reviewed services. Model files, pins, archives and evidence are kept."
