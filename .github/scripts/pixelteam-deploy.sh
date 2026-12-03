#!/usr/bin/env bash
# Deploy (or roll back) the Pixel Team Workspace, pixelteam-workspace on
# Erawan Cloud. Run by .github/workflows/pixelteam-deploy.yml (environment
# `production`, which holds the token); asked for from any machine with
# pixel-team's scripts/deploy-workspace.sh, which then writes the deploy note,
# moves the issues and announces it from the result this writes.
#
# From a checkout of this repository with the history of `erawan`.
#
#   PIXELTEAM_ACTION       deploy | rollback
#   PIXELTEAM_SHA          the fork commit to deploy: the tip of erawan when it was asked for
#   PIXELTEAM_MESSAGE      what changed (deploy) or why (rollback), in Thai
#   PIXELTEAM_ISSUES       issues named besides the commits' `Issue: #n` lines, e.g. "#12 #14"
#   PIXELTEAM_UNVERIFIED   1: the live version names no commit (deployed by hand) and was compared by a person
#   PIXELTEAM_DRY_RUN      1: the checks only, nothing deployed
#   PIXELTEAM_RESULT       where the result is written (JSON; default ./pixelteam-deploy.json)
#   ERAWAN_TOKEN           the deploy token (the workflow's secret); or PIXELTEAM_ERAWAN_PROFILE on a Mac
#
# The run's log is public (this repository is): it never prints the app's own
# log, only counts from it.
set -euo pipefail

APP=pixelteam-workspace
URL=https://team.erawan.cloud
ACTION="${PIXELTEAM_ACTION:-deploy}"
RESULT="${PIXELTEAM_RESULT:-$PWD/pixelteam-deploy.json}"
# The binary's path, found before the function below takes the name `erawan`.
ERAWAN_CLI="${ERAWAN_CLI:-$(command -v erawan || true)}"
[ -n "$ERAWAN_CLI" ] || { echo "✗ no erawan CLI on PATH" >&2; exit 1; }
erawan() {
  if [ -n "${PIXELTEAM_ERAWAN_PROFILE:-}" ]; then "$ERAWAN_CLI" --profile "$PIXELTEAM_ERAWAN_PROFILE" "$@"
  else "$ERAWAN_CLI" "$@"; fi
}
say() { printf '\n▸ %s\n' "$*"; }
die() { printf '\n✗ %s\n' "$*" >&2; exit 1; }

# Everything the asking machine needs for its note, as JSON (values from the environment).
result() {
  python3 -I -c '
import json, os, sys
keys = sys.argv[2:]
json.dump({k: os.environ.get("R_" + k, "") for k in keys}, open(sys.argv[1], "w"), ensure_ascii=False, indent=1)' \
    "$RESULT" "$@"
}

live() {
  erawan --json status "$APP" | python3 -I -c '
import json, sys
d = json.load(sys.stdin)
cur = d.get("current_version")
msg = next((x.get("message") or "" for x in d.get("deployments", []) if x.get("version") == cur), "")
print(cur); print(msg)'
}
wait_ready() {
  for _ in $(seq 1 60); do curl -sf -m 5 "$URL/ready" >/dev/null && return 0; sleep 5; done
  curl -sf -m 5 "$URL/ready" >/dev/null
}

erawan whoami >/dev/null 2>&1 || die "The Erawan CLI is not signed in (ERAWAN_TOKEN, or PIXELTEAM_ERAWAN_PROFILE on a Mac)."
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# -- rollback ---------------------------------------------------------------
if [ "$ACTION" = rollback ]; then
  [ -n "${PIXELTEAM_MESSAGE:-}" ] || die "PIXELTEAM_MESSAGE: why, in Thai"
  { read -r FROM; read -r _; } < <(live)
  case "$FROM" in ''|None) die "Cannot read $APP's live version: the token is not for its account, or the app is gone." ;; esac
  say "Rolling back $APP from v$FROM"
  erawan rollback "$APP"
  { read -r TO; read -r _; } < <(live)
  wait_ready || die "$URL/ready does not answer after the rollback: look at the logs now."
  R_action=rollback R_from="$FROM" R_to="$TO" R_message="$PIXELTEAM_MESSAGE" result action from to message
  say "Live: v$TO"
  exit 0
fi
[ "$ACTION" = deploy ] || die "PIXELTEAM_ACTION is deploy or rollback, not $ACTION"

# -- deploy -----------------------------------------------------------------
[ -n "${PIXELTEAM_MESSAGE:-}" ] || die "PIXELTEAM_MESSAGE: what changed, in Thai"
[ -n "${PIXELTEAM_SHA:-}" ] || die "PIXELTEAM_SHA: the commit that was asked for"

say "The commit asked for"
git cat-file -e "$PIXELTEAM_SHA^{commit}" 2>/dev/null || die "$PIXELTEAM_SHA is not a commit here."
git merge-base --is-ancestor "$PIXELTEAM_SHA" origin/erawan || die "$PIXELTEAM_SHA is not on erawan: only pushed work of erawan goes live."
git checkout --quiet --detach "$PIXELTEAM_SHA"
SHA="$(git rev-parse --short=9 HEAD)"
echo "  $SHA $(git log -1 --format=%s)"
BEHIND="$(git rev-list --count HEAD..origin/erawan)"
[ "$BEHIND" = 0 ] || echo "  ⚠ erawan has $BEHIND newer commits; deploying the one that was asked for and approved."

say "Alembic"
python3 -I - workspace/backend/alembic/versions <<'PY'
import ast, collections, pathlib, sys
revs, downs = collections.Counter(), set()
for f in pathlib.Path(sys.argv[1]).glob("*.py"):
    for node in ast.walk(ast.parse(f.read_text())):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if "revision" in names: revs[node.value.value] += 1
            if "down_revision" in names and node.value.value: downs.add(node.value.value)
dup = [r for r, n in revs.items() if n > 1]
heads = set(revs) - downs
if dup: sys.exit(f"  ✗ revision ids used twice: {dup}")
if len(heads) != 1: sys.exit(f"  ✗ {len(heads)} heads: {sorted(heads)}")
print(f"  one head: {heads.pop()}")
PY

say "Live now"
{ read -r LIVE; read -r LIVE_MSG; } < <(live)
case "$LIVE" in ''|None) die "Cannot read $APP's live version: the token is not for its account, or the app is gone." ;; esac
echo "  v$LIVE: $LIVE_MSG"
PREV="$(printf '%s' "$LIVE_MSG" | sed -nE 's/.*erawan ([0-9a-f]{7,40}).*/\1/p')"
if [ -n "$PREV" ]; then
  git cat-file -e "$PREV^{commit}" 2>/dev/null || die "The live version came from $PREV, which is not on erawan: someone deployed work that is not pushed. Stop and find out whose."
  git merge-base --is-ancestor "$PREV" HEAD || die "The live version ($PREV) is not in the history of $SHA: deploying would remove its work."
  RANGE="$PREV..HEAD"
  echo "  commits since: $(git rev-list --count "$RANGE")"
else
  RANGE=""
  echo "  ⚠ the live version's message names no commit (deployed by hand): cannot check it is in erawan, nor list its issues."
  if [ "${PIXELTEAM_DRY_RUN:-}" != 1 ] && [ "${PIXELTEAM_UNVERIFIED:-}" != 1 ]; then
    die "Compare that message with erawan's log; if erawan holds it, ask again with --unverified."
  fi
fi

ISSUES="$( { [ -n "$RANGE" ] && git log --format=%B "$RANGE" | sed -nE 's/^Issue: *(#[0-9]+.*)$/\1/p' | grep -oE '#[0-9]+'; printf '%s\n' ${PIXELTEAM_ISSUES:-}; } | grep -E '^#[0-9]+$' | sort -t'#' -k2 -n -u | tr '\n' ' ' | sed 's/ $//' || true)"
MIGRATIONS="$( [ -n "$RANGE" ] && git diff --name-only --diff-filter=A "$RANGE" -- workspace/backend/alembic/versions | xargs -n1 basename 2>/dev/null | tr '\n' ' ' | sed 's/ $//' || true)"
UPSTREAM="$( [ -n "$RANGE" ] && git log --format=%s "$RANGE" | grep -m1 -E '^Merge upstream' || true)"
echo "  issues: ${ISSUES:--}"
echo "  new migrations: ${MIGRATIONS:--}"
echo "  upstream merge: ${UPSTREAM:--}"

if [ "${PIXELTEAM_DRY_RUN:-}" = 1 ]; then
  R_action=dry-run R_sha="$SHA" R_live="$LIVE" R_issues="$ISSUES" R_migrations="$MIGRATIONS" R_upstream="$UPSTREAM" \
    result action sha live issues migrations upstream
  say "Dry run: nothing deployed."
  exit 0
fi

say "Assess"
erawan assess workspace

say "Deploy"
# A fresh context even when redeploying the same commit. Docker keys the
# Debian package layer on this file's contents (timestamps are insufficient).
python3 -I .github/scripts/stamp-workspace-packages.py
# The commit goes first: Erawan keeps about the first 500 characters of a
# message, and a long changelog cut the commit off v30's, which stopped the
# next deploy at "Live now".
erawan deploy workspace --name "$APP" -m "from pace6/openagents erawan $SHA · $PIXELTEAM_MESSAGE"
{ read -r NEW; read -r _; } < <(live)
[ "$NEW" != "$LIVE" ] || die "Still v$LIVE after the deploy: read the build log (erawan logs --build $APP)."

say "Waiting for $URL/ready (v$NEW)"
wait_ready || die "$URL/ready does not answer: look at the logs now; roll back if it does not come up."
echo "  ready; reading the first minutes of the log (counts only: this log is public)"
sleep 120
erawan logs "$APP" --tail 3000 > "$TMP/log.txt" 2>&1 || true
RAN="$(sed -nE 's/.*Running upgrade ([^,]+),.*/\1/p' "$TMP/log.txt" | tr '\n' ';' | sed 's/;$//; s/;/; /g')"
ERRORS="$(grep -cE '" 500 |Traceback' "$TMP/log.txt" || true)"
echo "  migrations run: ${RAN:--}"
echo "  500s and tracebacks so far: $ERRORS"

R_action=deploy R_new="$NEW" R_live="$LIVE" R_sha="$SHA" R_message="$PIXELTEAM_MESSAGE" R_issues="$ISSUES" \
  R_migrations="$MIGRATIONS" R_upstream="$UPSTREAM" R_ran="$RAN" R_errors="$ERRORS" \
  result action new live sha message issues migrations upstream ran errors
say "Live: v$NEW ($SHA)."
