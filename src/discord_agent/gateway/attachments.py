"""Attachments on a prompt: downloaded at once, hashed, kept, and handed to Pi.

Discord attachment URLs expire, so files are fetched when the message arrives and
kept under ``<home>/attachments/YYYYMMDD/<sha12>-<name>`` with their sha256 in the
event log. Images go to Pi as image content; small text files (CSV, logs, code)
are inlined into the prompt; anything else is named but not read.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
MAX_IMAGE_BYTES = 5 << 20
MAX_IMAGES = 4
TEXT_SUFFIXES = {".txt", ".csv", ".tsv", ".md", ".json", ".jsonl", ".log", ".yaml", ".yml",
                 ".toml", ".ini", ".py", ".sql", ".sh", ".ts", ".js", ".xml", ".html"}
MAX_TEXT_BYTES = 256 << 10
MAX_INLINE_CHARS = 30_000  # all text attachments together
SAFE_NAME = re.compile(r"[^\w.-]+")


class AttachmentLike(Protocol):
    filename: str
    size: int
    content_type: str | None

    async def read(self) -> bytes: ...


@dataclass
class Intake:
    images: list[dict] = field(default_factory=list)
    text: str = ""
    receipts: list[dict] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def _kind(name: str, content_type: str | None) -> str:
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime in IMAGE_TYPES:
        return "image"
    if Path(name).suffix.lower() in TEXT_SUFFIXES or mime.startswith("text/"):
        return "text"
    return "other"


def _keep(directory: Path | None, sha: str, name: str, data: bytes) -> None:
    if directory is None:
        return
    folder = directory / f"{datetime.now(UTC):%Y%m%d}"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{sha[:12]}-{SAFE_NAME.sub('_', name)[:80]}"
    if not target.exists():
        target.write_bytes(data)
        target.chmod(0o600)


async def collect(attachments: list[AttachmentLike], keep_dir: Path | None) -> Intake:
    intake = Intake()
    inline_left = MAX_INLINE_CHARS
    for attachment in attachments:
        kind = _kind(attachment.filename, attachment.content_type)
        limit = MAX_IMAGE_BYTES if kind == "image" else MAX_TEXT_BYTES
        if kind == "other" or attachment.size > limit:
            reason = "type not supported" if kind == "other" else f"over {limit >> 10} KB"
            intake.skipped.append(f"{attachment.filename} ({reason})")
            continue
        if kind == "image" and len(intake.images) >= MAX_IMAGES:
            intake.skipped.append(f"{attachment.filename} (more than {MAX_IMAGES} images)")
            continue
        data = await attachment.read()
        sha = hashlib.sha256(data).hexdigest()
        _keep(keep_dir, sha, attachment.filename, data)
        intake.receipts.append({"name": attachment.filename, "bytes": len(data), "sha256": sha,
                                "kind": kind})
        if kind == "image":
            mime = (attachment.content_type or "image/png").split(";")[0].strip()
            intake.images.append({"type": "image", "data": base64.b64encode(data).decode(),
                                  "mimeType": mime})
            continue
        body = data.decode("utf-8", errors="replace")
        shown = body[:inline_left]
        inline_left -= len(shown)
        cut = "" if len(shown) == len(body) else f"\n[… truncated, {len(body)} characters in all]"
        intake.text += f"\n\nAttached file `{attachment.filename}` (sha256 {sha[:12]}):\n" \
                       f"```\n{shown}{cut}\n```"
    if intake.skipped:
        intake.text += "\n\nAttachments not read: " + ", ".join(intake.skipped)
    return intake
