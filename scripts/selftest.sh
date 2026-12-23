#!/usr/bin/env bash
# Deterministic local checks; no model services or hardware actions.
set -euo pipefail
CHECKS_ONLY=0
JOBS=1
usage() { echo "usage: scripts/selftest.sh [--checks-only] [--jobs N]" >&2; exit "${PULSAR_USAGE_EXIT:-2}"; }
while [ "$#" -gt 0 ]; do
  case "$1" in
    --checks-only) CHECKS_ONLY=1 ;;
    -j|--jobs)
      [ "$#" -ge 2 ] && [[ "$2" =~ ^[1-9][0-9]*$ ]] || usage
      JOBS="$2"; shift ;;
    *) usage ;;
  esac
  shift
done
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONDONTWRITEBYTECODE=1
if [ "$CHECKS_ONLY" -eq 0 ] && [ "$JOBS" -gt 1 ]; then
  # The same two discovery passes, one process per test, longest first.
  python3 scripts/parallel_unittest.py --jobs "$JOBS"
elif [ "$CHECKS_ONLY" -eq 0 ]; then
  python3 -m unittest discover -s release_spec/tests -p 'test_*.py'
  # Resolve this repository's tests package before imports expose release_spec/tests.
  python3 -m unittest discover -s tests -t . -p 'test_*.py'
else
  echo "Checks-only mode: syntax and publication checks; unit tests were not run."
fi
python3 - "$ROOT" <<'PY'
import ast
import os
from pathlib import Path
import subprocess
import sys
root = Path(sys.argv[1])
ignored = {
    '.git', '.venv', '.pulsar', '.model-library', '.claude', '.ruff_cache',
    'experiments', 'exports', '__pycache__',
}
for base, dirs, files in os.walk(root):
    dirs[:] = sorted(name for name in dirs if name not in ignored)
    base_path = Path(base)
    for name in sorted(files):
        path = base_path / name
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix == '.py':
            ast.parse(path.read_text(), filename=str(path))
        elif path.suffix == '.sh' or path.name == 'pulsar':
            subprocess.run(['bash', '-n', str(path)], check=True)
print('Python and shell syntax checks passed')
PY
python3 scripts/check-catalog.py --repo-root "$ROOT"
python3 scripts/check_menu_interrupt.py --repo-root "$ROOT"
python3 scripts/check_publishable_privacy.py --repo-root "$ROOT"
