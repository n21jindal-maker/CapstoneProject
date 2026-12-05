#!/usr/bin/env bash
# Restore data/groww_loop.db and chroma_db from the newest unexpired `app-state` artifact when the
# cache restore left no database (GitHub evicts caches unused for 7 days). Used by both workflows
# (weekly-ingestion.yml and weekly-pulse.yml). Needs GH_TOKEN and GITHUB_REPOSITORY; a no-op when the
# database is already there. Exits 0 either way: whether to continue empty is the caller's decision.
set -euo pipefail

if [ -f data/groww_loop.db ]; then
  echo "State already restored from the cache."
  exit 0
fi

id=$(gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts?name=app-state&per_page=30" \
  --jq '[.artifacts[] | select(.expired == false)] | sort_by(.created_at) | last | .id // empty')

if [ -z "${id}" ]; then
  echo "No cache and no app-state artifact: there is no saved state."
  exit 0
fi

echo "Cache miss: restoring state from artifact ${id}"
gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/${id}/zip" > app-state.zip
unzip -q -o app-state.zip -d .
rm -f app-state.zip
