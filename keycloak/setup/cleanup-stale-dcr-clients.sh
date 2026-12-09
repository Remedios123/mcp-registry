#!/usr/bin/env bash
# Report mode is the default. Run with --help for the supported options.
set -euo pipefail
script_dir=$(cd "$(dirname "$0")" && pwd)
exec "${DCR_CLEANUP_PYTHON:-python3}" "$script_dir/cleanup-stale-dcr-clients.py" "$@"
