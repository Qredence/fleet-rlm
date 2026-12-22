"""Loopback-only Milestone B rehearsal. Use a fresh, disposable fleet_b database."""

import hashlib
import json
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlparse


def local_only(event, args):
    if event == "socket.connect" and isinstance(args[1], tuple):
        if args[1][0] not in {"127.0.0.1", "::1"}:
            raise PermissionError("Offline rehearsal refuses external connections")


def serve():
    import dspy
    import pandas as pd
    import uvicorn
    from fleet_rlm import agent, api, workspace_files
    from fleet_rlm.config import Settings
    from fleet_rlm.http.turn import execution as turn
    from fleet_rlm.http.turn import workspace as turn_workspace

    sys.path.insert(0, str(ROOT / "backend/tests"))
    from support.api import OfflineStorage
    from support.sandbox import MemorySandbox

    settings = Settings(_env_file=None, skills_dir=ROOT / "backend/skills")
    db = urlparse(settings.database_url)
    if (db.hostname, db.path) != (
        "127.0.0.1",
        "/fleet_b",
    ) or settings.database_direct_url != settings.database_url:
        raise ValueError("Use a disposable local fleet_b database")
    if (
        settings.mlflow_tracking_uri
        or settings.llm_api_key.get_secret_value() != "offline"
    ):
        raise ValueError("Use offline settings only")

    class Objects(OfflineStorage):
        async def copy_verified(self, source, key, *, sha256, size):
            data = self.objects[source]
            if len(data) != size or digest(data) != sha256:
                raise ValueError("Corrupt source")
            self.objects[key] = data
            return data[:65536]

    @asynccontextmanager
    async def client(_settings):
        yield None

    # A new fake VM per turn. The real project tools stage verified bytes.
    current = ContextVar("offline_sandbox")

    async def sandbox(*args, owner_run_id, **kwargs):
        vm = MemorySandbox()
        vm.id = str(owner_run_id)
        current.set(vm)
        return vm

    async def simulate(workspace):
        active = current.get()

        tools = {t.name: t.func for t in workspace.session_tools}
        catalog = await tools["list_project_files"]()
        data = {}
        for item in catalog["items"]:
            opened = await tools["open_project_file"](item["file_id"])
            data[opened["project_path"]] = active.files[opened["path"]]
        orders = pd.read_csv(BytesIO(data["sources/shipments.csv"]))
        saved = int(data["sources/report.txt"].split(b":")[1].split()[0])
        task = next(
            t for t in pilot.TRANSFER_TASKS if f"Save {t}.csv" in workspace.inputs.task
        )
        scope = "net" if "current net units" in workspace.inputs.task else "gross"
        orders["units"] = (
            orders.shipped - orders.returned if scope == "net" else orders.shipped
        )
        total = orders.units.sum()
        active.output = f"artifacts/{task}.csv"
        active.files[active.output] = orders.to_csv(
            index=False, columns=["order", "shipped", "returned", "units"]
        ).encode()
        workspace.telemetry.completion = "submit"
        return dspy.Prediction(
            answer=f"Offline simulation · {scope} {total} units · saved gross {saved} units "
            f"· difference {total - saved:+d} units",
        )

    async def discover(vm, *args, **kwargs):
        data = vm.files[vm.output]
        return [
            dict(
                path="/workspace/" + vm.output,
                size_bytes=len(data),
                sha256=digest(data),
            )
        ]

    async def download(vm, path, destination, **kwargs):
        destination.write_bytes(vm.files[path])

    api.Settings = lambda: settings
    api.ObjectStorage = Objects
    api.make_daytona_client = client
    turn.consolidate_turn = AsyncMock()
    turn.chat_sandbox = sandbox
    turn.hydrate_workspace = AsyncMock(return_value=0)
    workspace_files.stage_bundled_skill_files = AsyncMock(return_value={})
    turn_workspace.list_new_artifacts = discover
    turn_workspace.download_workspace_file = download
    agent.run_workspace_task = simulate
    import httpx

    @asynccontextmanager
    async def lifespan(app):
        async with (
            api.lifespan(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
            ) as local,
        ):
            driver = pilot.Pilot(local, None)
            if (await driver.call("GET", "/api/projects")).json():
                raise ValueError("Start with a fresh disposable database")
            for family in pilot.TRANSFER_PROJECTS:
                for pinned in (False, True):
                    await rehearse(driver, family, pinned)
            yield

    api.app.router.lifespan_context = lifespan
    uvicorn.run(api.app, host="127.0.0.1", port=8000)


async def rehearse(api, family, pinned):
    names = [pilot.TRANSFER_SKILL] if pinned else []
    label = family + (" pinned" if pinned else " disabled")
    project = (await api.call("POST", "/api/projects", json={"name": label})).json()
    pid = project["id"]
    await api.call(
        "PUT",
        f"/api/projects/{pid}/policy",
        json={
            "expected_version": project["policy_version"],
            "skill_allowlist": names,
            "default_pins": names,
        },
    )
    setup = await api.session("Sources", pid)
    session = await api.session("Reconciliation", pid)
    print(label, f"http://localhost:5173/#/sessions/{session}", flush=True)
    path = f"/api/sessions/{session}"
    sources = {}
    revision = 0
    for number, task in enumerate(pilot.TRANSFER_TASKS, 1):
        files, question = pilot.transfer_case(family, task)
        for name, body in files[revision:]:
            revision += 1
            previous = sources.get(name, {}).get("file_id")
            sources[name] = await api.publish(
                setup, pid, name, body, previous, revision
            )
        response = await api.call(
            "POST", path + "/chat", json=pilot.chat_payload(question)
        )
        frames = pilot.chat_frames(response.text)
        if not response.text.rstrip().endswith("data: [DONE]") or not any(
            f.get("finishReason") == "stop" for f in frames
        ):
            raise ValueError(response.text[-500:])
        messages = (await api.call("GET", path + "/messages")).json()
        if (
            len(messages) != 2 * number
            or messages[-1]["role"] != "assistant"
            or pilot.message_text(messages[-2]) != question
        ):
            raise ValueError("Conversation mismatch")
        parts = messages[-1]["parts"]
        activity = [p["data"] for p in parts if p["type"] == "data-run-activity"]
        opened = pilot.metrics(activity)["opened"]
        outputs = [
            r["evidence"]["outputs"]["Selected skill revisions"]
            for r in activity
            if "Selected skill revisions" in r.get("evidence", {}).get("outputs", {})
        ]
        answer = pilot.message_text(messages[-1])
        table = await api.call("GET", path + f"/files/artifacts/{task}.csv")
        if not pilot.check_reconciliation(files, task, answer, table.text):
            raise ValueError((answer, table.text))
        if not pilot.transfer_evidence(sources, opened, pinned, outputs):
            raise ValueError((opened, outputs))
        print(
            json.dumps(
                dict(
                    simulated=True,
                    project=label,
                    task=task,
                    prompt=question,
                    session=session,
                    run=messages[-1]["id"],
                    answer=answer,
                    opened=opened,
                    route=outputs[0],
                    artifact_sha256=digest(table.content),
                )
            ),
            flush=True,
        )


def digest(data):
    return hashlib.sha256(data).hexdigest()


ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.addaudithook(local_only)
    import project_reuse_cases as pilot

    skill = ROOT / "backend/skills/data-analysis/SKILL.md"
    if digest(skill.read_bytes()) != pilot.TRANSFER_DIGEST:
        raise ValueError("Reviewed Skill changed")
    serve()
