"""Titles for threads the bot creates.

A thread is created at once with a provisional title (the question, cut at a word
boundary) carrying the ``[bot]`` prefix that sets it apart from threads people open.
A short summary title is then asked from the tier's title model (``titles`` in
profiles.yaml, a light model; the quick model otherwise) in a one-shot Pi run without
tools, session or extensions, and replaces the provisional one if it arrives.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re

from discord_agent.backends.pi_rpc.launch import SECRET_ENV, pi_binary

log = logging.getLogger(__name__)

MAX_NAME = 100  # Discord's thread name limit
MAX_BODY = 60
MENTION = re.compile(r"<[@#][!&]?\d+>")
PROMPT = ("Write a title for a chat thread that starts with the question below. At most 8 "
          "words (20 characters in Chinese), in the language of the question, no quotes, no "
          "trailing punctuation. Output only the title.\n\nQuestion:\n{question}")


def _cut(text: str, limit: int) -> str:
    text = " ".join(MENTION.sub("", text).split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip(" ,.;:\uff0c\u3002\uff1b\uff1a") + "…"


def prefix(config) -> str:
    return config.branding.thread_prefix if config is not None else ""


def provisional(question: str, config=None) -> str:
    return (prefix(config) + (_cut(question, MAX_BODY) or "conversation"))[:MAX_NAME]


def clean(raw: str) -> str | None:
    """The first meaningful line of a model reply as a title body, or None."""
    for line in raw.splitlines():
        line = line.strip().strip("#*` ")
        # "Title:" in English, Traditional and Simplified Chinese; full-width punctuation.
        line = re.sub("^(title|\u6a19\u984c|\u6807\u9898)\\s*[:\uff1a]\\s*", "", line,
                      flags=re.IGNORECASE)
        line = line.strip().strip("#*`\"'\u300c\u300d\u201c\u201d").strip()
        if line:
            return _cut(line, MAX_BODY).rstrip("\u3002.")
    return None


async def summarize(runtime, tier: str, model: str, question: str,
                    timeout: float = 30.0) -> str | None:
    """A summary title from the tier's own model and login; None on any failure."""
    paths = runtime.paths
    env = {**os.environ, "PI_CODING_AGENT_DIR": str(paths.agent_dir(tier))}
    for key in SECRET_ENV:
        env.pop(key, None)
    scratch = paths.scratch(tier, "titles")
    scratch.mkdir(parents=True, exist_ok=True)
    # stdin must be closed: with a pipe open, `pi -p` waits for input after the prompt.
    argv = [pi_binary(runtime), "-p", "--no-session", "-nt", "-nc", "-ns", "-np", "-ne",
            "--model", model, "--thinking", "off",
            PROMPT.format(question=question[:1500])]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(scratch), env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as error:
        log.warning("title summary failed to start: %s", error)
        return None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        log.warning("title summary timed out")
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return None
    if proc.returncode != 0:
        log.warning("title summary exited %s: %s", proc.returncode, err.decode()[-200:])
        return None
    return clean(out.decode(errors="replace"))
