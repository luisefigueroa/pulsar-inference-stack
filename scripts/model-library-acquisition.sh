#!/usr/bin/env bash
# Internal operation helpers; sourced by model-library.sh only.

find_source_homes() {
  local rank result tmp known_homes
  known_homes=$(model_ctl "$(model_json operation homes model_id "$MODEL_ID" snapshot_revision "$REVISION")") || return 2
  tmp=$(mktemp)
  for ((rank=0; rank<CLUSTER_TOPOLOGY_COUNT; rank++)); do
    result=$(model_node "$rank" "$(model_node_request find-source model_id "$MODEL_ID" snapshot_revision "$REVISION" node_id "${CLUSTER_NODE_IDS[$rank]}" known_homes: "$known_homes" full: "$([ "$FULL" = 1 ] && echo true || echo false)")") \
      || { local rc=$?; rm -f "$tmp"; return "$rc"; }
    printf '%s\n' "$result" >>"$tmp"
  done
  local found known state record known_rank
  found=$(python3 -c 'import json,sys; print(json.dumps([h for line in open(sys.argv[1]) for h in json.loads(line)["homes"]]))' "$tmp")
  rm -f "$tmp"
  if [ -n "$MANIFEST_ID" ]; then
    known=$(model_ctl "$(model_json operation home snapshot_manifest_id "$MANIFEST_ID")") || return 2
    record=$(json_fields "$known" home)
    if [ -n "$record" ] && [ "$record" != null ]; then
      known_rank=$(model_physical_rank "$(json_fields "$record" node_id)") || return 255
      state=$(model_node "$known_rank" "$(model_node_request path-state path "$(json_fields "$record" path)")") || return $?
      if [ "$(json_fields "$state" state)" = present ]; then
        # Discovery already verified copies under the configured home root.
        # Only verify the registered path separately when it lies elsewhere.
        if ! printf '%s' "$found" | python3 -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if any((v["home"]["node_id"],v["home"]["path"])==(r["node_id"],r["path"]) for v in json.load(sys.stdin)) else 1)' "$record"; then
          record=$(verify_record "$record") || return $?
          found=$(printf '%s' "$found" | python3 -c 'import json,sys; a=json.load(sys.stdin); a.append({"home":json.loads(sys.argv[1]),"manifest":json.loads(sys.argv[2])}); print(json.dumps(a))' "$record" "$MANIFEST_JSON")
        fi
      fi
    fi
  fi
  printf '%s\n' "$found"
}

# search_archives: the archives of MODEL_ID at REVISION in the effective archive
# location, read under the shared configuration lock. Manifests only.
search_archives() {
  local -a location=(env -u PULSAR_COLD_ROOT)
  [ "${_MODEL_ARCHIVE_PROCESS_DEFINED:-0}" != 1 ] || location=(env PULSAR_COLD_ROOT="$_MODEL_ARCHIVE_PROCESS_VALUE")
  "${location[@]}" python3 -m model_library.configuration --repo-root "$REPO_DIR" run --allow-unconfigured -- \
    python3 -m model_library.archive_search "$MODEL_ID" "$REVISION"
}

# refuse_second_copy EXISTING RANK: a download with no spec stops here, before
# any model file is fetched, when the cluster or the archive already holds the
# files somewhere the download would not reuse. A home the command reuses, on
# the selected node or with no --node, is not refused. Sets ARCHIVE_SEARCH.
refuse_second_copy() {
  local existing="$1" rank="$2" count home_rank found
  count=$(printf '%s' "$existing" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
  [ "$count" -le 1 ] || die "multiple managed homes match; resolve the duplicate before acquisition"
  if [ "$count" -eq 1 ]; then
    home_rank=$(model_physical_rank "$(printf '%s' "$existing" | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["home"]["node_id"])')") \
      || die "the home found is on a node outside the saved cluster"
    if [ -n "$NODE" ] && [ "$home_rank" != "$rank" ]; then
      die "$MODEL_ID at $REVISION already has a home on $(human_node_name "$home_rank"); nothing was downloaded. Next: run this command with --node $(human_node_name "$home_rank") to record that home and save its manifest"
    fi
    return 0
  fi
  ARCHIVE_SEARCH=$(search_archives) || die "the archive location could not be searched; nothing was downloaded"
  found=$(printf '%s' "$ARCHIVE_SEARCH" | python3 -c 'import json,sys; a=json.load(sys.stdin)["archives"]; print(a[0]["manifest_path"] if a else "")')
  [ -z "$found" ] || die "an archive already holds $MODEL_ID at $REVISION ($(dirname "$found")); nothing was downloaded. Next: ./pulsar model restore --manifest $(printf '%q' "$found") --node $(human_node_name "$rank") --plan"
  if [ "$PLAN" -eq 0 ] && [ "$(json_fields "$ARCHIVE_SEARCH" state)" = unreadable ]; then
    warn "the archive location could not be read in full, so whether it holds these files is unknown; the download continues"
  fi
}

acquire_model() {
  local rank source existing="" count candidate result stage checked registered original_manifest="$MANIFEST_JSON"
  local action=download
  ARCHIVE_SEARCH=null
  # A manifest file that exists is never replaced: say so before anything is fetched.
  if [ "$PLAN" -eq 0 ] && [ -n "$MANIFEST_OUT" ] && { [ -e "$MANIFEST_OUT" ] || [ -L "$MANIFEST_OUT" ]; }; then
    die "manifest output $MANIFEST_OUT exists and is never replaced; nothing was changed. Name a new file"
  fi
  require_cluster_nodes 1 >/dev/null || die "acquisition requires confirmed topology"
  resolve_node_selector
  rank=$(model_physical_rank "${NODE:-0}")
  if [ -n "$SPEC_JSON" ] && [ "$SPEC_JSON" != null ] && [ "${NODES:-1}" -gt 1 ] && [ "$rank" -ge "$NODES" ]; then die "selected home node is outside exact serving geometry"; fi
  [ -n "$MODEL_ID" ] && [ -n "$REVISION" ] || die "acquire needs a spec or --model-id and --revision"
  if [ "$PLAN" -eq 0 ]; then
    [[ "$REVISION" =~ ^[0-9a-f]{40}$ ]] || die "download requires the exact commit printed by --plan"
  fi
  # A supplied spec/retained manifest already supplies expected identity.
  # Reuse matching bytes offline, without consulting Hugging Face again.
  if [ -n "$MANIFEST_JSON" ]; then
    existing=$(find_source_homes) || die "known model locations are unobservable"
    count=$(printf '%s' "$existing" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
    [ "$count" -le 1 ] || die "multiple managed homes match; use explicit movement or cleanup"
    if [ "$count" -eq 1 ]; then
      candidate=$(printf '%s' "$existing" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)[0]))')
      HOME_JSON=$(json_fields "$candidate" home)
      printf '%s' "$candidate" | python3 -c 'import json,sys; assert json.load(sys.stdin)["manifest"]==json.loads(sys.argv[1]), "home differs from selected manifest"' "$MANIFEST_JSON" || die "existing home has different bytes"
      if [ -n "$NODE" ] && [ "$(json_fields "$HOME_JSON" node_id)" != "${CLUSTER_NODE_IDS[$rank]}" ]; then die "home is on another node; use explicit move"; fi
      if [ "$PLAN" -eq 1 ] || [ -n "${_PULSAR_STORAGE_REVIEW:-}" ]; then
        result=$(model_json kind pulsar-acquisition-plan action reuse manifest: "$MANIFEST_JSON" home: "$HOME_JSON")
        if [ "$PLAN" -eq 1 ]; then emit_result "$result"; return; fi
        check_storage_review "$result"
      fi
      [ "$YES" -eq 1 ] || die "registering verified reuse requires --yes"
      result=$(save_home_result "$(model_json home: "$HOME_JSON")") || die "verified home registration failed"
      if [ -n "$MANIFEST_OUT" ]; then
        printf '%s' "$MANIFEST_JSON" | python3 -c 'import json,sys; from pathlib import Path; from model_library.integrity import atomic_json; atomic_json(Path(sys.argv[1]).absolute(),json.load(sys.stdin),replace=False)' "$MANIFEST_OUT" || die "manifest output cannot be written"
      fi
      emit_result "$(model_json kind pulsar-acquisition-result reused: true manifest: "$MANIFEST_JSON" home: "$(json_fields "$result" home)")"
      return
    fi
  fi
  if [[ ${_PULSAR_STORAGE_REVIEW:-} = reuse:* ]]; then
    die "the reviewed files are no longer present. Nothing was downloaded. Check the files again."
  fi
  # With no spec and an exact commit, look for the files before the Hub is asked.
  if [ -z "$original_manifest" ] && [[ "$REVISION" =~ ^[0-9a-f]{40}$ ]]; then
    existing=$(find_source_homes) || die "home presence could not be checked on every confirmed node"
    refuse_second_copy "$existing" "$rank"
  fi
  source=$(source_inventory_on_rank "$rank" "$MODEL_ID" "$REVISION") || die "cannot resolve selected source on selected node"
  REVISION=$(json_fields "$source" snapshot_revision)
  if [ -n "$MANIFEST_JSON" ]; then
    printf '%s' "$source" | python3 -c 'import json,sys; from model_library.source import compare_inventory_to_manifest; compare_inventory_to_manifest(json.load(sys.stdin),json.loads(sys.argv[1]))' "$MANIFEST_JSON" || die "source does not match selected spec"
  fi
  if [ -z "$existing" ]; then
    existing=$(find_source_homes) || die "home presence could not be checked on every confirmed node"
    # A branch or tag is resolved now: the same check, still before any download.
    [ -n "$original_manifest" ] || refuse_second_copy "$existing" "$rank"
  fi
  count=$(printf '%s' "$existing" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
  [ "$count" -le 1 ] || die "multiple managed homes match; resolve the duplicate before acquisition"
  [ "$count" -eq 0 ] || action=reuse
  if [ "$PLAN" -eq 1 ] || [ -n "${_PULSAR_STORAGE_REVIEW:-}" ]; then
    result=$(model_json kind pulsar-acquisition-plan action "$action" model_id "$MODEL_ID" snapshot_revision "$REVISION" selected_node "${CLUSTER_NODE_IDS[$rank]}" source: "$source" existing_homes: "$existing" archive_search: "$ARCHIVE_SEARCH")
    if [ "$action" = reuse ]; then
      result=$(printf '%s' "$result" | python3 -c 'import json,sys; d=json.load(sys.stdin); d["home"]=d["existing_homes"][0]["home"]; print(json.dumps(d))')
    fi
    if [ "$PLAN" -eq 1 ]; then emit_result "$result"; return; fi
    check_storage_review "$result"
  fi
  [ "$YES" -eq 1 ] || die "acquisition requires --yes after reviewing the exact commit and selected node"
  if [ "$count" -eq 1 ]; then
    phase 1 1 "reusing the recorded home; checking it against the upstream file list"
    candidate=$(printf '%s' "$existing" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)[0]))')
    HOME_JSON=$(json_fields "$candidate" home)
    if [ -n "$NODE" ] && [ "$(json_fields "$HOME_JSON" node_id)" != "${CLUSTER_NODE_IDS[$rank]}" ]; then
      die "home is on another node; use an explicit move instead of downloading again"
    fi
    rank=$(model_physical_rank "$(json_fields "$HOME_JSON" node_id)")
    registered=$(model_ctl "$(model_json operation home snapshot_manifest_id "$(json_fields "$HOME_JSON" snapshot_manifest_id)")") || die "registered home is unavailable"
    if printf '%s' "$registered" | python3 -c 'import json,sys; old=json.load(sys.stdin)["home"]; new=json.loads(sys.argv[1]); fields=("snapshot_manifest_id","node_id","hub_path","path"); sys.exit(0 if isinstance(old,dict) and all(old[k]==new[k] for k in fields) else 1)' "$HOME_JSON"; then
      MANIFEST_JSON=$(json_fields "$candidate" manifest)
      printf '%s' "$source" | python3 -c 'import json,sys; from model_library.source import compare_inventory_to_manifest; compare_inventory_to_manifest(json.load(sys.stdin),json.loads(sys.argv[1]))' "$MANIFEST_JSON" || die "source differs from the registered manifest"
    else
      checked=$(model_node "$rank" "$(model_node_request source-verify path "$(json_fields "$HOME_JSON" path)" source: "$source")") || die "existing bytes do not match the complete upstream inventory"
      MANIFEST_JSON=$(json_fields "$checked" manifest)
    fi
    result=$(model_json home: "$HOME_JSON")
  else
    phase 1 4 "staging on $(human_node_name "$rank")"
    stage=$(model_node "$rank" "$(model_node_request begin-source source: "$source" node_id "${CLUSTER_NODE_IDS[$rank]}")") || die "could not record private same-filesystem staging"
    ACQUISITION_ID=$(json_fields "$stage" acquisition_id)
    phase 2 4 "downloading $(source_summary "$source") to $(human_node_name "$rank")"
    checked=$(model_node "$rank" "$(model_node_request acquisition-transfer acquisition_id "$ACQUISITION_ID" node_id "${CLUSTER_NODE_IDS[$rank]}" action fresh source: "$source")") ||
      die "download incomplete or verification failed. Inspect acquisition $ACQUISITION_ID with ./pulsar model files"
    publish_acquisition "$rank" "$checked"
    return
  fi
  register_acquisition "$result" "$original_manifest"
}

register_acquisition() {
  local result="$1" original_manifest="$2"
  if [ -n "$original_manifest" ]; then
    printf '%s' "$MANIFEST_JSON" | python3 -c 'import json,sys; a=json.load(sys.stdin); b=json.loads(sys.argv[1]); assert a==b, "verified download differs from selected spec"' "$original_manifest" || die "verified files differ from selected spec"
  fi
  MANIFEST_ID=$(json_fields "$MANIFEST_JSON" manifest_id)
  result=$(save_home_result "$result") || die "home files exist but registration failed; inspect before retrying"
  if [ -n "$MANIFEST_OUT" ]; then
    printf '%s' "$MANIFEST_JSON" | python3 -c 'import json,sys; from pathlib import Path; from model_library.integrity import atomic_json; atomic_json(Path(sys.argv[1]).absolute(),json.load(sys.stdin),replace=False)' "$MANIFEST_OUT" || die "manifest output exists or cannot be written"
  fi
  emit_result "$(model_json kind pulsar-acquisition-result manifest: "$MANIFEST_JSON" home: "$(json_fields "$result" home)")"
}

check_acquisition_absence() {
  local existing archives
  existing=$(find_source_homes) || die "cannot recheck homes on every confirmed node"
  [ "$existing" = '[]' ] || die "a matching home already exists. Inspect model files before continuing"
  if [ "$RECOVERY_ACTION" = recover ]; then
    archives=$(search_archives) || die "cannot recheck the archive location"
    [ "$(json_fields "$archives" state)" != unreadable ] && [ "$(json_fields "$archives" archives)" = '[]' ] ||
      die "a matching archive exists or its location could not be checked"
  fi
}

review_acquisition_location() {
  local observed
  observed=$(JSON=1 PLAN=1 show_files) || die "cannot inspect unfinished downloads"
  printf '%s' "$observed" | python3 -c '
import json,sys
from model_library.acquisition import select, StorageError
try: print(select(json.load(sys.stdin), *sys.argv[1:]))
except StorageError as exc: raise SystemExit(str(exc))
' "$NODE" "$ACQUISITION_ID" "$RECOVERY_ACTION"
}

publish_acquisition() {
  local rank="$1" checked="$2" root="${3:-}" original_manifest="$MANIFEST_JSON" result
  local -a scope=()
  MANIFEST_JSON=$(json_fields "$checked" manifest)
  if [ -n "$root" ]; then
    [ "$(review_acquisition_location)" = "$root" ] || die "the recorded stage or its use changed"
    scope+=(home_root "$root")
  fi
  check_acquisition_absence
  phase 4 4 "publishing the home on $(human_node_name "$rank")"
  result=$(model_node "$rank" "$(model_node_request acquisition-publish acquisition_id "$ACQUISITION_ID" \
    node_id "${CLUSTER_NODE_IDS[$rank]}" generation "$(json_fields "$checked" generation)" "${scope[@]}")") ||
    die "home publication could not be confirmed. Inspect ./pulsar model files before retrying"
  register_acquisition "$result" "$original_manifest"
}

recover_acquisition() {
  local rank root record source=null result
  if [ -n "$MANIFEST_OUT" ] && { [ -e "$MANIFEST_OUT" ] || [ -L "$MANIFEST_OUT" ]; }; then
    die "manifest output already exists. Name a new file"
  fi
  require_cluster_nodes 1 >/dev/null || die "recovery requires confirmed topology"
  resolve_node_selector
  rank=$(model_physical_rank "$NODE")
  NODE="${CLUSTER_NODE_IDS[$rank]}"
  root=$(review_acquisition_location) || die "cannot select an unused recorded download on this node"
  local -a scope=(home_root "$root" node_id "$NODE" acquisition_id "$ACQUISITION_ID")
  record=$(model_node "$rank" "$(model_node_request acquisition-record "${scope[@]}")") || die "cannot verify acquisition ownership"
  MODEL_ID=$(json_fields "$record" model_id)
  REVISION=$(json_fields "$record" snapshot_revision)
  if [ "$RECOVERY_ACTION" = recover ]; then
    MANIFEST_JSON=$(json_fields "$record" manifest)
    if [ -n "$MANIFEST_JSON" ]; then MANIFEST_ID=$(json_fields "$MANIFEST_JSON" manifest_id); fi
    check_acquisition_absence
    source=$(source_inventory_on_rank "$rank" "$MODEL_ID" "$REVISION") || die "cannot recheck the recorded source commit"
  fi
  result=$(model_node "$rank" "$(model_node_request acquisition-transfer "${scope[@]}" action "$RECOVERY_ACTION" \
    plan: "$([ "$PLAN" = 1 ] && echo true || echo false)" confirmed: "$([ "$YES" = 1 ] && echo true || echo false)" \
    review_token "$REVIEW_TOKEN" reserve "${PULSAR_HOT_RESERVE_BYTES:-}" source: "$source")") ||
    die "acquisition $ACQUISITION_ID did not finish. Inspect model files and preview again"
  if [ "$PLAN" = 1 ] || [ "$RECOVERY_ACTION" = discard ]; then
    emit_result "$result"
  else
    publish_acquisition "$rank" "$result" "$root"
  fi
}
