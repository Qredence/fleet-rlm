"""Create an expiring Neon branch of main for day-to-day development.

Run `make neon-branch` from the repository root. See
docs/runbooks/operating-fleet-rlm.md#develop-on-a-neon-branch.
"""

import argparse
import json
import secrets
import tempfile
from contextlib import chdir
from datetime import UTC, datetime, timedelta

from dotenv import dotenv_values
from rehearse_roles import BACKEND, REFERENCE, checked, endpoints, neon, require

ENV_FILE = BACKEND / ".env.branch"
STORAGE_NAMES = {
    "AWS_ACCESS_KEY_ID": "FLEET_S3_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY": "FLEET_S3_SECRET_ACCESS_KEY",
    "AWS_ENDPOINT_URL_S3": "FLEET_S3_ENDPOINT_URL",
    "AWS_REGION": "FLEET_S3_REGION",
}


def create_branch(days):
    name = f"fleet-dev-{secrets.token_hex(3)}"
    expiry = datetime.now(UTC) + timedelta(days=days)
    neon(
        "branches",
        "create",
        "--parent",
        REFERENCE,
        "--name",
        name,
        "--expires-at",
        expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "--no-secrets",
    )
    branch = json.loads(neon("branches", "get", name, "-o", "json"))
    require(
        branch.get("parent_id") == REFERENCE
        and not branch["default"]
        and not branch["protected"]
        and branch.get("expires_at"),
        "Expected an expiring, unprotected child of main",
    )
    return branch


def storage_values(branch_id):
    """The branch's own S3 endpoint and keys, under the names Fleet reads."""
    # The CLI reads --file relative to the current directory, even an absolute path.
    with (
        tempfile.TemporaryDirectory(prefix="fleet-neon-") as directory,
        chdir(directory),
    ):
        neon(
            "env",
            "pull",
            "--branch",
            branch_id,
            "--service",
            "object-storage",
            "--file",
            "storage.env",
        )
        values = dotenv_values("storage.env")
    require(
        all(values.get(name) for name in STORAGE_NAMES),
        "Neon returned no storage credential",
    )
    return {fleet: values[name] for name, fleet in STORAGE_NAMES.items()}


def detach_sandboxes(url, branch_id):
    """Forget main's live sandboxes: deleting a copied thread would delete them."""
    with checked(url, branch_id) as connection:
        return connection.execute(
            "UPDATE public.sessions SET daytona_sandbox_id = NULL, "
            "pending_sandbox_name = NULL, sandbox_user_id = NULL, "
            "sandbox_needs_cleanup = false "
            "WHERE daytona_sandbox_id IS NOT NULL OR pending_sandbox_name IS NOT NULL"
        ).rowcount


def write_env(branch, values):
    ENV_FILE.unlink(missing_ok=True)
    ENV_FILE.touch(mode=0o600)
    header = f"# Neon branch {branch['name']} ({branch['id']}), expires {branch['expires_at']}"
    lines = [header, *(f"{name}='{value}'" for name, value in values.items())]
    ENV_FILE.write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7, help="Days until it expires.")
    days = parser.parse_args().days

    branch = create_branch(days)
    print(f"Created branch {branch['name']} ({branch['id']})", flush=True)
    direct, pooled = (
        url.update_query_dict({"sslmode": "require"})
        for url in endpoints(branch["id"], "app_migrator", "app_runtime")
    )
    with checked(pooled, branch["id"]):
        pass
    detached = detach_sandboxes(direct, branch["id"])
    # Written last: a branch that still names main's sandboxes is never made usable.
    write_env(
        branch,
        {
            "FLEET_DATABASE_URL": pooled.render_as_string(hide_password=False),
            "FLEET_DATABASE_DIRECT_URL": direct.render_as_string(hide_password=False),
            **storage_values(branch["id"]),
        },
    )
    print(f"Unlinked sandboxes from {detached} copied threads")
    print(f"Wrote {ENV_FILE}. Start on it with: make dev-backend BRANCH=1")


if __name__ == "__main__":
    main()
