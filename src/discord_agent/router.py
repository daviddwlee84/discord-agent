"""Decide what an incoming chat event does: ignore, refuse, or prompt which session.

Conversations are thread-first (one Discord thread = one agent session), and routing
follows what the user did, never a model's guess:

- a message in a thread bound to a session, or a reply to one of the bot's answers,
  continues that session (no mention needed);
- in a ``thread``-mode channel (the default) any message starts a new session in a
  new thread named after it; a mention in an unbound thread binds that thread;
- in a ``mention``-mode channel a mention (or any DM) gets an answer in place, with a
  button to move the conversation into a thread;
- ``/new`` starts a session in a new thread, ``/ask`` and the message menu answer in
  place; ``off`` channels only answer commands.

Tier rules (``discord_agent.policy``): nothing happens where no tier applies; an
existing session continues only where its tier may be posted; a new session takes
the tier of the place it is created and keeps it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from discord_agent import policy as pol
from discord_agent.policy import Place, Policy
from discord_agent.store import SessionRow

KINDS = ("message", "new", "ask", "menu")


@dataclass(frozen=True)
class Incoming:
    kind: str
    user_id: str
    place: Place
    role_ids: list[str] = field(default_factory=list)
    role_names: list[str] = field(default_factory=list)
    manage_guild: bool = False         # the member has Discord's Manage Server permission
    mentions_bot: bool = False
    everyone_can_read: bool = False    # @everyone of the server can view the channel
    in_thread: bool = False            # the channel is a thread
    thread_session: SessionRow | None = None
    reply_session: SessionRow | None = None
    dm_session: SessionRow | None = None
    profile: str | None = None         # requested with /new

    @property
    def is_dm(self) -> bool:
        return self.place.is_dm


@dataclass(frozen=True)
class Route:
    action: str  # ignore | refuse | prompt
    reason: str = ""                   # i18n key shown on refuse
    reason_values: dict = field(default_factory=dict)
    audience: str | None = None        # tier of the place the answer is posted
    tier: str | None = None            # tier of the session
    profile: str | None = None
    session: SessionRow | None = None  # continue this session; None creates one
    new_thread: bool = False           # create a thread for the new session first
    bind_thread: bool = False          # bind the current (unbound) thread to it
    offer_thread: bool = False         # an in-place answer offers "Open thread"
    when_busy: str = "follow_up"


def _quiet(event: Incoming, reason: str, **values: object) -> Route:
    # A plain message is answered only when it names the bot; then the person learns why.
    silent = event.kind == "message" and not event.mentions_bot and not event.is_dm
    return Route("ignore" if silent else "refuse", reason, dict(values))


def route(policy: Policy, event: Incoming, *, default_profile: str,
          invoke_default: dict[str, str] | None = None,
          require_hidden: set[str] | None = None) -> Route:
    if event.kind not in KINDS:
        raise ValueError(f"unknown kind {event.kind!r}")
    place = event.place
    existing = event.thread_session or event.reply_session
    if existing is None and event.is_dm and event.kind == "message":
        existing = event.dm_session
    mode = pol.channel_mode(place)
    addressed = event.mentions_bot or event.is_dm or existing is not None or (
        mode == "thread" and not event.in_thread)
    if event.kind == "message" and not addressed:
        return Route("ignore", "not addressed to the bot")

    audience = pol.audience_tier(place)
    if audience is None:
        if place.guild_id is not None and place.status == "pending" and event.kind != "message":
            return Route("refuse", "router.not_registered")
        if event.kind == "message":
            return Route("ignore", "router.not_enabled")
        return Route("refuse", "router.not_enabled")
    if pol.is_blocked(place, event.role_ids, event.role_names) and not policy.is_owner(event.user_id):
        return _quiet(event, "router.blocked_role")
    admin = pol.is_guild_admin(policy, place, event.user_id, event.role_ids, event.manage_guild)
    if not pol.may_invoke(policy, place, event.user_id, event.role_ids, event.role_names,
                          invoke_default=(invoke_default or {}).get(audience, "everyone"),
                          admin=admin):
        return _quiet(event, "router.not_allowed")
    # Who may ask is not who may read: a place whose tier must be hidden but that the
    # whole server can read is a configuration mistake unless the policy says so.
    if (audience in (require_hidden or set()) and event.everyone_can_read
            and not pol.readable_by_everyone_ok(place)):
        return Route("refuse", "router.hidden_required", {"tier": audience})

    busy = pol.when_busy(place)
    if existing is not None and event.kind in ("message", "ask"):
        if not pol.may_post(existing.tier, audience):
            return Route("refuse", "router.more_private")
        return Route("prompt", audience=audience, tier=existing.tier, profile=existing.profile,
                     session=existing, when_busy=busy)

    allowed = pol.profiles_allowed(policy, place)
    if not allowed:
        return _quiet(event, "router.no_profile")
    profile = event.profile or pol.default_profile(policy, place, default_profile)
    if profile not in allowed:
        return _quiet(event, "router.profile_not_allowed", profile=profile)

    if event.kind == "new":
        return Route("prompt", audience=audience, tier=audience, profile=profile,
                     new_thread=not (event.is_dm or event.in_thread),
                     bind_thread=event.in_thread, when_busy=busy)
    if event.kind in ("ask", "menu"):
        return Route("prompt", audience=audience, tier=audience, profile=profile,
                     offer_thread=not (event.is_dm or event.in_thread), when_busy=busy)
    # a plain message that starts something
    if event.is_dm:
        return Route("prompt", audience=audience, tier=audience, profile=profile, when_busy=busy)
    if mode == "off":
        return Route("ignore", "channel is commands-only")
    if event.in_thread:
        # A thread the bot does not own: bind it when someone names the bot.
        if not event.mentions_bot:
            return Route("ignore", "unbound thread")
        return Route("prompt", audience=audience, tier=audience, profile=profile,
                     bind_thread=True, when_busy=busy)
    if mode == "thread":
        return Route("prompt", audience=audience, tier=audience, profile=profile,
                     new_thread=True, when_busy=busy)
    return Route("prompt", audience=audience, tier=audience, profile=profile,
                 offer_thread=True, when_busy=busy)


def upgrade(policy: Policy, session: SessionRow, place: Place, user_id: str,
            role_ids: list[str] | None = None) -> str | None:
    """Why an in-place session may not move into a thread here (an i18n key), or None."""
    audience = pol.audience_tier(place)
    if audience is None or not pol.may_post(session.tier, audience):
        return "router.cannot_thread"
    if session.thread_id is not None:
        return "router.already_thread"
    if not pol.may_invoke(policy, place, user_id, role_ids, admin=pol.is_guild_admin(
            policy, place, user_id, role_ids)):
        return "router.not_allowed"
    return None
