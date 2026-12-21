#!/bin/sh
# Record one proof: evidence.sh NAME -- CMD...  -> $SANDBOX/evidence/NAME.{cmd,out,err,exit}
set -u
name=${1:?usage: evidence.sh NAME -- CMD...}; shift
[ "${1:-}" = "--" ] && shift
out="${SANDBOX:?source \$SANDBOX/env.sh first}/evidence/$name"
printf '%s\n' "$*" > "$out.cmd"
"$@" > "$out.out" 2> "$out.err"; code=$?
echo "$code" > "$out.exit"
echo "$name exit=$code"
exit 0
