#!/usr/bin/env bash
# Offline check for torclean: the unittest suite, no network, temp directories only.
# Usage: ./test.sh
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
exec python3 -B -m unittest -v test_torclean
