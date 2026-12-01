"""An example tool plugin: one tool, available to every tier."""

from __future__ import annotations

GREETINGS = {"en": "Hello", "fr": "Bonjour", "es": "Hola", "de": "Hallo", "ja": "こんにちは",
             "zh-TW": "你好"}


def register(api) -> None:
    @api.tool("hello_greet")
    def hello_greet(claims, name: str, language: str = "en") -> dict:
        """Greet someone by name in a language (en, fr, es, de, ja, zh-TW)."""
        word = GREETINGS.get(language)
        if word is None:
            raise ValueError(f"unknown language {language!r} (one of {', '.join(GREETINGS)})")
        return {"greeting": f"{word}, {name}!", "language": language}
