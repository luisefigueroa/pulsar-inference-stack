#!/usr/bin/env bash
# Internal operation helpers; sourced by model-library.sh only.

collect_node_views() {
  local rank result temp request scope="${1:-spec}"
  case "$scope" in
    spec) request=$(model_node_request view-records spec_id "$SPEC_ID") ;;
    snapshot) request=$(model_node_request view-records snapshot_manifest_id "$MANIFEST_ID") ;;
    all) request=$(model_node_request view-records) ;;
    *) return 2 ;;
  esac
  temp=$(mktemp)
  for ((rank=0; rank<CLUSTER_TOPOLOGY_COUNT; rank++)); do
    result=$(model_node "$rank" "$request") || { local rc=$?; rm -f "$temp"; return "$rc"; }
    printf '%s' "$result" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert all(v.get("node_id")==sys.argv[1] for key in ("views","transactions") for v in d[key]), "node record is bound to another physical node"' "${CLUSTER_NODE_IDS[$rank]}" || { rm -f "$temp"; return 2; }
    printf '%s\n' "$result" >>"$temp"
  done
  python3 -c 'import json,sys; rows=[json.loads(x) for x in open(sys.argv[1])]; print(json.dumps({"views":[v for r in rows for v in r["views"]],"transactions":[v for r in rows for v in r["transactions"]]}))' "$temp" || { local rc=$?; rm -f "$temp"; return "$rc"; }
  rm -f "$temp"
}

# prepare_copy_routes PLAN HOME_RANK: PLAN with the route of each copy, as
# the copy loop below will run it: from the home until this machine's slot is
# prepared, then from this machine. A route through a neighbour is proven
# now; one that cannot be made or proven blocks the plan, naming the hop.
prepare_copy_routes() {
  local plan="$1" source_rank="$2" slot rank action routes
  routes=$(mktemp)
  for ((slot=0; slot<${#SELECTED_RANKS[@]}; slot++)); do
    rank="${SELECTED_RANKS[$slot]}"
    action=$(printf '%s' "$plan" | python3 -c 'import json,sys; print(json.load(sys.stdin)["actions"][int(sys.argv[1])]["action"])' "$slot")
    if [ "$action" = copy ] && [ "$source_rank" != "$rank" ]; then
      model_transfer_plan_route "$source_rank" "$rank" || true
      printf '%s\n' "$(model_json slot: "$slot" passes_through: "$ROUTE_PASSES" refusal "$ROUTE_REFUSAL")" >>"$routes"
    fi
    [ "$rank" -ne 0 ] || source_rank=0
  done
  printf '%s' "$plan" | python3 -c 'import json,sys; from model_library.planning import with_copy_routes; print(json.dumps(with_copy_routes(json.load(sys.stdin),[json.loads(x) for x in open(sys.argv[1])])))' "$routes" \
    || { rm -f "$routes"; return 2; }
  rm -f "$routes"
}

flare_view_request() {
  local operation="$1" rank="$2" row="$3" allow="$4" observed=null
  # A long copy can outlive the inventory that supplied the plan.
  if [ "$allow" = true ]; then
    observed=$(model_container_observation "$rank") || return 2
  fi
  local request
  request=$(model_node_request "$operation" spec: "$SPEC_JSON" view: "$row" allow_grant: "$allow" observation: "$observed") || return 2
  model_node "$rank" "$request"
}

# Review the complete set before granting anything. The node rechecks
# ownership and the exact tree under lock.
prepare_flare_access() {
  local plan="$1" rows="$2" row rank slot node access result allow reviewed=0
  local -a grants=()
  while IFS= read -r row; do
    slot=$(json_fields "$row" rank)
    node=$(json_fields "$row" node_id)
    rank=$(model_physical_rank "$node") || return 2
    [ "$slot" = "$reviewed" ] && [ "$node" = "${SELECTED_IDS[$slot]:-}" ] || die "Flare preparation changed serving nodes."
    access=$(printf '%s' "$plan" | python3 -c '
import json,sys
from model_library.planning import flare_grant
plan, view = json.load(sys.stdin), json.loads(sys.argv[1])
action = plan["actions"][view["rank"]]
if (action["node_id"] != view["node_id"] or action["rank"] != view["rank"]
        or any(plan[k] != view[k] for k in ("spec_id", "snapshot_manifest_id", "topology_id"))
        or (action["flare_access"] == "grant" and
            action.get("flare_grant") != flare_grant(view["path"], view["is_home_view"]))):
    sys.exit(1)
print(action["flare_access"])' "$row") || die "The Flare copy changed. Preview Prepare again."
    allow=false
    if [ "$access" = grant ] && [ "$GRANT_FLARE_ACCESS" = 1 ]; then allow=true; fi
    result=$(flare_view_request review-flare-view "$rank" "$row" "$allow") \
      || die "Cannot verify Flare access on $(human_node_name "$rank"). Review the snapshot and preview Prepare again."
    case "$(json_fields "$result" needs_grant)" in
      true) [ "$allow" = true ] || die "Flare access changed. Preview Prepare again."
            grants+=("$row") ;;
      false) [ "$allow" = false ] || die "Flare access changed. Preview Prepare again." ;;
      *) die "Incomplete Flare access check on $(human_node_name "$rank")." ;;
    esac
    reviewed=$((reviewed+1))
  done < <(printf '%s' "$rows" | python3 -c 'import json,sys; [print(json.dumps(v)) for v in json.load(sys.stdin)]')
  [ "$reviewed" = "${#SELECTED_IDS[@]}" ] || die "Flare access review did not cover all serving nodes."
  for row in "${grants[@]}"; do
    node=$(json_fields "$row" node_id)
    rank=$(model_physical_rank "$node") || return 2
    result=$(flare_view_request grant-flare-view "$rank" "$row" true) \
      || die "Flare access is incomplete on $(human_node_name "$rank"). Earlier grants may remain. Preview Prepare again."
    refresh_verified_record "$row" "$row" "$result" >/dev/null || die "Cannot record the verified Flare copy."
    if [ "$(json_fields "$row" is_home_view)" = true ]; then
      refresh_verified_record "$HOME_JSON" "$HOME_JSON" "$result" >/dev/null || die "Cannot record the verified Flare home."
    fi
  done
}

prepare_snapshot() {
  [ -n "$SPEC_ID" ] && [ -n "$SPEC_JSON" ] || die "prepare requires a frozen spec"
  require_home
  selected_nodes
  local home_node home_rank observations existing transactions ranks_tmp budgets_tmp views_tmp previous row verified result plan rank slot node roots space budget available reserve used limit action stage source_rank source_path source_stamp candidates candidate reuse_view destination adopted_tmp
  local -a adopt=()
  local -a flare_stage=()
  local access_record access_report
  if [ "${SERVING_ENGINE:-}" = flare ]; then
    # selected_nodes already checked the original saved order and links.
    flare_stage=(flare_stage: true)
  fi
  home_node=$(json_fields "$HOME_JSON" node_id)
  home_rank=$(model_physical_rank "$home_node")
  [ "$home_rank" -lt "$CLUSTER_TOPOLOGY_COUNT" ] || die "snapshot home is outside confirmed membership"
  HOME_JSON=$(verify_record "$HOME_JSON") || die "home verification failed"
  observations=$(all_observations) || die "all confirmed nodes must be observable before preparation"
  # A takeover interrupted between the node and controller records leaves
  # them naming different memberships, or different ranks under this one;
  # Prepare resolves only that case. Between memberships it keeps the record
  # left behind, so its plan takes the copy over again and writes both the
  # node's record and the controller's. Between ranks it keeps the node's:
  # its plan writes that rank to the controller, or takes the copy over.
  existing=$(merged_views snapshot "$CLUSTER_TOPOLOGY_ID") || die "node and controller preparation records cannot be reconciled"
  transactions=$(json_fields "$existing" transactions)
  existing=$(json_fields "$existing" views)
  ranks_tmp=$(mktemp); budgets_tmp=$(mktemp); views_tmp=$(mktemp)
  for ((slot=0; slot<${#SELECTED_RANKS[@]}; slot++)); do
    rank="${SELECTED_RANKS[$slot]}"; node="${CLUSTER_NODE_IDS[$rank]}"
    candidates=$(model_ctl "$(model_json operation prepare-candidates spec: "$SPEC_JSON" home: "$HOME_JSON" node_id "$node" views: "$existing" transactions: "$transactions")") || die "prepared candidates are inconsistent"
    row=null; reuse_view=null
    while IFS= read -r candidate; do
      if [ "$(json_fields "$candidate" spec_id)" != "$SPEC_ID" ]; then
        result=$(model_node "$rank" "$(model_node_request path-state path "$(json_fields "$candidate" hub_path)")") || die "prepared candidate is unobservable"
        [ "$(json_fields "$result" state)" != missing ] || continue
        reuse_view="$candidate"
      fi
      row="$candidate"; break
    done < <(printf '%s' "$candidates" | python3 -c 'import json,sys; [print(json.dumps(v)) for v in json.load(sys.stdin)]')
    verified=false
    # This recipe's copy is verified whatever membership it was made under:
    # one made before the membership changed can be taken over (rebind).
    if [ "$row" != null ]; then
      if result=$(verify_record "$row"); then
        verified=true
        # Keep the original pin and ownership metadata; only verification cache changes.
        if [ "$reuse_view" != null ]; then reuse_view="$result"; else printf '%s\n' "$result" >>"$views_tmp"; fi
      fi
    fi
    # A rank with no record to reuse gets a new copy; ask whether its path is
    # already taken by a folder that no record names, which Prepare must not
    # replace. With --adopt-unrecorded the node also says, without hashing,
    # whether that folder could be taken over (D7).
    destination=null
    if [ "$row" = null ] && [ "$node" != "$home_node" ]; then
      adopt=()
      [ "$ADOPT_UNRECORDED" != 1 ] || adopt=(adopt: true)
      destination=$(model_node "$rank" "$(model_node_request view-destination spec_id "$SPEC_ID" node_id "$node" rank: "$slot" topology_id "$CLUSTER_TOPOLOGY_ID" "${adopt[@]}" "${flare_stage[@]}")") || die "cannot plan the prepared copy on $(human_node_name "$rank"); inspect its destination and retained staging using the preceding error"
    fi
    access_report=null
    if [ "${SERVING_ENGINE:-}" = flare ]; then
      access_record=null
      if [ "$node" = "$home_node" ]; then access_record="$HOME_JSON"
      elif [ "$verified" = true ]; then access_record="$result"; fi
      if [ "$access_record" != null ]; then
        access_report=$(model_node "$rank" "$(model_node_request inspect-flare-copy record: "$access_record")") \
          || die "Cannot check Flare access on $(human_node_name "$rank")."
      fi
    fi
    printf '%s\n' "$(model_json node_id "$node" view_verified: "$verified" reuse_view: "$reuse_view" destination: "$destination" flare_access: "$access_report")" >>"$ranks_tmp"
    roots=$(model_node "$rank" "$(model_node_request roots)") || die "node storage roots are unavailable"
    space=$(model_node "$rank" "$(model_node_request space path "$(json_fields "$roots" view_root)")") || die "node disk usage is unavailable"
    budget=$(printf '%s' "$space" | python3 -c 'import json,sys; from model_library.planning import storage_budget; print(json.dumps(storage_budget(json.load(sys.stdin),sys.argv[1],sys.argv[2],path=sys.argv[3])))' "${PULSAR_HOT_RESERVE_BYTES:-}" "${PULSAR_HOT_BUDGET_BYTES:-}" "$(json_fields "$roots" view_root)") || die "invalid disk budget"
    printf '%s\n' "$(model_json node_id "$node" budget: "$budget")" >>"$budgets_tmp"
  done
  observations=$(printf '%s' "$observations" | python3 -c 'import json,sys; all=json.load(sys.stdin); selected=[json.loads(x) for x in open(sys.argv[1])]; print(json.dumps([{**next(o for o in all if o["node_id"]==v["node_id"]),**v} for v in selected]))' "$ranks_tmp")
  budget=$(python3 -c 'import json,sys; print(json.dumps({r["node_id"]:r["budget"] for r in map(json.loads,open(sys.argv[1]))}))' "$budgets_tmp")
  plan=$(model_ctl "$(model_json operation plan-prepare snapshot "${PREPARE_SNAPSHOT:-target}" views: "$existing" spec: "$SPEC_JSON" home: "$HOME_JSON" node_ids: "$NODE_IDS_JSON" confirmed_node_ids: "$(all_node_ids)" topology_id "$CLUSTER_TOPOLOGY_ID" observations: "$observations" budgets: "$budget" adopt_unrecorded: "$([ "$ADOPT_UNRECORDED" = 1 ] && echo true || echo false)" grant_flare_access: "$([ "$GRANT_FLARE_ACCESS" = 1 ] && echo true || echo false)")") || die "could not build preparation plan"
  rm -f "$ranks_tmp" "$budgets_tmp"
  . "$REPO_DIR/scripts/model-transfer.sh"
  plan=$(prepare_copy_routes "$plan" "$home_rank") || die "could not check the copy routes"
  if [ "$PLAN" -eq 1 ]; then rm -f "$views_tmp"; emit_result "$plan"; return; fi
  if [ -n "${_PULSAR_STORAGE_REVIEW:-}" ] && ! (check_storage_review "$plan"); then
    rm -f "$views_tmp"
    return 1
  fi
  [ "$YES" -eq 1 ] || die "preparation requires --yes after reviewing placement and storage"
  [ "$(json_fields "$plan" eligible)" = true ] || { emit_result "$plan"; rm -f "$views_tmp"; return 1; }
  local steps=$(( ${#SELECTED_RANKS[@]} + 1 )) scope=""
  [ "$VIEW_SCHEMA" != 2 ] || scope="${PREPARE_SNAPSHOT:-target} "
  source_rank="$home_rank"; source_path=$(json_fields "$HOME_JSON" path); source_stamp=$(json_fields "$HOME_JSON" verification)
  # Folders taken over (D7) go first: each node hashes every file of its
  # folder and records it only if all match, so a folder that does not match
  # stops Prepare before any rank is copied. Nothing is deleted or moved.
  adopted_tmp=$(mktemp)
  for ((slot=0; slot<${#SELECTED_RANKS[@]}; slot++)); do
    rank="${SELECTED_RANKS[$slot]}"; node="${CLUSTER_NODE_IDS[$rank]}"
    action=$(printf '%s' "$plan" | python3 -c 'import json,sys; print(json.load(sys.stdin)["actions"][int(sys.argv[1])]["action"])' "$slot")
    [ "$action" = adopt ] || continue
    phase $((slot + 1)) "$steps" "${scope}rank $slot on $(human_node_name "$rank"): checking every file of the folder no record names before taking it over"
    result=$(model_node "$rank" "$(model_node_request adopt-view spec_id "$SPEC_ID" node_id "$node" rank: "$slot" topology_id "$CLUSTER_TOPOLOGY_ID")") \
      || { rm -f "$views_tmp" "$adopted_tmp"; die "the folder on $(human_node_name "$rank") was not taken over; nothing was copied or deleted"; }
    printf '%s\n' "$(json_fields "$result" view)" >>"$adopted_tmp"
  done
  # Rank 0 is prepared first when a remote home serves multiple ranks. Its
  # required verified working copy supplies later transfers; no extra home.
  for ((slot=0; slot<${#SELECTED_RANKS[@]}; slot++)); do
    rank="${SELECTED_RANKS[$slot]}"; node="${CLUSTER_NODE_IDS[$rank]}"
    action=$(printf '%s' "$plan" | python3 -c 'import json,sys; print(json.load(sys.stdin)["actions"][int(sys.argv[1])]["action"])' "$slot")
    case "$action" in
      adopt) ;;
      reuse) phase $((slot + 1)) "$steps" "${scope}rank $slot on $(human_node_name "$rank"): reusing verified files" ;;
      bind) phase $((slot + 1)) "$steps" "${scope}rank $slot on $(human_node_name "$rank"): binding to existing verified files" ;;
      rebind)
        # The same saved cluster: only the role order of these nodes changed.
        previous=$(printf '%s' "$plan" | python3 -c 'import json,sys; print((json.load(sys.stdin)["actions"][int(sys.argv[1])].get("previous") or {}).get("topology_id") or "")' "$slot")
        if [ "$previous" = "$CLUSTER_TOPOLOGY_ID" ]; then
          phase $((slot + 1)) "$steps" "${scope}rank $slot on $(human_node_name "$rank"): taking over verified files prepared for these nodes in another role order"
        else
          phase $((slot + 1)) "$steps" "${scope}rank $slot on $(human_node_name "$rank"): taking over verified files prepared before the membership changed"
        fi ;;
      home-view) phase $((slot + 1)) "$steps" "${scope}rank $slot on $(human_node_name "$rank"): using files from the home" ;;
      *) phase $((slot + 1)) "$steps" "${scope}rank $slot on $(human_node_name "$rank"): copying and verifying files" ;;
    esac
    if [ "$action" = reuse ]; then
      if [ "$rank" -eq 0 ] && [ "$home_rank" -ne 0 ]; then
        source_rank=0
        source_path=$(python3 -c 'import json,sys; print(next(json.loads(x)["path"] for x in open(sys.argv[1]) if json.loads(x)["node_id"]==sys.argv[2]))' "$views_tmp" "$node")
        source_stamp=$(python3 -c 'import json,sys; print(json.dumps(next(json.loads(x)["verification"] for x in open(sys.argv[1]) if json.loads(x)["node_id"]==sys.argv[2])))' "$views_tmp" "$node")
      fi
      continue
    fi
    if [ "$action" = adopt ]; then
      row=$(python3 -c 'import json,sys; print(next(x.strip() for x in open(sys.argv[1]) if json.loads(x)["node_id"]==sys.argv[2]))' "$adopted_tmp" "$node") \
        || die "the folder taken over on $(human_node_name "$rank") was not recorded"
    elif [ "$action" = rebind ]; then
      # Records only: the verified record now names this membership and
      # position, on the node first and on the controller with the others.
      # Its pin and files are unchanged.
      row=$(python3 -c '
import json,sys
rows=[json.loads(x) for x in open(sys.argv[1])]
mine=[r for r in rows if r["node_id"]==sys.argv[2]]
assert len(mine)==1, "taken-over copy was not verified during planning"
print(json.dumps({**mine[0],"topology_id":sys.argv[3],"rank":int(sys.argv[4])}))
with open(sys.argv[1],"w") as stream:
    for r in rows:
        if r["node_id"]!=sys.argv[2]: stream.write(json.dumps(r)+"\n")
' "$views_tmp" "$node" "$CLUSTER_TOPOLOGY_ID" "$slot") || die "prepared copy could not be taken over; no file was changed"
      model_node "$rank" "$(model_node_request save-view view: "$row")" >/dev/null \
        || die "prepared copy could not be taken over on $(human_node_name "$rank"); no file was changed"
    elif [ "$action" = bind ]; then
      row=$(printf '%s' "$plan" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["actions"][int(sys.argv[1])]["source_view"]))' "$slot")
      model_ctl "$(model_json operation protect-shared-copy source_view: "$row")" >/dev/null || die "shared-copy protection could not be recorded"
      result=$(model_node "$rank" "$(model_node_request bind-view source_view: "$row" spec_id "$SPEC_ID" node_id "$node" rank: "$slot" topology_id "$CLUSTER_TOPOLOGY_ID")") || die "prepared-copy binding failed; original files retained"
      row=$(json_fields "$result" view)
    elif [ "$action" = home-view ]; then
      row=$(model_ctl "$(model_json operation record-view view_schema: "$VIEW_SCHEMA" home: "$HOME_JSON" spec_id "$SPEC_ID" topology_id "$CLUSTER_TOPOLOGY_ID" rank: "$slot" is_home_view: true)") || die "home view could not be recorded"
      model_node "$rank" "$(model_node_request save-view view: "$row")" >/dev/null || die "home view node record failed"
    else
      stage=$(model_node "$rank" "$(model_node_request begin-view spec_id "$SPEC_ID" node_id "$node" rank: "$slot" topology_id "$CLUSTER_TOPOLOGY_ID" "${flare_stage[@]}")") || die "prepared-copy staging failed"
      model_transfer "$source_rank" "$source_path" "$rank" "$(json_fields "$stage" path)" "$MANIFEST_JSON" "$source_stamp" publication "$(json_fields "$stage" complete_files)" || \
        die "preparation is incomplete; no all-rank readiness was published. Staging on $(human_node_name "$rank"): $(json_fields "$stage" stage). Retry model prepare for this recipe."
      result=$(model_node "$rank" "$(model_node_request publish-view stage "$(json_fields "$stage" stage)" spec_id "$SPEC_ID" node_id "$node" rank: "$slot" topology_id "$CLUSTER_TOPOLOGY_ID" "${flare_stage[@]}")") || die "prepared-copy publication failed"
      row=$(json_fields "$result" view)
    fi
    if [ "$rank" -eq 0 ]; then source_rank=0; source_path=$(json_fields "$row" path); source_stamp=$(json_fields "$row" verification); fi
    remember_preparation_verification "$row" || die "could not retain preparation verification"
    printf '%s\n' "$row" >>"$views_tmp"
  done
  existing=$(python3 -c 'import json,sys; print(json.dumps(sorted([json.loads(x) for x in open(sys.argv[1])],key=lambda r:r["rank"])))' "$views_tmp")
  rm -f "$views_tmp" "$adopted_tmp"
  local -a final_checks=()
  if [ "${SERVING_ENGINE:-}" = flare ]; then
    phase "$steps" "$steps" "checking Flare user access on every serving node"
    prepare_flare_access "$plan" "$existing"
    final_checks=(flare_access: true)
  fi
  # All-rank barrier checks current identity/metadata, rehashing changed copies.
  phase "$steps" "$steps" "${scope}verifying every rank before recording readiness"
  local verified_tmp
  verified_tmp=$(mktemp)
  while IFS= read -r row; do
    verified=$(verify_record "$row" "$FULL" "${final_checks[@]}") || { rm -f "$verified_tmp"; die "final all-rank verification failed"; }
    printf '%s\n' "$verified" >>"$verified_tmp"
  done < <(printf '%s' "$existing" | python3 -c 'import json,sys; [print(json.dumps(r)) for r in json.load(sys.stdin)]')
  existing=$(python3 -c 'import json,sys; print(json.dumps([json.loads(x) for x in open(sys.argv[1])]))' "$verified_tmp"); rm -f "$verified_tmp"
  result=$(model_ctl "$(model_json operation save-views manifest: "$MANIFEST_JSON" spec_id "$SPEC_ID" expected_node_ids: "$NODE_IDS_JSON" views: "$existing")") || die "node copies verified but all-rank record publication failed; inspect before retrying"
  emit_result "$result"
}


prepare_model() (
  # Subshells used to capture JSON share this private, invocation-only cache.
  PREPARE_VERIFICATION_DIR=$(mktemp -d) || return 2
  trap 'rm -rf -- "$PREPARE_VERIFICATION_DIR"' EXIT
  if [ "$VIEW_SCHEMA" != 2 ]; then prepare_snapshot; return; fi
  local name tmp result plan saved_plan="$PLAN" saved_json="$JSON" saved_full="$FULL"
  tmp=$(mktemp)
  # Review every snapshot and the combined storage budget before any mutation.
  PLAN=1 JSON=1
  while IFS= read -r name <&3; do
    select_snapshot "$name" || { rm -f "$tmp"; return 2; }
    PREPARE_SNAPSHOT="$name"
    result=$(prepare_snapshot) || { local rc=$?; rm -f "$tmp"; return "$rc"; }
    printf '%s\n' "$result" >>"$tmp"
  done 3< <(snapshot_names)
  plan=$(python3 - "$tmp" "$SPEC_JSON" <<'PYCODE'
import json,sys
from model_library.planning import preparation_set_plan
print(json.dumps(preparation_set_plan(json.loads(sys.argv[2]),[json.loads(x) for x in open(sys.argv[1])])) )
PYCODE
  ) || { rm -f "$tmp"; return 2; }
  rm -f "$tmp"
  PLAN="$saved_plan" JSON="$saved_json"
  if [ "$PLAN" = 1 ]; then emit_result "$plan"; return; fi
  [ "$(json_fields "$plan" eligible)" = true ] || { emit_result "$plan"; return 1; }
  [ "$YES" = 1 ] || die "preparation requires --yes after reviewing the complete snapshot set"
  check_storage_review "$plan"
  # Each set is planned again at its turn. A new action on just one
  # machine also needs a fresh review.
  local _PULSAR_STORAGE_REVIEW="${_PULSAR_STORAGE_REVIEW:-}"
  while IFS= read -r name <&3; do
    select_snapshot "$name"
    PREPARE_SNAPSHOT="$name"
    if [ -n "$_PULSAR_STORAGE_REVIEW" ]; then
      _PULSAR_STORAGE_REVIEW=$(printf '%s' "$plan" | python3 -m model_library.menu_review prepare "$SPEC_ID" "$name") \
        || die "cannot identify the reviewed preparation step"
      [ -n "$_PULSAR_STORAGE_REVIEW" ] || die "the preparation review is missing"
    fi
    prepare_snapshot >/dev/null || return $?
  done 3< <(snapshot_names)
  FULL=0
  result=$(prepared_info) || die "preparation incomplete; required snapshot verification failed"
  FULL="$saved_full"
  emit_result "$result"
)
