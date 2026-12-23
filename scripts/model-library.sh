#!/usr/bin/env bash
# Manifest-based storage boundary. Python owns data; shared Bash owns topology/SSH.
set -euo pipefail
SCRIPT_NAME=model-library
ORIGINAL_ARGS=("$@")
_MODEL_ARCHIVE_PROCESS_DEFINED=0
_MODEL_ARCHIVE_PROCESS_VALUE=""
if [ -n "${PULSAR_COLD_ROOT+x}" ]; then
  _MODEL_ARCHIVE_PROCESS_DEFINED=1
  _MODEL_ARCHIVE_PROCESS_VALUE="$PULSAR_COLD_ROOT"
fi
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
. "$REPO_DIR/scripts/model-library-common.sh"
. "$REPO_DIR/scripts/acquire-source.sh"

# Retain the original command identity across the archive-lock exec wrapper.
# Node transports also track their immediate caller; neither identity is a PID
# alone, so a reused PID cannot keep an abandoned verification alive.
if [ -z "${PULSAR_VERIFICATION_OWNER:-}" ]; then
  PULSAR_VERIFICATION_OWNER=$(python3 -c 'import json,sys; from model_library.verification_process import process_identity; print(json.dumps(process_identity(int(sys.argv[1]))))' "$$")
  export PULSAR_VERIFICATION_OWNER
fi

usage() {
  cat <<'HELP' | python3 -c 'import sys; from scripts.terminal_format import emit_laid_out_help; emit_laid_out_help(sys.stdin.read())'
Usage: pulsar model OPERATION [SPEC_ID] [options]

  acquire       Download an exact snapshot or reuse verified files
  prepare       Prepare verified files on the exact serving nodes
  info          Inspect the selected prepared set
  check         Check known locations and save a catalog observation
  move          Move a home to an explicitly selected node
  restore       Restore the selected snapshot from its verified archive
  archive create|verify   Save or verify an archive
  pin|unpin     Protect or release prepared copies
  purge         Remove unpinned, unused prepared copies
  remove        Remove an unused home; no archive required
  budget        Inspect prepared-copy usage and headroom on all confirmed nodes
  files         List managed model files and placement across all confirmed nodes

Options:
  --spec-file FILE       Explicit lab candidate spec
  --snapshot NAME       Select target (the serving model) or a required snapshot's declared name
  --node NODE            Home node or one-node placement: hostname or node ID
  --placement-nodes LIST  Ordered confirmed nodes for prepare/info/check
  --manifest FILE       Retained source manifest for lab storage
  --model-id ORG/NAME --model-commit COMMIT   Acquire only, before any spec: download, verify and record the home
  --recover ID          Resume a recorded download on --node after checking retained files
  --discard-acquisition ID   Discard the unfinished download or finish its cleanup on --node
  --review-token TOKEN  Match the reviewed grant or recovery plan with --yes
  --manifest-out FILE   Save the resulting verified source manifest
  --plan                Preview; do not change model files or records
  --yes                 Confirm a model-byte or retention mutation
  --discard-unpromoted   Compatibility flag; --yes is still required
  --json                Machine-readable output
  --full                Force full SHA-256 verification instead of reuse
  --verification-jobs N  Prepared-copy workers (default 3; one per node)
  --adopt-unrecorded    Prepare: take over an unrecorded copy if every file hashes
  --grant-flare-access  Prepare only. Let the Flare user read snapshots, including the serving home.

Archive location is explicit PULSAR_COLD_ROOT. Configure an existing
location with ./pulsar configure archive-root. No archive deletion exists.
HELP
}

OP="${1:-help}"; [ $# -eq 0 ] || shift
ARCHIVE_ACTION=""
if [ "$OP" = archive ]; then ARCHIVE_ACTION="${1:-}"; [ $# -eq 0 ] || shift; fi
SPEC_ID="" SPEC_FILE="${PULSAR_SPEC_FILE:-}" MANIFEST_FILE="" MODEL_ID="" REVISION=""
SNAPSHOT="" SNAPSHOTS_JSON="" VIEW_SCHEMA=1
NODE="" PLACEMENT_NODES="" YES=0 PLAN=0 JSON=0 FULL=0 MANIFEST_OUT="" ADOPT_UNRECORDED=0
VERIFICATION_JOBS=3
GRANT_FLARE_ACCESS=0
PREPARE_VERIFICATION_DIR=""
RECOVERY_ACTION="" ACQUISITION_ID="" REVIEW_TOKEN="" RECOVERY_OPTIONS=" " RECOVERY_CONFLICT=0
while [ $# -gt 0 ]; do
  case "$1" in
    --recover|--discard-acquisition|--review-token|--node|--manifest-out|--plan|--yes|--json)
      if [[ "$RECOVERY_OPTIONS" == *" $1 "* ]]; then RECOVERY_CONFLICT=1; fi
      RECOVERY_OPTIONS+="$1 " ;;
    *) RECOVERY_CONFLICT=1 ;;
  esac
  case "$1" in
    --recover|--discard-acquisition)
      [ -z "$RECOVERY_ACTION" ] && [[ "${2:-}" =~ ^[0-9a-f]{32}$ ]] || usage_die "select one valid acquisition ID"
      if [ "$1" = --recover ]; then RECOVERY_ACTION=recover; else RECOVERY_ACTION=discard; fi
      ACQUISITION_ID="$2"; shift ;;
    --review-token)
      [ -z "$REVIEW_TOKEN" ] || usage_die "supply --review-token only once"
      [[ "${2:-}" =~ ^[0-9a-f]{64}$ ]] || usage_die "supply the exact review token from --plan"
      REVIEW_TOKEN="$2"; shift ;;
    --snapshot|--spec-file|--manifest|--model-id|--model-commit|--revision|--node|--placement-nodes|--manifest-out|--verification-jobs)
      [ $# -ge 2 ] || usage_die "$1 needs a value"
      case "$1" in
        --spec-file) SPEC_FILE="$2" ;;
        --snapshot) SNAPSHOT="$2" ;;
        --manifest) MANIFEST_FILE="$2" ;;
        --model-id) MODEL_ID="$2" ;;
        --model-commit|--revision) REVISION="$2" ;;
        --node) NODE="$2" ;;
        --placement-nodes) PLACEMENT_NODES="$2" ;;
        --manifest-out) MANIFEST_OUT="$2" ;;
        --verification-jobs) VERIFICATION_JOBS="$2" ;;
      esac; shift ;;
    --yes) YES=1 ;;
    --plan) PLAN=1 ;;
    --json) JSON=1 ;;
    --full) FULL=1 ;;
    --adopt-unrecorded) ADOPT_UNRECORDED=1 ;;
    --grant-flare-access) GRANT_FLARE_ACCESS=1 ;;
    --for-launch) ;;
    --discard-unpromoted) : ;; # Compatibility: --yes confirms every home removal.
    --backend) [ "${2:-}" = copy ] || usage_die "--backend accepts only copy (local-file preparation)"; shift ;;
    --transport) [ "${2:-}" = ssh-roce ] || usage_die "--transport accepts only ssh-roce: bulk copies require confirmed ssh-roce"; shift ;;
    --copy-streams) [ "${2:-}" = 8 ] || usage_die "--copy-streams accepts only 8: bulk copies use eight streams"; shift ;;
    -h|--help) usage; exit 0 ;;
    --*) usage_die "unknown option: $1" ;;
    *) [ -z "$SPEC_ID" ] || usage_die "unexpected argument: $1"; SPEC_ID="$1" ;;
  esac
  shift
done
if [ "$OP" = prepare ] && [ -n "$REVIEW_TOKEN" ]; then
  [[ -z $RECOVERY_ACTION && $GRANT_FLARE_ACCESS = 1 && $PLAN = 0 && $YES = 1 && -z ${_PULSAR_STORAGE_REVIEW:-} ]] \
    || usage_die "a Flare grant review requires --grant-flare-access --yes and one --review-token"
  _PULSAR_STORAGE_REVIEW="$REVIEW_TOKEN"
elif [ -n "$RECOVERY_ACTION$REVIEW_TOKEN" ]; then
  [ "$OP" = acquire ] && [ -n "$ACQUISITION_ID" ] && [ -n "$NODE" ] && [ -z "$SPEC_FILE" ] &&
    [ "$RECOVERY_CONFLICT" = 0 ] || usage_die "acquisition recovery requires one action, --node and no other source options"
  if [ "$PLAN" = 1 ]; then
    [ -z "$REVIEW_TOKEN$MANIFEST_OUT" ] || usage_die "preview without a review token or manifest output"
  else
    [ "$YES" = 1 ] && [ -n "$REVIEW_TOKEN" ] || usage_die "first use --plan, then confirm with --review-token TOKEN --yes"
    [ "$RECOVERY_ACTION" = recover ] || [ -z "$MANIFEST_OUT" ] || usage_die "discard cannot export a manifest"
  fi
fi
case "$OP" in help|-h|--help) usage; exit 0 ;; esac
[ -z "$PLACEMENT_NODES" ] || case "$OP" in prepare|info|check) : ;; *) usage_die "--placement-nodes applies only to prepare, info and check" ;; esac
[ "$ADOPT_UNRECORDED" = 0 ] || [ "$OP" = prepare ] || usage_die "--adopt-unrecorded applies only to prepare"
[ "$GRANT_FLARE_ACCESS" = 0 ] || [ "$OP" = prepare ] || usage_die "--grant-flare-access applies only to prepare"
[[ "$VERIFICATION_JOBS" =~ ^[1-9][0-9]*$ ]] || usage_die "--verification-jobs requires a positive integer"
[ "$YES" -eq 0 ] || [ "$PLAN" -eq 0 ] || usage_die "--plan and --yes are separate operations"
case "$OP" in acquire|prepare|info|check|move|restore|archive|pin|unpin|purge|remove|budget|files) ;; *) usage_die "unknown operation: $OP" ;; esac
if [ "$OP" = archive ]; then case "$ARCHIVE_ACTION" in create|verify) ;; *) usage_die "archive requires create or verify" ;; esac; fi
# Before anything is resolved or locked: a spec file also selects the spec.
case "$OP" in
  prepare|info|check|pin|unpin|purge) [ -n "$SPEC_ID$SPEC_FILE" ] || usage_die "$OP requires a spec id" ;;
esac
MANIFEST_JSON="" SPEC_JSON="" MANIFEST_ID="" HOME_JSON="null"

. "$REPO_DIR/scripts/model-library-context.sh"
. "$REPO_DIR/scripts/model-library-inspection.sh"
. "$REPO_DIR/scripts/model-library-acquisition.sh"
. "$REPO_DIR/scripts/model-library-recovery.sh"
. "$REPO_DIR/scripts/model-library-preparation.sh"
. "$REPO_DIR/scripts/model-library-retention.sh"
. "$REPO_DIR/scripts/model-library-observations.sh"
. "$REPO_DIR/scripts/model-library-inventory.sh"
if [ "$OP" = files ]; then
  for argument in "${ORIGINAL_ARGS[@]:1}"; do
    [ "$argument" = --json ] || usage_die "files accepts only --json; it observes every confirmed node"
  done
fi

# Hold the chosen archive root fixed for the entire operation. On re-entry
# lib.sh preserves the frozen process value even if .env contains another value.
case "$OP" in archive|restore|check)
  if [ "${PULSAR_ARCHIVE_CONFIG_LOCKED:-0}" != 1 ]; then
    archive_lock_options=()
    case "$OP" in check) archive_lock_options+=(--allow-unconfigured --error-exit 3) ;; esac
    if [ "$_MODEL_ARCHIVE_PROCESS_DEFINED" = 1 ]; then
      exec env PULSAR_COLD_ROOT="$_MODEL_ARCHIVE_PROCESS_VALUE" python3 -m model_library.configuration --repo-root "$REPO_DIR" run "${archive_lock_options[@]}" -- "$REPO_DIR/scripts/model-library.sh" "${ORIGINAL_ARGS[@]}"
    else
      exec env -u PULSAR_COLD_ROOT python3 -m model_library.configuration --repo-root "$REPO_DIR" run "${archive_lock_options[@]}" -- "$REPO_DIR/scripts/model-library.sh" "${ORIGINAL_ARGS[@]}"
    fi
  fi
  ;;
esac

# model check follows the check scripts' exit convention: 0 ready, 1 missing or
# changed files, 3 the check could not run or observe them.
[ "$OP" != check ] || check_exit_convention keep-usage
if [ "$OP" != budget ] && [ "$OP" != files ]; then
  if [ "$OP" != acquire ] || [ -n "$SPEC_ID$SPEC_FILE$MANIFEST_FILE" ]; then
    resolve_selected || die "selected spec or manifest is invalid"
  fi
fi
if [ "$GRANT_FLARE_ACCESS" = 1 ] && [ "${SERVING_ENGINE:-}" != flare ]; then
  usage_die "--grant-flare-access requires a Flare recipe"
fi
if [ -n "$SNAPSHOT" ]; then
  case "$OP:$ARCHIVE_ACTION" in acquire:|restore:|move:|remove:|archive:*) ;; *) usage_die "$OP always covers the complete recipe; omit --snapshot" ;; esac
elif [ "$VIEW_SCHEMA" = 2 ]; then
  case "$OP:$ARCHIVE_ACTION" in acquire:|restore:|move:|remove:|archive:create) usage_die "$OP requires --snapshot NAME for a schema-3 recipe" ;; esac
fi
case "$OP" in
  prepare|info|check|pin|unpin|purge) [ -n "$SPEC_ID" ] || usage_die "$OP requires a spec id" ;;
esac
# A reviewed menu operation must acquire its own lock. An inherited variable
# alone does not show that this process holds the exclusive lock.
if [ -n "${_PULSAR_STORAGE_REVIEW:-}" ]; then
  [ -z "${PULSAR_MODEL_LIBRARY_LOCK_FD:-}" ] || die "A reviewed storage step must acquire its own lock."
fi
# Preview commands and archive verification never write model-library records.
if [ "$PLAN" -eq 0 ] && [ "$OP" != files ]; then
  case "$OP:$ARCHIVE_ACTION" in
    info:|budget:|archive:verify) acquire_model_library_lifecycle_lock shared ;;
    *) acquire_model_library_lifecycle_lock exclusive
       storage_overview_changed storage
       trap 'storage_overview_changed storage' EXIT ;;
  esac
fi
case "$OP" in
  acquire) if [ -n "$RECOVERY_ACTION" ]; then recover_acquisition; else acquire_model; fi ;;
  prepare) prepare_model ;;
  info) result=$(prepared_info) || exit $?; emit_result "$result" ;;
  check) check_rc=0; check_model || check_rc=$?; check_result "$check_rc" ;;
  archive)
    if [ "$ARCHIVE_ACTION" = verify ]; then
      phase 1 1 "verifying archive contents against the expected file hashes"
      result=$(archive_verify) || die "archive verification failed"
      emit_result "$result"
    else archive_create; fi ;;

  restore) restore_model ;;
  pin|unpin|purge) retention_model ;;
  move) move_home ;;
  remove) remove_home ;;
  budget) show_budget ;;
  files) show_files ;;
esac
