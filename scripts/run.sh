#!/usr/bin/env bash
set -eo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
if [[ -r /usr/cloudberry-db/cloudberry-env.sh ]]; then
    source /usr/cloudberry-db/cloudberry-env.sh
fi
exec python3 "$root/scripts/run.py" "$@"
