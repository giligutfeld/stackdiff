#!/usr/bin/env bash
# Create or update the single stackdiff comment on a pull request.
# Pull requests from forks get a read-only token, so failing to comment is only a warning.
set -uo pipefail

warn() {
  echo "::warning::stackdiff could not comment on the pull request ($1); the report is in the job summary"
  exit 0
}

id=$(gh api --paginate "repos/$REPO/issues/$NUMBER/comments" \
  --jq '.[] | select(.user.type == "Bot" and (.body | startswith("<!-- stackdiff -->"))) | .id' | head -n 1) \
  || warn "listing comments failed"
if [ -n "$id" ]; then
  gh api --method PATCH "repos/$REPO/issues/comments/$id" -F "body=@$REPORT" --silent || warn "update failed"
else
  gh api --method POST "repos/$REPO/issues/$NUMBER/comments" -F "body=@$REPORT" --silent || warn "create failed"
fi
