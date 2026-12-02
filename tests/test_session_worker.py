"""SessionWorker and the Pi RPC backend against a real Pi worker and a scripted model."""

import asyncio

import pytest
from conftest import make_runtime, needs_pi, worker_factory
from scripted_model import scripted_model, write_instance

from discord_agent.agent.events import TurnEvent

pytestmark = needs_pi


class Recorder:
    def __init__(self, name: str):
        self.name = name
        self.events: list[TurnEvent] = []
        self.done = asyncio.Event()

    async def on_event(self, event: TurnEvent) -> None:
        self.events.append(event)
        if event.kind == "done":
            self.done.set()

    def kinds(self) -> list[str]:
        return [e.kind for e in self.events]

    def answer(self) -> str:
        return next((e.text for e in self.events if e.kind == "answer"), "")

    def outcome(self) -> str:
        return next(e.outcome for e in self.events if e.kind == "done")


def _factory(home):
    return worker_factory(make_runtime(home))


SPEC = dict(tier="private", profile="quick", exec_mode="none", model="dagent-test/scripted",
            thinking="off")


async def _with_pool(body, home, **pool_args):
    from discord_agent.backends.pi_rpc.pool import PiRpcBackend, WorkerSpec

    pool = PiRpcBackend(_factory(home), **pool_args)
    try:
        return await body(pool, WorkerSpec(**SPEC))
    finally:
        await pool.close_all()


def test_follow_up_answers_route_in_order(instance):
    async def body(pool, spec):
        worker = await pool.acquire("s-follow", spec)
        first, second = Recorder("first"), Recorder("second")
        await worker.submit("alpha question", first)
        await asyncio.sleep(0.5)  # the first run is waiting on the model
        assert worker.busy
        await worker.submit("beta question", second)
        await asyncio.wait_for(asyncio.gather(first.done.wait(), second.done.wait()), 60)
        return first, second

    with scripted_model([], delay=1.5) as base_url:
        write_instance(instance, base_url)
        first, second = asyncio.run(_with_pool(body, instance))
    assert first.outcome() == second.outcome() == "answered"
    assert first.answer().endswith("alpha question")
    assert second.answer().endswith("beta question")
    assert [e.queued for e in second.events if e.kind == "accepted"] == [True]


def test_tools_reach_the_current_prompt_and_abort_ends_all(instance):
    async def body(pool, spec):
        worker = await pool.acquire("s-abort", spec)
        first, queued = Recorder("first"), Recorder("queued")
        await worker.submit("run tools", first)
        await asyncio.sleep(0.5)
        await worker.submit("never answered", queued)
        await asyncio.sleep(1.0)
        assert await pool.abort("s-abort")
        await asyncio.wait_for(asyncio.gather(first.done.wait(), queued.done.wait()), 60)
        # The worker stays usable after an abort.
        third = Recorder("third")
        await worker.submit("after abort", third)
        await asyncio.wait_for(third.done.wait(), 60)
        return first, queued, third

    calls = [("tool_search", {"query": "x"})] * 5
    with scripted_model(calls, delay=0.6) as base_url:
        write_instance(instance, base_url)
        first, queued, third = asyncio.run(_with_pool(body, instance))
    assert first.outcome() == "aborted" and queued.outcome() == "aborted"
    assert "tool_start" in first.kinds() and "tool_start" not in queued.kinds()
    assert third.outcome() == "answered"


def test_pool_reuses_respawns_and_limits(instance):
    from discord_agent.backends.pi_rpc.pool import PoolError, WorkerSpec

    async def body(pool, spec):
        a = await pool.acquire("s-a", spec)
        assert await pool.acquire("s-a", spec) is a
        research = WorkerSpec(**{**SPEC, "profile": "research"})
        a2 = await pool.acquire("s-a", research)  # idle: restarted with the new spec
        assert a2 is not a and a2.spec == research
        b = await pool.acquire("s-b", spec)
        busy = Recorder("b")
        await b.submit("slow", busy)
        await asyncio.sleep(0.3)
        with pytest.raises(PoolError):
            await pool.acquire("s-b", research)  # busy and a different spec
        c = await pool.acquire("s-c", spec)  # full: evicts idle s-a, not busy s-b
        assert pool.get("s-a") is None and pool.get("s-b") is b
        busy_c = Recorder("c")
        await c.submit("slow too", busy_c)
        with pytest.raises(PoolError):
            await pool.acquire("s-d", spec)  # every worker is busy
        # The model holds every answer for minutes, so "busy" cannot lapse even when a
        # loaded machine takes tens of seconds per worker start; abort to finish.
        assert await pool.abort("s-b") and await pool.abort("s-c")
        await asyncio.wait_for(asyncio.gather(busy.done.wait(), busy_c.done.wait()), 120)
        return True

    with scripted_model([], delay=300.0) as base_url:
        write_instance(instance, base_url)
        asyncio.run(_with_pool(body, instance, max_workers=2))


def test_usage_events_and_steering(instance):
    async def body(pool, spec):
        worker = await pool.acquire("s-steer", spec)
        first, steer = Recorder("first"), Recorder("steer")
        await worker.submit("first task", first)
        await asyncio.sleep(0.5)
        await worker.submit("steer it", steer, when_busy="steer")
        await asyncio.wait_for(asyncio.gather(first.done.wait(), steer.done.wait()), 60)
        stats = await worker.stats()
        return first, steer, stats

    calls = [("tool_search", {"query": "x"})]
    with scripted_model(calls, delay=0.8) as base_url:
        write_instance(instance, base_url)
        first, steer, stats = asyncio.run(_with_pool(body, instance))
    usages = [e.usage for e in first.events if e.kind == "usage"]
    assert usages and all(u.model for u in usages)
    assert first.outcome() == "answered" and steer.outcome() in ("answered", "no_answer")
    assert stats.get("tokens") is not None


def test_interrupt_aborts_then_runs(instance):
    async def body(pool, spec):
        worker = await pool.acquire("s-int", spec)
        first, second = Recorder("first"), Recorder("second")
        await worker.submit("long task", first)
        await asyncio.sleep(0.5)
        await worker.submit("new direction", second, when_busy="interrupt")
        await asyncio.wait_for(asyncio.gather(first.done.wait(), second.done.wait()), 60)
        return first, second

    with scripted_model([], delay=1.0) as base_url:
        write_instance(instance, base_url)
        first, second = asyncio.run(_with_pool(body, instance))
    assert first.outcome() == "aborted"
    assert second.outcome() == "answered" and second.answer().endswith("new direction")


def test_missing_provider_login_is_reported_once(instance, monkeypatch):
    """A model whose provider has no login: the sink gets one error and the caller a
    TurnReported, so the gateway does not post a second "internal error"."""
    from discord_agent.agent.backend import TurnReported
    from discord_agent.backends.pi_rpc.pool import WorkerSpec

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    write_instance(instance, "http://127.0.0.1:9/v1")

    async def body(pool, _spec):
        spec = WorkerSpec(**{**SPEC, "model": "anthropic/claude-haiku-5-5"})
        worker = await pool.acquire("s-nologin", spec)
        sink = Recorder("nologin")
        with pytest.raises(TurnReported, match="No API key found for anthropic"):
            await worker.submit("hello", sink)
        assert [e.kind for e in sink.events].count("done") == 1
        assert sink.outcome() == "error"

    asyncio.run(_with_pool(body, instance))
