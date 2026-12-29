#!/usr/bin/env bash
set -euo pipefail
umask 077

state="$HOME/.fleet-neon-smoke"
branch_file="$state/branch-id"

neon_api() {
  : "${NEON_CI_API_KEY:?Missing neon-ci API key}"
  : "${NEON_CI_PROJECT_ID:?Missing neon-ci project ID}"
  local path=$1
  shift
  curl --fail --silent --show-error --max-time 30 \
    --header "Authorization: Bearer $NEON_CI_API_KEY" \
    "$@" "https://console.neon.tech/api/v2/projects/$NEON_CI_PROJECT_ID/$path"
}

connection_uri() {
  neon_api connection_uri --get \
    --data-urlencode "branch_id=$1" \
    --data-urlencode "pooled=$2" \
    --data-urlencode 'database_name=neondb' \
    --data-urlencode 'role_name=neondb_owner' |
    jq -er '.uri | strings | select(length > 0)'
}

provision() {
  : "${NEON_CI_PARENT_BRANCH_ID:?Missing neon-ci parent branch ID}"
  : "${CIRCLE_WORKFLOW_JOB_ID:?Missing CircleCI job ID}"
  local name="ci-$CIRCLE_WORKFLOW_JOB_ID"
  local expires_at payload branch_id
  expires_at=$(date -u --date='+1 hour' +'%Y-%m-%dT%H:%M:%SZ')
  payload=$(jq -n --arg name "$name" --arg parent "$NEON_CI_PARENT_BRANCH_ID" \
    --arg expires "$expires_at" \
    '{branch: {name: $name, parent_id: $parent, expires_at: $expires}, endpoints: [{type: "read_write"}]}')
  mkdir -p "$state"
  branch_id=$(neon_api branches --header 'Content-Type: application/json' \
    --data "$payload" | jq -er '.branch.id | select(test("^br-[a-z0-9-]+$"))')
  printf '%s\n' "$branch_id" > "$branch_file"
  printf 'Created Neon branch %s\n' "$branch_id"
  connection_uri "$branch_id" false > "$state/direct-url"
  connection_uri "$branch_id" true > "$state/pooled-url"
}

verify() {
  export FLEET_DATABASE_DIRECT_URL FLEET_DATABASE_URL
  FLEET_DATABASE_DIRECT_URL=$(<"$state/direct-url")
  FLEET_DATABASE_URL=$(<"$state/pooled-url")
  cd backend
  uv run --locked alembic upgrade head
  # The branch is disposable, so global project cleanup cannot touch shared rows.
  FLEET_TEST_ISOLATED_DB=1 uv run --locked pytest -q -rs tests/test_phase1_locking.py \
    tests/test_maintenance.py tests/test_db_schema.py tests/test_user_accounts_db.py \
    tests/optimization/test_optimize_runs.py \
    tests/api/test_projects.py tests/api/test_multi_user_isolation.py \
    "tests/api/test_sessions.py::test_two_project_sessions" \
    --junitxml "$state/results.xml"
  uv run --locked python - "$state/results.xml" <<'PY'
import sys
from xml.etree import ElementTree

if ElementTree.parse(sys.argv[1]).find(".//skipped") is not None:
    sys.exit("Neon smoke tests must run without skips")
PY
}

cleanup() {
  if [[ ! -s "$branch_file" ]]; then
    return
  fi
  local branch_id
  branch_id=$(<"$branch_file")
  neon_api "branches/$branch_id" --request DELETE --output /dev/null
  printf 'Deleted Neon branch %s\n' "$branch_id"
  rm -f "$branch_file" "$state/direct-url" "$state/pooled-url"
}

case "${1:-}" in
  provision) provision ;;
  verify) verify ;;
  cleanup) cleanup ;;
  *) printf 'Usage: %s {provision|verify|cleanup}\n' "$0" >&2; exit 2 ;;
esac
