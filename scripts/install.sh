#!/bin/bash
# Install (or reinstall) the Watchman morning check.
# Safe to run more than once.
set -euo pipefail

LABEL="com.anthony.watchman"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

echo "Installing the Watchman morning check..."

# Make sure it actually runs before scheduling it.
mkdir -p "$ROOT/data"
if ! /usr/bin/python3 "$ROOT/watchman.py" --dry-run >/dev/null 2>&1; then
  echo "It did not run cleanly, so nothing was scheduled. Run this to see why:"
  echo "  /usr/bin/python3 $ROOT/watchman.py --dry-run"
  exit 1
fi
echo "  ✓ the check runs"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
cp "$ROOT/launchagent/$LABEL.plist" "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "  ✓ scheduled for 3:00 and 8:00 every morning"

if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  echo
  echo "Done. From now on you will only hear from Watchman when something needs you."
  echo "To see the current state any time:  /usr/bin/python3 $ROOT/watchman.py --report"
else
  echo "The schedule did not load. Try again, or run the command above by hand."
  exit 1
fi
