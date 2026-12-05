#!/bin/sh
# Installs this stack's monitoring fragments into the monitoring core's drop-in directory (/dst).
# Usage: install.sh <stack>. Run by the monitoring-install service.
set -eu
[ "${1:-}" = media-stack ] || { echo 'set MONITORING_DIR; expected stack media-stack' >&2; exit 1; }
stack=$1 src=$(dirname "$0") dst=/dst
[ -d "$dst/scrape.d" ] && [ -d "$dst/dashboards" ] || { echo "$dst is not a monitoring directory" >&2; exit 1; }
for d in "$dst/scrape.d" "$dst/dashboards" "$dst/dashboards/$stack"; do [ ! -L "$d" ] || { echo "refusing symlink: $d" >&2; exit 1; }; done
owner=$(stat -c %u:%g "$dst")
# write then rename: the readers never see a half-written file, and they ignore the temporary file's random suffix
put() ( set -e; t=$(mktemp "$2.XXXXXX"); trap 'rm -f "$t"' 0; cp "$1" "$t"; chmod 644 "$t"; chown "$owner" "$t"; mv -fT "$t" "$2"; )
mkdir -p "$dst/dashboards/$stack" && chown "$owner" "$dst/dashboards/$stack"
put "$src/scrape.yml" "$dst/scrape.d/$stack.yml"
for f in "$src"/dashboards/*.json; do [ -e "$f" ] || continue; put "$f" "$dst/dashboards/$stack/${f##*/}"; done
for f in "$dst/dashboards/$stack"/*.json; do [ -e "$f" ] || continue; [ -e "$src/dashboards/${f##*/}" ] || rm "$f"; done
