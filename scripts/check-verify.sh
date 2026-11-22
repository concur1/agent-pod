#!/usr/bin/env bash
# Host check for `ap verify`: runs it against throwaway session branches in a
# temp repo and prints PASS/FAIL/INFO per check.
#
# Checks:
#   1. a passing branch verifies (exit 0, verify.json status "passed"), and the
#      container sees the branch's committed tree but no .git, /host.git,
#      /repo.git or uncommitted files
#   2. a failing command fails verify (exit 1) and the commands after it still run
#   3. in allowlist mode the checks get the egress proxy, and a host not on the
#      allowlist is refused (recorded in verify.json's egress_denied)
#   4. no verify container or egress network is left behind
#
# Usage: scripts/check-verify.sh   (from anywhere; needs `ap` and a built image)
#   AP_AGENT   agent whose image to verify in (default: pi)
set -uo pipefail

AGENT=${AP_AGENT:-pi}
ID="vcheck$$"
STATE="$HOME/.config/container-agents/$AGENT"
REPO=$(mktemp -d)
pass=0
fail=0

result() { # result PASS|FAIL|INFO message
  printf '%-4s %s\n' "$1" "$2"
  case $1 in PASS) pass=$((pass + 1)) ;; FAIL) fail=$((fail + 1)) ;; esac
}
show() { tail -n 8 <<<"$1" | while IFS= read -r line; do printf '       %s\n' "$line"; done; }
cleanup() {
  rm -rf "$REPO" "$STATE/$ID-ok" "$STATE/$ID-bad"
}
trap cleanup EXIT

latest() { # latest SESSION FILE: FILE from the session's latest verify run
  local dir
  dir=$(ls -d "$STATE/$1/.verify/"*/ 2>/dev/null | sort | tail -n 1)
  cat "${dir}$2" 2>/dev/null
}

command -v ap >/dev/null || { result FAIL "ap is on PATH"; exit 1; }
cd "$REPO" || exit 1
git init -q -b main
git -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m init
git checkout -q -b "agent/default/$ID-ok/main"
echo committed >marker.txt
git add marker.txt
git -c user.name=t -c user.email=t@example.com commit -q -m marker
git branch "agent/default/$ID-bad/main"
git checkout -q main
echo uncommitted >stray.txt

cat >.agent-pod.yaml <<EOF
agent: $AGENT
verify:
  commands:
    - test "\$(cat marker.txt)" = committed
    - test ! -e stray.txt
    - test ! -e .git && test ! -e /host.git && test ! -e /repo.git
    - echo "HTTPS_PROXY=\${HTTPS_PROXY:-unset}"
EOF

out=$(ap verify "$ID-ok" 2>&1)
code=$?
json=$(latest "$ID-ok" verify.json)
if [ "$code" = 0 ] && grep -q '"status": "passed"' <<<"$json"; then
  result PASS "passing branch verifies; tree is the commit, no .git or host repo"
else
  result FAIL "passing branch verifies (exit $code)" && show "$out"
fi
proxy=$(latest "$ID-ok" verify.log | grep -o 'HTTPS_PROXY=.*' | head -n 1)
result INFO "${proxy:-HTTPS_PROXY not printed} (expect a proxy URL in allowlist mode)"

cat >>.agent-pod.yaml <<'EOF'
    - exit 3
    - echo after-failure
EOF
out=$(ap verify "$ID-bad" 2>&1)
code=$?
json=$(latest "$ID-bad" verify.json)
if [ "$code" = 1 ] && grep -q '"status": "failed"' <<<"$json" &&
  latest "$ID-bad" verify.log | grep -qx 'after-failure'; then
  result PASS "a failing command fails verify (exit 1) and later commands still run"
else
  result FAIL "a failing command fails verify (exit $code)" && show "$out"
fi

if [ -n "$proxy" ] && [ "$proxy" != "HTTPS_PROXY=unset" ]; then
  cat >.agent-pod.yaml <<EOF
agent: $AGENT
verify:
  commands:
    - python3 -c "import urllib.request as u; u.urlopen('https://www.wikipedia.org', timeout=10)" || curl -sf --max-time 10 https://www.wikipedia.org
EOF
  out=$(ap verify "$ID-ok" 2>&1)
  code=$?
  if [ "$code" = 1 ] && latest "$ID-ok" verify.json | grep -q 'www.wikipedia.org'; then
    result PASS "a host not on the allowlist is refused"
  else
    result FAIL "a host not on the allowlist is refused (exit $code)" && show "$out"
  fi
else
  result INFO "skipped the egress refusal check (not in allowlist mode)"
fi

left=$(podman ps -a --format '{{.Names}}' | grep -- "$ID.*-verify" ; podman network ls --format '{{.Name}}' | grep -- "$ID.*-verify")
if [ -z "$left" ]; then
  result PASS "no verify container or network left behind"
else
  result FAIL "no verify container or network left behind" && show "$left"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[ "$fail" = 0 ]
