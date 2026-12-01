import asyncio
import itertools
import json

from discord_agent.agent.backend import SessionSpec
from discord_agent.agent.events import ToolCall, TurnEvent, Usage
from discord_agent.gateway import hooks, render
from discord_agent.gateway.attachments import collect
from discord_agent.gateway.sink import DiscordSink
from discord_agent.i18n import t
from discord_agent.store import SessionRow


def test_tables_become_aligned_code_blocks():
    text = "結果：\n\n| 標的 | 成交 |\n|---|---:|\n| 111012 | **11** |\n| 128xxx | 3 |\n\n結束"
    out = render.tables_to_code(text)
    assert "|---" not in out
    block = out.split("```")[1].strip("\n").splitlines()
    assert block[0].startswith("標的") and set(block[1]) <= {"-", " "}
    assert render.display_width(block[0].split("  ")[0]) == 4  # CJK counts double
    assert "11" in block[2] and "**" not in block[2]
    fenced = "```\n| a | b |\n|---|---|\n```"
    assert render.tables_to_code(fenced) == fenced  # tables inside code stay as they are


def test_chunks_respect_limits_and_fences():
    long_code = "```python\n" + "\n".join(f"x{i} = {i}" for i in range(600)) + "\n```"
    parts = render.chunk("intro\n\n" + long_code, limit=500)
    assert len(parts) > 3 and all(len(p) <= 500 for p in parts)
    for part in parts:
        assert part.count("```") % 2 == 0, part[:80]
    assert parts[1].startswith("```python")
    words = render.chunk("word " * 1000, limit=300)
    assert all(len(p) <= 300 for p in words)
    short, too_long = render.prepare_answer("hi")
    assert short == ["hi"] and not too_long
    first, too_long = render.prepare_answer("para\n\n" * 3000)
    assert too_long and len(first) == 1


def test_progress_and_footer():
    text = render.progress(12.4, [("mcp__agent__context_search", "ok"), ("read", "running")])
    assert "12s" in text and "context_search ✓" in text and "read …" in text
    assert "Queued" in render.progress(0, [], queued=True)
    assert "排隊" in render.progress(0, [], queued=True, locale="zh-TW")
    footer = render.footer(tier="team", profile="quick", model="provider/model-x", tools=1,
                           seconds=3.2)
    assert footer == "-# team · quick · model-x · 1 tool · 3s"


class FakeMessage:
    ids = itertools.count(100)

    def __init__(self, channel, **kwargs):
        self.id = next(self.ids)
        self.channel = channel
        self.content = kwargs.get("content")
        self.view = kwargs.get("view")
        self.files = kwargs.get("files")
        self.reference = kwargs.get("reference")
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        self.content = kwargs.get("content", self.content)
        self.view = kwargs.get("view", self.view)


class FakeChannel:
    def __init__(self):
        self.sent: list[FakeMessage] = []

    async def send(self, **kwargs):
        message = FakeMessage(self, **kwargs)
        self.sent.append(message)
        return message


class FakeUI:
    def __init__(self, deny=()):
        self.deny = set(deny)
        self.links = []
        self.alerts = []
        self.records = []

    def stop_view(self, sid):
        return f"stop:{sid}"

    def thread_view(self, sid):
        return f"thread:{sid}"

    async def hook_files(self, calls, session):
        return [("hooked", c.name) for c in calls if c.name.endswith("make_chart")]

    def file(self, name, text):
        return (name, len(text))

    def link(self, message_id, sid):
        self.links.append((message_id, sid))

    def denylist_hits(self, text):
        return sorted(t for t in self.deny if t in text)

    async def alert_admins(self, text):
        self.alerts.append(text)

    async def offer_feedback(self, message):
        self.feedback_on = message.id

    def record(self, kind, **fields):
        self.records.append((kind, fields))


SESSION = SessionRow("s-1", "team", "quick", "discord", "g", "c", None, "u", None, "t", 0.0, 0.0)
SPEC = SessionSpec("team", "quick", "none", "provider/model-x", "low")


def _run_sink(events, audience="team", deny=(), offer=True, locale=None, usage=None):
    async def body():
        channel, ui = FakeChannel(), FakeUI(deny)
        sink = DiscordSink(ui, channel=channel, session=SESSION, spec=SPEC, audience=audience,
                           offer_thread=offer, where="g #c", locale=locale,
                           trusted=audience == "private", on_usage=usage)
        await sink.begin()
        for event in events:
            await sink.on_event(event)
        return channel, ui
    return asyncio.run(body())


def _tool(name, error=False):
    return ToolCall(id=name, name=name, args={}, is_error=error)


def test_sink_turns_status_into_answer_with_thread_button():
    channel, ui = _run_sink([
        TurnEvent("accepted"), TurnEvent("tool_start", tool=_tool("mcp__agent__context_search")),
        TurnEvent("tool_end", tool=_tool("mcp__agent__context_search")),
        TurnEvent("answer", text="答案在這裡"), TurnEvent("done", outcome="answered")])
    assert len(channel.sent) == 1
    status = channel.sent[0]
    assert status.view == "thread:s-1"
    assert status.content.startswith("答案在這裡") and "1 tool" in status.content
    assert ui.links == [(status.id, "s-1")]
    assert [k for k, _ in ui.records] == ["answer"]
    assert ui.feedback_on == status.id  # 👍/👎 go on the answer


def test_sink_splits_long_answers_and_attaches_very_long_ones():
    long = "\n\n".join(f"段落 {i} " + "內容" * 600 for i in range(3))
    channel, ui = _run_sink([TurnEvent("answer", text=long), TurnEvent("done", outcome="answered")])
    assert len(channel.sent) >= 2 and all(len(m.content) <= 2000 for m in channel.sent)
    assert channel.sent[-1].view == "thread:s-1" and channel.sent[0].view is None
    assert {m.id for m in channel.sent} == {i for i, _ in ui.links}
    assert ui.feedback_on == channel.sent[-1].id  # on the last chunk
    huge = "x " * 20000
    channel, _ = _run_sink([TurnEvent("answer", text=huge), TurnEvent("done", outcome="answered")])
    assert channel.sent[-1].files == [("answer.md", len(huge))]
    # With a tool call there is a status message, and the files land on it.
    tool = _tool("mcp__agent__docs_search")
    channel, _ = _run_sink([TurnEvent("tool_start", tool=tool), TurnEvent("tool_end", tool=tool),
                            TurnEvent("answer", text=huge), TurnEvent("done", outcome="answered")])
    assert channel.sent[0].edits[-1]["attachments"] == [("answer.md", len(huge))]


def test_tripwire_blocks_team_answers_but_not_private_ones():
    leaky = [TurnEvent("answer", text="the files are on secret-host-9"),
             TurnEvent("done", outcome="answered")]
    channel, ui = _run_sink(leaky, audience="team", deny=["secret-host-9"])
    assert channel.sent[0].content == t("sink.blocked")
    assert ui.alerts and "secret-host-9" not in ui.alerts[0]
    assert ui.records[0][0] == "tripwire" and ui.records[0][1]["hits"] == ["secret-host-9"]
    channel, ui = _run_sink(leaky, audience="private", deny=["secret-host-9"])
    assert "secret-host-9" in channel.sent[0].content and not ui.alerts


def test_sink_reports_outcomes_without_answers():
    channel, _ = _run_sink([TurnEvent("done", outcome="aborted")])
    assert channel.sent[0].content.startswith("⏹️ Stopped")
    channel, _ = _run_sink([TurnEvent("done", outcome="aborted")], locale="zh-TW")
    assert channel.sent[0].content.startswith("⏹️ 已停止")
    channel, _ = _run_sink([TurnEvent("done", outcome="error", text="429 rate limited")])
    assert "429 rate limited" in channel.sent[0].content
    channel, _ = _run_sink([TurnEvent("note", text="private musing")], audience="team")


class FakeAttachment:
    def __init__(self, filename, data, content_type=None):
        self.filename = filename
        self.data = data
        self.size = len(data)
        self.content_type = content_type

    async def read(self):
        return self.data


def test_attachments_split_into_images_text_and_skipped(tmp_path):
    files = [FakeAttachment("nav.png", b"\x89PNG fake", "image/png"),
             FakeAttachment("fills.csv", b"time,qty\n09:30,10\n", "text/csv"),
             FakeAttachment("model.bin", b"\x00" * 10, "application/octet-stream"),
             FakeAttachment("big.log", b"x" * (300 << 10), "text/plain")]
    intake = asyncio.run(collect(files, tmp_path))
    assert len(intake.images) == 1 and intake.images[0]["mimeType"] == "image/png"
    assert "fills.csv" in intake.text and "09:30,10" in intake.text
    assert "model.bin (type not supported)" in intake.text and "big.log (over 256 KB)" in intake.text
    assert [r["name"] for r in intake.receipts] == ["nav.png", "fills.csv"]
    kept = sorted(p.name.split("-", 1)[1] for p in tmp_path.rglob("*") if p.is_file())
    assert kept == ["fills.csv", "nav.png"]


def test_quick_answers_skip_the_status_message_and_type_instead():
    class TypingChannel(FakeChannel):
        typing_entered = 0

        def typing(self):
            channel = self

            class Typing:
                async def __aenter__(self):
                    channel.typing_entered += 1

                async def __aexit__(self, *exc):
                    return False
            return Typing()

    async def body():
        channel, ui = TypingChannel(), FakeUI()
        sink = DiscordSink(ui, channel=channel, session=SESSION, spec=SPEC, audience="team",
                           reply_to="question")
        await sink.begin()
        await asyncio.sleep(0)  # let the typing task start
        await sink.on_event(TurnEvent("accepted"))
        await sink.on_event(TurnEvent("answer", text="短答"))
        await sink.on_event(TurnEvent("done", outcome="answered"))
        return channel

    channel = asyncio.run(body())
    assert channel.typing_entered == 1
    assert len(channel.sent) == 1 and channel.sent[0].content.startswith("短答")
    assert channel.sent[0].reference == "question" and not channel.sent[0].edits


def test_usage_events_go_to_accounting_and_tool_files_attach(tmp_path):
    seen = []
    chart = _tool("mcp__agent__make_chart")
    channel, _ = _run_sink([TurnEvent("usage", usage=Usage(10, 5, model="m")),
                            TurnEvent("tool_start", tool=chart), TurnEvent("tool_end", tool=chart),
                            TurnEvent("answer", text="see chart"),
                            TurnEvent("done", outcome="answered")], usage=seen.append)
    assert seen and seen[0].input == 10
    assert channel.sent[0].edits[-1]["attachments"] == [("hooked", "mcp__agent__make_chart")]


def test_files_hook_only_attaches_inside_allowed_roots(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "plot.png").write_bytes(b"png")
    (tmp_path / "secret.txt").write_text("no")
    result = {"files": [{"path": str(scratch / "plot.png"), "name": "plot.png"},
                        {"path": str(tmp_path / "secret.txt")},
                        {"path": str(scratch / "../secret.txt")}]}
    call = ToolCall("1", "mcp__agent__x", {}, result_text=json.dumps(result))
    ctx = hooks.HookContext("s", "team", (scratch,))
    assert hooks.files_hook(call, ctx) == [("plot.png", b"png")]
    assert hooks.files_hook(ToolCall("2", "y", {}, result_text="not json"), ctx) == []
