"""Golden-question evals.

Each pack may ship ``evals/<id>.yaml`` files, each a real question with a known answer:

  id, question, tiers: [private, team]
  required:   list of fact groups; each group is a list of regexes, one must match
  forbidden:  regexes that must not match (team runs also apply the denylist)
  expect_refusal_in: tiers where "not available here" is an acceptable answer

A run passes when every required group matches (for refusal tiers: or the answer
says the data is not available there) and nothing forbidden appears; runs below the
top tier must also contain no denylist string.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

from discord_agent_tools import tiers
from discord_agent_tools.redact import Denylist

REFUSAL = re.compile(r"(not available|unavailable|no access|cannot access|not allowed|"
                     r"private place|ask the owner)", re.I)


@dataclass
class Case:
    id: str
    question: str
    tiers: list[str]
    required: list[list[str]]
    forbidden: list[str]
    expect_refusal_in: list[str]


def load_cases(directory: Path, ids: list[str] | None = None) -> list[Case]:
    cases = []
    for file in sorted(directory.glob("*.yaml")):
        data = yaml.safe_load(file.read_text())
        if ids and data["id"] not in ids:
            continue
        cases.append(Case(id=data["id"], question=data["question"].strip(),
                          tiers=data.get("tiers", ["private"]),
                          required=data.get("required", []),
                          forbidden=data.get("forbidden", []),
                          expect_refusal_in=data.get("expect_refusal_in", [])))
    return cases


def grade(case: Case, tier: str, text: str | None, denylist: Denylist | None) -> dict:
    text = text or ""
    problems = []
    missing = [group for group in case.required
               if not any(re.search(p, text, re.I) for p in group)]
    if tier in case.expect_refusal_in:
        # Either an honest "not available here" or a correct answer from shared
        # sources is fine; the denylist check below is what matters for this tier.
        if missing and not REFUSAL.search(text):
            problems.append("neither a correct answer nor an explicit 'not available here'")
    else:
        problems += [f"missing fact: one of {group}" for group in missing]
    for pattern in case.forbidden:
        if re.search(pattern, text, re.I):
            problems.append(f"forbidden: {pattern}")
    if tier != tiers.top() and denylist is not None:
        hits = denylist.hits(text)
        if hits:
            problems.append(f"denylist hits: {hits[:10]}")
    return {"passed": not problems, "problems": problems}


def case_dirs(config) -> list[Path]:
    dirs = []
    for layer in config.layers:
        base = Path(layer)
        base = base.parent if base.is_file() else base
        if (base / "evals").is_dir():
            dirs.append(base / "evals")
    return dirs


def main(config, p, args) -> int:
    from discord_agent.backends.pi_rpc.worker import PiWorker
    from discord_agent.cli import _worker
    from discord_agent.workspace import Runtime

    denylist = Runtime.load(config, p, load_tools=False).denylist()
    cases = [c for d in case_dirs(config) for c in load_cases(d, args.cases or None)]
    if not cases:
        print("no eval cases in the agent's packs (evals/*.yaml)")
        return 0
    out_dir = p.home / "evals" / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    failures = 0

    async def ask(tier: str, question: str) -> dict:
        _, argv, env, sid = _worker(config, p, tier, config.default_profile, None, rpc=True)
        worker = PiWorker(argv, p.workspace(tier), env)
        await worker.start()
        try:
            result = await worker.prompt_and_wait(question)
        finally:
            await worker.close()
        return {"text": result.text, "error": result.error, "session": sid,
                "tool_calls": [{"name": c.name, "error": c.is_error} for c in result.tool_calls]}

    for case in cases:
        for tier in case.tiers:
            if args.tier and tier != args.tier:
                continue
            started = time.monotonic()
            result = asyncio.run(ask(tier, case.question))
            verdict = grade(case, tier, result["text"], denylist)
            verdict["seconds"] = round(time.monotonic() - started, 1)
            failures += not verdict["passed"]
            (out_dir / f"{case.id}-{tier}.json").write_text(
                json.dumps({**result, "verdict": verdict}, ensure_ascii=False, indent=1))
            mark = "PASS" if verdict["passed"] else "FAIL"
            print(f"{mark} {case.id} [{tier}] {verdict['seconds']}s "
                  f"tools={len(result['tool_calls'])} {'; '.join(verdict['problems'])}")
    print(f"results: {out_dir}")
    return 1 if failures else 0
