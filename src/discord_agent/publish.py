"""Publish results to Discord: drafts a person confirms, posted as Components V2 cards.

A model may only *draft* a post (``discord_draft``). Code decides how it gets
confirmed and posts it, so the bot never posts on the model's say-so:

- the requester confirms: the person whose question led to the draft, or the operator
  for the terminal. They get a DM with the rendered card and Send / Cancel buttons;
  the daemon handles the click.
- a server may let a place post directly (``publish.confirm: direct``, or
  ``publish_confirm`` on a channel), except when the content's tier is above the
  target's: that always needs an owner or server admin to confirm. Targets below the
  most private tier always pass the denylist check first.
- a draft may only target the server its conversation belongs to (owners excepted).
- ``mode: thread`` opens a thread under the posted card and binds it to a new session
  seeded with the card, so follow-ups in the thread are answered by the agent.

Cards use Components V2: a container with the title, body, images (media gallery),
other files, and a source line. Text beyond Discord's limit goes into ``body.md``.
"""

from __future__ import annotations

import io
import json
import logging
import re
import secrets
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import discord

from discord_agent import titles
from discord_agent.gateway import render
from discord_agent.i18n import t
from discord_agent.policy import Place, Policy, audience_tier, is_guild_admin, may_invoke
from discord_agent.store import Store
from discord_agent_tools import tiers
from discord_agent_tools.auth import tier_rank
from discord_agent_tools.redact import Denylist

log = logging.getLogger(__name__)

DRAFTS_PER_HOUR = 10
MAX_FILE_BYTES = 8 << 20
MAX_FILES = 6
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
FILE_SUFFIXES = IMAGE_SUFFIXES | {".csv", ".tsv", ".txt", ".md", ".json", ".pdf", ".html"}
TEXT_LIMIT = 3600          # Components V2 allow 4,000 characters of text per message
ACCENT = 0x1F4E79
LINK = re.compile(r"discord(?:app)?\.com/channels/(\d+|@me)/(\d+)(?:/(\d+))?")
MODES = ("post", "reply", "thread")


class PublishError(Exception):
    pass


# place(guild_id, channel_id, parent_id) -> the effective Place of a channel
PlaceResolver = Callable[[str | None, str | None, str | None], Place]


@dataclass
class Publisher:
    client: discord.Client                     # logged in (REST, or the daemon's gateway)
    store: Store
    policy: Callable[[], Policy]
    place: PlaceResolver
    home: Path                                 # instance dir: drafts/<id>/ keeps files
    denylist: Callable[[], Denylist]
    record: Callable[..., None]
    invoke_default: Callable[[str], str] = lambda tier: "everyone"
    locale: str | None = None

    # -- drafting -------------------------------------------------------------------

    def operator(self) -> str:
        """The Discord user who confirms drafts from the terminal."""
        operator = self.policy().operator()
        if not operator:
            raise PublishError("no operator: set publish.operator or owners in policy.yaml")
        return operator

    async def _target(self, channel: str | None, default_channel: str | None = None
                      ) -> tuple[Any, str | None]:
        """The channel object to post in, and a message id when ``channel`` is a link."""
        text = str(channel or default_channel or "").strip()
        if not text:
            raise PublishError("no target channel: pass channel (or set the server's "
                               "publish.default_channel)")
        message_id = None
        link = LINK.search(text)
        if link:
            text, message_id = link.group(2), link.group(3)
        if not text.lstrip("#").isdigit():
            raise PublishError("give the target as a channel id or a message link "
                               "(discord_channels lists ids)")
        try:
            target = await self.client.fetch_channel(int(text.lstrip("#")))
        except discord.HTTPException as error:
            raise PublishError(f"cannot open channel {text}: {error.text or error}") from error
        return target, message_id

    @staticmethod
    def confirm_mode(place: Place, content_tier: str, target_tier: str) -> str:
        if tier_rank(content_tier) > tier_rank(target_tier):
            return "admin"  # more private content than the place: an admin confirms
        mode = place.channel.publish_confirm or (place.guild.publish.confirm if place.guild else "dm")
        return "direct" if mode == "direct" else "dm"

    def _keep(self, draft_id: str, files: list[str], extra: list[tuple[str, bytes]],
              allowed_roots: list[Path] | None = None) -> list[str]:
        if len(files) + len(extra) > MAX_FILES:
            raise PublishError(f"at most {MAX_FILES} files per post")
        folder = self.home / "drafts" / draft_id
        kept: list[str] = []
        for raw in files:
            path = Path(raw).expanduser()
            if path.suffix.lower() not in FILE_SUFFIXES:
                raise PublishError(f"{path.name}: file type not allowed ({sorted(FILE_SUFFIXES)})")
            if not path.is_file():
                raise PublishError(f"{raw}: not a readable file")
            if allowed_roots is not None and not any(
                    path.resolve().is_relative_to(root.resolve()) for root in allowed_roots):
                raise PublishError(f"{path.name}: only files in this conversation's working "
                                   "directory can be attached")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise PublishError(f"{path.name}: larger than {MAX_FILE_BYTES >> 20} MB")
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / re.sub(r"[^\w.-]+", "_", path.name)
            shutil.copyfile(path, target)
            kept.append(str(target))
        for name, data in extra:
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / re.sub(r"[^\w.-]+", "_", name)
            target.write_bytes(data)
            kept.append(str(target))
        return kept

    async def create(self, *, content_tier: str, requester: str, origin: str, title: str,
                     body: str, channel: str | None = None, mode: str = "post",
                     sources: list[str] | None = None, files: list[str] | None = None,
                     origin_guild: str | None = None, default_channel: str | None = None,
                     allowed_roots: list[Path] | None = None,
                     extra_files: list[tuple[str, bytes]] | None = None) -> dict:
        """Store a draft and either post it (direct) or ask the requester to confirm."""
        if mode not in MODES:
            raise PublishError(f"mode must be one of {MODES}")
        title, body = " ".join(str(title).split())[:200], str(body).strip()
        if not title or not body:
            raise PublishError("a draft needs a title and a body")
        if self.store.drafts_since(requester, time.time() - 3600) >= DRAFTS_PER_HOUR:
            raise PublishError(f"at most {DRAFTS_PER_HOUR} drafts per hour")
        target, message_id = await self._target(channel, default_channel)
        if mode == "reply" and not message_id:
            raise PublishError("mode reply needs a message link as channel")
        guild = getattr(target, "guild", None)
        guild_id = str(guild.id) if guild else None
        parent_id = str(target.parent_id) if isinstance(target, discord.Thread) else None
        policy = self.policy()
        if origin != "operator" and guild_id != origin_guild and not policy.is_owner(requester):
            raise PublishError("a draft can only be posted in the server its conversation "
                               "belongs to")
        place = self.place(guild_id, str(target.id), parent_id)
        target_tier = audience_tier(place)
        if target_tier is None:
            raise PublishError("the bot is not enabled in that channel")
        if not may_invoke(policy, place, requester, invoke_default=self.invoke_default(target_tier)):
            raise PublishError("the requester may not post there")
        confirm = self.confirm_mode(place, content_tier, target_tier)
        if confirm == "admin" and not is_guild_admin(policy, place, requester):
            raise PublishError("this draft is more private than the target channel; only an "
                               "admin may confirm it, so ask an admin to post it")
        draft_id = f"d{time.strftime('%m%d')}-{secrets.token_hex(3)}"
        kept = self._keep(draft_id, list(files or []), list(extra_files or []), allowed_roots)
        draft = self.store.create_draft({
            "id": draft_id, "tier": content_tier, "requester": requester, "origin": origin,
            "target_channel": str(target.id), "target_guild": guild_id, "reply_to": message_id,
            "mode": mode, "title": title, "body": body, "sources": list(sources or [])[:10],
            "files": kept})
        self.record("draft", draft=draft_id, origin=origin, requester=requester,
                    tier=content_tier, target=str(target.id), confirm=confirm, guild=guild_id)
        if confirm == "direct":
            posted = await self.post(draft)
            result = {"draft": draft_id, "status": "sent", "url": posted["url"],
                      "thread": posted.get("thread")}
        else:
            await self.send_confirmation(draft, target)
            result = {"draft": draft_id, "status": "pending",
                      "note": "A confirmation card was sent to the requester by DM; nothing is "
                              "posted until they confirm."}
        return result

    # -- rendering ---------------------------------------------------------------------

    def card(self, draft: dict, header: str | None = None,
             buttons: bool = False) -> tuple[discord.ui.LayoutView, list[discord.File]]:
        files: list[discord.File] = []
        images, others = [], []
        for raw in draft["files"]:
            path = Path(raw)
            if not path.is_file():
                continue
            files.append(discord.File(io.BytesIO(path.read_bytes()), filename=path.name))
            (images if path.suffix.lower() in IMAGE_SUFFIXES else others).append(path.name)
        body = render.tables_to_code(draft["body"])  # Discord shows no Markdown tables
        sources = " · ".join(draft["sources"])
        budget = TEXT_LIMIT - len(draft["title"]) - len(sources) - len(header or "") - 40
        if len(body) > budget:
            files.append(discord.File(io.BytesIO(body.encode()), filename="body.md"))
            others.append("body.md")
            body = body[: max(budget - 40, 200)].rstrip() + "\n… (full text in body.md)"
        children: list[discord.ui.Item] = [discord.ui.TextDisplay(f"## {draft['title']}"),
                                           discord.ui.TextDisplay(body)]
        if images:
            children.append(discord.ui.MediaGallery(
                *[discord.MediaGalleryItem(f"attachment://{name}") for name in images]))
        children += [discord.ui.File(f"attachment://{name}") for name in others]
        if sources:
            children.append(discord.ui.TextDisplay(f"-# Sources: {sources}"))
        view = discord.ui.LayoutView(timeout=None)
        if header:
            view.add_item(discord.ui.TextDisplay(header))
        view.add_item(discord.ui.Container(*children, accent_colour=ACCENT))
        if buttons:
            view.add_item(discord.ui.ActionRow(
                discord.ui.Button(label=t("button.send", self.locale),
                                  style=discord.ButtonStyle.success,
                                  custom_id=f"dagent:draft:send:{draft['id']}"),
                discord.ui.Button(label=t("button.cancel", self.locale),
                                  style=discord.ButtonStyle.secondary,
                                  custom_id=f"dagent:draft:cancel:{draft['id']}")))
        return view, files

    async def send_confirmation(self, draft: dict, target: Any) -> None:
        where = getattr(target, "name", None) or draft["target_channel"]
        guild = getattr(target, "guild", None)
        place = f"{guild.name} #{where}" if guild else f"#{where}"
        how = {"post": "post", "reply": "reply to a message", "thread": "post and open a thread"}
        header = (t("draft.card_title", self.locale, target=place)
                  + f" · `{draft['id']}` ({how[draft['mode']]})")
        view, files = self.card(draft, header=header, buttons=True)
        try:
            user = await self.client.fetch_user(int(draft["requester"]))
            message = await user.send(view=view, files=files)
        except discord.HTTPException as error:
            self.store.update_draft(draft["id"], status="failed", error=f"DM failed: {error}")
            raise PublishError(f"could not DM the requester ({error.text or error}); "
                               "they may have DMs from server members turned off") from error
        self.store.update_draft(draft["id"], confirm_message=str(message.id))

    # -- posting ---------------------------------------------------------------------

    async def post(self, draft: dict) -> dict:
        if draft["status"] not in ("pending",):
            raise PublishError(f"draft {draft['id']} is {draft['status']}")
        target = await self.client.fetch_channel(int(draft["target_channel"]))
        parent_id = str(target.parent_id) if isinstance(target, discord.Thread) else None
        tier = audience_tier(self.place(draft["target_guild"], draft["target_channel"], parent_id))
        if tier is None:
            raise PublishError("the bot is no longer enabled in that channel")
        if tier != tiers.top():
            text = "\n".join([draft["title"], draft["body"], *draft["sources"]])
            hits = self.denylist().hits(text)
            if hits:
                self.store.update_draft(draft["id"], status="failed", error="denylist")
                self.record("tripwire", draft=draft["id"], hits=hits, where="publish")
                raise PublishError("the draft contains strings that must not reach this "
                                   "channel; it was not posted")
        view, files = self.card(draft)
        kwargs: dict[str, Any] = {"view": view, "files": files}
        if draft["mode"] == "reply" and draft["reply_to"]:
            kwargs["reference"] = target.get_partial_message(int(draft["reply_to"]))
            kwargs["mention_author"] = False
        message = await target.send(**kwargs)
        result: dict[str, Any] = {"url": message.jump_url}
        if draft["mode"] == "thread" and not isinstance(target, discord.Thread):
            thread = await message.create_thread(name=titles.provisional(draft["title"]),
                                                 auto_archive_duration=1440)
            session_id = f"discord-{uuid.uuid4().hex[:12]}"
            profiles = (self.place(draft["target_guild"], draft["target_channel"], None).guild)
            profile = (profiles.default_profile or (profiles.profiles or ["quick"])[-1]) \
                if profiles else "quick"
            seed = (f"This thread continues from a card the bot posted (draft {draft['id']}).\n"
                    f"Title: {draft['title']}\n{draft['body']}\n"
                    + (f"Sources: {', '.join(draft['sources'])}\n" if draft["sources"] else ""))
            self.store.create_session(
                session_id, tier=tier, profile=profile, surface="discord",
                guild_id=draft["target_guild"], channel_id=draft["target_channel"],
                thread_id=str(thread.id), created_by=draft["requester"], title=draft["title"],
                label=f"{getattr(target.guild, 'name', '')} #{getattr(target, 'name', '')}")
            self.store.set_seed(session_id, seed)
            await thread.send("-# Write in this thread and the agent continues from this card.")
            result["thread"] = thread.jump_url
            self.store.update_draft(draft["id"], posted_thread=str(thread.id))
        self.store.update_draft(draft["id"], status="sent", posted_message=str(message.id))
        self.record("publish", draft=draft["id"], url=message.jump_url, tier=tier)
        return result

    async def cancel(self, draft: dict) -> None:
        if draft["status"] == "pending":
            self.store.update_draft(draft["id"], status="cancelled")
            self.record("publish_cancel", draft=draft["id"])


def done_view(text: str) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay(text))
    return view


DRAFT_DESCRIPTION = (
    "Draft a Discord post (a card with title, markdown body, optional images/CSV files, and "
    "source links) in this server. Nothing is posted by this call: the requester confirms "
    "it by DM unless the place allows direct posts. channel: a channel id or a message link "
    "(default: the server's configured channel); mode: post, reply (channel must be a "
    "message link) or thread (opens a thread under the card that the bot keeps answering "
    "in). files: paths of PNG/CSV/MD files in your working directory to attach. Cite "
    "sources with jump links.")


def tool_result(result: dict | None = None, error: Exception | None = None) -> str:
    if error is not None:
        return json.dumps({"error": str(error)}, ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)
