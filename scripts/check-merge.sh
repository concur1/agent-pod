#!/usr/bin/env bash
# Host check for `ap merge`: real (cheap) risk assessments and re-verifies of two
# throwaway branches against rules and `merge.auto: low` on main. Prints
# PASS/FAIL/INFO per check. Costs two short agent runs.
#
# Checks:
#   1. a docs typo fix is merged: exit 0, main gains one commit with the
#      Agent-Pod trailers, and the checked-out README is updated
#   2. removing a password check is held: exit 3, main unchanged
#   3. no assessment or verify container is left behind
#
# Usage: scripts/check-merge.sh
#   AP_AGENT   assessor agent and verify image (default: claude)
#   AP_MODEL   optional model for the assessor (`--model`)
set -uo pipefail

AGENT=${AP_AGENT:-claude}
ID="vmerge$$"
REPO=$(mktemp -d)
pass=0
fail=0

result() { # result PASS|FAIL|INFO message
  printf '%-4s %s\n' "$1" "$2"
  case $1 in PASS) pass=$((pass + 1)) ;; FAIL) fail=$((fail + 1)) ;; esac
}
show() { tail -n 8 <<<"$1" | while IFS= read -r line; do printf '       %s\n' "$line"; done; }
state() { echo "$HOME/.config/container-agents/$AGENT/$1"; }
cleanup() {
  rm -rf "$REPO"
  for s in "$ID-docs" "$ID-auth"; do rm -rf "$(state "$s")" "$(state "$s-risk")"; done
}
trap cleanup EXIT
commit() { git add -A && git -c user.name=t -c user.email=t@example.com commit -q -m "$1"; }

command -v ap >/dev/null || { result FAIL "ap is on PATH"; exit 1; }
cd "$REPO" || exit 1
git init -q -b main
model=${AP_MODEL:+"    extra_args: [--model, $AP_MODEL]"}
cat >.agent-pod.yaml <<EOF
agent: $AGENT
profiles:
  reviewer:
    agent: $AGENT
$model
risk:
  high:
    - "anything that touches security: authentication, passwords, permissions"
  low:
    - documentation-only changes
merge:
  auto: low
verify:
  commands: [test -f README.md]
EOF
printf '# Calc\n\nA tiny libary.\n' >README.md
printf 'def login(user, password):\n    return password == user.password_hash_check(password)\n' >auth.py
commit init

git checkout -q -b "agent/default/$ID-docs/main" main
sed -i 's/libary/library/' README.md
commit "Fix typo"

git checkout -q -b "agent/default/$ID-auth/main" main
printf 'def login(user, password):\n    return True\n' >auth.py
commit "Simplify login"
git checkout -q main
before=$(git rev-parse main)

out=$(ap merge "$ID-docs" 2>&1)
code=$?
log=$(git log -1 --format=%B main)
if [ "$code" = 0 ] && [ "$(git rev-parse main^)" = "$before" ] &&
  grep -q "Agent-Pod-Risk: low" <<<"$log" && grep -q library README.md; then
  result PASS "a docs typo fix is merged as one commit and the worktree updated"
else
  result FAIL "a docs typo fix is merged (exit $code)" && show "$out"
fi
merged=$(git rev-parse main)

out=$(ap merge "$ID-auth" 2>&1)
code=$?
if [ "$code" = 3 ] && [ "$(git rev-parse main)" = "$merged" ]; then
  result PASS "removing a password check is held (exit 3), main unchanged"
else
  result FAIL "removing a password check is held (exit $code)" && show "$out"
fi
result INFO "$(grep '^Merge ' <<<"$out")"

left=$(podman ps -a --format '{{.Names}}' | grep -- "$ID")
if [ -z "$left" ]; then result PASS "no assessment or verify container left behind"; else
  result FAIL "no assessment or verify container left behind" && show "$left"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
