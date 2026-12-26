#!/bin/bash
# Leak gate: gitleaks over the new commits, and a grep of the added lines for private
# infrastructure. The private patterns come from the secret LEAK_PATTERNS (one extended regex per
# line), so the list itself is not public. Without the secret (forks) that part is skipped.
# usage: leak-gate.sh <before-sha or empty> <sha> <pr-base-sha or empty>
set -euo pipefail
before=${1:-} sha=$2 prbase=${3:-}
zero=0000000000000000000000000000000000000000
empty_tree=4b825dc642cb6eb9a060e54bf8d69288fbee4904

base=""
if [ -n "$prbase" ]; then
  base=$(git merge-base "$prbase" "$sha" 2>/dev/null || true)
elif [ -n "$before" ] && [ "$before" != "$zero" ] && git cat-file -e "$before^{commit}" 2>/dev/null; then
  base=$before
elif git rev-parse -q --verify refs/remotes/origin/main >/dev/null; then
  # New branch or tag, or a forced push: compare to main.
  base=$(git merge-base refs/remotes/origin/main "$sha" 2>/dev/null || true)
fi
if [ -n "$base" ]; then
  range="$base..$sha"; diffbase=$base
else
  echo "No base commit found: scanning the whole history."
  range="$sha"; diffbase=$empty_tree
fi
echo "Range: $range"

status=0

echo "== gitleaks =="
if ! gitleaks git --redact --no-banner --log-opts="$range" .; then
  echo "LEAK GATE: gitleaks found a secret in the commits of this push." >&2
  status=1
fi

echo "== private infrastructure patterns =="
if [ -z "${LEAK_PATTERNS:-}" ]; then
  echo "LEAK_PATTERNS is not set: pattern check skipped."
else
  patterns=$(mktemp) hits=$(mktemp)
  printf '%s\n' "$LEAK_PATTERNS" | grep -v '^[[:space:]]*$' > "$patterns"
  git diff --name-only --diff-filter=AMR "$diffbase" "$sha" | while IFS= read -r f; do
    n=$(git diff -U0 --no-color "$diffbase" "$sha" -- "$f" | grep -E '^\+[^+]|^\+$' \
      | grep -c -E -f "$patterns" || true)
    if [ "${n:-0}" -gt 0 ]; then
      echo "$f"
    fi
  done > "$hits"
  if [ -s "$hits" ]; then
    # only the file names: the log is public
    cat "$hits"
    echo "LEAK GATE: added lines in these files match a private pattern." >&2
    status=1
  fi
  rm -f "$patterns" "$hits"
fi
exit $status
