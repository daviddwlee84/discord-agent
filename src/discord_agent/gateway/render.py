"""Text shaping for Discord (pure functions, no discord.py imports).

Discord renders a Markdown subset: no tables, 2,000 characters per message. Answers
are reshaped deterministically instead of trusting the model to remember:

- Markdown tables become aligned code blocks (CJK characters count double);
- long text is split on paragraph, line, then word boundaries, closing and
  reopening code fences across chunks;
- progress and footer lines use Discord's small ``-#`` subtext.
"""

from __future__ import annotations

import re
import unicodedata

from discord_agent.i18n import t

LIMIT = 1900          # leave room under Discord's 2,000 for fence repair and footers
MAX_CHUNKS = 4        # beyond this, post the first chunk and attach the full answer
TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
FENCE = re.compile(r"^\s*(```|~~~)(\S*)")


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _cells(row: str) -> list[str]:
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    return [c.strip().replace("**", "").replace("`", "") for c in row.split("|")]


def _table_block(rows: list[str]) -> list[str]:
    cells = [_cells(r) for r in rows if not TABLE_RULE.match(r)]
    columns = max(len(r) for r in cells)
    cells = [r + [""] * (columns - len(r)) for r in cells]
    widths = [max(display_width(r[i]) for r in cells) for i in range(columns)]

    def line(row: list[str]) -> str:
        return "  ".join(c + " " * (w - display_width(c)) for c, w in zip(row, widths, strict=True)).rstrip()

    out = ["```", line(cells[0]), "  ".join("-" * w for w in widths)]
    out += [line(r) for r in cells[1:]]
    out.append("```")
    return out


def tables_to_code(text: str) -> str:
    """Rewrite Markdown tables (header, rule, rows) outside code fences as code blocks."""
    lines = text.split("\n")
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if FENCE.match(line):
            in_fence = not in_fence
        if (not in_fence and TABLE_ROW.match(line) and i + 1 < len(lines)
                and TABLE_RULE.match(lines[i + 1])):
            j = i + 2
            while j < len(lines) and TABLE_ROW.match(lines[j]):
                j += 1
            out += _table_block(lines[i:j])
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _split_point(text: str, limit: int) -> int:
    window = text[:limit]
    for sep in ("\n\n", "\n", " "):
        index = window.rfind(sep)
        if index > limit // 3:
            return index + len(sep)
    return limit


def chunk(text: str, limit: int = LIMIT) -> list[str]:
    """Split ``text`` into messages of at most ``limit`` characters, fences intact."""
    text = text.strip()
    chunks: list[str] = []
    reopen = ""
    while text:
        body = reopen + text
        if len(body) <= limit:
            chunks.append(body)
            break
        cut = _split_point(body, limit - 4)
        piece, text = body[:cut].rstrip(), body[cut:].lstrip("\n")
        fence_lang = None
        for line in piece.split("\n"):
            match = FENCE.match(line)
            if match:
                fence_lang = None if fence_lang is not None else match.group(2)
        if fence_lang is not None:  # inside a code block at the cut: close and reopen it
            piece += "\n```"
            reopen = f"```{fence_lang}\n"
        else:
            reopen = ""
        chunks.append(piece)
    return chunks or ["(empty answer)"]


def prepare_answer(text: str) -> tuple[list[str], bool]:
    """Chunks to post, and whether the answer is too long to post whole."""
    shaped = tables_to_code(text.strip() or "(empty answer)")
    parts = chunk(shaped)
    if len(parts) > MAX_CHUNKS:
        return parts[:1], True
    return parts, False


def short_model(model: str) -> str:
    return model.split("/", 1)[-1]


def footer(*, tier: str, profile: str, model: str, tools: int, seconds: float,
           extra: str = "") -> str:
    bits = [tier, profile, short_model(model)]
    if tools:
        bits.append(f"{tools} tool{'s' if tools != 1 else ''}")
    bits.append(f"{seconds:.0f}s")
    if extra:
        bits.append(extra)
    return "-# " + " · ".join(bits)


TOOL_LABEL = re.compile(r"^mcp__[a-z0-9]+__")


def tool_label(name: str) -> str:
    return TOOL_LABEL.sub("", name)


def progress(seconds: float, tools: list[tuple[str, str]], *, queued: bool = False,
             note: str = "", retry: str = "", locale: str | None = None) -> str:
    """``tools``: (name, state) with state running | ok | error."""
    head = t("progress.queued", locale) if queued else t("progress.working", locale,
                                                          seconds=f"{seconds:.0f}")
    lines = [head]
    if tools:
        marks = {"running": "…", "ok": "✓", "error": "✗"}
        shown = tools[-8:]
        prefix = f"… +{len(tools) - len(shown)} · " if len(tools) > len(shown) else ""
        lines.append("-# " + prefix + " · ".join(f"{tool_label(n)} {marks.get(s, '')}"
                                                 for n, s in shown))
    if retry:
        lines.append("-# " + t("progress.retry", locale, error=retry[:120]))
    if note:
        lines.append("-# " + " ".join(note.split())[:180])
    return "\n".join(lines)
