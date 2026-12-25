#!/bin/bash
#
# Remove the vid2lang worker LaunchAgent. Leaves the config, the secrets, the
# report mirror and the logs alone: this uninstalls the supervision, not the
# archive.
set -euo pipefail

LABEL="com.example.vid2lang-worker"
AGENT="$HOME/Library/LaunchAgents/$LABEL.plist"

WAS_LOADED=no
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "gui/$(id -u)/$LABEL"
  WAS_LOADED=yes
  # `bootout` returns before launchd has finished tearing the job down, and the
  # install script refuses while a job is loaded — so running uninstall then
  # install in one breath fails with "already loaded" about a job that is on its
  # way out. Wait for it rather than leaving the next command to lose a race.
  for _ in $(seq 1 50); do
    launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
    sleep 0.2
  done
  echo "booted out $LABEL"
else
  echo "$LABEL was not loaded"
fi

if [ -f "$AGENT" ]; then
  rm "$AGENT"
  echo "removed $AGENT"
else
  echo "no agent file at $AGENT"
fi

if [ "$WAS_LOADED" = yes ]; then
  echo
  echo "Nothing is claiming the queue now. Jobs submitted from the web app will"
  echo "get their Gemini analysis and then wait: no transcript, no PDF, no Drive"
  echo "copy, and no message on the page saying why."
fi

cat <<EOF

Left in place, on purpose:
  ~/.config/vid2lang/       secrets and service account
  ~/vid2lang/               the report mirror and the migration journal
  ~/Library/Logs/vid2lang/  logs

To run a single pass by hand instead:
  cd worker && uv run vid2lang-worker run --once
EOF
