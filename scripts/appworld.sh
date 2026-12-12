#!/usr/bin/env bash
set -euo pipefail
project=$(cd "$(dirname "$0")/.." && pwd)
env_dir="$HOME/.venvs/agentos-m1"
world_dir="$HOME/.local/share/agentos/world"
case "${1:-}" in
  setup)
    python3.12 -m venv "$env_dir"
    "$env_dir/bin/python" -m pip install 'appworld==0.1.3.post1'
    mkdir -p "$world_dir" "$project/.appworld/data/datasets"
    cd "$world_dir"
    "$env_dir/bin/appworld" install
    if [ ! -f data/datasets/train.txt ]; then
      if [ -d data ]; then
        echo "Incomplete data directory; inspect $world_dir/data before setup." >&2
        exit 1
      fi
      if [ -f "$project/.appworld/official-data.bundle" ]; then
        "$env_dir/bin/python" - "$project/.appworld/official-data.bundle" <<'PY'
import sys
from appworld.download import PASSWORD, SALT, unpack_bundle
unpack_bundle(bundle_file_path=sys.argv[1], base_directory=".", password=PASSWORD, salt=SALT)
PY
      else
        "$env_dir/bin/appworld" download data
      fi
    fi
    cp data/datasets/{train,dev,test_normal}.txt "$project/.appworld/data/datasets/"
    ;;
  serve)
    cd "$world_dir"
    exec "$env_dir/bin/python" -m uvicorn agentos_appworld:app --app-dir "$project/scripts" --host 127.0.0.1 --port "${2:-8901}" --no-access-log
    ;;
  verify)
    cd "$world_dir"
    # This pinned CLI exits with status 0 even if a suite reports failure.
    test_log=$(mktemp)
    trap 'rm -f -- "$test_log"' EXIT
    PYTHONUNBUFFERED=1 "$env_dir/bin/appworld" verify tests | tee "$test_log"
    if [ "$(grep -cFx 'All tests passed.' "$test_log")" -ne 2 ]; then
      echo "AppWorld did not report success for both test suites." >&2
      exit 1
    fi
    "$env_dir/bin/python" -u - <<'PY'
import os
from appworld import update_root
from appworld.verify import verify_tasks

update_root(os.getcwd())
# Match the official CLI's quick exit after the result has been printed.
os._exit(0 if verify_tasks() else 1)
PY
    ;;
  *) echo "Usage: bash scripts/appworld.sh {setup|serve|verify}" >&2; exit 2 ;;
esac
