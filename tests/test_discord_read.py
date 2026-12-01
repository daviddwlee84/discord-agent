import asyncio
from datetime import datetime

import pytest

from discord_agent.daemon import GuildRegistry
from discord_agent.discord_read import (
    VIEW_CHANNEL,
    DiscordReader,
    ReadError,
    Viewer,
    mask_content,
    message_text,
    point,
    snowflake_at,
    time_of,
)
from discord_agent.policy import Policy
from discord_agent.store import Store

TEAM_GUILD, HOME_GUILD = "100000000000000001", "200000000000000002"


class FakeHttp:
    def __init__(self):
        self.calls = []

    async def request(self, route, params=None):
        self.calls.append((route.path, route.url, params))
        url = route.url
        if url.endswith("/users/@me/guilds"):
            return [{"id": TEAM_GUILD, "name": "Team"}, {"id": HOME_GUILD, "name": "Home"}]
        if url.endswith(f"/guilds/{TEAM_GUILD}/roles"):
            return [{"id": TEAM_GUILD, "permissions": str(VIEW_CHANNEL)}]
        if url.endswith(f"/guilds/{HOME_GUILD}/roles"):
            return [{"id": HOME_GUILD, "permissions": str(VIEW_CHANNEL)}]
        if url.endswith(f"/guilds/{TEAM_GUILD}/channels"):
            hidden = [{"id": TEAM_GUILD, "type": 0, "deny": str(VIEW_CHANNEL), "allow": "0"}]
            return [{"id": "11", "type": 0, "name": "general"},
                    {"id": "12", "type": 0, "name": "core", "permission_overwrites": hidden},
                    {"id": "13", "type": 2, "name": "voice"}]
        if url.endswith(f"/guilds/{HOME_GUILD}/channels"):
            return [{"id": "21", "type": 0, "name": "agent"}]
        if url.endswith(f"/guilds/{TEAM_GUILD}/threads/active"):
            return {"threads": [{"id": "14", "type": 11, "name": "a thread", "parent_id": "12"}]}
        if "/threads/active" in url:
            return {"threads": []}
        if "/messages/search" in url:
            return {"total_results": 2, "messages": [
                [{"id": "1445000000000000000", "channel_id": "11", "content": "acct 99990000111122",
                  "author": {"username": "alice"}}],
                [{"id": "1445000000000000001", "channel_id": "12", "content": "core secret",
                  "author": {"username": "bob"}}]]}
        if "/messages" in url:
            return [{"id": "1445000000000000002", "channel_id": "11", "content": "",
                     "embeds": [{"title": "Daily", "description": "Report 品質"}],
                     "author": {"username": "Daily Report", "bot": True}}]
        raise AssertionError(url)


RAW = {
    "guilds": {TEAM_GUILD: {"max_tier": "private", "default_tier": "team",
                            "discord_read": {"enabled": True}},
               HOME_GUILD: {"max_tier": "private", "channels": {"21": {"tier": "private"}},
                            "discord_read": {"enabled": True}}},
}


def _reader(raw=None, tmp=None):
    import tempfile
    from pathlib import Path

    policy = Policy.from_dict(raw or RAW)
    registry = GuildRegistry(Store(Path(tmp or tempfile.mkdtemp()) / "s.db"), lambda: policy)
    http = FakeHttp()
    reader = DiscordReader(lambda: http, lambda: policy, registry.place)
    reader.registry = registry
    return reader, http


OWNER = Viewer("private", owner=True)


def test_points_and_text_helpers(monkeypatch):
    monkeypatch.setenv("DAGENT_TIMEZONE", "UTC")
    moment = datetime.fromisoformat("2026-12-01T09:30:00+08:00")
    assert time_of(snowflake_at(moment)) == moment
    assert point("2026-12-01 09:30") == snowflake_at(datetime.fromisoformat("2026-12-01T09:30:00+00:00"))
    assert point("1445000000000000000") == 1445000000000000000
    with pytest.raises(ReadError):
        point("yesterday")
    text = mask_content("acct 99990000111122 <@1111222233334444555> "
                        "https://discord.com/channels/1/2/1445000000000000000")
    assert text.startswith("acct <id> <@1111222233334444555> https://discord.com/channels/1/2/1445")
    embed = {"title": "T", "fields": [{"name": "a", "value": "b"}]}
    assert message_text({"content": "", "embeds": [embed]}) == "T a: b"


def test_sessions_read_only_their_own_server():
    reader, _ = _reader()

    async def body():
        team = await reader.readable(Viewer("team", TEAM_GUILD, "11"))
        own_thread = await reader.readable(Viewer("team", TEAM_GUILD, "14"))
        top = await reader.readable(Viewer("private", TEAM_GUILD, "11"))
        owner = await reader.readable(OWNER)
        return team, own_thread, top, owner

    team, own_thread, top, owner = asyncio.run(body())
    assert sorted(team) == ["11"]                      # "core" is hidden and not listed
    assert sorted(own_thread) == ["11", "12", "14"]    # its own thread and that thread's parent
    assert sorted(top) == ["11", "12", "14"]           # top tier: the whole server, no other
    assert sorted(owner) == ["11", "12", "14", "21"]   # the owner's local client: everything
    with pytest.raises(ReadError, match="inside a server"):
        asyncio.run(reader.readable(Viewer("team")))
    with pytest.raises(ReadError, match="only this server"):
        asyncio.run(reader.readable(Viewer("private", TEAM_GUILD, "11"), HOME_GUILD))


def test_search_filters_and_masks_for_the_team():
    reader, http = _reader()
    result = asyncio.run(reader.search(Viewer("team", TEAM_GUILD, "11"), "acct", after="2026-12-01"))
    assert [m["channel"] for m in result["messages"]] == ["#general"]  # hidden channel dropped
    assert result["messages"][0]["content"] == "acct <id>"
    search = next(c for c in http.calls if "/messages/search" in c[1])
    params = dict(search[2])
    assert params["content"] == "acct" and params["channel_id"] == "11" and "min_id" in params
    private = asyncio.run(reader.search(Viewer("private", TEAM_GUILD, "11"), "secret"))
    assert {m["channel"] for m in private["messages"]} == {"#general", "#core"}


def test_history_reads_embeds_and_refuses_other_tiers():
    reader, _ = _reader()
    history = asyncio.run(reader.history(Viewer("team", TEAM_GUILD, "11"), limit=5))
    assert history["channel"] == "#general"
    assert history["messages"][0]["content"] == "Daily Report 品質" and history["messages"][0]["bot"]
    with pytest.raises(ReadError, match="not readable"):
        asyncio.run(reader.history(Viewer("team", TEAM_GUILD, "11"), channel="21"))
    with pytest.raises(ReadError, match="not readable"):
        asyncio.run(reader.history(Viewer("team", TEAM_GUILD, "11"), channel="#core"))


def test_servers_must_enable_reading_and_owners_may_allow_cross_reads():
    raw = {**RAW, "guilds": {**RAW["guilds"], HOME_GUILD: {"max_tier": "private",
                                                           "default_tier": "team"}}}
    reader, _ = _reader(raw)
    with pytest.raises(ReadError, match="not enabled"):
        asyncio.run(reader.readable(Viewer("team", HOME_GUILD, "21")))
    crossing = {**RAW, "cross_guild_read": {HOME_GUILD: [TEAM_GUILD]}}
    reader, _ = _reader(crossing)
    readable = asyncio.run(reader.readable(Viewer("private", HOME_GUILD, "21"), TEAM_GUILD))
    assert sorted(readable) == ["11", "12", "14"]


def test_labels_and_thread_names_resolve():
    reader, _ = _reader()

    async def body():
        viewer = OWNER
        listing = await reader.channel_list(viewer)
        ids = {}
        for row in listing["channels"]:  # every label we print resolves back to its id
            ids[row["channel"]] = (await reader._resolve_channel(viewer, row["channel"]))["id"]
        loose = await reader._resolve_channel(viewer, "core>A Thread")
        bare = await reader._resolve_channel(viewer, "a thread")
        return listing, ids, loose, bare

    listing, ids, loose, bare = asyncio.run(body())
    assert ids == {row["channel"]: row["id"] for row in listing["channels"]}
    assert ids["#core › a thread"] == "14" and loose["id"] == "14" and bare["id"] == "14"


def test_forwards_are_read_and_not_called_replies():
    from discord_agent.discord_read import FORWARD

    reader, _ = _reader()
    forward = {"id": "1445000000000000009", "channel_id": "11", "content": "",
               "author": {"username": "carol"},
               "message_reference": {"type": FORWARD, "guild_id": TEAM_GUILD, "channel_id": "11",
                                     "message_id": "1300000000000000000"},
               "message_snapshots": [{"message": {"content": "split feature and predict files",
                                                  "attachments": [{"filename": "plan.md"}]}}]}
    reply = {"id": "1445000000000000010", "channel_id": "11", "content": "ok",
             "author": {"username": "dan"}, "message_reference": {"message_id": "1445000000000000009"}}
    channels = {"11": {"id": "11", "label": "#general", "guild_id": TEAM_GUILD}}
    row = reader._row(Viewer("team", TEAM_GUILD, "11"), forward, channels)
    assert row["content"] == "[forwarded] split feature and predict files"
    assert row["attachments"] == ["plan.md"] and "reply_to" not in row
    assert row["forwarded_from"].endswith(f"/{TEAM_GUILD}/11/1300000000000000000")
    assert reader._row(OWNER, reply, channels)["reply_to"] == "1445000000000000009"


def test_links_anchor_history_and_search_pages():
    reader, http = _reader()
    link = f"https://discord.com/channels/{TEAM_GUILD}/11/1445000000000000000"
    history = asyncio.run(reader.history(OWNER, channel=link, limit=5))
    params = dict(next(c for c in http.calls if c[1].endswith("/channels/11/messages"))[2])
    assert params["around"] == "1445000000000000000"
    assert history["next_before"] == history["next_after"] == "1445000000000000002"
    result = asyncio.run(reader.search(OWNER, "acct", guild=TEAM_GUILD, limit=1,
                                       offset=0))
    assert result["next_offset"] == 1
    paged = asyncio.run(reader.search(OWNER, "acct", guild=TEAM_GUILD, limit=1,
                                      offset=1))
    search_params = [dict(c[2]) for c in http.calls if "/messages/search" in c[1]]
    assert search_params[-1]["offset"] == "1" and "next_offset" not in paged


def test_output_budget_ends_as_valid_json():
    import json as _json

    from discord_agent.discord_read import fit

    rows = [{"id": str(1445000000000000000 + i), "content": "x" * 500} for i in range(60)]
    history = _json.loads(fit({"channel": "#general", "messages": rows}, budget=5000))
    assert history["truncated"] and 0 < len(history["messages"]) < 60
    assert history["next_after"] == history["messages"][-1]["id"]
    search = _json.loads(fit({"total_results": 60, "offset": 0, "returned": 60,
                              "messages": rows}, budget=5000))
    assert search["truncated"] and search["next_offset"] == len(search["messages"])
    small = {"channel": "#general", "messages": rows[:2]}
    assert _json.loads(fit(small)) == small


def test_stale_note_flags_a_moved_checkout():
    from discord_agent.discord_read import stale_note

    current = {"sha": "aaa111"}
    annotate = stale_note("aaa111", lambda: current["sha"])
    assert "stale_server" not in annotate({"messages": []})
    current["sha"] = "bbb222"
    note = annotate({"messages": []})["stale_server"]
    assert "aaa111" in note and "bbb222" in note and "/mcp" in note
    assert "stale_server" not in stale_note("unknown", lambda: "bbb222")({})


def test_components_v2_cards_are_read():
    from discord_agent.discord_read import message_text

    card = {"id": "1111222233334444666", "channel_id": "11", "content": "", "flags": 32768,
            "author": {"username": "Agent Dev", "bot": True},
            "components": [{"type": 17, "components": [
                {"type": 10, "content": "## 11 月報告"},
                {"type": 10, "content": "淨額 45,703"},
                {"type": 12, "items": [{"media": {"url": "https://cdn/x/chart.png"}}]},
                {"type": 13, "file": {"url": "https://cdn.discordapp.com/attachments/1/2/fills.csv?ex=1"},
                 "name": "fills.csv"},
                {"type": 10, "content": "-# 來源：https://discord.com/channels/1/2/3"}]},
                {"type": 1, "components": [{"type": 2, "label": "送出"}]}]}
    text = message_text(card)
    assert text.startswith("## 11 月報告 淨額 45,703 [image: attachment] [file: fills.csv]")
    assert "來源" in text and "送出" not in text
    reader, _ = _reader()
    row = reader._row(OWNER, card, {"11": {"id": "11", "label": "#general",
                                                        "guild_id": TEAM_GUILD}})
    assert row["attachments"] == ["fills.csv"] and row["bot"]
