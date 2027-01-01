#!/usr/bin/env bash
set -euo pipefail
umask 077

state="$HOME/.fleet-neon-smoke"
branch_file="$state/branch-id"
# The parent branch may hold another schema, so the tests get an empty database.
database=fleet_ci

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
    --data-urlencode "database_name=$database" \
    --data-urlencode 'role_name=neondb_owner' |
    jq -er '.uri | strings | select(length > 0)'
}

create_database() {
  local created id
  # Neon refuses changes while the new branch is still starting.
  created=$(neon_api "branches/$1/databases" --retry 12 --retry-delay 5 --retry-all-errors \
    --header 'Content-Type: application/json' \
    --data "{\"database\": {\"name\": \"$database\", \"owner_name\": \"neondb_owner\"}}")
  for id in $(jq -r '.operations[].id' <<<"$created"); do
    for _ in {1..30}; do
      [[ $(neon_api "operations/$id" | jq -r '.operation.status') == finished ]] && break
      sleep 2
    done
  done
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
  create_database "$branch_id"
  connection_uri "$branch_id" false > "$state/direct-url"
  connection_uri "$branch_id" true > "$state/pooled-url"
}

verify() {
  export FLEET_DATABASE_DIRECT_URL FLEET_DATABASE_URL
  FLEET_DATABASE_DIRECT_URL=$(<"$state/direct-url")
  FLEET_DATABASE_URL=$(<"$state/pooled-url")
  local report="$PWD/test-results/neon.xml"
  local result=0
  cd backend
  uv run --locked alembic upgrade head
  # The branch is disposable, so global project cleanup cannot touch shared rows.
  FLEET_TEST_ISOLATED_DB=1 uv run --locked pytest -q -rs \
    tests/test_concurrency_db.py tests/test_projects_db.py \
    tests/test_optimization.py::test_a_run_becomes_the_version_chats_use \
    tests/test_optimization.py::test_cancelling_a_run \
    --durations=10 -o junit_family=xunit1 --junitxml "$state/results.xml" || result=$?
  uv run --locked python - "$state/results.xml" "$report" <<'PY'
import sys
from pathlib import Path
from xml.etree import ElementTree

# Failure details can contain a connection URI. Publish only test identity, status and timing.
tree = ElementTree.parse(sys.argv[1])
for case in tree.iter("testcase"):
    for detail in case:
        detail.clear()
Path(sys.argv[2]).parent.mkdir(exist_ok=True)
tree.write(sys.argv[2], encoding="utf-8")
if tree.find(".//skipped") is not None:
    sys.exit("Neon smoke tests must run without skips")
PY
  return "$result"
}

cleanup() {
  if [[ ! -s "$branch_file" ]]; then
    return
  fi
  local branch_id
  branch_id=$(<"$branch_file")
  neon_api "branches/$branch_id" --request DELETE --output /dev/null
  printf 'Deleted Neon branch %s\n' "$branch_id"
  rm -f "$state/results.xml" "$branch_file" "$state/direct-url" "$state/pooled-url"
}

case "${1:-}" in
  provision) provision ;;
  verify) verify ;;
  cleanup) cleanup ;;
  *) printf 'Usage: %s {provision|verify|cleanup}\n' "$0" >&2; exit 2 ;;
esac
