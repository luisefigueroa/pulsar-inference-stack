#!/usr/bin/env bash
# Bundled node adapter. Its caller passes the locked stage descriptor through
# to this shell and its children. The NUL stream contains only literal paths.
set -euo pipefail
model=$1 revision=$2 snapshot=$3 cache=$4 selection=$5
cli=$(command -v hf || true)
if [ -z "$cli" ] && [ -x "$HOME/.hf-cli/venv/bin/hf" ]; then cli="$HOME/.hf-cli/venv/bin/hf"; fi
[ -n "$cli" ] || { echo 'modern hf CLI is required on selected node' >&2; exit 64; }
export HF_HUB_OFFLINE=0 PYTHONDONTWRITEBYTECODE=1
export HF_HUB_CACHE="$cache/hub" HF_XET_CACHE="$cache/xet" HF_ASSETS_CACHE="$cache/assets" TMPDIR="$cache/tmp"

download_batch() {
  "$cli" download "$model" "$@" --revision "$revision" --local-dir "$snapshot" --quiet </dev/null >&2
}

case "$selection" in
  all) download_batch ;;
  selected)
    batch=() size=0
    while IFS= read -r -d '' name; do
      if (( size + ${#name} + 1 > 65536 && ${#batch[@]} )); then
        download_batch "${batch[@]}"
        batch=() size=0
      fi
      batch+=("$name")
      size=$((size + ${#name} + 1))
    done
    # An empty positional list would request the entire repository.
    if (( ${#batch[@]} )); then download_batch "${batch[@]}"; fi ;;
  *) exit 64 ;;
esac
