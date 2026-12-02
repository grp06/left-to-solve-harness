#!/bin/sh
set -eu

example_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
demo_dir=$(mktemp -d)
trap 'rm -rf "$demo_dir"' EXIT
q() { lean-proof queue --db "$demo_dir/queue.sqlite3" "$@"; }

q offer demo --brief "$example_dir/demo.lean" --lane points \
  --points 25 --price-source "$example_dir/replay.json" \
  --p-route 0.95 --p-first 0.8 --write 3 --verify 2 \
  --basis "The target is True" --next "Use trivial"
q competition demo --clear --source "$example_dir/replay.json"
q rank --mode first-proof
q next worker-1
q prompt demo
q artifact demo worker-1 "$example_dir/demo.lean"
q replay "$example_dir/replay.json"
