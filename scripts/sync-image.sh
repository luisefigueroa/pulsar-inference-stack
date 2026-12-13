#!/usr/bin/env bash
# Explicit image staging; inspection never pulls. Streaming falls back to pulling
# the exact digest only with --pull-if-stream-incomplete, which start passes when
# --pull-image grants pulling.
set -euo pipefail
if [ "${1:-}" = --help ] || [ "${1:-}" = -h ]; then echo "Usage: pulsar image stage SPEC [--spec-file FILE] [--node NODE | --placement-nodes LIST] [--plan | --yes] [--pull | --pull-if-stream-incomplete | --export-tag repository:tag] [--json]"; exit 0; fi
SCRIPT_NAME=sync-image
PLACEMENT_NODES=""
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
case "${1:-}" in ""|-*) usage_die "image stage requires a spec ID; see ./pulsar image --help" ;; esac
NAME="$1"; shift
PULL=0 YES=0 PLAN=0 JSON=0 NODE_SELECTOR="" PULL_FALLBACK=0 EXPORT_TAG=""
# The operator's selection and transfer flags, repeated in a suggested --plan command.
selection_flags=()
while [ $# -gt 0 ]; do
  case "$1" in
    --placement-nodes|--export-tag|--node|--spec-file)
      case "${2:-}" in ""|-*) usage_die "$1 requires a value" ;; esac
      case "$1" in
        --placement-nodes) PLACEMENT_NODES="$2" ;;
        --export-tag) EXPORT_TAG="$2" ;;
        --node) NODE_SELECTOR="$2" ;;
        --spec-file) export PULSAR_SPEC_FILE="$2" ;;
      esac
      selection_flags+=("$1" "$2"); shift ;;
    --pull) PULL=1; selection_flags+=("$1") ;;
    --pull-if-stream-incomplete) PULL_FALLBACK=1; selection_flags+=("$1") ;;
    --yes|-y) YES=1 ;;
    --plan) PLAN=1 ;;
    --json) JSON=1 ;;
    *) usage_die "unknown argument: $1" ;;
  esac
  shift
done
[ "$YES" = 0 ] || [ "$PLAN" = 0 ] || usage_die "preview and apply are separate operations; use --plan or --yes"
[ -z "$EXPORT_TAG" ] || { [ "$PULL" = 0 ] && [ "$PULL_FALLBACK" = 0 ]; } \
  || usage_die "named export and registry pulling are separate modes"
load_conf "$NAME"
[ "$NODES" != 1 ] || [ -z "$PLACEMENT_NODES" ] || usage_die "--placement-nodes requires a multi-node spec; use --node"
export_image="$IMAGE"
source_image_id=""
verify_export_source() {
  local tag="${1:-$EXPORT_TAG}" inspected
  inspected=$("$PULSAR_DOCKER" image inspect "$IMAGE" "$tag") || {
    error_line "export tag or pinned image is unavailable"
    return 1
  }
  printf '%s' "$inspected" | python3 -c '
import json,re,sys
image,tag=sys.argv[1:]
repository,digest=image.rsplit("@",1)
if not tag.startswith(repository+":") or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}",tag[len(repository)+1:]):
 raise SystemExit("export tag must be an explicit tag in the pinned repository")
rows=json.load(sys.stdin)
if not isinstance(rows,list) or len(rows)!=2:raise SystemExit("export image observation incomplete")
for row in rows:
 if row.get("Architecture")!="arm64" or row.get("Os")!="linux" or not row.get("Id"):
  raise SystemExit("export requires exact ARM64 Linux images")
 if image not in row.get("RepoDigests",[]):
  raise SystemExit("export tag does not resolve to the pinned digest")
if rows[0]["Id"]!=rows[1]["Id"]:raise SystemExit("export tag image differs from pinned image")
print(rows[0]["Id"])
' "$IMAGE" "$tag"
}
matching_export_tag() {
  local candidate tags
  tags=$("$PULSAR_DOCKER" image inspect --format '{{range .RepoTags}}{{println .}}{{end}}' "$IMAGE" 2>/dev/null) || return 1
  while IFS= read -r candidate; do
    [[ "$candidate" == "${IMAGE%@*}:"* ]] || continue
    if verify_export_source "$candidate" >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done <<<"$tags"
  return 1
}
if [ -n "$EXPORT_TAG" ]; then
  if [[ "$EXPORT_TAG" != "${IMAGE%@*}:"* ]]; then
    hint=""
    if tag=$(matching_export_tag); then hint=" Use --export-tag $tag."; fi
    usage_die "--export-tag requires the full repository:tag in the pinned repository.$hint"
  fi
  source_image_id=$(verify_export_source) || die "export tag identity check failed"
  export_image="$EXPORT_TAG"
fi
placement=()
if [ "$NODES" = 1 ]; then
  NODE_SELECTOR=$(spec_overlay_node_selector "$NODE_SELECTOR")
  resolve_single_node_placement "$NODE_SELECTOR" || die "selected node is not confirmed"
  placement=(--node "${SINGLE_NODE_ID:-$SINGLE_NODE_INDEX}")
else
  resolve_serving_placement "$NODE_SELECTOR" "$PLACEMENT_NODES" || die "selected serving nodes are not confirmed"
  [ -z "$PLACEMENT_NODES" ] || placement=(--placement-nodes "$PLACEMENT_NODES")
fi
rc=0
report=$("$REPO_DIR/scripts/check-image.sh" "$NAME" "${placement[@]}" --json) || rc=$?
if [[ -n ${_PULSAR_IMAGE_REVIEW:-} && $rc = 130 ]]; then exit 130; fi
[ -n "$report" ] || die "image inspection failed"
state=$(printf '%s' "$report" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')
case "$state" in
  ok) ;;
  missing-on-head|missing-on-rank|missing-both) ;;
  *) die "all target nodes must be observable and image identities valid before staging ($state)" ;;
esac
mode=stream-from-controller
[ "$PULL" = 0 ] || mode=pull-exact-digest
if [ -n "$EXPORT_TAG" ]; then
  # Loading a named archive must never replace a different existing tag.
  mapfile -t destinations < <(printf '%s' "$report" | python3 -c 'import json,sys; [print(r["topology_index"]) for r in json.load(sys.stdin)["ranks"] if r["state"] in ("missing","other-name")]')
  for physical in "${destinations[@]}"; do
    [ "$physical" != 0 ] || die "export tag requires the controller pinned image"
    ids=$(ssh_node "$physical" "$(shell_join_q docker image ls --all --quiet --no-trunc "$EXPORT_TAG")") || die "destination export tag observation failed"
    while IFS= read -r id; do
      [ -z "$id" ] || [ "$id" = "$source_image_id" ] || die "destination export tag belongs to another image"
    done <<<"$ids"
  done
fi
# Preserve placement and spec-file selection when changing transfer mode.
stage_name_command() {
  local -a flags=() kept=(${selection_flags[@]+"${selection_flags[@]}"})
  local i=0
  while [ "$i" -lt "${#kept[@]}" ]; do
    case "${kept[$i]}" in
      --pull|--pull-if-stream-incomplete) ;;
      --export-tag) i=$((i + 1)) ;;
      *) flags+=("${kept[$i]}") ;;
    esac
    i=$((i + 1))
  done
  printf './pulsar image stage %s\n' \
    "$(python3 -c 'import shlex,sys; print(shlex.join(sys.argv[1:]))' "$NAME" ${flags[@]+"${flags[@]}"} "$@")"
}
if [ "$PLAN" = 1 ]; then
  if [ "$mode" = stream-from-controller ] && [ -z "$EXPORT_TAG" ] \
      && printf '%s' "$report" | python3 -c 'import json,sys; raise SystemExit(0 if any(r["state"] in ("missing","other-name") for r in json.load(sys.stdin)["ranks"]) else 1)'; then
    # Said on stderr: stdout is the preview's JSON.
    if [ "$PULL_FALLBACK" = 1 ]; then
      warn "a copy from this machine can arrive without the pinned name, on a node whose Docker uses the containerd image store; --pull-if-stream-incomplete then calls the registry on that node to add the name, reusing the content the copy brought"
    elif tag=$(matching_export_tag); then
      warn "a copy can arrive without the pinned name. Use $(stage_name_command --export-tag "$tag" --yes) for a verified named export."
    else
      warn "a copy from this machine can arrive without the pinned name, on a node whose Docker uses the containerd image store; staging then ends with the content there and the name missing, and $(stage_name_command --pull --yes) adds the name: it contacts the registry and reuses the content already there"
    fi
  fi
  printf '%s' "$report" | python3 -c 'import json,sys; d=json.load(sys.stdin);d["operation"]="stage-image";d.update(mode=sys.argv[1],export_reference=sys.argv[2],source_image_id=sys.argv[3] or None);print(json.dumps(d,indent=2))' "$mode" "$export_image" "$source_image_id"
  exit 0
fi
# A successful stage lets a guided plan continue, even when no transfer is
# needed. Check the reviewed inspection before either path can succeed.
if [ -n "${_PULSAR_IMAGE_REVIEW:-}" ]; then
  # check-image returns 1 for a confirmed missing image. A failed check can
  # also leave a complete report on stdout, but cannot authorize a transfer.
  [[ ( $state = ok && $rc = 0 ) || ( $state != ok && $rc = 1 ) ]] \
    || die "the reviewed image inspection did not complete as expected"
  [[ $PULL_FALLBACK = 0 && -z $EXPORT_TAG ]] || die "the reviewed image source changed"
  reviewed=("$NAME" "$mode" "${CLUSTER_TOPOLOGY_ID:-}" --apply "$IMAGE")
  for id in "${CLUSTER_NODE_IDS[@]}"; do reviewed+=(--node "$id"); done
  if [ "$NODES" = 1 ]; then
    reviewed+=(--serving "${SINGLE_NODE_ID:-}")
  else
    for id in "${SERVING_NODE_IDS[@]}"; do reviewed+=(--serving "$id"); done
  fi
  current=$(printf '%s' "$report" | python3 "$REPO_DIR/scripts/image_review.py" "${reviewed[@]}") \
    || die "the reviewed image staging plan could not be checked"
  [ "$current" = "$_PULSAR_IMAGE_REVIEW" ] || die "the image staging plan changed. Review it again."
fi
if [ "$state" = ok ]; then
  if [ "$JSON" = 1 ]; then printf '%s\n' "$report"; else log "Exact spec image already present on all $NODES serving ranks."; fi
  exit 0
fi
if [ "$YES" != 1 ]; then
  # Not a usage mistake: like every approval gate, this refuses after looking,
  # and says what staging would change.
  lacking_rows=$(printf '%s' "$report" | python3 -c 'import json,sys; [print(r["rank"], r["topology_index"], r["state"]) for r in json.load(sys.stdin)["ranks"] if r["state"] in ("missing","other-name")]')
  missing_nodes="" renamed_nodes="" renamed=0 controller=""
  while read -r rank physical lacking; do
    if [ "$lacking" = missing ]; then missing_nodes+="$(human_node_name "$physical") (rank $rank), "
    else renamed_nodes+="$(human_node_name "$physical") (rank $rank), "; renamed=$((renamed + 1)); fi
    [ "$physical" != 0 ] || controller="$lacking"
  done <<<"$lacking_rows"
  retry_mode=()
  why="" suggested=(${selection_flags[@]+"${selection_flags[@]}"})
  if [ "$PULL" = 0 ] && [ -z "$EXPORT_TAG" ] && [ -n "$lacking_rows" ]; then
    # Without --pull, staging copies from this node; when this node lacks the
    # image too, only a pull works. A copy can also drop registry references,
    # while a pull records the pinned name over content already there.
    if [ "$controller" = missing ]; then
      why=" This node lacks it too, so staging must pull the exact digest from its registry."
      retry_mode=(--pull)
    elif [ -n "$renamed_nodes" ]; then
      if tag=$(matching_export_tag); then
        why=" Try a verified named export; Docker must retain the pinned reference."
        retry_mode=(--export-tag "$tag")
      else
        why=" A pull adds the pinned name and reuses the content already there."
        retry_mode=(--pull)
      fi
    fi
  fi
  found=""
  [ -z "$missing_nodes" ] || found="the pinned image is missing on ${missing_nodes%, }"
  verb=holds; [ "$renamed" -le 1 ] || verb=hold
  [ -z "$renamed_nodes" ] || found+="${found:+; }${renamed_nodes%, } $verb the pinned content only under another name"
  suggestion=$(python3 -c 'import shlex,sys; print(shlex.join(sys.argv[1:]))' "$NAME" ${suggested[@]+"${suggested[@]}"})
  command="./pulsar image stage $suggestion --plan"
  if [ "${#retry_mode[@]}" -gt 0 ]; then command=$(stage_name_command "${retry_mode[@]}" --plan); fi
  die "$found; nothing was staged.$why Next: $command, then rerun it with --yes"
fi
if [ "$PULL" = 0 ]; then
  # Docker save/load can omit registry references. A stream never falls back to
  # a registry pull unless the caller passed --pull-if-stream-incomplete.
  controller_holds_pinned_image || die "controller cannot verify the exact pinned ARM64 image; acquire the pinned image on the controller or explicitly pull it on the destination"
fi
# A node that holds the pinned content under another name gets no second copy
# when a pull may follow (--pull-if-stream-incomplete): the pull adds the name
# and reuses the content already there.
copy_states='"missing","other-name"'
[ "$PULL" = 1 ] || [ "$PULL_FALLBACK" != 1 ] || copy_states='"missing"'
mapfile -t missing < <(printf '%s' "$report" | python3 -c 'import json,sys; [print(r["topology_index"]) for r in json.load(sys.stdin)["ranks"] if r["state"] in ('"$copy_states"',)]')
for physical in "${missing[@]}"; do
  if [ "$PULL" = 1 ]; then
    if [ "$physical" = 0 ]; then "$PULSAR_DOCKER" pull "$IMAGE" >&2; else ssh_node "$physical" "$(shell_join_q docker pull "$IMAGE")" >&2; fi
  else
    [ "$physical" != 0 ] || die "local missing image requires explicit --pull"
    if [ -n "$EXPORT_TAG" ]; then
      [ "$(verify_export_source)" = "$source_image_id" ] || die "export source changed before transfer"
      ids=$(ssh_node "$physical" "$(shell_join_q docker image ls --all --quiet --no-trunc "$EXPORT_TAG")") || die "destination export tag observation failed"
      while IFS= read -r id; do
        [ -z "$id" ] || [ "$id" = "$source_image_id" ] || die "destination export tag changed before transfer"
      done <<<"$ids"
    fi
    "$PULSAR_DOCKER" save "$export_image" | PULSAR_SSH_NODE_STDIN=1 ssh_node "$physical" 'docker load' >&2
    if [ -n "$EXPORT_TAG" ]; then
      [ "$(verify_export_source)" = "$source_image_id" ] || die 'export source changed during transfer'
    fi
  fi
done
# A reviewed transfer must establish the pinned reference on the same ranks.
# The menu needs the interrupt status to offer inspection after a partial copy.
inspect_staged_image() {
  local status=0
  report=$("$REPO_DIR/scripts/check-image.sh" "$NAME" "${placement[@]}" --json) || status=$?
  if [ -n "${_PULSAR_IMAGE_REVIEW:-}" ]; then
    [ "$status" != 130 ] || exit 130
    if [ "$status" = 0 ]; then
      printf '%s' "$report" | python3 "$REPO_DIR/scripts/image_review.py" "${reviewed[@]}" --complete >/dev/null \
        || die "the image transfer ran but the reviewed image or machines could not be verified"
    fi
  fi
  return "$status"
}
if ! inspect_staged_image; then
  # A plain copy to a remote one-node placement names the state it observed. A
  # named export reports each failed rank and the pull command below instead.
  if [ "$NODES" = 1 ] && [ "$SINGLE_NODE_REMOTE" = 1 ] && [ "$PULL" = 0 ] && [ "$PULL_FALLBACK" != 1 ] \
      && [ -z "$EXPORT_TAG" ]; then
    state=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["ranks"][0]["state"])' <<<"$report" 2>/dev/null) || state=unknown
    case "$state" in
      unreachable) die "the destination became unreachable after staging; reconnect and check the pinned image" ;;
      docker-error) die "Docker could not verify the pinned image after staging; check Docker and its image metadata on the destination" ;;
      missing) die "the pinned image is missing after staging; check the destination image store. An explicit pull needs registry access." ;;
    esac
  fi
  if [ "$PULL" != 0 ] || [ "$PULL_FALLBACK" != 1 ]; then
    if [ "$PULL" = 0 ] && [ -z "$EXPORT_TAG" ]; then
      # A copy whose content arrived but whose pinned name Docker did not keep
      # (the containerd image store): the check finds the content by digest.
      lacking=$(printf '%s' "$report" | python3 -c 'import json,sys; [print(r["rank"], r["topology_index"], r["state"]) for r in json.load(sys.stdin)["ranks"] if r["state"] in ("missing","other-name")]' 2>/dev/null || true)
      arrived="" still_missing=""
      while read -r rank physical lacking_state; do
        [ -n "$rank" ] || continue
        if [ "$lacking_state" = other-name ]; then arrived+="${arrived:+, }$(human_node_name "$physical") (rank $rank)"
        else still_missing+="${still_missing:+, }$(human_node_name "$physical") (rank $rank)"; fi
      done <<<"$lacking"
      if [ -n "$arrived" ] && [ -z "$still_missing" ]; then
        if tag=$(matching_export_tag); then
          die "the image content arrived on $arrived without the pinned name. Next: $(stage_name_command --export-tag "$tag" --yes), which tries the verified local tag without registry access and checks the pinned reference afterward"
        fi
        die "the image content arrived on $arrived, but Docker there did not record the pinned name, so the pinned image is not established yet. Next: $(stage_name_command --pull --yes), which contacts the registry to add the pinned name and reuses the content already there"
      fi
    fi
    if [ -n "$EXPORT_TAG" ]; then
      failed=$(python3 -c 'import json,sys; [print(r["rank"], r["topology_index"], r["state"]) for r in json.load(sys.stdin)["ranks"] if not r["ok"]]' <<<"$report" 2>/dev/null) || failed=""
      while read -r rank physical state; do
        [ -n "$rank" ] || continue
        reason="$state"
        [ "$state" != other-name ] || reason="content present without the pinned repository digest"
        error_line "$(human_node_name "$physical") (rank $rank): $reason"
      done <<<"$failed"
      die "named export could not verify the pinned image. No pull was attempted. Check the destination image store. If the pinned image is published, retry with: $(stage_name_command --pull --yes)"
    fi
    die "staging did not establish the pinned digest on every node; rerun with --pull to pull the exact digest"
  fi
  report=$("$REPO_DIR/scripts/check-image.sh" "$NAME" "${placement[@]}" --json || true)
  mapfile -t still < <(printf '%s' "$report" | python3 -c 'import json,sys; [print(r["topology_index"]) for r in json.load(sys.stdin)["ranks"] if r["state"] in ("missing","other-name")]' 2>/dev/null)
  for physical in "${still[@]}"; do
    log "pulling the pinned image on $(human_node_name "$physical"); streaming did not keep its digest"
    if [ "$physical" = 0 ]; then "$PULSAR_DOCKER" pull "$IMAGE" >&2; else ssh_node "$physical" "$(shell_join_q docker pull "$IMAGE")" >&2; fi \
      || die "pulling $IMAGE failed on $(human_node_name "$physical"); check registry access on that node"
  done
  "$REPO_DIR/scripts/check-image.sh" "$NAME" "${placement[@]}" --json >/dev/null \
    || die "the pinned image is still missing after pulling it; run ./pulsar doctor"
fi
inspect_staged_image || die "the pinned repository/digest reference is not established on every serving rank"
if [ "$JSON" = 1 ]; then printf '%s\n' "$report"; else log "Pinned spec image verified on all $NODES serving ranks."; fi
