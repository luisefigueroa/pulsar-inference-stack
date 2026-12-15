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
EXPORT_TAG=${4:?export tag required}
source_image_id=${5:?controller image ID required}
shift 5
[[ $mode == --plan || $mode == --yes ]] || usage_die "Use --plan or --yes."

check_ring() {
  if ! reload_cluster_topology || ! require_topology_ssh_trust ||
      [[ $CLUSTER_TOPOLOGY_ID != "$expected" || $CLUSTER_TOPOLOGY_COUNT != 4 ]]; then
    die "Flare membership or SSH trust changed. Run pulsar flare check."
  fi
}

check_ring
[ "$(verify_export_source "$EXPORT_TAG")" = "$source_image_id" ] || die "Flare export tag identity check failed"
for physical in "$@"; do
  [[ $physical =~ ^[123]$ ]] || die "Flare can only copy to ranks 1, 2 and 3."
  check_export_destination "$physical" "$source_image_id"
done
[ "$mode" = --yes ] || exit 0
for physical in "$@"; do
  check_ring
  stream_pinned_image "$physical" "$EXPORT_TAG" "$source_image_id"
done
check_ring
