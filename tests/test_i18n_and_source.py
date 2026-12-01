"""Every UI string has a translation, and none is hard-coded in the source."""

import re
from pathlib import Path

from conftest import REPO

from discord_agent.i18n import Catalog

CJK = re.compile(r"[㐀-鿿豈-﫿]")


def test_locale_key_parity():
    catalog = Catalog()
    assert catalog.keys("en") == catalog.keys("zh-TW")


def test_no_hard_coded_cjk_in_source():
    offenders = []
    for path in (REPO / "src").rglob("*.py"):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if CJK.search(line):
                offenders.append(f"{path.relative_to(REPO)}:{number}")
    assert not offenders, offenders


def test_used_keys_exist():
    catalog = Catalog()
    keys = catalog.keys("en")
    used = set()
    for path in (REPO / "src" / "discord_agent").rglob("*.py"):
        used |= set(re.findall(r"""\bt\(\s*["']([a-z_]+\.[a-z_.]+)["']""", path.read_text()))
    used |= {f"outcome.{o}" for o in ("aborted", "error", "no_answer", "exited")}
    missing = sorted(k for k in used if k not in keys)
    assert not missing, missing


def test_router_reasons_are_catalog_keys():
    source = (REPO / "src" / "discord_agent" / "router.py").read_text()
    reasons = set(re.findall(r'"(router\.[a-z_]+)"', source))
    assert reasons and reasons <= Catalog().keys("en")
    assert Path(REPO / "src" / "discord_agent" / "locales" / "zh-TW.yaml").is_file()
