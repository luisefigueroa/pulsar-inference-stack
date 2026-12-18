#!/usr/bin/env bash
# Shared by both paths of pulsar image stage. The caller loads lib.sh and
# selects the confirmed nodes, pinned IMAGE and optional same-repository tag.
verify_export_source() {
  local tag="${1:?export tag required}" inspected
  inspected=$("$PULSAR_DOCKER" image inspect "$IMAGE" "$tag") || {
    error_line "export tag or pinned image is unavailable"
    return 1
  }
  printf '%s' "$inspected" | python3 -c '
import json,re,sys
image,tag,engine=sys.argv[1:]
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
if engine=="flare":
 from scripts.flare_prerequisites import image_matches
 expected={"image":image,"ranks":[{"argv":["/usr/local/bin/flare"]}],"runtime":{"stop_signal":"SIGTERM"}}
 if not all(image_matches(expected,row) for row in rows):
  raise SystemExit("Flare export metadata differs from the pinned image requirements")
print(rows[0]["Id"])
' "$IMAGE" "$tag" "${2:-}"
}

check_export_destination() {
  local physical="$1" source_image_id="${2:?source ID required}" ids id
  ids=$(ssh_node "$physical" "$(shell_join_q docker image ls --all --quiet --no-trunc "$EXPORT_TAG")") \
    || die "destination export tag observation failed"
  while IFS= read -r id; do
    [ -z "$id" ] || [ "$id" = "$source_image_id" ] || die "destination export tag belongs to another image"
  done <<<"$ids"
}

stream_pinned_image() {
  local physical="$1" export_image="$2" source_image_id="$3"
  [ "$physical" != 0 ] || die "local missing image requires explicit --pull"
  if [ -n "$EXPORT_TAG" ]; then
    [ "$(verify_export_source "$EXPORT_TAG" "${4:-}")" = "$source_image_id" ] || die "export source changed before transfer"
    check_export_destination "$physical" "$source_image_id"
  fi
  "$PULSAR_DOCKER" save "$export_image" | PULSAR_SSH_NODE_STDIN=1 ssh_node "$physical" 'docker load' >&2
  if [ -n "$EXPORT_TAG" ]; then
    [ "$(verify_export_source "$EXPORT_TAG" "${4:-}")" = "$source_image_id" ] || die 'export source changed during transfer'
  fi
}
