import json

from discord_agent.backends.pi_rpc.worker import split_records
from discord_agent.evals import Case, grade
from discord_agent_tools.redact import Denylist


def test_split_records_only_on_lf():
    record = json.dumps({"type": "message", "text": "a b c"}, ensure_ascii=False)
    buffer = bytearray((record + "\n" + '{"type":"x"}\n{"partial"').encode())
    records = split_records(buffer)
    assert [json.loads(r)["type"] for r in records] == ["message", "x"]
    assert json.loads(records[0])["text"] == "a b c"
    assert bytes(buffer) == b'{"partial"'


def _case():
    return Case(id="G", question="q", tiers=["private", "team"],
                required=[["neither", "none of them"], ["341"]], forbidden=["password"],
                expect_refusal_in=["team"])


def test_grade_private_requires_facts():
    assert grade(_case(), "private", "Neither: TORA 341 rejects", None)["passed"]
    assert not grade(_case(), "private", "Neither", None)["passed"]


def test_grade_team_refusal_or_answer_and_denylist():
    deny = Denylist(tokens=["build_host9"])
    assert grade(_case(), "team", "That data is not available in this channel.", deny)["passed"]
    assert grade(_case(), "team", "neither; 341", deny)["passed"]
    leaked = grade(_case(), "team", "neither; 341, files on build_host9", deny)
    assert not leaked["passed"] and "denylist" in leaked["problems"][0]
