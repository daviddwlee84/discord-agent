import pytest

from discord_agent_tools import auth, tiers
from discord_agent_tools.redact import Denylist, RedactionRule, Redactor, mask_ids

KEY = b"k" * 40


def test_token_roundtrip_and_tier():
    token = auth.mint(KEY, "team", "s1", now=1000)
    claims = auth.verify(KEY, token, now=1001)
    assert claims.tier == "team" and claims.sid == "s1"


def test_token_forgery_and_expiry():
    token = auth.mint(KEY, "team", "s1", ttl_s=10, now=1000)
    payload, sig = token.split(".")
    # Swap the payload for a private-tier one but keep the team signature.
    forged = auth.mint(b"x" * 40, "private", "s1", now=1000).split(".")[0] + "." + sig
    with pytest.raises(auth.TokenError):
        auth.verify(KEY, forged, now=1001)
    with pytest.raises(auth.TokenError):
        auth.verify(KEY, token, now=2000)
    with pytest.raises(auth.TokenError):
        auth.verify(b"y" * 40, token, now=1001)


def test_bearer_parsing():
    assert auth.bearer("Bearer abc") == "abc"
    with pytest.raises(auth.TokenError):
        auth.bearer(None)


def test_tier_order_default_and_configured():
    assert auth.tier_rank("public") < auth.tier_rank("team") < auth.tier_rank("private")
    tiers.configure(["open", "staff", "owner"])
    assert auth.all_tiers() == ("open", "staff", "owner")
    assert tiers.visible("staff") == ["open", "staff"] and tiers.top() == "owner"
    with pytest.raises(ValueError):
        auth.mint(KEY, "private", "s1")  # not a configured tier any more


def test_token_scope_carries_guild_and_memory_opt_in():
    token = auth.mint(KEY, "team", "s1", scope={"surface": "discord", "guild": "g1",
                                                "channel": "c1", "memory_global": "1",
                                                "bogus": "x"})
    claims = auth.verify(KEY, token)
    assert claims.place("guild") == "g1" and claims.place("memory_global") == "1"
    assert claims.place("bogus") is None


def test_redactor_rules_by_tier():
    redactor = Redactor([RedactionRule(r"\d{11,20}", "<id>", below="private"),
                         RedactionRule(r"secret-\w+", "<x>")])
    assert redactor.apply("team", "a 99990000111122 secret-abc") == "a <id> <x>"
    assert redactor.apply("private", "a 99990000111122 secret-abc") == "a 99990000111122 <x>"


def test_mask_ids_and_denylist():
    assert mask_ids("account 99990000111122 ok, price 7455000") == "account <id> ok, price 7455000"
    deny = Denylist(tokens=["build_host9", "10.1.2.3", "/srv/vault"])
    assert deny.hits("data is on build_host9 under /srv/vault/x") == ["/srv/vault", "build_host9"]
    assert deny.hits("the build_host99 host") == []
    assert deny.hits("ip 10.1.2.30") == []


def test_denylist_text_file(tmp_path):
    path = tmp_path / "denylist.txt"
    path.write_text("# private hosts\nbuild-box-7\n\n10.9.8.7\n")
    deny = Denylist.load(path)
    assert deny.hits("ran on build-box-7 (10.9.8.7)") == ["10.9.8.7", "build-box-7"]
    merged = Denylist.merge([deny, Denylist(tokens=["other"])])
    assert merged.hits("other build-box-7") == ["build-box-7", "other"]
