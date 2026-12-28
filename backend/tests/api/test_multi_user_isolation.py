"""Multi-user isolation matrix (Alice vs. Bob vs. Admin Carol).

Offline cases exercise edge access, router authorization, redaction, fallback, and semaphore
ordering without Postgres. Isolated-Postgres cases (`workspace_api`) verify real SQL
`project_members` joins, cross-tenant `404`/`403`/`409` ordering, single-row deletes, and the
advisory-locked per-user turn cap when `FLEET_TEST_ISOLATED_DB=1`.
"""

from __future__ import annotations

import hashlib
from dataclasses import is_dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from dspy.lm15 import BillingError
from pydantic import SecretStr

from fleet_rlm import api, db, llm
from fleet_rlm.auth import ADMIN_TOKEN_USER_ID, AuthError, Principal
from fleet_rlm.http import chat as http_chat
from fleet_rlm.http import models as http_models
from fleet_rlm.http.turn import memories as turn_memories
from fleet_rlm.http.turn import state as turn_state

ALICE = Principal(user_id="neon:alice", is_admin=False, auth_kind="neon_jwt", email="a@test")
BOB = Principal(user_id="neon:bob", is_admin=False, auth_kind="neon_jwt", email="b@test")
CAROL = Principal(user_id="neon:carol", is_admin=True, auth_kind="neon_jwt", email="c@test")

ALICE_AUTH = {"Authorization": "Bearer jwt-alice"}
BOB_AUTH = {"Authorization": "Bearer jwt-bob"}
CAROL_AUTH = {"Authorization": "Bearer jwt-carol"}
ADMIN_TOKEN = "break-glass-admin"
ADMIN_TOKEN_AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


class _FakeVerifier:
    def __init__(self, mapping: dict[str, Principal]) -> None:
        self._mapping = mapping

    async def verify(self, token: str) -> Principal:
        if token in self._mapping:
            return self._mapping[token]
        raise AuthError(401, "Invalid bearer token")


def _enable_neon_auth(runtime, *, admin_token: str | None = ADMIN_TOKEN) -> None:
    neon_settings = runtime.settings.model_copy(
        update={
            "api_bearer_token": None,
            "provider_admin_token": SecretStr(admin_token) if admin_token else None,
            "neon_auth_base_url": "https://auth.example.neon.tech/neondb/auth",
            "neon_auth_jwks_url": "https://auth.example.neon.tech/neondb/auth/.well-known/jwks.json",
            "admin_user_ids": frozenset({CAROL.user_id}),
        }
    )
    updates = {
        "settings": neon_settings,
        "auth_verifier": _FakeVerifier(
            {
                "jwt-alice": ALICE,
                "jwt-bob": BOB,
                "jwt-carol": CAROL,
            }
        ),
    }
    api.app.state.runtime = (
        replace(runtime, **updates)
        if is_dataclass(runtime) and not isinstance(runtime, type)
        else SimpleNamespace(**(vars(runtime) | updates))
    )


async def test_offline_admin_token_cannot_create_or_see_projects(offline):
    _enable_neon_auth(api.app.state.runtime)
    client = offline.client

    listed = await client.get("/api/projects", headers=ADMIN_TOKEN_AUTH)
    assert listed.status_code == 200
    assert listed.json() == []

    created = await client.post(
        "/api/projects", json={"name": "Forbidden"}, headers=ADMIN_TOKEN_AUTH
    )
    assert created.status_code == 403

    me = (await client.get("/api/auth/me", headers=ADMIN_TOKEN_AUTH)).json()
    assert me["user_id"] == ADMIN_TOKEN_USER_ID
    assert me["is_admin"] is True


async def test_offline_saved_trace_links_follow_the_current_role(offline):
    _enable_neon_auth(api.app.state.runtime)
    for member in (ALICE, CAROL):
        offline.store.add(
            db.ProjectMember(
                project_id=offline.store.project_id, user_id=member.user_id, role="owner"
            )
        )
    details = {"type": "data-turn-details", "data": {"trace_url": "https://mlflow.internal/t"}}
    offline.store.ui_messages_by_session[offline.store.session_id] = [
        {"id": "r1", "role": "assistant", "parts": [details]}
    ]
    for headers, expected in ((ALICE_AUTH, None), (CAROL_AUTH, "https://mlflow.internal/t")):
        messages = (await offline.client.get(f"{offline.base}/messages", headers=headers)).json()
        assert messages[0]["parts"][0]["data"]["trace_url"] == expected


async def test_offline_revoked_global_memory_is_hidden_when_its_turn_is_refined(
    offline, monkeypatch
):
    _enable_neon_auth(api.app.state.runtime)
    run = db.Run(id=uuid4(), status="completed", prompt="Reconcile", ui_parts=[])
    memory = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="global",
        origin_session_id=offline.store.session_id,
        origin_run_id=run.id,
        content="Withdrawn procedure",
        approved=False,
    )
    offline.store.add(memory)
    monkeypatch.setattr(db, "get_turn_for_refinement", AsyncMock(return_value=(run, memory)))
    source = {"session_id": str(offline.store.session_id), "run_id": str(run.id)}

    async def refine(headers):
        return await offline.client.post("/api/memories", json=source, headers=headers)

    assert (await refine(ALICE_AUTH)).status_code == 404
    assert (await refine(CAROL_AUTH)).json()["memory"]["content"] == "Withdrawn procedure"
    memory.approved = True
    assert (await refine(ALICE_AUTH)).status_code == 200


async def test_offline_non_admin_gates_on_providers_optimize_settings_and_skills(
    offline, monkeypatch
):
    _enable_neon_auth(api.app.state.runtime)
    monkeypatch.setattr(db, "fail_silent_optimizations", AsyncMock(return_value=0))
    client = offline.client

    # Providers & Optimize are admin-only across all methods.
    for path in ("/api/providers", "/api/optimize"):
        assert (await client.get(path, headers=ALICE_AUTH)).status_code == 403
        assert (await client.get(path, headers=CAROL_AUTH)).status_code == 200

    # Settings GET returns status=None for non-admins; PATCH/DELETE return 403.
    alice_settings = await client.get("/api/settings", headers=ALICE_AUTH)
    assert alice_settings.status_code == 200
    assert alice_settings.json()["status"] is None
    assert (
        await client.patch("/api/settings", json={"rlm_max_iters": 10}, headers=ALICE_AUTH)
    ).status_code == 403
    assert (await client.delete("/api/settings", headers=ALICE_AUTH)).status_code == 403

    # Global skill install/delete are admin-only; global install rejects before touching S3.
    offline.storage.download.reset_mock()
    resp = await client.post(
        "/api/skills",
        headers=ALICE_AUTH,
        json={
            "session_id": str(offline.store.session_id),
            "path": "artifacts/x/SKILL.md",
            "sha256": "0" * 64,
            "scope": "global",
        },
    )
    assert resp.status_code == 403
    offline.storage.download.assert_not_awaited()
    assert (await client.delete("/api/skills/anything", headers=ALICE_AUTH)).status_code == 403


async def test_offline_skills_no_squatting_and_single_row_global_delete(offline):
    _enable_neon_auth(api.app.state.runtime)
    # Seed Alice's project + session + skill artifact.
    alice_project = db.Project(
        id=uuid4(),
        name="Alice private",
        revision=0,
        instructions="",
        skill_allowlist=None,
        default_pins=[],
        policy_version=0,
        created_at=datetime.now(UTC),
    )
    alice_session = db.Session(
        id=uuid4(),
        project_id=alice_project.id,
        title="Alice thread",
        deleting=False,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    offline.store.add(alice_project)
    offline.store.add(db.ProjectMember(project_id=alice_project.id, user_id=ALICE.user_id))
    offline.store.add(alice_session)

    private_md = b"---\nname: shared-name\ndescription: Alice private\n---\nSecret.\n"
    global_md = b"---\nname: shared-name\ndescription: Global official\n---\nPublic.\n"
    carol_project = db.Project(
        id=uuid4(),
        name="Carol",
        revision=0,
        instructions="",
        skill_allowlist=None,
        default_pins=[],
        policy_version=0,
        created_at=datetime.now(UTC),
    )
    carol_session = db.Session(
        id=uuid4(),
        project_id=carol_project.id,
        title="Carol thread",
        deleting=False,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    offline.store.add(carol_project)
    offline.store.add(db.ProjectMember(project_id=carol_project.id, user_id=CAROL.user_id))
    offline.store.add(carol_session)

    alice_art = offline.storage.objects
    stored_alice = db.StoredObject(
        key=f"objects/{uuid4()}",
        sha256=hashlib.sha256(private_md).hexdigest(),
        size_bytes=len(private_md),
    )
    alice_art[stored_alice.key] = private_md
    offline.store.publish_file(
        alice_session.id, db.StagedFile("artifacts/shared/SKILL.md", "artifact", stored_alice)
    )
    stored_carol = db.StoredObject(
        key=f"objects/{uuid4()}",
        sha256=hashlib.sha256(global_md).hexdigest(),
        size_bytes=len(global_md),
    )
    alice_art[stored_carol.key] = global_md
    offline.store.publish_file(
        carol_session.id, db.StagedFile("artifacts/shared/SKILL.md", "artifact", stored_carol)
    )

    # Alice installs private project Skill.
    assert (
        await offline.client.post(
            "/api/skills",
            headers=ALICE_AUTH,
            json={
                "session_id": str(alice_session.id),
                "path": "artifacts/shared/SKILL.md",
                "sha256": stored_alice.sha256,
                "scope": "project",
            },
        )
    ).status_code == 201

    # Bob and even admin Carol cannot read Alice's private project Skill list/body.
    assert (
        await offline.client.get(
            "/api/skills", params={"project_id": str(alice_project.id)}, headers=BOB_AUTH
        )
    ).status_code == 404
    assert (
        await offline.client.get(
            "/api/skills/shared-name",
            params={"project_id": str(alice_project.id)},
            headers=CAROL_AUTH,
        )
    ).status_code == 404

    # Carol can still install global Skill with same name (no squatting!).
    assert (
        await offline.client.post(
            "/api/skills",
            headers=CAROL_AUTH,
            json={
                "session_id": str(carol_session.id),
                "path": "artifacts/shared/SKILL.md",
                "sha256": stored_carol.sha256,
                "scope": "global",
            },
        )
    ).status_code == 201

    # Alice can repeat her identical install although the global Skill differs, but not change it.
    repeat = {
        "session_id": str(alice_session.id),
        "path": "artifacts/shared/SKILL.md",
        "sha256": stored_alice.sha256,
        "scope": "project",
    }
    repeated = await offline.client.post("/api/skills", headers=ALICE_AUTH, json=repeat)
    assert repeated.status_code == 201

    # Carol deletes global Skill even while Alice's project pins it; private Skill survives.
    alice_project.default_pins = ["shared-name"]
    assert (
        await offline.client.delete("/api/skills/shared-name", headers=CAROL_AUTH)
    ).status_code == 204
    assert (None, "shared-name") not in offline.store.skills
    assert (alice_project.id, "shared-name") in offline.store.skills


async def test_offline_edit_policy_precheck_and_pruning(offline, monkeypatch):
    _enable_neon_auth(api.app.state.runtime)
    alice_project = db.Project(
        id=uuid4(),
        name="Alice policy",
        revision=0,
        instructions="",
        skill_allowlist=["vanished-global"],
        default_pins=["vanished-global"],
        policy_version=0,
        created_at=datetime.now(UTC),
    )
    offline.store.add(alice_project)
    offline.store.add(db.ProjectMember(project_id=alice_project.id, user_id=ALICE.user_id))

    registry_called = False
    from fleet_rlm.http import projects as http_projects

    real_registry = http_projects.skill_registry

    async def spy_registry(runtime, project_id=None):
        nonlocal registry_called
        registry_called = True
        return await real_registry(runtime, project_id)

    monkeypatch.setattr(http_projects, "skill_registry", spy_registry)

    # Bob (and non-member admin Carol) hit 404 BEFORE skill_registry is ever called.
    for headers in (BOB_AUTH, CAROL_AUTH):
        resp = await offline.client.put(
            f"/api/projects/{alice_project.id}/policy",
            headers=headers,
            json={
                "expected_version": 0,
                "instructions": "",
                "skill_allowlist": None,
                "default_pins": [],
            },
        )
        assert resp.status_code == 404
    assert registry_called is False

    # Stub edit_policy so we inspect the normalized Policy object directly.
    saved_policies: list[db.projects.Policy] = []

    async def fake_edit_policy(_db, _pid, _expected, policy, *, user_id, installed_skills=()):
        assert user_id == ALICE.user_id
        saved_policies.append(policy)
        alice_project.instructions = policy.instructions
        alice_project.skill_allowlist = policy.skill_allowlist
        alice_project.default_pins = policy.default_pins
        alice_project.policy_version += 1
        return alice_project

    monkeypatch.setattr(http_projects.catalog, "edit_policy", fake_edit_policy)

    # An allowlist emptied by deleted-global pruning stays restricted; None would allow every Skill.
    resp = await offline.client.put(
        f"/api/projects/{alice_project.id}/policy",
        headers=ALICE_AUTH,
        json={
            "expected_version": 0,
            "instructions": "Keep going",
            "skill_allowlist": ["vanished-global"],
            "default_pins": ["vanished-global"],
        },
    )
    assert resp.status_code == 200
    assert saved_policies[-1].skill_allowlist == []
    assert saved_policies[-1].default_pins == []

    # Explicitly submitted [] with zero pruned names stays [].
    explicit_empty = await offline.client.put(
        f"/api/projects/{alice_project.id}/policy",
        headers=ALICE_AUTH,
        json={
            "expected_version": 1,
            "instructions": "Disable all",
            "skill_allowlist": [],
            "default_pins": [],
        },
    )
    assert explicit_empty.status_code == 200
    assert saved_policies[-1].skill_allowlist == []

    # Brand new unknown Skill still fails with 422.
    bad = await offline.client.put(
        f"/api/projects/{alice_project.id}/policy",
        headers=ALICE_AUTH,
        json={
            "expected_version": 2,
            "instructions": "",
            "skill_allowlist": ["never-existed"],
            "default_pins": [],
        },
    )
    assert bad.status_code == 422


async def test_offline_chat_semaphore_checked_after_membership(offline, monkeypatch):
    _enable_neon_auth(api.app.state.runtime)
    alice_project = db.Project(
        id=uuid4(), name="Alice", revision=0, instructions="", default_pins=[], policy_version=0
    )
    alice_session = db.Session(
        id=uuid4(), project_id=alice_project.id, title="Alice chat", deleting=False
    )
    offline.store.add(alice_project)
    offline.store.add(db.ProjectMember(project_id=alice_project.id, user_id=ALICE.user_id))
    offline.store.add(alice_session)

    acquire_spy = AsyncMock(side_effect=AssertionError("Semaphore must not be acquired"))
    monkeypatch.setattr(http_chat, "_acquire_turn_permit", acquire_spy)

    resp = await offline.client.post(
        f"/api/sessions/{alice_session.id}/chat",
        headers=BOB_AUTH,
        json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "Hi"}]}]},
    )
    assert resp.status_code == 404
    acquire_spy.assert_not_awaited()


async def test_offline_models_deleted_provider_fallback_and_errors(offline, monkeypatch):
    runtime = api.app.state.runtime
    deleted_id = uuid4()
    deleted_ref = f"provider/{deleted_id}/gpt-4.1"
    ssrf_id = uuid4()
    ssrf_ref = f"provider/{ssrf_id}/gpt-4.1"
    decrypt_id = uuid4()
    decrypt_ref = f"provider/{decrypt_id}/gpt-4.1"

    key = Fernet.generate_key().decode("ascii")
    runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(update={"credentials_encryption_key": SecretStr(key)}),
    )

    async def fake_get_provider(_db, pid: UUID):
        if pid == ssrf_id:
            return db.LLMProvider(
                id=ssrf_id,
                name="Ssrf",
                dialect="openai_compatible",
                credential_source="explicit",
                api_mode="chat",
                base_url="http://169.254.169.254/latest",
                api_key_ciphertext=Fernet(key.encode("ascii")).encrypt(b"sk-test").decode("ascii"),
            )
        if pid == decrypt_id:
            return db.LLMProvider(
                id=decrypt_id,
                name="BadCipher",
                dialect="openai",
                credential_source="explicit",
                api_mode="chat",
                base_url=None,
                api_key_ciphertext="not-valid-fernet",
            )
        return None

    monkeypatch.setattr(db, "get_llm_provider", fake_get_provider)

    # Deleted provider session override falls back to effective.llm_model in primary_chat_model.
    fallback_model = await http_models.primary_chat_model(
        runtime, runtime.settings, deleted_ref, fallback_deleted_provider=True
    )
    assert fallback_model.id == runtime.settings.llm_model

    # _resolve_chat_model clears override before llm.settings_lm branch.
    lm, label, owned = await http_models._resolve_chat_model(runtime, runtime.settings, deleted_ref)
    assert lm is runtime.lm and owned is False and runtime.settings.llm_model in label

    # Direct preview endpoint GET /api/settings/chat-model?model=provider/<deleted>/x stays 409.
    api.app.state.runtime = runtime
    preview = await offline.client.get("/api/settings/chat-model", params={"model": deleted_ref})
    assert preview.status_code == 409

    # Malformed provider/ string still raises ValueError (never falls back).
    with pytest.raises(ValueError, match="provider"):
        await http_models._resolve_chat_model(
            runtime, runtime.settings, "provider/not-a-uuid/gpt-4.1"
        )

    # Existing provider with SSRF URL error or decrypt error does NOT fall back.
    with pytest.raises(llm.EndpointValidationError):
        await http_models._resolve_chat_model(runtime, runtime.settings, ssrf_ref)
    with pytest.raises(llm.CredentialEncryptionError):
        await http_models._resolve_chat_model(runtime, runtime.settings, decrypt_ref)


async def test_offline_turn_redaction_and_memory_evidence(offline):
    runtime = replace(
        api.app.state.runtime,
        settings=api.app.state.runtime.settings.model_copy(
            update={"mlflow_tracking_uri": "https://mlflow.internal.example"}
        ),
        mlflow_experiment_id="exp-1",
    )
    assert turn_state.trace_link(runtime, "tr-1", include_trace_link=True) is not None
    assert turn_state.trace_link(runtime, "tr-1", include_trace_link=False) is None

    gw_err = llm.GatewayBillingError(
        reason="paid_plan_required",
        recovery_url="https://console.neon.tech/billing",
        message="Billing required at https://gateway.internal.example/billing",
    )
    user_gw_msg = turn_state.turn_failure_message(gw_err, "provider/x/model", is_admin=False)
    assert user_gw_msg == "Workspace model billing failed. Contact your administrator."
    assert "gateway.internal.example" not in user_gw_msg
    assert "console.neon.tech" not in user_gw_msg

    billing_err = BillingError("402", provider="openai", status=402)
    user_bill_msg = turn_state.turn_failure_message(
        billing_err, "https://secret-host.internal/gpt", is_admin=False
    )
    assert (
        user_bill_msg == "Model billing failed. Choose another model or contact your administrator."
    )
    assert "secret-host.internal" not in user_bill_msg

    # record_memory_evidence omits origin_session_id for global memories, keeps for local.
    from fleet_rlm.activity import RunActivity

    activity = RunActivity()
    local_mem = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="session",
        origin_session_id=uuid4(),
        skill_name="table",
    )
    global_mem = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="global",
        origin_session_id=uuid4(),
        skill_name="table",
    )
    with activity.step("memory") as (row_id, _):
        turn_memories.record_memory_evidence(
            activity, row_id, [local_mem, global_mem], [local_mem, global_mem], []
        )
    sources = activity.rows()[0]["evidence"]["outputs"]["Supplied sources"]
    assert "origin_session_id" in sources[0]
    assert "origin_session_id" not in sources[1]


# ---------------------------------------------------------------------------
# Isolated-Postgres end-to-end tenancy cases (run with FLEET_TEST_ISOLATED_DB=1)
# ---------------------------------------------------------------------------


async def _make_user_project_and_session(postgres, user_id: str, name: str) -> tuple[UUID, UUID]:
    project = db.Project(name=name)
    async with postgres.begin() as conn:
        conn.add(project)
        await conn.flush()
        conn.add(db.ProjectMember(project_id=project.id, user_id=user_id, role="owner"))
    session = await db.create_session(postgres, project_id=project.id, user_id=user_id)
    return project.id, session.id


async def test_pg_cross_tenant_isolation_matrix(postgres, workspace_api, monkeypatch):
    client, runtime = workspace_api
    _enable_neon_auth(runtime)

    alice_pid, alice_sid = await _make_user_project_and_session(postgres, ALICE.user_id, "Alice P")
    bob_pid, bob_sid = await _make_user_project_and_session(postgres, BOB.user_id, "Bob P")
    carol_pid, carol_sid = await _make_user_project_and_session(postgres, CAROL.user_id, "Carol P")
    unclaimed_pid, _ = await _make_user_project_and_session(
        postgres, "fleet:workspace", "Legacy Unclaimed"
    )
    extra_pids = [alice_pid, bob_pid, carol_pid, unclaimed_pid]
    try:
        # Cross-tenant project/session/skills/files routes return 404 (even for non-member admin).
        for headers in (BOB_AUTH, CAROL_AUTH):
            assert (
                await client.post(
                    "/api/sessions", headers=headers, json={"project_id": str(alice_pid)}
                )
            ).status_code == 404
            assert (
                await client.patch(
                    f"/api/sessions/{alice_sid}", headers=headers, json={"title": "Hijacked"}
                )
            ).status_code == 404
            assert (
                await client.post(
                    f"/api/sessions/{alice_sid}/files",
                    headers=headers,
                    files={"file": ("note.txt", b"hijack", "text/plain")},
                )
            ).status_code == 404
            assert (
                await client.get(f"/api/projects/{alice_pid}", headers=headers)
            ).status_code == 404
            assert (
                await client.get(f"/api/projects/{alice_pid}/skills", headers=headers)
            ).status_code == 404
            assert (
                await client.delete(f"/api/projects/{alice_pid}/skills/x", headers=headers)
            ).status_code == 404
            assert (
                await client.get(f"/api/sessions/{alice_sid}", headers=headers)
            ).status_code == 404
            assert (
                await client.get(f"/api/sessions/{alice_sid}/chat-model", headers=headers)
            ).status_code == 404
            assert (
                await client.delete(f"/api/sessions/{alice_sid}", headers=headers)
            ).status_code == 404
            assert (
                await client.get(f"/api/sessions/{alice_sid}/files", headers=headers)
            ).status_code == 404
            assert (
                await client.get(f"/api/sessions/{alice_sid}/workspace", headers=headers)
            ).status_code == 404
            assert (
                await client.get(
                    f"/api/sessions/{alice_sid}/workspace/files/a.txt", headers=headers
                )
            ).status_code == 404

        # Publication pre-auth ordering: Bob cannot publish Alice's answer into Bob's project,
        # and no bytes are uploaded to S3.
        alice_run = await db.start_run(postgres, alice_sid, "Secret prompt", user_id=ALICE.user_id)
        await db.finish_run(postgres, alice_run.id, status="completed", answer="Secret answer")
        put_spy = AsyncMock(wraps=runtime.storage.put)
        monkeypatch.setattr(runtime.storage, "put", put_spy)
        pub = await client.post(
            f"/api/projects/{bob_pid}/files",
            headers=BOB_AUTH,
            json={
                "path": "notes/stolen.md",
                "expected_file_id": None,
                "source": {
                    "kind": "answer",
                    "session_id": str(alice_sid),
                    "run_id": str(alice_run.id),
                    "sha256": hashlib.sha256(b"Secret answer").hexdigest(),
                },
            },
        )
        assert pub.status_code == 404
        put_spy.assert_not_awaited()

        # Publication save_edit pre-auth ordering: Bob cannot edit Alice's project file version.
        edit_resp = await client.post(
            f"/api/projects/{alice_pid}/files/{uuid4()}/versions",
            headers=BOB_AUTH,
            files={"file": ("notes.md", b"hijack-edit", "text/markdown")},
        )
        assert edit_resp.status_code == 404
        put_spy.assert_not_awaited()

        # Cross-tenant POST /api/memories (refine_turn) returns 404.
        assert (
            await client.post(
                "/api/memories",
                headers=BOB_AUTH,
                json={"session_id": str(alice_sid), "run_id": str(alice_run.id)},
            )
        ).status_code == 404

        # Admin GET /api/settings reports unclaimed_workspace_projects >= 1 in neon_auth mode.
        carol_settings = await client.get("/api/settings", headers=CAROL_AUTH)
        assert carol_settings.status_code == 200
        assert carol_settings.json()["status"]["unclaimed_workspace_projects"] >= 1

        # Memories: session-scoped procedure (project_id IS NULL), global 3-field redaction,
        # PATCH/DELETE oracle ordering, archived-project promotion vs demotion 403/404/409.
        token = f"iso{uuid4().hex[:8]}"
        alice_proc = db.Memory(
            kind="procedure",
            scope="session",
            session_id=alice_sid,
            origin_session_id=alice_sid,
            origin_project_id=alice_pid,
            origin_run_id=alice_run.id,
            content=f"{token} alice local procedure",
            approved=False,
        )
        approved_global = db.Memory(
            kind="fact",
            scope="global",
            origin_session_id=alice_sid,
            origin_project_id=alice_pid,
            content=f"{token} shared global fact",
            approved=True,
        )
        unapproved_global = db.Memory(
            kind="fact",
            scope="global",
            origin_session_id=alice_sid,
            origin_project_id=alice_pid,
            content=f"{token} draft global fact",
            approved=False,
        )
        async with postgres.begin() as conn:
            conn.add_all([alice_proc, approved_global, unapproved_global])
            await conn.flush()
            proc_id, app_glob_id, unapp_glob_id = (
                alice_proc.id,
                approved_global.id,
                unapproved_global.id,
            )

        # Bob sees ONLY approved global, with origin_session_id/origin_run_id/project_id redacted.
        bob_list = (await client.get("/api/memories", params={"q": token}, headers=BOB_AUTH)).json()
        assert [row["id"] for row in bob_list] == [str(app_glob_id)]
        assert bob_list[0]["origin_session_id"] is None
        assert bob_list[0]["origin_run_id"] is None
        assert bob_list[0]["project_id"] is None

        # Alice sees her session procedure + approved global (with origin intact on her project).
        alice_list = (
            await client.get("/api/memories", params={"q": token}, headers=ALICE_AUTH)
        ).json()
        assert {row["id"] for row in alice_list} == {str(proc_id), str(app_glob_id)}
        alice_glob = next(row for row in alice_list if row["id"] == str(app_glob_id))
        assert alice_glob["origin_session_id"] == str(alice_sid)
        assert alice_glob["project_id"] == str(alice_pid)

        # Admin Carol sees both globals (still redacted for Alice's project).
        carol_list = (
            await client.get("/api/memories", params={"q": token}, headers=CAROL_AUTH)
        ).json()
        assert {row["id"] for row in carol_list} == {str(app_glob_id), str(unapp_glob_id)}

        # PATCH/DELETE oracle ordering:
        assert (
            await client.delete(f"/api/memories/{proc_id}", headers=BOB_AUTH)
        ).status_code == 404
        assert (
            await client.delete(f"/api/memories/{unapp_glob_id}", headers=BOB_AUTH)
        ).status_code == 404
        assert (
            await client.delete(f"/api/memories/{app_glob_id}", headers=BOB_AUTH)
        ).status_code == 403
        # Demotion by non-admin -> 403 on approved global, 404 on unapproved global.
        assert (
            await client.patch(
                f"/api/memories/{app_glob_id}",
                headers=BOB_AUTH,
                json={"scope": "project", "approved": True},
            )
        ).status_code == 403
        assert (
            await client.patch(
                f"/api/memories/{unapp_glob_id}",
                headers=BOB_AUTH,
                json={"scope": "project", "approved": True},
            )
        ).status_code == 404
        # Demotion by admin Carol to Alice's project (Carol is not member) -> 404.
        assert (
            await client.patch(
                f"/api/memories/{app_glob_id}",
                headers=CAROL_AUTH,
                json={"scope": "project", "approved": True},
            )
        ).status_code == 404

        # Deleting-session GET ?session_id= succeeds for owner, 404 for non-member.
        async with postgres.begin() as conn:
            sess = await conn.get(db.Session, bob_sid)
            assert sess is not None
            sess.deleting = True
        assert (
            await client.get("/api/memories", params={"session_id": str(bob_sid)}, headers=BOB_AUTH)
        ).status_code == 200
        assert (
            await client.get(
                "/api/memories", params={"session_id": str(bob_sid)}, headers=ALICE_AUTH
            )
        ).status_code == 404

        # Single-row provider delete ignores Bob's session model_override.
        provider = await db.create_llm_provider(
            postgres, name=f"P-{uuid4().hex[:8]}", dialect="openai"
        )
        try:
            async with postgres.begin() as conn:
                bob_sess = await conn.get(db.Session, bob_sid)
                assert bob_sess is not None
                bob_sess.model_override = f"provider/{provider.id}/gpt-4.1"
            assert await db.delete_llm_provider(postgres, provider.id) is not None
        finally:
            await db.delete_llm_provider(postgres, provider.id)

        # Non-admin self-promotion to global -> 403; non-member promotion -> 404.
        assert (
            await client.patch(
                f"/api/memories/{proc_id}",
                headers=ALICE_AUTH,
                json={
                    "approved": True,
                    "scope": "global",
                    "expected_content": f"{token} alice local procedure",
                },
            )
        ).status_code == 403
        assert (
            await client.patch(
                f"/api/memories/{proc_id}",
                headers=BOB_AUTH,
                json={
                    "approved": True,
                    "scope": "global",
                    "expected_content": f"{token} alice local procedure",
                },
            )
        ).status_code == 404

        # Deleted-origin global demotion to session: 422 for member admin Carol, 404 for non-member.
        carol_del_sid = (
            await db.create_session(postgres, project_id=carol_pid, user_id=CAROL.user_id)
        ).id
        carol_del_mem_id = uuid4()
        async with postgres.begin() as conn:
            conn.add(
                db.Memory(
                    id=carol_del_mem_id,
                    kind="procedure",
                    scope="global",
                    origin_session_id=carol_del_sid,
                    origin_project_id=carol_pid,
                    content=f"{token} carol deleted origin",
                    approved=True,
                )
            )
        async with postgres.begin() as conn:
            from sqlalchemy import delete as sql_delete

            await conn.execute(sql_delete(db.Session).where(db.Session.id == carol_del_sid))
        assert (
            await client.patch(
                f"/api/memories/{carol_del_mem_id}",
                headers=CAROL_AUTH,
                json={"approved": True, "scope": "session"},
            )
        ).status_code == 422
        assert (
            await client.patch(
                f"/api/memories/{app_glob_id}",
                headers=CAROL_AUTH,
                json={"approved": True, "scope": "session"},
            )
        ).status_code == 404

        # Archived-project edits/promotions succeed for scope in (None, global), 409 for project.
        carol_arch_mem_id = uuid4()
        async with postgres.begin() as conn:
            carol_proj = await conn.get(db.Project, carol_pid)
            assert carol_proj is not None
            carol_proj.archived_at = datetime.now(UTC)
            conn.add(
                db.Memory(
                    id=carol_arch_mem_id,
                    kind="fact",
                    scope="project",
                    project_id=carol_pid,
                    origin_project_id=carol_pid,
                    content=f"{token} archived fact",
                    approved=True,
                )
            )
        assert (
            await client.patch(
                f"/api/memories/{carol_arch_mem_id}",
                headers=CAROL_AUTH,
                json={"content": f"{token} archived edited"},
            )
        ).status_code == 200
        assert (
            await client.patch(
                f"/api/memories/{carol_arch_mem_id}",
                headers=CAROL_AUTH,
                json={
                    "approved": True,
                    "scope": "global",
                    "expected_content": f"{token} archived edited",
                },
            )
        ).status_code == 200
        assert (
            await client.patch(
                f"/api/memories/{carol_arch_mem_id}",
                headers=CAROL_AUTH,
                json={"approved": True, "scope": "project"},
            )
        ).status_code == 409

        # Per-user turn cap via pg_advisory_xact_lock: same-session 409 precedes user-cap 429.
        s2 = await db.create_session(postgres, project_id=alice_pid, user_id=ALICE.user_id)
        r1 = await db.start_run(
            postgres,
            alice_sid,
            "first",
            user_id=ALICE.user_id,
            max_concurrent_turns_per_user=1,
        )
        with pytest.raises(db.TurnConflictError):
            await db.start_run(
                postgres,
                alice_sid,
                "same-session-retry",
                user_id=ALICE.user_id,
                max_concurrent_turns_per_user=1,
            )
        with pytest.raises(db.QuotaExceededError) as exc:
            await db.start_run(
                postgres,
                s2.id,
                "second",
                user_id=ALICE.user_id,
                max_concurrent_turns_per_user=1,
            )
        assert exc.value.status == 429 and exc.value.retry_after == 5

        # Real-Postgres user-scoped reap_stale_runs reaps only Alice's stale run, preserving Bob's.
        bob_live_sid = (
            await db.create_session(postgres, project_id=bob_pid, user_id=BOB.user_id)
        ).id
        bob_run = await db.start_run(postgres, bob_live_sid, "bob stale", user_id=BOB.user_id)
        async with postgres.begin() as conn:
            from datetime import timedelta

            old_ts = datetime.now(UTC) - timedelta(hours=2)
            for rid in (r1.id, bob_run.id):
                row = await conn.get(db.Run, rid)
                assert row is not None
                row.created_at = old_ts
        reaped = await db.reap_stale_runs(postgres, 60, user_id=ALICE.user_id)
        assert reaped >= 1
        async with postgres() as conn:
            alice_after = await conn.get(db.Run, r1.id)
            bob_after = await conn.get(db.Run, bob_run.id)
            assert alice_after is not None and alice_after.status == "failed"
            assert bob_after is not None and bob_after.status == "running"
        await db.finish_run(postgres, bob_run.id, status="cancelled")
    finally:
        from sqlalchemy import delete

        async with postgres.begin() as conn:
            await conn.execute(delete(db.Memory).where(db.Memory.project_id.in_(extra_pids)))
            await conn.execute(delete(db.Memory).where(db.Memory.origin_project_id.in_(extra_pids)))
            await conn.execute(delete(db.Session).where(db.Session.project_id.in_(extra_pids)))
            await conn.execute(delete(db.Project).where(db.Project.id.in_(extra_pids)))
