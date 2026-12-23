#!/usr/bin/env bash
# Internal operation helpers; sourced by model-library.sh only.

# shellcheck source=interrupt.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/interrupt.sh"

archive_record_failure() {
  local verified="$1"
  printf '%s' "$verified" | python3 -c '
import json, os, shlex, sys, tempfile
from pathlib import Path
from scripts.spec_selector import catalog_ids, displayed_command
from scripts.terminal_format import TerminalWriter, error_line

repo, manifest_id, spec_id, spec_file, manifest_file, snapshot, error_file = sys.argv[1:8]
try:
    verified = json.load(sys.stdin)
except ValueError:
    verified = None
if not isinstance(verified, dict) or verified.get("verified") is not True or verified.get("snapshot_manifest_id") != manifest_id:
    error_line("archive verification did not prove expected identity", tag="model-library")
    raise SystemExit(1)

argv = ["./pulsar", "model", "archive", "verify"]
if spec_id:
    argv.append(spec_id)
    if spec_file:
        argv += ["--spec-file", spec_file]
    if snapshot:
        argv += ["--snapshot", snapshot]
elif manifest_file:
    argv += ["--manifest", manifest_file]
else:
    argv.append(manifest_id)

verify_json = shlex.join(argv)
verify_plain = shlex.join(displayed_command(argv, catalog_ids(Path(repo))))
subject = f"snapshot {snapshot}" if snapshot else "the model files"
headline = (
    f"Archive verified for {subject} ({manifest_id[:12]}), "
    "but Pulsar could not confirm that it saved the archive record."
)
error_line(headline, tag="model-library")
writer = TerminalWriter(stream=sys.stderr)
writer.emit("Verify this file set (read-only)", initial_indent="  ", subsequent_indent="  ")
writer.emit_command(verify_plain, "    ", "      ")
writer.emit(
    "Keep the current archive location while checking it. Correct the recording error, "
    "then review archive creation again to save the record. An existing archive is verified and never replaced.",
    initial_indent="  ", subsequent_indent="  ",
)

if error_file:
    payload = {
        "code": "archive_record_failed",
        "message": headline,
        "details": [
            {
                "field": "archive_record",
                "snapshot_manifest_id": manifest_id,
                "snapshot": snapshot or None,
                "archive_verified": True,
                "record_state": "unconfirmed",
                "verify_command": verify_json,
                "message": "Archive verified, but Pulsar could not confirm that it saved the archive record.",
            }
        ],
    }
    target = Path(error_file)
    temp_path = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".error.", dir=target.parent)
        temp_path = Path(temp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
        os.replace(temp_path, target)
    except OSError:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
' "$REPO_DIR" "$MANIFEST_ID" "${SPEC_ID:-}" "${SPEC_FILE:-}" "${MANIFEST_FILE:-}" "${SNAPSHOT:-}" "${PULSAR_MODEL_ERROR_FILE:-}"
}

archive_create() {
  require_cluster_nodes 1 >/dev/null || die "archive creation requires confirmed topology"
  require_archive_root
  require_home
  local rank result verified recorded rc=0 stage exists
  ROUTE_PASSES='[]' ROUTE_REFUSAL=""
  # An existing archive is never replaced: the run verifies it and copies nothing.
  exists=$(python3 -c 'from pathlib import Path; import sys; from model_library.local import location; import json; p=location(sys.argv[1],json.loads(sys.argv[2]),archive=True); print(int(p.exists() or p.is_symlink()))' "$PULSAR_COLD_ROOT" "$MANIFEST_JSON")
  # A home on another node is copied to this machine, through the nodes
  # between when they share no cable; only that copy has a route. A home
  # outside the membership previews as before; the run below refuses it.
  if [ "$exists" -eq 0 ] && rank=$(model_physical_rank "$(json_fields "$HOME_JSON" node_id)" 2>/dev/null) \
      && [ "$rank" -ne 0 ]; then
    . "$REPO_DIR/scripts/model-transfer.sh"
    model_transfer_plan_route "$rank" 0 || true
  fi
  if [ "$PLAN" -eq 1 ] || [ -n "${_PULSAR_STORAGE_REVIEW:-}" ]; then
    # Only the Storage menu needs the distinction for its review. The
    # ordinary command's preview keeps its existing JSON shape.
    local -a detail=()
    if [ "${_PULSAR_MENU_ARCHIVE:-0}" = 1 ]; then
      if [ "$exists" = 1 ]; then detail=(archive_action verify); else detail=(archive_action copy); fi
    fi
    result=$(model_json kind pulsar-archive-plan snapshot_manifest_id "$MANIFEST_ID" home: "$HOME_JSON" \
      archive_root "$PULSAR_COLD_ROOT" "${detail[@]}")
    if [ "$ROUTE_PASSES" != '[]' ] || [ -n "$ROUTE_REFUSAL" ]; then
      result=$(model_transfer_route_plan "$result" "$(json_fields "$HOME_JSON" node_id)") || die "could not check the copy route"
    fi
    if [ "$PLAN" -eq 1 ]; then emit_result "$result"; return; fi
    check_storage_review "$result"
  fi
  [ "$YES" -eq 1 ] || die "archive creation requires --yes"
  phase 1 3 "verifying the home on $(human_node_name "$(model_physical_rank "$(json_fields "$HOME_JSON" node_id)")")"
  HOME_JSON=$(verify_record "$HOME_JSON") || die "home verification failed"
  rank=$(model_physical_rank "$(json_fields "$HOME_JSON" node_id)")
  # An existing archive is never replaced. Corruption requires explicit inspection.
  if [ "$exists" -eq 1 ]; then
    phase 2 3 "an archive already exists; verifying it instead of replacing it"
    result=$(archive_verify) || die "existing archive did not verify; it was not replaced"
  elif [ "$rank" -eq 0 ]; then
    phase 2 3 "copying the home into the archive"
    result=$(local_node "$(model_node_request archive path "$(json_fields "$HOME_JSON" path)" archive_root "$PULSAR_COLD_ROOT")") || die "archive copy failed"
  else
    # Only a copy needs its route; verifying an existing archive does not.
    [ -z "$ROUTE_REFUSAL" ] || die "$ROUTE_REFUSAL; nothing was archived"
    phase 2 3 "copying the home from $(human_node_name "$rank") into the archive"
    . "$REPO_DIR/scripts/model-transfer.sh"
    stage=$(local_node "$(model_node_request begin-archive archive_root "$PULSAR_COLD_ROOT")") || die "archive staging failed"
    # publish-archive hashes the received archive in full before accepting it.
    model_transfer "$rank" "$(json_fields "$HOME_JSON" path)" 0 "$(json_fields "$stage" path)" "$MANIFEST_JSON" inventory publication || die "archive transfer incomplete"
    result=$(local_node "$(model_node_request publish-archive archive_root "$PULSAR_COLD_ROOT" stage "$(json_fields "$stage" stage)")") || die "archive was not published"
  fi
  verified="$result"
  phase 3 3 "recording the verified archive"
  recorded=$(model_ctl "$(model_json operation archive-record snapshot_manifest_id "$MANIFEST_ID" root "$PULSAR_COLD_ROOT" result: "$verified")") || rc=$?
  if [ "$rc" -ne 0 ]; then
    # Preserve interruption status instead of masking signals as a recording failure.
    if [ "$rc" -gt 128 ] && [ "$rc" -le 160 ]; then return "$rc"; fi
    archive_record_failure "$verified" || true
    return 1
  fi
  emit_result "$recorded"
}

restore_model() {
  require_archive_root
  local rank existing stage result archive_path previous roots destination_root="" space=null rc
  require_cluster_nodes 1 >/dev/null || die "restoration requires confirmed topology"
  load_home || die "existing home registration cannot be inspected"
  previous="$HOME_JSON"
  resolve_node_selector
  rank=$(model_physical_rank "${NODE:-0}")
  if [ -n "$SPEC_JSON" ] && [ "$SPEC_JSON" != null ] && [ "${NODES:-1}" -gt 1 ] && [ "$rank" -ge "$NODES" ]; then die "selected home node is outside exact serving geometry"; fi
  existing=$(find_source_homes) || die "all-node home presence is unobservable"
  [ "$(printf '%s' "$existing" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" -eq 0 ] || die "a home exists; verify/reuse it instead of replacing it"
  ROUTE_PASSES='[]' ROUTE_REFUSAL=""
  if [ "$rank" -ne 0 ]; then
    # The archive on this machine is copied to the node, through the nodes between when they share no cable.
    . "$REPO_DIR/scripts/model-transfer.sh"
    model_transfer_plan_route 0 "$rank" || true
  fi
  if [ "$PLAN" -eq 1 ] || [ -n "${_PULSAR_STORAGE_REVIEW:-}" ]; then
    # Capacity is advisory: an unavailable observation stays unknown and does
    # not replace the restore operation's existing checks or stage any files.
    if roots=$(model_node "$rank" "$(model_node_request roots)"); then
      destination_root=$(json_fields "$roots" home_root)
      if [ -n "$destination_root" ]; then
        space=$(model_node "$rank" "$(model_node_request space path "$destination_root")") \
          || { rc=$?; keep_interrupt "$rc" || return 130; space=null; }
      fi
    else
      rc=$?; keep_interrupt "$rc" || return 130
    fi
    result=$(model_json kind pulsar-restore-plan snapshot_manifest_id "$MANIFEST_ID" \
      total_bytes: "$(json_fields "$MANIFEST_JSON" total_bytes)" file_count: "$(json_fields "$MANIFEST_JSON" file_count)" \
      selected_node "${CLUSTER_NODE_IDS[$rank]}" archive_root "$PULSAR_COLD_ROOT" \
      destination_root "$destination_root" destination_space: "$space")
    [ "$rank" -eq 0 ] || result=$(model_transfer_route_plan "$result" "${CLUSTER_NODE_IDS[$rank]}") || die "could not check the copy route"
    if [ "$PLAN" -eq 1 ]; then emit_result "$result"; return; fi
    check_storage_review "$result"
  fi
  [ "$YES" -eq 1 ] || die "restoration requires --yes"
  [ -z "$ROUTE_REFUSAL" ] || die "$ROUTE_REFUSAL; nothing was restored"
  archive_path=$(python3 -c 'from model_library.local import location,payload; import json,sys; m=json.loads(sys.argv[2]); print(payload(location(sys.argv[1],m,archive=True),m))' "$PULSAR_COLD_ROOT" "$MANIFEST_JSON")
  # Suggested commands select the same snapshot as this restore: a catalog spec by
  # its 12-character prefix, a candidate with its --spec-file, or the --manifest.
  local spec_ref what="${SNAPSHOT:+snapshot $SNAPSHOT}"
  local -a selector=()
  if [ -n "$SPEC_ID" ]; then
    if [ -z "$SPEC_FILE" ] && [ -f "$REPO_DIR/releases/$SPEC_ID.json" ]; then selector+=("${SPEC_ID:0:12}"); else selector+=("$SPEC_ID"); fi
  fi
  [ -z "$SPEC_FILE" ] || selector+=(--spec-file "$SPEC_FILE")
  [ -n "$SPEC_ID$SPEC_FILE" ] || [ -z "$MANIFEST_FILE" ] || selector+=(--manifest "$MANIFEST_FILE")
  spec_ref=$(printf '%q ' "${selector[@]}"); spec_ref="${spec_ref% }"
  # A missing archive is not a mismatch: point to Download instead of to corruption.
  [ -d "$archive_path" ] || die "no archive of ${what:-the model files} in $PULSAR_COLD_ROOT; nothing was restored. Next: ./pulsar model acquire $spec_ref${SNAPSHOT:+ --snapshot $SNAPSHOT} --node $(human_node_name "$rank") --yes"
  # File set and sizes only: the copy compares every byte with the manifest, and
  # the staged home is hashed in full before publication.
  phase 1 4 "checking the archive's files and sizes"
  local_node "$(model_node_request archive-inspect archive_root "$PULSAR_COLD_ROOT")" >/dev/null || die "the archive of ${what:-the model files} in $PULSAR_COLD_ROOT does not match the spec's manifest; nothing was restored. Next: ./pulsar model archive verify $spec_ref shows the failing files"
  local damaged="if the archive's contents differ, ./pulsar model archive verify $spec_ref shows the failing files"
  phase 2 4 "staging on $(human_node_name "$rank")"
  stage=$(model_node "$rank" "$(model_node_request begin-home)") || die "restore staging failed"
  phase 3 4 "copying from the archive to $(human_node_name "$rank")"
  if [ "$rank" -eq 0 ]; then
    python3 -c 'from model_library.local import copy_files; from pathlib import Path; import json,sys; copy_files(Path(sys.argv[1]),Path(sys.argv[2]),json.loads(sys.argv[3]))' "$archive_path" "$(json_fields "$stage" path)" "$MANIFEST_JSON" || die "restore copy failed; nothing was restored; $damaged"
  else
    . "$REPO_DIR/scripts/model-transfer.sh"
    # publish-home hashes the received home in full before accepting it.
    model_transfer 0 "$archive_path" "$rank" "$(json_fields "$stage" path)" "$MANIFEST_JSON" inventory publication || die "restore transfer failed; nothing was restored; $damaged"
  fi
  existing=$(find_source_homes) || die "cannot recheck all-node home absence"
  [ "$(printf '%s' "$existing" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')" -eq 0 ] || die "another home appeared; restore remains staged"
  phase 4 4 "publishing the home on $(human_node_name "$rank")"
  result=$(model_node "$rank" "$(model_node_request publish-home stage "$(json_fields "$stage" stage)" node_id "${CLUSTER_NODE_IDS[$rank]}")") || die "restore publication failed; $damaged"
  result=$(save_home_result "$result" "$previous") || die "verified files were published but home registration failed; inspect before retrying"
  emit_result "$result"
}
