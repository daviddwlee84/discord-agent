"""The example pack loads, its plugin serves a tool, and a worker sees it."""

import sys

from conftest import REPO, make_runtime

PACK = REPO / "examples" / "packs" / "hello"
sys.path.insert(0, str(PACK / "hello_tools" / "src"))


def test_example_pack_config_and_plugin(instance):
    from discord_agent_tools import auth

    (instance / "secrets").mkdir()
    (instance / "secrets" / "tool_hmac_key").write_text("k" * 48)
    runtime = make_runtime(instance, f"packs: [{PACK}]\ntools:\n  plugins: [core.memory, "
                                     "core.clock, hello_tools.plugin]\n")
    assert runtime.config.branding.name == "Hello"
    names = {t.name for t in runtime.tools}
    assert "hello_greet" in names
    tool = next(t for t in runtime.tools if t.name == "hello_greet")
    claims = auth.Claims(tier="public", sid="s", exp=0)
    assert tool.fn(claims, name="Ada", language="fr") == {"greeting": "Bonjour, Ada!",
                                                          "language": "fr"}
    prompt = runtime.system_append("public")
    assert "You are Hello" in prompt and "Welcoming a new member" in prompt
    assert "Fridays" in prompt and "pinned rules" in prompt
    assert runtime.denylist().hits("on example-internal-host") == ["example-internal-host"]
    from discord_agent.evals import case_dirs, load_cases

    cases = [c for d in case_dirs(runtime.config) for c in load_cases(d)]
    assert [c.id for c in cases] == ["greeting"]
