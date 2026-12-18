#!/usr/bin/env bash
# Transport for image.stage after Flare plan and live identity verification.
set -euo pipefail
umask 077
# shellcheck source=scripts/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
# shellcheck source=scripts/image-export.sh
. "$REPO_DIR/scripts/image-export.sh"

mode=${1:?mode required}
expected=${2:?topology ID required}
IMAGE=${3:?image required}
EXPORT_TAG=${4:?export tag or --pull required}
source_image_id=${5?controller image ID required for export}
shift 5
[[ $mode == --plan || $mode == --yes ]] || usage_die "Use --plan or --yes."
[[ $IMAGE =~ ^[^@[:space:]]+@sha256:[0-9a-f]{64}$ ]] || die "Flare requires a pinned image digest."

check_ring() {
  if ! reload_cluster_topology || ! require_topology_ssh_trust ||
      [[ $CLUSTER_TOPOLOGY_ID != "$expected" || $CLUSTER_TOPOLOGY_COUNT != 4 ]]; then
    die "Flare membership or SSH trust changed. Run pulsar flare check."
  fi
}

check_ring
if [ "$EXPORT_TAG" = --pull ]; then
  for physical in "$@"; do
    [[ $physical =~ ^[0-3]$ ]] || die "Flare requires the four saved ranks."
  done
  [ "$mode" = --yes ] || exit 0
  for physical in "$@"; do
    check_ring
    if [ "$physical" = 0 ]; then
      "$PULSAR_DOCKER" pull "$IMAGE" >&2
    else
      ssh_node "$physical" "$(shell_join_q docker pull "$IMAGE")" >&2
    fi
  done
  check_ring
  exit 0
fi
[ "$(verify_export_source "$EXPORT_TAG" flare)" = "$source_image_id" ] || die "Flare export tag identity check failed"
for physical in "$@"; do
  [[ $physical =~ ^[123]$ ]] || die "Flare can only copy to ranks 1, 2 and 3."
  check_export_destination "$physical" "$source_image_id"
done
[ "$mode" = --yes ] || exit 0
for physical in "$@"; do
  check_ring
  stream_pinned_image "$physical" "$EXPORT_TAG" "$source_image_id" flare
done
check_ring
