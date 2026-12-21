#!/usr/bin/env bash
# Eight-stream flat snapshot transfer over one exact confirmed RoCE rail.
# Source this file after lib.sh and model-library-common.sh.

# model_transfer_prove_hops MAP: for a copy route through neighbours (the
# transfer map's hops), prove on both ends of every hop, over control SSH,
# that the far end's address on their cable goes out through that cable's
# interface from the node's own address on it. On the first that is not,
# sets ROUTE_REFUSAL to a reason that names the hop and returns 1.
model_transfer_prove_hops() {
  local mapped="$1" from_rank from_name from_ip from_dev to_rank to_name to_ip to_dev _to_alias network route
  ROUTE_REFUSAL=""
  while IFS=$'\t' read -r from_rank from_name from_ip from_dev to_rank to_name to_ip to_dev _to_alias network; do
    [ -n "$from_rank" ] || continue
    if [ "$from_rank" = 0 ]; then
      route=$("${PULSAR_IP:-ip}" -j route get "$to_ip" </dev/null) \
        || { ROUTE_REFUSAL="the copy route is not proven: this machine has no route to $to_name's address $to_ip on their cable"; return 1; }
    else
      route=$(ssh_node "$from_rank" "$(shell_join_q ip -j route get "$to_ip")" </dev/null) \
        || { ROUTE_REFUSAL="the copy route is not proven: $from_name did not say how it reaches $to_name's address $to_ip on their cable"; return 1; }
    fi
    printf '%s' "$route" | python3 -m model_library.transfer route --remote-ip "$to_ip" --netdev "$from_dev" --source-ip "$from_ip" \
      || { ROUTE_REFUSAL="the copy route is not proven: on $from_name, $to_name's address $to_ip ($network) does not go out through $from_dev from $from_ip"; return 1; }
    route=$(ssh_node "$to_rank" "$(shell_join_q ip -j route get "$from_ip")" </dev/null) \
      || { ROUTE_REFUSAL="the copy route is not proven: $to_name did not say how it reaches $from_name's address $from_ip on their cable"; return 1; }
    printf '%s' "$route" | python3 -m model_library.transfer route --remote-ip "$from_ip" --netdev "$to_dev" --source-ip "$to_ip" \
      || { ROUTE_REFUSAL="the copy route is not proven: on $to_name, $from_name's address $from_ip ($network) does not go out through $to_dev from $to_ip"; return 1; }
  done < <(printf '%s' "$mapped" | python3 -m model_library.transfer hops)
}

# model_transfer_jump MAP DIR: write one SSH wrapper per hop of the route in
# DIR, then prove each in order with one short command: this machine to its
# neighbour over their cable, then each next node through the one before.
# Sets JUMP_WRAPPER, the wrapper that reaches the far end, and JUMP_THROUGH,
# the machines the copy passes through. On a hop that does not connect, sets
# ROUTE_REFUSAL to a reason that names it and returns 1.
model_transfer_jump() {
  local mapped="$1" dir="$2" options path alias to_name from_name to_ip index=0
  local -a passed=()
  JUMP_WRAPPER="" JUMP_THROUGH="" ROUTE_REFUSAL=""
  mkdir -m 700 "$dir" || { ROUTE_REFUSAL="the copy route could not be prepared on this machine"; return 1; }
  options=$(python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "${PULSAR_SSH_OPTS[@]}")
  while IFS=$'\t' read -r path alias to_name from_name to_ip; do
    [ -n "$path" ] || continue
    if ! "$path" -n -- "$alias" true </dev/null >/dev/null 2>"$dir/proof.err"; then
      if [ "$index" = 0 ]; then
        ROUTE_REFUSAL="the copy route is not proven: SSH from this machine to $to_name over their cable ($to_ip) did not connect: $(tail -n1 "$dir/proof.err")"
        return 1
      fi
      ROUTE_REFUSAL="the copy route is not proven: SSH to $to_name through $from_name did not connect: $(tail -n1 "$dir/proof.err"). $from_name's SSH server must allow it to forward the connection to $to_ip (AllowTcpForwarding)"
      return 1
    fi
    [ "$index" = 0 ] || passed+=("$from_name")
    JUMP_WRAPPER="$path"
    index=$((index + 1))
  done < <(printf '%s' "$mapped" | python3 -m model_library.transfer jump --dir "$dir" --ssh "$PULSAR_SSH" --options-json "$options")
  [ -n "$JUMP_WRAPPER" ] || { ROUTE_REFUSAL="the copy route has no hop to prove"; return 1; }
  JUMP_THROUGH=$(python3 -c 'import sys; names=sys.argv[1:]; print(names[0] if len(names)<2 else ", ".join(names[:-1])+" and "+names[-1])' "${passed[@]}")
}

# model_transfer_rsync_folder DIR: whether rsync can run a program in DIR
# as its -e. rsync splits -e itself, at spaces and quotes, and does not read
# the backslashes shell_join_q writes; a path shell_join_q leaves unchanged is
# one word. Otherwise sets ROUTE_REFUSAL and returns 1.
model_transfer_rsync_folder() {
  [ "$(shell_join_q "$1")" != "$1" ] || return 0
  ROUTE_REFUSAL="the copy route cannot use the temporary folder $1: rsync cannot run a program whose path holds a space, a quote or another character the shell must escape; set TMPDIR to a folder without them"
  return 1
}

# model_transfer_plan_route SOURCE DEST: for the plan of a copy between two
# physical ranks, what it passes through, as model_transfer runs it, with each
# route through a neighbour proven now by the same read-only checks (route
# lookups, then one `true` through each hop). Sets ROUTE_PASSES to the legs
# that pass through another node, as JSON ([] when none). When a leg has no
# chain of cables or its route is not proven, sets ROUTE_REFUSAL to the reason
# and returns 1. A copy with no node in between checks nothing here.
model_transfer_plan_route() {
  local source_rank="$1" destination_rank="$2" legs node rank mapped dir
  ROUTE_PASSES='[]' ROUTE_REFUSAL=""
  legs=$(python3 -m model_library.transfer legs --topology "$CLUSTER_TOPOLOGY_FILE" --source-rank "$source_rank" --destination-rank "$destination_rank") \
    || { ROUTE_REFUSAL="the copy route could not be read from the saved membership"; return 1; }
  ROUTE_PASSES=$(json_fields "$legs" passes_through)
  ROUTE_REFUSAL=$(printf '%s' "$legs" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("refusal") or "")')
  [ -z "$ROUTE_REFUSAL" ] || return 1
  [ "$ROUTE_PASSES" != '[]' ] || return 0
  require_topology_ssh_trust >/dev/null 2>&1 \
    || { ROUTE_REFUSAL="the copy route cannot be proven: the cluster's SSH identities are not enrolled"; return 1; }
  while IFS= read -r node; do
    rank=$(model_physical_rank "$node") || { ROUTE_REFUSAL="the copy route names a node outside the saved membership"; return 1; }
    mapped=$(python3 -m model_library.transfer map --topology "$CLUSTER_TOPOLOGY_FILE" --source-rank 0 --destination-rank "$rank") \
      || { ROUTE_REFUSAL="the copy route to $(human_node_name "$rank") has no confirmed cable"; return 1; }
    model_transfer_prove_hops "$mapped" || return 1
    dir=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-route.XXXXXX") || { ROUTE_REFUSAL="the copy route could not be prepared on this machine"; return 1; }
    # A copy to or from this machine runs the route as rsync's -e; a relay runs it in Bash.
    if [ "$source_rank" = 0 ] || [ "$destination_rank" = 0 ]; then
      model_transfer_rsync_folder "$dir" || { rm -rf -- "$dir"; return 1; }
    fi
    if ! model_transfer_jump "$mapped" "$dir/route"; then rm -rf -- "$dir"; return 1; fi
    rm -rf -- "$dir"
  done < <(printf '%s' "$ROUTE_PASSES" | python3 -c 'import json,sys; [print(leg["node_id"]) for leg in json.load(sys.stdin)]')
}

# model_transfer_route_plan PLAN NODE_ID: PLAN, of one copy to or from
# NODE_ID (move, restore, archive), with the route model_transfer_plan_route
# found: its legs through other nodes, or the blocker that says why not.
model_transfer_route_plan() {
  printf '%s' "$1" | python3 -c 'import json,sys; from model_library.planning import with_copy_route; print(json.dumps(with_copy_route(json.load(sys.stdin),sys.argv[1],json.loads(sys.argv[2]),sys.argv[3])))' \
    "$2" "${ROUTE_PASSES:-[]}" "${ROUTE_REFUSAL:-}"
}

# Only a preparation retry supplies a list of verified retained files. An
# ordinary copy still needs an empty private stage, even for a move.
model_transfer_check_stage() {
  local rank="$1" path="$2" revision="$3" manifest="$4" complete="$5" code layout
  local -a args=("$path" "$revision")
  if [ -n "$complete" ]; then
    code=$(python3 -m model_library.transfer resume-code) || return 1
    layout=$(printf '%s' "$manifest" | python3 -m model_library.transfer staging-layout --complete "$complete") || return 1
    args+=("$layout")
  else
    code=$(python3 -m model_library.transfer staging-code) || return 1
  fi
  if [ "$rank" = 0 ]; then python3 -c "$code" "${args[@]}"
  else ssh_node "$rank" "$(shell_join_q python3 -c "$code" "${args[@]}")"; fi
}

# Refuse a source checked only by inventory unless publication owns the
# destination hash: something must still hash every byte before acceptance.
model_transfer_check_owners() {
  case "$2" in transfer|publication|preparation) ;; *) die "invalid destination verification owner" ;; esac
  if [ "$1" = inventory ] && [ "$2" = transfer ]; then
    die "a source checked by inventory requires publication to hash the destination"
  fi
}

# Check the source through the existing node service, no parallel schema: a full
# or stamped verification, or the file inventory when publication hashes the copy.
model_transfer_check_source() {
  local rank="$1" path="$2" manifest="$3" stamp="$4"
  if [ "$stamp" = inventory ]; then
    model_node "$rank" "$(model_json operation inspect manifest: "$manifest" path "$path")" >/dev/null
  else
    model_node "$rank" "$(model_json operation verify manifest: "$manifest" path "$path" stamp: "$stamp" full: false)" >/dev/null
  fi
}

model_transfer() (
  set -euo pipefail
  set +m  # each setsid child keeps the PID tracked below
  local source_rank="${1:?source physical rank}" source_path="${2:?source snapshot}"
  local destination_rank="${3:?destination physical rank}" destination_path="${4:?destination staging snapshot}"
  local manifest="${5:?canonical manifest JSON}" transfer_map remote_rank alias expected_alias
  # Source check (argument 6): null hashes the source in full; a stamp from this
  # invocation is reused; "inventory" checks the file set and sizes only.
  # Destination hash owner (argument 7): "transfer" hashes the received copy in
  # full; "publication" leaves it to finish_staging, which hashes every byte
  # before acceptance; "preparation" is publication plus preparation's private
  # re-entry staging. Restore, move and archive staging are published through
  # finish_staging, so they pass inventory and publication.
  local source_stamp="${6:-null}" destination_verification="${7:-transfer}" complete="${8:-}"
  model_transfer_check_owners "$source_stamp" "$destination_verification"
  local local_ip local_dev remote_ip remote_dev route shell command revision temp effective pid rc=0 hops
  local -a children=() ssh_argv=() fields=()
  [[ "$source_rank" =~ ^[0-9]+$ ]] && [[ "$destination_rank" =~ ^[0-9]+$ ]] || die "physical ranks must be nonnegative integers"
  [ "$source_rank" != "$destination_rank" ] || die "same-node copies use the local storage copy operation"
  if [ "$source_rank" != 0 ] && [ "$destination_rank" != 0 ]; then
    if [ "$destination_verification" = preparation ] && [ "${SERVING_ENGINE:-}" = flare ]; then
      die "Flare preparation requires a private transfer to or from rank 0."
    fi
    model_transfer_relay "$source_rank" "$source_path" "$destination_rank" "$destination_path" "$manifest" "$source_stamp" "$destination_verification" "$complete"
    return
  fi
  require_topology_ssh_trust >/dev/null || die "transfer requires enrolled confirmed SSH identities"
  transfer_map=$(python3 -m model_library.transfer map --topology "$CLUSTER_TOPOLOGY_FILE" --source-rank "$source_rank" --destination-rank "$destination_rank") || die "transfer topology is invalid"
  mapfile -t fields < <(printf '%s' "$transfer_map" | python3 -c 'import json,sys; d=json.load(sys.stdin); [print(d[k]) for k in ("remote_rank","control_ssh_host","local_ip","local_netdev","remote_ip","remote_netdev","topology_id")]')
  [ "${#fields[@]}" = 7 ] || die "transfer map is incomplete"
  remote_rank="${fields[0]}" alias="${fields[1]}" local_ip="${fields[2]}" local_dev="${fields[3]}" remote_ip="${fields[4]}" remote_dev="${fields[5]}"
  expected_alias="${CLUSTER_NODE_SSH_HOSTS[$remote_rank]:-}"
  [ -n "$expected_alias" ] && [ "$alias" = "$expected_alias" ] && [ "${fields[6]}" = "$CLUSTER_TOPOLOGY_ID" ] || die "transfer SSH identity or topology changed"
  hops=$(printf '%s' "$transfer_map" | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("hops") or []))')
  temp=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-transfer.XXXXXX")
  cleanup_transfer() {
    local child
    for child in "${children[@]}"; do
      # Each still-unwaited child owns the session created below.
      kill -TERM -- "-$child" 2>/dev/null || true
    done
    for child in "${children[@]}"; do wait "$child" 2>/dev/null || true; done
    rm -rf -- "$temp"
  }
  trap cleanup_transfer EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  if [ "$hops" -gt 0 ]; then
    model_transfer_rsync_folder "$temp" || die "$ROUTE_REFUSAL; nothing was copied"
  fi
  effective=$(printf '%s' "$manifest" | python3 -m model_library.transfer partition --out "$temp" --complete "${complete:-[]}") || die "invalid transfer manifest"
  revision=$(printf '%s' "$manifest" | python3 -c 'import json,sys; print(json.load(sys.stdin)["snapshot_revision"])')
  # Prove both endpoint routes using the control plane before starting bulk SSH.
  if [ "$hops" -gt 0 ]; then
    # No shared link: prove every hop's cable on both of its ends.
    model_transfer_prove_hops "$transfer_map" || die "$ROUTE_REFUSAL; nothing was copied"
  else
  route=$("${PULSAR_IP:-ip}" -j route get "$remote_ip") || die "local RoCE route is unavailable"
  printf '%s' "$route" | python3 -m model_library.transfer route --remote-ip "$remote_ip" --netdev "$local_dev" --source-ip "$local_ip" || die "local route differs from confirmed rail"
  command=$(shell_join_q ip -j route get "$local_ip")
  route=$(ssh_node "$remote_rank" "$command") || die "remote RoCE route is unavailable"
  printf '%s' "$route" | python3 -m model_library.transfer route --remote-ip "$local_ip" --netdev "$remote_dev" --source-ip "$remote_ip" || die "remote route differs from confirmed rail"
  fi
  model_transfer_check_source "$source_rank" "$source_path" "$manifest" "$source_stamp" || die "transfer source does not match manifest"
  model_transfer_check_stage "$destination_rank" "$destination_path" "$revision" "$manifest" "$complete" || die "destination staging is unsafe"
  if [ "$hops" -gt 0 ]; then
    # Each hop is one SSH connection on its own cable; the proofs run the
    # same wrappers rsync uses. rsync splits -e itself: one word (checked above).
    model_transfer_jump "$transfer_map" "$temp/route" || die "$ROUTE_REFUSAL; nothing was copied"
    if [ "$destination_rank" = 0 ]; then
      log "Copies from $(human_node_name "$remote_rank") pass through $JUMP_THROUGH." >&2
    else
      log "Copies to $(human_node_name "$remote_rank") pass through $JUMP_THROUGH." >&2
    fi
    shell=$(shell_join_q "$JUMP_WRAPPER")
  else
  ssh_argv=("$PULSAR_SSH" "${PULSAR_SSH_OPTS[@]}" -o "HostName=$remote_ip" -o "HostKeyAlias=$alias" -o "BindAddress=$local_ip" -o StrictHostKeyChecking=yes -o CheckHostIP=no -o UpdateHostKeys=no)
  shell=$(shell_join_q "${ssh_argv[@]}")
  fi
  # --from0 and --protect-args preserve literal filenames and remote paths.
  # Prepare writes only missing names into private staging. A killed receiver
  # leaves a named partial for the retry to verify. Never overwrite an entry
  # that appeared after the check; publication must still hash the whole tree.
  local -a prepare_options=()
  if [ "$destination_verification" = preparation ]; then
    prepare_options=(--inplace --ignore-existing)
    # The group bits of an existing Flare grant represent an ACL mask.
    # Without a private receive mode they become real group permissions.
    if [ "${SERVING_ENGINE:-}" = flare ]; then
      prepare_options+=('--chmod=Du=rwx,Dgo=,Fu=rw,Fgo=')
    fi
  fi
  for ((stream=0; stream<effective; stream++)); do
    if [ "$source_rank" = 0 ]; then
      setsid "${PULSAR_RSYNC:-rsync}" -rt "${prepare_options[@]}" --protect-args --from0 --files-from="$temp/stream-$stream.list" --timeout=120 -e "$shell" -- "$source_path/" "$alias:$destination_path/" &
    else
      setsid "${PULSAR_RSYNC:-rsync}" -rt "${prepare_options[@]}" --protect-args --from0 --files-from="$temp/stream-$stream.list" --timeout=120 -e "$shell" -- "$alias:$source_path/" "$destination_path/" &
    fi
    children+=("$!")
  done
  while [ "${#children[@]}" -gt 0 ]; do
    pid="${children[0]}"
    wait "$pid" || rc=$?
    children=("${children[@]:1}")
    [ "$rc" = 0 ] || die "snapshot stream failed (exit=$rc); pending staging retained" "$rc"
  done
  if [ "$destination_verification" = transfer ]; then
    model_node "$destination_rank" "$(model_json operation verify manifest: "$manifest" path "$destination_path" full: true)" >/dev/null || die "transferred snapshot differs from manifest"
    log "Snapshot transferred and verified across $effective streams on the confirmed rail." >&2
  else
    log "Snapshot transferred across $effective streams; staging publication will verify received bytes." >&2
  fi
)

# Selected explicitly for a move between two remote nodes. The controller holds
# only bounded pipe buffers; no snapshot or temporary model files are written.
model_transfer_relay() (
  set -euo pipefail
  set +m
  local source_rank="${1:?}" source_path="${2:?}" destination_rank="${3:?}" destination_path="${4:?}" manifest="${5:?}"
  local source_stamp="${6:-null}" destination_verification="${7:-transfer}" complete="${8:-}"
  model_transfer_check_owners "$source_stamp" "$destination_verification"
  local temp effective revision role rank mapped route command local_ip local_dev remote_ip remote_dev alias rshell stream send receive pipeline pid rc=0
  local -a children=() fields=()
  local -A shells=() aliases=() through=()
  [ "$source_rank" != 0 ] && [ "$destination_rank" != 0 ] && [ "$source_rank" != "$destination_rank" ] || die "relay requires two different remote nodes"
  require_topology_ssh_trust >/dev/null || die "relay requires enrolled confirmed SSH identities"
  temp=$(mktemp -d "${TMPDIR:-/tmp}/pulsar-relay.XXXXXX")
  cleanup_relay() {
    local child
    for child in "${children[@]}"; do kill -TERM -- "-$child" 2>/dev/null || true; done
    for child in "${children[@]}"; do wait "$child" 2>/dev/null || true; done
    rm -rf -- "$temp"
  }
  trap cleanup_relay EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  effective=$(printf '%s' "$manifest" | python3 -m model_library.transfer partition --out "$temp" --complete "${complete:-[]}") || die "invalid relay manifest"
  revision=$(printf '%s' "$manifest" | python3 -c 'import json,sys; print(json.load(sys.stdin)["snapshot_revision"])')
  for role in source destination; do
    if [ "$role" = source ]; then rank="$source_rank"; else rank="$destination_rank"; fi
    mapped=$(python3 -m model_library.transfer map --topology "$CLUSTER_TOPOLOGY_FILE" --source-rank 0 --destination-rank "$rank") || die "relay leg has no confirmed rail"
    mapfile -t fields < <(printf '%s' "$mapped" | python3 -c 'import json,sys; d=json.load(sys.stdin); [print(d[k]) for k in ("control_ssh_host","local_ip","local_netdev","remote_ip","remote_netdev","topology_id")]')
    [ "${#fields[@]}" = 6 ] || die "relay leg map is incomplete"
    alias="${fields[0]}" local_ip="${fields[1]}" local_dev="${fields[2]}" remote_ip="${fields[3]}" remote_dev="${fields[4]}"
    [ "$alias" = "${CLUSTER_NODE_SSH_HOSTS[$rank]:-}" ] && [ "${fields[5]}" = "$CLUSTER_TOPOLOGY_ID" ] || die "relay leg SSH identity or topology changed"
    aliases[$role]="$alias"
    if [ "$(printf '%s' "$mapped" | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("hops") or []))')" -gt 0 ]; then
      # This leg shares no link with this machine: it passes through neighbours.
      model_transfer_prove_hops "$mapped" || die "$ROUTE_REFUSAL; nothing was copied"
      model_transfer_jump "$mapped" "$temp/route-$role" || die "$ROUTE_REFUSAL; nothing was copied"
      shells[$role]=$(shell_join_q "$JUMP_WRAPPER")
      through[$role]="$JUMP_THROUGH"
      continue
    fi
    route=$("${PULSAR_IP:-ip}" -j route get "$remote_ip") || die "relay local route is unavailable"
    printf '%s' "$route" | python3 -m model_library.transfer route --remote-ip "$remote_ip" --netdev "$local_dev" --source-ip "$local_ip" || die "relay local route differs from confirmed rail"
    route=$(ssh_node "$rank" "$(shell_join_q ip -j route get "$local_ip")") || die "relay remote route is unavailable"
    printf '%s' "$route" | python3 -m model_library.transfer route --remote-ip "$local_ip" --netdev "$remote_dev" --source-ip "$remote_ip" || die "relay remote route differs from confirmed rail"
    shells[$role]=$(shell_join_q "$PULSAR_SSH" "${PULSAR_SSH_OPTS[@]}" -o "HostName=$remote_ip" -o "HostKeyAlias=$alias" -o "BindAddress=$local_ip" -o StrictHostKeyChecking=yes -o CheckHostIP=no -o UpdateHostKeys=no)
    aliases[$role]="$alias"
  done
  log "Move transfer route: $(human_node_name "$source_rank") → controller pipe → $(human_node_name "$destination_rank"); verified RoCE rail on each leg, no controller model copy." >&2
  [ -z "${through[source]:-}" ] || log "Copies from $(human_node_name "$source_rank") pass through ${through[source]}." >&2
  [ -z "${through[destination]:-}" ] || log "Copies to $(human_node_name "$destination_rank") pass through ${through[destination]}." >&2
  model_transfer_check_source "$source_rank" "$source_path" "$manifest" "$source_stamp" || die "relay source does not match manifest"
  model_transfer_check_stage "$destination_rank" "$destination_path" "$revision" "$manifest" "$complete" || die "relay destination staging is unsafe"
  for ((stream=0; stream<effective; stream++)); do
    send=$(printf '%s' "$manifest" | python3 -m model_library.transfer stream-command --mode send --path "$source_path" --stream "$stream" --complete "${complete:-[]}") || die "cannot build source stream"
    receive=$(printf '%s' "$manifest" | python3 -m model_library.transfer stream-command --mode receive --path "$destination_path" --stream "$stream" --complete "${complete:-[]}") || die "cannot build destination stream"
    pipeline="${shells[source]} -n -- $(shell_join_q "${aliases[source]}" "$send") | ${shells[destination]} -- $(shell_join_q "${aliases[destination]}" "$receive")"
    setsid bash -o pipefail -c "$pipeline" &
    children+=("$!")
  done
  while [ "${#children[@]}" -gt 0 ]; do
    pid="${children[0]}"; wait "$pid" || rc=$?
    children=("${children[@]:1}")
    [ "$rc" = 0 ] || die "relay stream failed (exit=$rc); pending staging retained" "$rc"
  done
  if [ "$destination_verification" = transfer ]; then
    model_node "$destination_rank" "$(model_json operation verify manifest: "$manifest" path "$destination_path" full: true)" >/dev/null || die "relayed snapshot differs from manifest"
    log "Snapshot relayed and verified across $effective streams; controller stored no model files." >&2
  else
    log "Snapshot relayed across $effective streams; staging publication will verify received bytes." >&2
  fi
)

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  SCRIPT_NAME=model-transfer
  . "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
  . "$REPO_DIR/scripts/model-library-common.sh"
  [ "$#" = 6 ] && [ "${6:-}" = --yes ] || die "standalone transfer requires five arguments followed by --yes; use the model-library command for a reviewable plan" 2
  model_transfer "${@:1:5}"
fi
