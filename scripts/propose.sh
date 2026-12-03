#!/bin/sh
# Opens (or updates) one pull request per proposal of scripts/upstream.py
# check, on the branch upstream/<component>. Patch and minor updates get
# auto-merge (they change only pins.env, which has no code owner, so CI is
# their only gate); a new major version or series waits for a review.
#   propose.sh <proposals.json>
# Needs GH_TOKEN (a GitHub App's: pull requests opened with GITHUB_TOKEN
# don't run CI) and a checkout that can push with it.
set -eu
proposals=$1
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
git fetch -q origin main

n=$(jq length "$proposals")
i=0
while [ "$i" -lt "$n" ]; do
  p=$(jq -c ".[$i]" "$proposals")
  i=$((i + 1))
  c=$(echo "$p" | jq -r .component)
  from=$(echo "$p" | jq -r .from)
  to=$(echo "$p" | jq -r .to)
  review=$(echo "$p" | jq -r .review)
  published=$(echo "$p" | jq -r .published)
  branch="upstream/$c"
  title="Update $c to $to"

  pr=$(gh pr list --head "$branch" --state open --json number,title --jq '.[0] | select(. != null) | "\(.number) \(.title)"')
  if [ "${pr#* }" = "$title" ]; then
    echo "$title: already proposed in #${pr%% *}"
    continue
  fi

  git checkout -q -B "$branch" origin/main
  echo "$p" | jq -r '.changes | to_entries[] | "\(.key)=\(.value)"' | while IFS== read -r k v; do
    sed -i "s/^$k=.*/$k=$v/" pins.env
  done
  python3 scripts/upstream.py validate
  git commit -q -am "$title"
  git push -q -f origin "$branch"

  if [ "$review" = true ]; then
    gate="A new major version or series: **needs a review** (build changes are likely), so this one doesn't merge by itself."
  else
    gate="Merges by itself once CI (build and smoke tests on both architectures) passes; the merge releases the tools that use it."
  fi
  body="$c $from → $to, published $published (older than the cooldown in scripts/upstream.py).

Its signature is checked against the key pinned in keys/ when CI fetches it.

$gate"
  if [ -n "$pr" ]; then
    gh pr edit "${pr%% *}" --title "$title" --body "$body"
    num=${pr%% *}
  else
    num=$(gh pr create --base main --head "$branch" --title "$title" --body "$body" | sed 's|.*/||')
  fi
  if [ "$review" = false ]; then
    gh pr merge "$num" --auto --squash
  fi
  echo "$title: #$num"
done
git checkout -q -
