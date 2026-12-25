#!/bin/bash
#
# Install the vid2lang worker LaunchAgent so the queue is drained at login and
# after a reboot.
#
# There is no port to look for, so the stacking check looks for a worker
# process started from this repository instead. TWO WORKERS BOTH CLAIMING TASKS
# IS THE ONE FAILURE MODE THAT COSTS MONEY — the claim is transactional so they
# would not run the same task twice, but they would both pick up paid work at
# twice the rate nobody is watching.
#
# It refuses rather than stacking, and it checks what the daemon needs before
# installing rather than after: a worker that starts and then parks everything
# is worse than one that will not install.
set -euo pipefail

LABEL="com.example.vid2lang-worker"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENT_DIR="$HOME/Library/LaunchAgents"
AGENT="$AGENT_DIR/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs/vid2lang"
TEMPLATE="$REPO/worker/launchd/com.example.vid2lang-worker.plist.template"
PYTHON="$REPO/worker/.venv/bin/python"

die() { printf 'install-agent: %s\n' "$1" >&2; exit 1; }
warn() { printf 'install-agent: WARNING: %s\n' "$1" >&2; }

# --- refuse to touch anything while a worker is running -----------------------

if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  die "$LABEL is already loaded. Run scripts/uninstall-agent.sh first."
fi

if pgrep -f "$REPO/worker" >/dev/null 2>&1; then
  die "a process is already running from $REPO/worker. Stop it first — two workers both claiming tasks would take paid work at twice the rate."
fi

# --- what the template cannot know --------------------------------------------

[ -x "$PYTHON" ] ||
  die "no interpreter at $PYTHON. Run \`uv sync\` in worker/ first."

"$PYTHON" -c 'import vid2lang_worker' 2>/dev/null ||
  die "$PYTHON cannot import vid2lang_worker. Run \`uv pip install -e '.[dev,firestore,transcript]'\` in worker/."

# --- preconditions, checked before installing rather than discovered after -----
#
# Each of these is something the worker needs to do its job and cannot fix for
# itself. A daemon that comes up and parks every task with the same error is
# harder to diagnose than one that refused to install and said why.

[ -f "$HOME/.config/vid2lang/secrets.env" ] ||
  die "no secrets at ~/.config/vid2lang/secrets.env. The worker cannot call any engine without it."

"$PYTHON" - <<'PRECHECK' || die "the worker cannot run with this configuration; \`uv run vid2lang-worker doctor\` in worker/ explains it"
import sys

from vid2lang_worker.config import load

# `problems` and `can_claim_tasks` are properties, not methods. The first draft
# of this guarded with `callable(...)` in case they were either — which meant it
# silently checked nothing and reported success. A precondition that cannot fail
# is not a precondition, and hedging about an API is how you write one.
config = load()

if not config.can_claim_tasks:
    print("  no Firestore credentials; there is no queue to read", file=sys.stderr)
    sys.exit(1)

# Reported, not fatal beyond the floor above: a missing Twelve Labs key means
# Arm B parks, which is a real limitation and not a reason to refuse the two
# arms that do work.
for problem in config.problems:
    print(f"  {problem}", file=sys.stderr)
PRECHECK

command -v ffmpeg >/dev/null 2>&1 ||
  warn "ffmpeg is not on PATH. Motion classification and audio extraction will fail; every other task still runs."

# The Drive token. A warning rather than a refusal: Drive is a copy of a copy
# and the worker is useful without it, but a token that no longer refreshes
# means every Drive sync parks with an auth error and nobody looks at the logs.
if command -v gog >/dev/null 2>&1; then
  gog auth list >/dev/null 2>&1 ||
    warn "gog is installed but \`gog auth list\` failed. Drive sync will park every copy until the token is refreshed."
else
  warn "gog is not on PATH. Drive sync will not work; reports are still written and mirrored."
fi

# --- render, check, install ---------------------------------------------------

[ -f "$TEMPLATE" ] || die "no template at $TEMPLATE"

TMP="$(mktemp -t vid2lang-plist)"
trap 'rm -f "$TMP"' EXIT

sed \
  -e "s|{{LABEL}}|$LABEL|g" \
  -e "s|{{PYTHON}}|$PYTHON|g" \
  -e "s|{{REPO}}|$REPO|g" \
  -e "s|{{LOG_DIR}}|$LOG_DIR|g" \
  -e "s|{{HOME}}|$HOME|g" \
  "$TEMPLATE" > "$TMP"

# `{{NAME}}` specifically, not any `{{`: the template's own comment explains that
# install-agent.sh renders "the {{...}} values", and matching that prose made this
# refuse a correctly rendered file while printing an empty list of what was wrong.
LEFTOVER="$(grep -o '{{[A-Z_][A-Z_]*}}' "$TMP" | sort -u | tr '\n' ' ' || true)"
[ -z "$LEFTOVER" ] ||
  die "the rendered plist still has placeholders in it: $LEFTOVER"

plutil -lint "$TMP" >/dev/null || die "the rendered plist is not valid. This is a bug in the template."

# The one flag that must never be there, checked in the arguments rather than in
# the file. `grep -- --drain "$TMP"` was the first version and it refused every
# install — because the template's own comment explains at length why --drain
# must never appear, and a grep cannot tell a warning about a thing from the
# thing. `plutil -extract` reads what launchd will actually execute.
ARGV="$(plutil -extract ProgramArguments json -o - "$TMP")"
case "$ARGV" in
  *--drain*)
    die "ProgramArguments contains --drain. That flag claims work held back because it costs money; a supervised daemon must never carry it."
    ;;
esac
case "$ARGV" in
  *'"run"'*) ;;
  *) die "ProgramArguments does not invoke \`run\`: $ARGV" ;;
esac

mkdir -p "$LOG_DIR" "$AGENT_DIR"
cp "$TMP" "$AGENT"

launchctl bootstrap "gui/$(id -u)" "$AGENT"

cat <<EOF

Installed $LABEL.

  agent    $AGENT
  python   $PYTHON
  repo     $REPO
  logs     $LOG_DIR/worker.log  (stdout and stderr together; the worker logs to stderr)

Check that it came up:

  launchctl print gui/$(id -u)/$LABEL | head -20
  tail -f $LOG_DIR/worker.log

To remove it again: scripts/uninstall-agent.sh
EOF
