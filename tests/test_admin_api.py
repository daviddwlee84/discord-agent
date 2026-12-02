"""The admin service and HTTP API: auth, authorization, conflicts, events, the contract."""

import asyncio
import json

import pytest
from scripted_model import write_instance
from starlette.testclient import TestClient

from discord_agent.admin.service import Actor, AdminError, AdminService

POLICY = """
owners: [owner]
guild_defaults: {max_tier: team, default_tier: public}
"""


@pytest.fixture
def service(instance):
    from discord_agent import settings
    from discord_agent.config import paths
    from discord_agent.daemon import Daemon
    from discord_agent.scheduler.runner import Scheduler

    write_instance(instance, "http://127.0.0.1:9/v1")
    (instance / "policy.yaml").write_text(POLICY)
    daemon = Daemon.open(settings.load(home=instance), paths())
    daemon.registry.joined("111", "One")
    daemon.registry.joined("222", "Two")
    return AdminService(daemon, Scheduler(daemon))


@pytest.fixture
def client(service):
    from discord_agent.admin.http import build_app

    return TestClient(build_app(service, "secret-token"),
                      headers={"Authorization": "Bearer secret-token"})


def test_token_is_required(service):
    from discord_agent.admin.http import build_app

    bare = TestClient(build_app(service, "secret-token"))
    response = bare.get("/v1/status")
    assert response.status_code == 401 and response.json()["code"] == "unauthorized"
    assert response.headers["content-type"].startswith("application/problem+json")


def test_guild_lifecycle_and_if_match(client):
    listed = client.get("/v1/guilds").json()
    assert {g["id"]: g["status"] for g in listed} == {"111": "pending", "222": "pending"}
    registered = client.post("/v1/guilds/111/register", json={"max_tier": "team"}).json()
    assert registered["status"] == "active" and registered["max_tier"] == "team"
    version = registered["config_version"]
    patched = client.patch("/v1/guilds/111/config", json={"default_tier": "private"},
                           headers={"If-Match": str(version)})
    body = patched.json()
    assert patched.status_code == 200 and body["warnings"]  # clamped to team
    stale = client.patch("/v1/guilds/111/config", json={"mode": "mention"},
                         headers={"If-Match": str(version)})
    assert stale.status_code == 412 and stale.json()["code"] == "conflict"
    effective = client.get("/v1/guilds/111/effective").json()
    assert effective["config"]["default_tier"] == "team"
    bad = client.patch("/v1/guilds/111/config", json={"mode": "loud"})
    assert bad.status_code == 400 and bad.json()["code"] == "invalid"
    assert client.post("/v1/guilds/222/block").json()["status"] == "blocked"
    assert client.get("/v1/guilds/999").status_code == 404


def test_jobs_usage_audit_models_plugins(client, service):
    client.post("/v1/guilds/111/register", json={})
    job = client.post("/v1/jobs", json={"guild_id": "111", "channel_id": "c1", "kind": "remind",
                                        "spec": "in 2h", "prompt": "stand up"})
    assert job.status_code == 200, job.text
    job_id = job.json()["id"]
    assert client.post(f"/v1/jobs/{job_id}/pause").json()["status"] == "paused"
    assert client.post(f"/v1/jobs/{job_id}/resume").json()["status"] == "active"
    assert [j["id"] for j in client.get("/v1/jobs?guild=111").json()] == [job_id]
    unknown = client.post("/v1/jobs", json={"guild_id": "111", "channel_id": "c1",
                                            "kind": "cron", "spec": "x", "prompt": "p", "bogus": 1})
    assert unknown.status_code == 400
    service.store.add_usage(guild_id="111", session_id="s", user_id="u", cost=0.5, model="m")
    usage = client.get("/v1/usage?since=0&group_by=model").json()
    assert usage[0]["key"] == "m" and usage[0]["cost"] == pytest.approx(0.5)
    actions = [a["action"] for a in client.get("/v1/audit").json()]
    assert "guild.register" in actions and "job.paused" in actions
    models = client.get("/v1/models").json()
    assert {m["tier"] for m in models["models"]} == {"public", "team", "private"}
    plugins = client.get("/v1/plugins").json()
    assert "clock_now" in {t["name"] for t in plugins["tools"]}
    assert client.get("/v1/workers").json() == []
    assert client.post("/v1/policy/validate", json={"text": "owners: [1]\n"}).json()["ok"]
    assert not client.post("/v1/policy/validate", json={"text": "dm: {users: {u: x}}"}).json()["ok"]


def test_server_admins_only_reach_their_server(service):
    admin = Actor("guild_admin", "boss", frozenset({"111"}))
    assert [g["id"] for g in service.guilds(admin)] == ["111"]
    with pytest.raises(AdminError) as denied:
        service.guild(admin, "222")
    assert denied.value.status == 403
    with pytest.raises(AdminError):
        service.guild_register(admin, "111")  # owners only
    with pytest.raises(AdminError):
        service.guild_patch(admin, "111", {"max_tier": "private"})
    with pytest.raises(AdminError):
        service.usage(admin, since=0)  # must name its server


def test_event_stream_replays_and_resumes(service):
    hub = service.daemon.hub
    first = hub.publish("jobs", "created", {"job": "a"}, "111")
    hub.publish("jobs", "created", {"job": "b"}, "222")

    async def collect(after, topics, guilds=None, count=1):
        out = []
        async for event in hub.subscribe(after, topics, guilds):
            out.append(event)
            if len(out) == count:
                return out
        return out

    replay = asyncio.run(collect(0, ["jobs"], count=2))
    assert [e["data"]["job"] for e in replay][-2:] == ["a", "b"]
    resumed = asyncio.run(collect(first, ["jobs"]))
    assert resumed[0]["data"]["job"] == "b"
    scoped = asyncio.run(collect(0, ["jobs"], {"222"}))
    assert scoped[0]["data"]["job"] == "b"


def test_committed_openapi_matches_the_routes():
    from conftest import REPO

    from discord_agent.admin.http import OPS, openapi

    committed = json.loads((REPO / "api" / "openapi.v1.json").read_text())
    assert committed == json.loads(json.dumps(openapi()))
    ids = [op.op_id for op in OPS]
    assert len(ids) == len(set(ids))


def test_unknown_server_effective_is_404(client):
    assert client.get("/v1/guilds/999/effective").status_code == 404


def test_application_owners_survive_policy_reload(instance):
    import os

    from discord_agent import settings
    from discord_agent.config import paths
    from discord_agent.daemon import Daemon

    write_instance(instance, "http://127.0.0.1:9/v1")
    policy_file = instance / "policy.yaml"
    policy_file.write_text("owners: []\n")
    daemon = Daemon.open(settings.load(home=instance), paths())
    daemon.set_app_owners(["42"])
    assert daemon.policy.is_owner("42")
    policy_file.write_text("owners: []\nonboarding: {mode: manual}\n")
    os.utime(policy_file, (1, 1))
    assert daemon.refresh_policy()
    assert daemon.policy.is_owner("42")
    policy_file.write_text("owners: ['7']\n")
    os.utime(policy_file, (2, 2))
    assert daemon.refresh_policy()
    assert daemon.policy.is_owner("7") and not daemon.policy.is_owner("42")
