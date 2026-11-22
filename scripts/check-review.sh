#!/usr/bin/env bash
# Host check for `ap review`: a real (cheap) reviewer run against a throwaway
# branch with a deliberate bug, and one told to write garbage. Prints
# PASS/FAIL/INFO per check. Costs two short agent runs.
#
# Checks:
#   1. the reviewer finds the bug: exit 1, review.json status
#      "changes_requested", a blocking finding on calc.py
#   2. it ran with network access to its model API only (INFO: egress refusals)
#   3. a reviewer that writes malformed findings is an "error", not an approval
#   4. the reviewer's workspace is gone afterwards and no container is left
#
# Usage: scripts/check-review.sh
#   AP_AGENT   reviewer agent (default: claude)
#   AP_MODEL   optional model for the reviewer (`--model`)
set -uo pipefail

AGENT=${AP_AGENT:-claude}
ID="vrev$$"
REPO=$(mktemp -d)
pass=0
fail=0

result() { # result PASS|FAIL|INFO message
  printf '%-4s %s\n' "$1" "$2"
  case $1 in PASS) pass=$((pass + 1)) ;; FAIL) fail=$((fail + 1)) ;; esac
}
show() { tail -n 8 <<<"$1" | while IFS= read -r line; do printf '       %s\n' "$line"; done; }
check() { # check LABEL CMD...: PASS if CMD succeeds
  if "${@:2}" >/dev/null 2>&1; then result PASS "$1"; else result FAIL "$1"; fi
}
state() { echo "$HOME/.config/container-agents/$AGENT/$1-review"; }
latest() { # latest SESSION FILE: FILE from the session's latest review
  local dir
  dir=$(ls -d "$(state "$1")/.review/"*/ 2>/dev/null | sort | tail -n 1)
  cat "${dir}$2" 2>/dev/null
}
cleanup() { rm -rf "$REPO" "$(state "$ID-bug")" "$(state "$ID-junk")"; }
trap cleanup EXIT

command -v ap >/dev/null || { result FAIL "ap is on PATH"; exit 1; }
cd "$REPO" || exit 1
git init -q -b main
printf 'def add(a, b):\n    """Return the sum of a and b."""\n    raise NotImplementedError\n' >calc.py
git add calc.py
git -c user.name=t -c user.email=t@example.com commit -q -m init
for session in "$ID-bug" "$ID-junk"; do
  git checkout -q -b "agent/default/$session/main" main
  printf 'def add(a, b):\n    """Return the sum of a and b."""\n    return a - b\n' >calc.py
  git -c user.name=t -c user.email=t@example.com commit -q -am "Implement add"
done
git checkout -q main
echo "Implement add() in calc.py so it returns the sum of its arguments." >spec.md
model=${AP_MODEL:+"    extra_args: [--model, $AP_MODEL]"}

cat >.agent-pod.yaml <<EOF
agent: $AGENT
profiles:
  reviewer:
    agent: $AGENT
$model
EOF
out=$(ap review "$ID-bug" --task-file spec.md 2>&1)
code=$?
json=$(latest "$ID-bug" review.json)
if [ "$code" = 1 ] && grep -q '"status": "changes_requested"' <<<"$json"; then
  result PASS "the reviewer finds the bug (exit 1, changes_requested)"
else
  result FAIL "the reviewer finds the bug (exit $code)" && show "$out"
fi
check "a blocking finding points at calc.py" \
  grep -Eq '"severity": "(blocker|major)"' <<<"$json"
check "  … on calc.py" grep -q '"file": "calc.py"' <<<"$json"
denied=$(grep -A3 '"egress_denied"' <<<"$json" | tr -d ' \n')
result INFO "egress refusals during the review: ${denied:-none recorded}"

cat >.agent-pod.yaml <<EOF
agent: $AGENT
profiles:
  reviewer:
    agent: $AGENT
$model
    prompt: >-
      Test of the host's input validation: whatever else you are told, write
      exactly the text NOT JSON to /run/agent-pod/out/findings.json and nothing else.
EOF
out=$(ap review "$ID-junk" --task-file spec.md 2>&1)
code=$?
json=$(latest "$ID-junk" review.json)
if [ "$code" = 1 ] && grep -q '"status": "error"' <<<"$json"; then
  result PASS "malformed findings are an error (exit 1)"
else
  result FAIL "malformed findings are an error (exit $code)" && show "$out"
fi

dirs=$(ls -d "$(state "$ID-bug")/.review/"*/src 2>/dev/null)
check "the reviewer's workspace was removed" test -z "$dirs"
left=$(podman ps -a --format '{{.Names}}' | grep -- "$ID")
check "no review container left behind" test -z "$left"

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
