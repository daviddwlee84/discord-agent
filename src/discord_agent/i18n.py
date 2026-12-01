"""User-facing text of the chat surfaces, by locale.

Catalogs are YAML files ``locales/<locale>.yaml`` (flat keys, ``str.format`` fields):
the built-in ones in this package, then ``locales/`` of each agent pack layer, later
wins. A missing key falls back to English, then to the key itself. A server's
``locale`` (or the agent's) picks the catalog.
"""

from __future__ import annotations

import logging
from importlib import resources
from pathlib import Path

import yaml

log = logging.getLogger(__name__)
DEFAULT = "en"


def _load(path: Path) -> dict[str, str]:
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as error:
        log.warning("locale %s unreadable: %s", path, error)
        return {}
    return {str(k): str(v) for k, v in data.items()}


class Catalog:
    def __init__(self, layers: list[str] | None = None, default: str = DEFAULT):
        self.default = default
        self._tables: dict[str, dict[str, str]] = {}
        builtin = Path(str(resources.files("discord_agent") / "locales"))
        dirs = [builtin]
        for layer in layers or []:
            base = Path(layer)
            base = base.parent if base.is_file() else base
            if (base / "locales").is_dir() and base != builtin.parent / "core":
                dirs.append(base / "locales")
        for directory in dirs:
            for path in sorted(directory.glob("*.yaml")):
                self._tables.setdefault(path.stem, {}).update(_load(path))

    @property
    def locales(self) -> list[str]:
        return sorted(self._tables)

    def t(self, key: str, locale: str | None = None, **values: object) -> str:
        for loc in (locale or self.default, self.default, DEFAULT):
            text = self._tables.get(loc, {}).get(key)
            if text is not None:
                break
        else:
            text = key
        try:
            return text.format(**values) if values else text
        except (KeyError, IndexError, ValueError):
            return text

    def keys(self, locale: str) -> set[str]:
        return set(self._tables.get(locale, {}))


_catalog: Catalog | None = None


def catalog() -> Catalog:
    global _catalog
    if _catalog is None:
        _catalog = Catalog()
    return _catalog


def install(cat: Catalog) -> Catalog:
    global _catalog
    _catalog = cat
    return cat


def t(key: str, locale: str | None = None, **values: object) -> str:
    return catalog().t(key, locale, **values)
