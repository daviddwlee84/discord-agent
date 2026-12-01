"""Shared memory: isolation by token tier and place, through a real tools service."""

import asyncio
import json
import socket
import threading
import time

import pytest

from discord_agent_tools import auth
from discord_agent_tools.memory import MemoryError as NoteError
from discord_agent_tools.memory import MemoryStore, digest, injectable

KEY = b"memory-test-key-" + b"x" * 32
TEAM_A = {"surface": "discord", "guild": "g-team", "channel": "c-a", "label": "Team #a"}
TEAM_B = {"surface": "discord", "guild": "g-team", "channel": "c-b", "label": "Team #b"}
OTHER = {"surface": "discord", "guild": "g-other", "channel": "c-o", "label": "Other #o"}
PRIVATE = {"surface": "discord", "guild": "g-private", "channel": "c-p", "label": "Home #p"}


def claims(tier, scope=None, role="worker", sid="s-1"):
    return auth.verify(KEY, auth.mint(KEY, tier, sid, role=role, scope=scope))


def test_store_places_tiers_and_rules(tmp_path):
    store = MemoryStore(tmp_path)
    human = store.add(claims("team", TEAM_A, role="daemon"), "Reply in Traditional Chinese",
                      scope="server", kind="preference", author="u-1")
    assert human["via"] == "human" and human["guild"] == "g-team" and human["channel"] is None
    agent = store.add(claims("team", TEAM_A), "Use bp per traded value for daily PnL", kind="decision")
    assert agent["via"] == "agent" and agent["author"] == "s-1" and agent["channel"] == "c-a"
    private = store.add(claims("private", PRIVATE), "private-only fact", kind="fact")

    in_a = [n["text"] for n in store.for_place(claims("team", TEAM_A))]
    in_b = [n["text"] for n in store.for_place(claims("team", TEAM_B))]
    assert in_a[0] == "Reply in Traditional Chinese"  # preferences first
    assert "Use bp per traded value for daily PnL" in in_a
    assert in_b == ["Reply in Traditional Chinese"]  # channel notes stay in their channel...
    assert [n["id"] for n in store.search(claims("team", TEAM_B), "traded value")] == [agent["id"]]
    # ...higher-tier notes never reach a lower tier...
    assert not store.search(claims("team", TEAM_A), "private-only")
    # ...and servers never see each other's notes, whatever the tier.
    assert [n["id"] for n in store.search(claims("private", PRIVATE), "")] == [private["id"]]
    assert not store.search(claims("private", PRIVATE), "bp")
    assert not store.for_place(claims("team", OTHER))

    with pytest.raises(NoteError, match="credentials"):
        store.add(claims("team", TEAM_A), "the api_key is abc")
    with pytest.raises(NoteError, match="no channel"):
        store.add(claims("private"), "terminal note")  # terminal tokens carry no place
    with pytest.raises(NoteError, match="owner-only"):
        store.add(claims("private", PRIVATE), "everywhere", scope="global")
    assert store.add(claims("team", TEAM_A), "account 12345678901234 ok")["text"] == "account <id> ok"
    with pytest.raises(NoteError, match="admin"):
        store.remove(claims("team", TEAM_A), agent["id"])
    with pytest.raises(NoteError, match="same tier"):
        store.add(claims("private", {**TEAM_A, "channel": "c-a"}), "replace", supersedes=agent["id"])
    with pytest.raises(NoteError, match="no active note"):  # another server's note
        store.add(claims("team", OTHER), "replace", supersedes=agent["id"])
    newer = store.add(claims("team", TEAM_B), "Use bp per traded value; exclude repo",
                      supersedes=agent["id"])
    assert agent["id"] not in [n["id"] for n in store.search(claims("team", TEAM_A), "bp")]
    assert newer["supersedes"] == agent["id"]
    with pytest.raises(NoteError, match="no active note"):  # a daemon acting for another server
        store.remove(claims("team", OTHER, role="daemon"), newer["id"])
    store.remove(claims("team", TEAM_A, role="daemon"), newer["id"])
    assert not store.search(claims("team", TEAM_A), "exclude repo")
    journal = [json.loads(line)["action"] for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert journal.count("add") == 5 and journal[-1] == "remove"
    # Only same-tier preferences go into the prompt; the rest is counted, read on demand.
    chosen, others = injectable(store.for_place(claims("team", TEAM_A)), "team")
    assert [n["text"] for n in chosen] == ["Reply in Traditional Chinese"] and others >= 1
    text = digest(chosen, others=others)
    assert text.startswith("# Saved preferences for this place") and "memory_list" in text
    assert digest([]) == ""
    # A team preference does not steer a private session in the same place.
    team_pref_in_private = injectable(store.for_place(claims("private", {**TEAM_A})), "private")
    assert team_pref_in_private[0] == []


def test_global_notes_need_an_owner_and_an_opt_in(tmp_path):
    store = MemoryStore(tmp_path)
    note = store.add(claims("public", role="daemon"), "The bot's name is Ada", scope="global",
                     kind="fact", author="owner")
    assert note["guild"] is None and note["scope"] == "global"
    assert not store.for_place(claims("public", TEAM_A))  # not opted in
    opted = {**TEAM_A, "memory_global": "1"}
    assert [n["id"] for n in store.for_place(claims("public", opted))] == [note["id"]]
    assert [n["id"] for n in store.search(claims("team", opted), "Ada")] == [note["id"]]
    assert [n["id"] for n in store.for_place(claims("team", {"surface": "terminal"}))] == [note["id"]]
    assert [n["id"] for n in store.list_all(query="Ada")] == [note["id"]]


@pytest.fixture
def tools_server(tmp_path, monkeypatch):
    import uvicorn

    from discord_agent_tools import server

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("DAGENT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DAGENT_MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.setenv("DAGENT_TOOL_HMAC_KEY", KEY.decode())
    monkeypatch.setenv("DAGENT_TOOLS_URL", f"http://127.0.0.1:{port}/mcp")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    app = server.build(KEY, port=port, audit_dir=tmp_path / "audit").streamable_http_app()
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not uv.started and time.time() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    uv.should_exit = True
    thread.join(5)


async def _worker_call(url, tool, args, tier, scope):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    token = auth.mint(KEY, tier, "worker-1", scope=scope)
    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http, streamable_http_client(url, http_client=http) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            result = await session.call_tool(tool, args)
    return json.loads(result.content[0].text)


def test_memory_tools_through_the_service(tools_server):
    from discord_agent.memory_client import MemoryClientError, call

    async def body():
        note = await call("memory_add_as", {"text": "Reply in Traditional Chinese", "author": "u-1",
                                            "scope": "server", "kind": "preference"},
                          tier="team", scope=TEAM_A)
        agent = await _worker_call(tools_server, "memory_add", {"text": "channel note"}, "team", TEAM_B)
        forged = await _worker_call(tools_server, "memory_add_as",
                                    {"text": "x", "author": "u-2"}, "team", TEAM_B)
        removal = await _worker_call(tools_server, "memory_remove", {"note_id": note["id"]},
                                     "team", TEAM_B)
        listed = await call("memory_list", {}, tier="team", scope=TEAM_B)
        other_server = await _worker_call(tools_server, "memory_search", {"query": "Chinese"},
                                          "private", PRIVATE)
        same_server = await _worker_call(tools_server, "memory_search", {"query": "Chinese"},
                                         "private", TEAM_A)
        await call("memory_remove", {"note_id": agent["id"]}, tier="team", scope=TEAM_B)
        with pytest.raises(MemoryClientError, match="no active note"):
            await call("memory_remove", {"note_id": agent["id"]}, tier="team", scope=TEAM_B)
        return note, agent, forged, removal, listed, other_server, same_server

    note, agent, forged, removal, listed, other_server, same_server = asyncio.run(body())
    assert note["via"] == "human" and agent["via"] == "agent" and agent["channel"] == "c-b"
    assert "daemon" in forged["error"] and "daemon" in removal["error"]
    assert [n["text"] for n in listed["notes"]] == ["Reply in Traditional Chinese", "channel note"]
    assert other_server["notes"] == []  # another server sees nothing
    assert [n["id"] for n in same_server["notes"]] == [note["id"]]


def test_clock_and_exec_gate_through_the_service(tools_server):
    async def body():
        clock = await _worker_call(tools_server, "clock_now", {"timezone": "Asia/Taipei"},
                                   "public", TEAM_A)
        refused = await _worker_call(tools_server, "run_python", {"code": "print(1)"},
                                     "private", PRIVATE)
        return clock, refused

    clock, refused = asyncio.run(body())
    assert clock["timezone"] == "Asia/Taipei" and "T" in clock["now"]
    assert "exec mode" in refused["error"]
