#!/usr/bin/env bash
# Shared source-tree admission check; run from any directory in the repository.
set -euo pipefail
root="$(git rev-parse --show-toplevel)"
expected_link="$(printf %s ../frontend/node_modules | git -C "$root" hash-object --stdin)"
git -C "$root" ls-files --stage -z | (
  bad=0
  while IFS= read -r -d '' entry; do
    meta="${entry%%$'\t'*}"
    f="${entry#*$'\t'}"
    mode="${meta%% *}"
    oid="${meta#* }"
    oid="${oid%% *}"
    # The admin console shares the locked frontend dependencies. Only the
    # existing relative symlink is allowed, never an installed dependency tree.
    if [[ "$f" == xc/admin-console/node_modules && "$mode" == 120000 ]] &&
       [[ "$oid" == "$expected_link" ]]; then
      continue
    fi
    if [[ "$f" =~ (^|/)(node_modules|__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.vite|\.dart_tool|\.nox|\.tox|\.venv|\.gradle|\.codex-artifacts|test-results|playwright-report|chroma|chroma_db)(/|$) ]] ||
       [[ "$f" =~ (^|/)(\.DS_Store|Thumbs\.db|\.coverage)(/|$) ]] ||
       [[ "$f" =~ \.(pyc|pyo|tsbuildinfo|whl|dmg|msi|apk|ipa)$ ]] ||
       [[ "$f" =~ (^|/)\.nm- ]] ||
       [[ "$f" =~ ^(build|dist|xc/frontend/dist|xc/admin-console/dist|xc/templates/(admin-vue-dist|vue-dist|sunbird-vue-dist))(/|$) ]] ||
       [[ "$f" =~ login_out\.json$|\.der$|(^|/)vector_data/.*\.sqlite$ ]] ||
       [[ "$f" =~ ^(xc/)?test_reports(/|$) ]] ||
       { [[ "$f" =~ (^|/)\.env(\.|$)|(^|/)secret\.yaml$ ]] &&
         [[ "$f" != *.example && "$f" != xc/frontend/.env.generic && "$f" != xc/frontend/.env.minimal ]]; }; then
      printf 'Tracked path that must stay out of Git: %q\n' "$f" >&2
      bad=1
    fi
  done
  if (( bad )); then exit 1; fi
  echo 'Repo hygiene check passed.'
)
