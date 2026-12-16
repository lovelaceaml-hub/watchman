#!/bin/bash
# Bring the checkouts on this Mac up to date with GitHub, only where that is safe.
# Fast-forwards a checkout when it is on its default branch with nothing unsaved.
# Everything else is listed and left alone. It never merges, stashes or restarts a job.
#   scripts/update-projects.sh            update
#   scripts/update-projects.sh --dry-run  only say what would change
set -uo pipefail
dry=""; [ "${1:-}" = "--dry-run" ] && dry=1
config="$(cd "$(dirname "$0")/.." && pwd)/config.json"

update() {
  local repo="$1" name branch main behind
  [ -d "$repo/.git" ] && [ ! -L "$repo" ] || return 0
  name="$(basename "$repo")"
  git -C "$repo" fetch --quiet 2>/dev/null || { echo "skipped  $name: could not reach GitHub"; return 0; }
  behind="$(git -C "$repo" rev-list --count 'HEAD..@{u}' 2>/dev/null || echo 0)"
  [ "$behind" -gt 0 ] || return 0
  branch="$(git -C "$repo" branch --show-current)"
  main="$(git -C "$repo" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null)"; main="${main#origin/}"
  if [ "$branch" != "${main:-main}" ]; then echo "skipped  $name: on branch $branch"; return 0; fi
  if [ -n "$(git -C "$repo" status --porcelain)" ]; then echo "skipped  $name: has unsaved changes"; return 0; fi
  if [ -n "$dry" ]; then echo "would update  $name ($behind)"; return 0; fi
  if git -C "$repo" merge --ff-only --quiet '@{u}' >/dev/null 2>&1; then echo "updated  $name ($behind)"
  else echo "skipped  $name: needs a real merge"; fi
}

for repo in "$HOME"/Projects/*; do update "$repo"; done
/usr/bin/python3 -c 'import json,sys; print("\n".join(json.load(open(sys.argv[1])).get("extra_repos", [])))' "$config" |
  while IFS= read -r extra; do update "$HOME/$extra"; done
