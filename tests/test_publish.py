"""Drafts, confirmation and Components V2 posts (discord_agent.publish) against fake Discord objects."""

import asyncio
import itertools

import discord
import pytest

from discord_agent.daemon import GuildRegistry
from discord_agent.policy import Policy
from discord_agent.publish import MAX_FILES, Publisher, PublishError
from discord_agent.store import Store
from discord_agent_tools.redact import Denylist

TEAM_GUILD, TEAM_CHANNEL, PRIVATE_CHANNEL = "100", "11", "21"
ids = itertools.count(5000)


class FakeMessage:
    def __init__(self, channel, **kwargs):
        self.id = next(ids)
        self.channel = channel
        self.kwargs = kwargs
        self.jump_url = f"https://discord.com/channels/{TEAM_GUILD}/{channel.id}/{self.id}"
        self.threads = []

    async def create_thread(self, name, auto_archive_duration):
        thread = FakeChannel(str(next(ids)), name)
        self.threads.append(thread)
        return thread


class FakeChannel:
    def __init__(self, cid, name, guild=None):
        self.id = int(cid)
        self.name = name
        self.guild = guild
        self.sent = []

    async def send(self, content=None, **kwargs):
        message = FakeMessage(self, content=content, **kwargs)
        self.sent.append(message)
        return message

    def get_partial_message(self, message_id):
        return ("partial", message_id)

    @property
    def jump_url(self):
        return f"https://discord.com/channels/{TEAM_GUILD}/{self.id}"


class FakeGuild:
    def __init__(self, gid, name):
        self.id = int(gid)
        self.name = name


class FakeUser:
    def __init__(self):
        self.dms = []

    async def send(self, **kwargs):
        message = FakeMessage(FakeChannel("1", "dm"), **kwargs)
        self.dms.append(message)
        return message


class FakeClient:
    def __init__(self):
        guild = FakeGuild(TEAM_GUILD, "Team")
        self.channels = {TEAM_CHANNEL: FakeChannel(TEAM_CHANNEL, "general", guild),
                         PRIVATE_CHANNEL: FakeChannel(PRIVATE_CHANNEL, "private-bot", guild)}
        self.users = {}

    async def fetch_channel(self, cid):
        return self.channels[str(cid)]

    async def fetch_user(self, uid):
        return self.users.setdefault(str(uid), FakeUser())


def _publisher(tmp_path, **publish):
    policy = Policy.from_dict({
        "owners": ["900"],
        "guilds": {TEAM_GUILD: {"max_tier": "private", "default_tier": "team",
                                "profiles": ["quick", "research"], "default_profile": "research",
                                "channels": {PRIVATE_CHANNEL: {"tier": "private"}},
                                "publish": {"default_channel": TEAM_CHANNEL, **publish}}}})
    records = []
    client = FakeClient()
    store = Store(tmp_path / "state.db")
    registry = GuildRegistry(store, lambda: policy)
    pub = Publisher(client, store, lambda: policy, registry.place, tmp_path,
                    lambda: Denylist(tokens=["secret-host-9"]),
                    lambda kind, **f: records.append((kind, f)),
                    invoke_default=lambda tier: "admins" if tier == "private" else "everyone")
    return pub, client, records


def create(pub, **kwargs):
    kwargs.setdefault("origin_guild", TEAM_GUILD)
    kwargs.setdefault("default_channel", TEAM_CHANNEL)
    return asyncio.run(pub.create(**kwargs))


def test_card_layout_files_and_long_bodies(tmp_path):
    pub, _, _ = _publisher(tmp_path)
    png = tmp_path / "chart.png"
    png.write_bytes(b"\x89PNG fake")
    csv = tmp_path / "fills.csv"
    csv.write_text("a,b\n1,2\n")
    draft = {"id": "d1", "title": "November report", "body": "x" * 5000,
             "sources": ["https://discord.com/channels/1/2/3"], "files": [str(png), str(csv)],
             "mode": "post"}

    async def body():
        return pub.card(draft, header="Draft", buttons=True)

    view, files = asyncio.run(body())
    assert isinstance(view, discord.ui.LayoutView)
    assert [f.filename for f in files] == ["chart.png", "fills.csv", "body.md"]
    assert [type(c).__name__ for c in view.children] == ["TextDisplay", "Container", "ActionRow"]
    inner = [type(c).__name__ for c in view.children[1].children]
    assert inner[:2] == ["TextDisplay", "TextDisplay"] and "MediaGallery" in inner
    assert inner.count("File") == 2
    buttons = [b.custom_id for b in view.children[2].children]
    assert buttons == ["dagent:draft:send:d1", "dagent:draft:cancel:d1"]


def test_default_is_a_dm_card_for_the_requester(tmp_path):
    pub, client, records = _publisher(tmp_path)
    result = create(pub, content_tier="team", requester="301", origin="s1", title="T", body="B")
    assert result["status"] == "pending"
    assert len(client.users["301"].dms) == 1 and not client.channels[TEAM_CHANNEL].sent
    draft = pub.store.draft(result["draft"])
    assert draft["status"] == "pending" and draft["confirm_message"]
    assert records[0][0] == "draft" and records[0][1]["confirm"] == "dm"


def test_direct_places_post_at_once_and_threads_get_a_seeded_session(tmp_path):
    pub, client, _ = _publisher(tmp_path, confirm="direct")
    result = create(pub, content_tier="team", requester="301", origin="s1", title="T",
                    body="card body", mode="thread", sources=["https://x/1"])
    assert result["status"] == "sent" and result["thread"]
    message = client.channels[TEAM_CHANNEL].sent[0]
    assert isinstance(message.kwargs["view"], discord.ui.LayoutView)
    session = pub.store.session_for_thread(str(message.threads[0].id))
    assert session.tier == "team" and session.profile == "research"
    assert "card body" in session.seed and "https://x/1" in session.seed


def test_private_content_for_a_team_channel_needs_an_admin(tmp_path):
    pub, client, _ = _publisher(tmp_path, confirm="direct")
    with pytest.raises(PublishError, match="only an\nadmin|only an admin"):
        create(pub, content_tier="private", requester="301", origin="s1", title="T", body="B")
    result = create(pub, content_tier="private", requester="900", origin="operator",
                    title="T", body="B")
    assert result["status"] == "pending"  # never direct, even where direct is allowed
    assert client.users["900"].dms and not client.channels[TEAM_CHANNEL].sent


def test_drafts_stay_in_their_own_server(tmp_path):
    pub, _, _ = _publisher(tmp_path)
    with pytest.raises(PublishError, match="server its conversation"):
        create(pub, content_tier="team", requester="301", origin="s1", title="T", body="B",
               origin_guild="999")
    # Owners may cross servers (still confirmed by DM).
    assert create(pub, content_tier="team", requester="900", origin="s1", title="T", body="B",
                  origin_guild="999")["status"] == "pending"


def test_denylist_blocks_posts_below_the_top_tier(tmp_path):
    pub, client, records = _publisher(tmp_path)
    result = create(pub, content_tier="team", requester="301", origin="s1", title="T",
                    body="on secret-host-9")
    draft = pub.store.draft(result["draft"])
    with pytest.raises(PublishError, match="must not reach"):
        asyncio.run(pub.post(draft))
    assert pub.store.draft(result["draft"])["status"] == "failed"
    assert not client.channels[TEAM_CHANNEL].sent and records[-1][0] == "tripwire"
    ok = create(pub, content_tier="private", requester="900", origin="operator", title="T",
                body="on secret-host-9", channel=PRIVATE_CHANNEL)
    asyncio.run(pub.post(pub.store.draft(ok["draft"])))
    assert client.channels[PRIVATE_CHANNEL].sent


def test_files_rate_and_modes(tmp_path):
    pub, _, _ = _publisher(tmp_path)
    exe = tmp_path / "run.sh"
    exe.write_text("echo")
    with pytest.raises(PublishError, match="not allowed"):
        create(pub, content_tier="team", requester="301", origin="s", title="T", body="B",
               files=[str(exe)])
    many = []
    for i in range(MAX_FILES + 1):
        f = tmp_path / f"f{i}.csv"
        f.write_text("x")
        many.append(str(f))
    with pytest.raises(PublishError, match="at most"):
        create(pub, content_tier="team", requester="301", origin="s", title="T", body="B",
               files=many)
    with pytest.raises(PublishError, match="message link"):
        create(pub, content_tier="team", requester="301", origin="s", title="T", body="B",
               mode="reply")
    with pytest.raises(PublishError, match="working directory"):
        create(pub, content_tier="team", requester="301", origin="s", title="T", body="B",
               files=many[:1], allowed_roots=[tmp_path / "scratch"])
    kept = create(pub, content_tier="team", requester="302", origin="s", title="T", body="B",
                  files=many[:1], allowed_roots=[tmp_path])
    path = pub.store.draft(kept["draft"])["files"][0]
    assert path.startswith(str(tmp_path / "drafts")) and path.endswith("f0.csv")
    for _ in range(9):
        create(pub, content_tier="team", requester="302", origin="s", title="T", body="B")
    with pytest.raises(PublishError, match="per hour"):
        create(pub, content_tier="team", requester="302", origin="s", title="T", body="B")


def test_card_tables_become_aligned_code_blocks(tmp_path):
    pub, _, _ = _publisher(tmp_path)
    draft = {"id": "d2", "title": "T", "sources": [], "files": [], "mode": "post",
             "body": "Result:\n\n| 日期 | 損益 |\n|---|---:|\n| 11-04 | +32,700 |\n| 11-16 | -9,638 |"}

    async def body():
        return pub.card(draft)

    view, _ = asyncio.run(body())
    text = view.children[0].children[1].content
    assert "|---" not in text and "```" in text
    rows = text.split("```")[1].strip("\n").splitlines()
    assert rows[0].startswith("日期") and rows[2].startswith("11-04")
    assert rows[2].index("+32,700") == rows[0].index("損益") + 2  # CJK header counts double
