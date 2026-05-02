"""Maubot plugin: Google Calendar integration.

Mirrors Slack's Google Calendar app surface, scoped to what Matrix can
do natively:

  - Per-user OAuth (each user `!gcal connect`s their own Google account)
  - Pre-meeting reminders in DM (configurable lead time)
  - Daily agenda DM at a user-chosen time
  - List today/tomorrow/specific date
  - Per-user notification mute toggles (invites, updates, cancellations,
    all-day events, reminders)
  - RSVP via reactions (👍 = yes, 👎 = no, 🤔 = maybe) on event cards

Deliberately out of scope:
  - Status sync (Matrix has no Slack-style custom status)
  - Channel-mode shared calendars (low team value, big code surface)
  - Event creation from chat (no rich modal, text fallback is awkward)
  - Other-person availability lookup (no built-in MUI for it)
"""

from __future__ import annotations

import asyncio
import secrets
import time
import urllib.parse
from datetime import datetime, timedelta, timezone, date as ddate
from typing import Optional, Type, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
from aiohttp import web
from mautrix.types import (
    EventType,
    Format,
    MessageType,
    ReactionEvent,
    RoomID,
    TextMessageEventContent,
    UserID,
)
from mautrix.util import markdown
from mautrix.util.async_db import Connection, UpgradeTable
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper
from maubot import MessageEvent, Plugin
from maubot.handlers import command, event, web as webhandler

# --- Google OAuth + API constants --------------------------------------------

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_API_BASE = "https://www.googleapis.com/calendar/v3"

# auth/calendar.events covers reading user's calendars + updating their
# attendee response on events they're invited to (needed for RSVP).
# Narrower scopes don't allow modifying attendee responses on events
# the user doesn't own.
GOOGLE_SCOPES = "https://www.googleapis.com/auth/calendar.events"

RSVP_REACTIONS = {
    "👍": "accepted",
    "👎": "declined",
    "🤔": "tentative",
}

# Strips chars that vary between platforms but don't change which emoji
# is meant. Matrix's m.reaction key field is whatever the client sent,
# so we get unpredictable variants:
#   - U+FE0F: emoji-presentation variation selector (macOS, iOS append it)
#   - U+FE0E: text-presentation variation selector
#   - U+1F3FB..U+1F3FF: skin-tone modifiers (👍🏽 -> "thumbs up" still)
# We normalize both incoming reactions and the dict keys to bare base
# codepoints before comparing so any client variant matches.
import re as _re
EMOJI_VARIATIONS = _re.compile(
    "[︎️\U0001F3FB-\U0001F3FF]"
)


def _normalize_emoji(s: str) -> str:
    return EMOJI_VARIATIONS.sub("", s).strip()


RSVP_REACTIONS_NORMALIZED = {
    _normalize_emoji(k): v for k, v in RSVP_REACTIONS.items()
}


# --- DB schema ---------------------------------------------------------------

upgrade_table = UpgradeTable()


@upgrade_table.register(description="Initial schema")
async def upgrade_v1(conn: Connection) -> None:
    await conn.execute(
        """
        CREATE TABLE accounts (
            mxid              TEXT PRIMARY KEY,
            refresh_token     TEXT NOT NULL,
            access_token      TEXT,
            access_expiry     BIGINT,
            primary_calendar  TEXT NOT NULL DEFAULT 'primary',
            notify_minutes    INTEGER NOT NULL DEFAULT 5,
            summary_time      TEXT,            -- HH:MM, NULL = disabled
            tz                TEXT NOT NULL DEFAULT 'UTC',
            mute_invites      BOOLEAN NOT NULL DEFAULT FALSE,
            mute_updates      BOOLEAN NOT NULL DEFAULT FALSE,
            mute_cancellations BOOLEAN NOT NULL DEFAULT FALSE,
            mute_allday       BOOLEAN NOT NULL DEFAULT FALSE,
            mute_reminders    BOOLEAN NOT NULL DEFAULT FALSE
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE notified (
            mxid              TEXT NOT NULL,
            event_id          TEXT NOT NULL,
            calendar_id       TEXT NOT NULL,
            fired_at          TIMESTAMP WITH TIME ZONE NOT NULL,
            matrix_event_id   TEXT,            -- the room event we sent (for RSVP reactions)
            matrix_room_id    TEXT,
            PRIMARY KEY (mxid, event_id)
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE pending_oauth (
            state             TEXT PRIMARY KEY,
            mxid              TEXT NOT NULL,
            created_at        TIMESTAMP WITH TIME ZONE NOT NULL
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE summary_log (
            mxid              TEXT NOT NULL,
            sent_for_date     DATE NOT NULL,
            PRIMARY KEY (mxid, sent_for_date)
        )
        """
    )


@upgrade_table.register(description="Track DM room for OAuth confirmation")
async def upgrade_v2(conn: Connection) -> None:
    # Capture the room where !gcal connect was issued so the callback
    # can post the confirmation back into that DM instead of creating
    # a fresh DM room each time. Nullable so existing pending_oauth
    # rows from before this migration don't break.
    await conn.execute("ALTER TABLE pending_oauth ADD COLUMN dm_room_id TEXT")


@upgrade_table.register(description="Cache DM room per account")
async def upgrade_v3(conn: Connection) -> None:
    # Persist the DM room ID on the account so reminders, daily
    # summaries, and DM-redirected command responses all reuse the
    # same room rather than create-room-ing a new one each time.
    # Captured at connect time from the originating DM where the user
    # ran `!gcal connect`. If the user later deletes that DM, sends
    # will fail; the user can `!gcal disconnect` and reconnect from a
    # fresh DM to refresh.
    await conn.execute("ALTER TABLE accounts ADD COLUMN dm_room_id TEXT")


@upgrade_table.register(description="Track new-invite notifications")
async def upgrade_v4(conn: Connection) -> None:
    # Separate from `notified` (which dedups reminder cards) so that an
    # invite-received card and a later reminder card for the same
    # event don't dedup against each other -- different lifecycles,
    # different tables, both feed into the same reaction handler.
    await conn.execute(
        """
        CREATE TABLE notified_invites (
            mxid              TEXT NOT NULL,
            event_id          TEXT NOT NULL,
            calendar_id       TEXT NOT NULL,
            notified_at       TIMESTAMP WITH TIME ZONE NOT NULL,
            matrix_event_id   TEXT,
            matrix_room_id    TEXT,
            PRIMARY KEY (mxid, event_id)
        )
        """
    )


@upgrade_table.register(description="Per-user time format preference")
async def upgrade_v5(conn: Connection) -> None:
    # NULL = inherit `default_time_format` from instance config.
    # Either '12h' or '24h' otherwise. Toggled via `!gcal time <12|24>`.
    await conn.execute(
        "ALTER TABLE accounts ADD COLUMN time_format TEXT"
    )


# --- Config ------------------------------------------------------------------


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        helper.copy("oauth.client_id")
        helper.copy("oauth.client_secret")
        helper.copy("default_notify_minutes")
        helper.copy("default_timezone")
        helper.copy("default_time_format")
        helper.copy("polling_interval_seconds")
        helper.copy("allowed_users")


# --- Plugin ------------------------------------------------------------------


class GCalPlugin(Plugin):
    _poll_task: asyncio.Task | None = None

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config

    @classmethod
    def get_db_upgrade_table(cls) -> UpgradeTable:
        return upgrade_table

    async def start(self) -> None:
        await super().start()
        self.config.load_and_update()
        self._poll_task = asyncio.create_task(self._polling_loop())

    async def stop(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
        await super().stop()

    # --- ACL helper ----------------------------------------------------------

    def _allowed(self, sender: str) -> bool:
        allowed = self.config["allowed_users"] or []
        return not allowed or sender in allowed

    # --- Time format helpers ------------------------------------------------
    #
    # Resolve the user's configured time format (12h vs 24h), falling
    # back to the instance-level default. Used by all date/time
    # rendering so a single user setting flows through reminder cards,
    # invite cards, agenda cards, and !gcal next/today/etc. listings.

    def _resolve_time_format(self, user_tf: Optional[str]) -> str:
        return (user_tf or self.config["default_time_format"] or "24h").lower()

    def _time_strftime(self, user_tf: Optional[str]) -> str:
        return "%I:%M %p" if self._resolve_time_format(user_tf) == "12h" else "%H:%M"

    def _datetime_strftime(self, user_tf: Optional[str]) -> str:
        return (
            "%a %b %d, %I:%M %p %Z"
            if self._resolve_time_format(user_tf) == "12h"
            else "%a %b %d, %H:%M %Z"
        )

    # --- Reply helpers -------------------------------------------------------
    #
    # Element X (and basically every modern Matrix client) only renders
    # the `formatted_body` HTML, never the plain `body` -- so a reply
    # of "**bold**" shows literal asterisks. We render the markdown to
    # HTML once and pass both forms.

    @staticmethod
    def _md_to_html(body: str) -> str:
        # mautrix's renderer wraps single-line bodies in <p>...</p>;
        # strip that since most replies are single-paragraph and the
        # extra whitespace looks awkward in DM clients.
        html = markdown.render(body).strip()
        if html.startswith("<p>") and html.endswith("</p>") and html.count("<p>") == 1:
            html = html[3:-4]
        return html

    async def _reply_md(self, evt: MessageEvent, body: str) -> None:
        # MaubotMessageEvent.reply() in this version doesn't accept an
        # `html=` kwarg, so we build a full TextMessageEventContent.
        # Using NOTICE matches the convention for bot-generated text
        # (clients render it with reduced visual weight in some themes,
        # and it suppresses notifications in shared rooms).
        content = TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            body=body,
            formatted_body=self._md_to_html(body),
        )
        await evt.reply(content)

    async def _reply_md_in(self, room_id: RoomID, body: str) -> None:
        content = TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            body=body,
            formatted_body=self._md_to_html(body),
        )
        await self.client.send_message(room_id, content)

    async def _is_dm(self, evt: MessageEvent) -> bool:
        """True iff `evt` was sent in a 1:1 between the bot and the sender.

        Used to gate connect-flow commands -- the OAuth URL embeds a
        one-time `state` token that any reader of the URL could click
        to bind their Google account to a different Matrix MXID.
        Posting it in a shared room is a CSRF-flavored hijack vector."""
        try:
            members = await self.client.get_joined_members(evt.room_id)
        except Exception:
            self.log.exception("get_joined_members failed for %s", evt.room_id)
            return False
        # A DM with the bot has exactly 2 joined members and the sender
        # is one of them. (Bot is necessarily in the room since it
        # received the event.)
        return len(members) == 2 and evt.sender in members

    async def _reply_private(
        self, evt: MessageEvent, body: str, *, html: str | None = None,
    ) -> None:
        """Reply privately. If `evt` is in a DM with the bot, just reply
        there. Otherwise route the actual content to the sender's DM and
        post a brief "→ DM" acknowledgment in the originating room.

        This mirrors Slack's GCal-app convention: calendar data never
        lands in a multi-user channel transcript. Matrix has no
        ephemeral message primitive, so DM redirection is the closest
        analog.

        Rendering: if caller provides `html`, use it verbatim. Otherwise
        render `body` as markdown to HTML so e.g. **bold** and `code`
        render as expected in Element X (which doesn't auto-render
        markdown from plain `body`)."""
        rendered_html = html if html is not None else self._md_to_html(body)
        content = TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            body=body,
            formatted_body=rendered_html,
        )
        if await self._is_dm(evt):
            await evt.reply(content)
            return
        dm_room = await self._dm_room_for(evt.sender)
        if not dm_room:
            await evt.reply(
                "Couldn't open a DM with you. Start a direct message with me "
                "first, then re-run the command."
            )
            return
        await self.client.send_message(dm_room, content)
        # Brief in-room ack so the user knows the command landed.
        await evt.reply("📬 Sent to your DM.")

    # --- Redirect URI --------------------------------------------------------

    @property
    def redirect_uri(self) -> str:
        # `self.webapp_url` is provided by Maubot at runtime: it's the
        # plugin's externally-reachable base URL, derived from
        # server.public_url + plugin_base_path + instance_id.
        # Strip the trailing slash maubot adds so we don't end up with
        # `.../gcal//oauth/callback` in the registered redirect URI.
        return f"{str(self.webapp_url).rstrip('/')}/oauth/callback"

    # --- Commands ------------------------------------------------------------

    @command.new("gcal", help="Google Calendar integration. Try `!gcal help`.")
    async def gcal(self, evt: MessageEvent) -> None:
        await self._reply_md(
            evt,
            "**Usage:** `!gcal <subcommand>`\n\n"
            "Calendar data (schedule listings, settings) is always routed to "
            "your DM with the bot — never posted into shared rooms — even "
            "when you invoke the command from a channel.\n\n"
            "**Connection**\n"
            "- `!gcal setup` — show the OAuth callback URL to register in Google Cloud Console (admin)\n"
            "- `!gcal connect` — link your Google Calendar (DM-only)\n"
            "- `!gcal disconnect` — unlink + revoke\n\n"
            "**Schedule** (replies in DM)\n"
            "- `!gcal next [N]` — your next N events (default 1)\n"
            "- `!gcal today` / `!gcal tomorrow` — that day's events\n"
            "- `!gcal date YYYY-MM-DD` — events on a specific day\n\n"
            "**Settings**\n"
            "- `!gcal notify <minutes>` — set pre-meeting reminder lead time\n"
            "- `!gcal summary HH:MM` / `!gcal summary off` — daily agenda DM time\n"
            "- `!gcal tz <Area/City>` — set IANA timezone\n"
            "- `!gcal time <12|24|default>` — set time-of-day format\n"
            "- `!gcal mute <invites|updates|cancellations|allday|reminders>` — toggle\n"
            "- `!gcal settings` — show your current settings (in DM)\n\n"
            "**RSVP:** react 👍 / 👎 / 🤔 to an event card to mark accepted / declined / tentative."
        )

    @gcal.subcommand("setup", help="Show the OAuth redirect URI to paste into Google Cloud Console")
    async def cmd_setup(self, evt: MessageEvent) -> None:
        if not self._allowed(evt.sender):
            return
        await self._reply_md(
            evt,
            "**OAuth setup**\n\n"
            "1. Create an OAuth 2.0 Client in Google Cloud Console "
            "(Application type: Web application).\n"
            f"2. Add this exact URL as an Authorized redirect URI:\n\n"
            f"`{self.redirect_uri}`\n\n"
            f"3. Copy the resulting Client ID and Client Secret into this plugin "
            f"instance's config (`oauth.client_id`, `oauth.client_secret`).\n"
            f"4. Users can then `!gcal connect` (in a DM to the bot)."
        )

    @gcal.subcommand("connect", help="Link your Google Calendar (DM only)")
    async def cmd_connect(self, evt: MessageEvent) -> None:
        if not self._allowed(evt.sender):
            return
        # Hard DM gate: the connect URL embeds a single-use state token
        # whose holder gets to bind a Google account to evt.sender's
        # Matrix ID. Posting that URL in a multi-user room lets anyone
        # else in the room hijack the bind.
        if not await self._is_dm(evt):
            await self._reply_md(
                evt,
                "`!gcal connect` only works in a direct message with the bot. "
                "Open a DM with me and try again — the connect URL contains a "
                "one-time secret that shouldn't be visible to other users."
            )
            return
        if not self.config["oauth.client_id"] or not self.config["oauth.client_secret"]:
            await self._reply_md(evt, "OAuth isn't configured yet. Ask an admin to run `!gcal setup`.")
            return

        # Generate a one-time state and stash it. State is what tells the
        # callback "this code belongs to this Matrix user."
        state = secrets.token_urlsafe(24)
        await self.database.execute(
            "INSERT INTO pending_oauth (state, mxid, created_at, dm_room_id) "
            "VALUES ($1, $2, $3, $4)",
            state, evt.sender, datetime.now(tz=timezone.utc), str(evt.room_id),
        )
        # Reap stale pending states (>15 min old).
        await self.database.execute(
            "DELETE FROM pending_oauth WHERE created_at < $1",
            datetime.now(tz=timezone.utc) - timedelta(minutes=15),
        )

        params = {
            "client_id": self.config["oauth.client_id"],
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": GOOGLE_SCOPES,
            "access_type": "offline",  # gives us a refresh_token
            "prompt": "consent",       # force consent so we always get refresh_token
            "state": state,
        }
        url = f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"
        await self._reply_md(
            evt,
            f"[**Click here to connect your Google Calendar**]({url})\n\n"
            f"_Open in a browser on the same network as the bot._ "
            f"This link is valid for 15 minutes."
        )

    @gcal.subcommand("disconnect", help="Disconnect your Google Calendar")
    async def cmd_disconnect(self, evt: MessageEvent) -> None:
        if not self._allowed(evt.sender):
            return
        row = await self.database.fetchrow(
            "SELECT refresh_token FROM accounts WHERE mxid = $1", evt.sender,
        )
        if not row:
            await self._reply_md(evt, "You're not currently connected.")
            return
        # Best-effort revoke at Google's side. If it fails (e.g. token
        # already revoked from Google's UI), we still drop the local row.
        try:
            async with self.http.post(
                GOOGLE_REVOKE_URL,
                data={"token": row["refresh_token"]},
            ) as resp:
                await resp.read()
        except Exception:
            self.log.warning("Revoke at Google failed; dropping local row anyway.")
        await self.database.execute("DELETE FROM accounts WHERE mxid = $1", evt.sender)
        await self.database.execute("DELETE FROM notified WHERE mxid = $1", evt.sender)
        await self.database.execute("DELETE FROM notified_invites WHERE mxid = $1", evt.sender)
        await self.database.execute("DELETE FROM summary_log WHERE mxid = $1", evt.sender)
        await self._reply_md(evt, "Disconnected and revoked.")

    @gcal.subcommand("next", help="Your next event(s) (replies in DM)")
    @command.argument("count", required=False)
    async def cmd_next(self, evt: MessageEvent, count: str = "") -> None:
        if not self._allowed(evt.sender):
            return
        n = max(1, min(10, int(count) if count.isdigit() else 1))
        events = await self._fetch_events(
            evt.sender,
            time_min=datetime.now(tz=timezone.utc),
            time_max=datetime.now(tz=timezone.utc) + timedelta(days=14),
            max_results=n,
        )
        if events is None:
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        if not events:
            await self._reply_private(evt, "No upcoming events in the next 14 days.")
            return
        await self._post_event_list(evt, events, header=f"**Next {len(events)} event(s)**")

    @gcal.subcommand("today", help="Today's events")
    async def cmd_today(self, evt: MessageEvent) -> None:
        await self._cmd_day(evt, days_offset=0, label="today")

    @gcal.subcommand("tomorrow", help="Tomorrow's events")
    async def cmd_tomorrow(self, evt: MessageEvent) -> None:
        await self._cmd_day(evt, days_offset=1, label="tomorrow")

    @gcal.subcommand("date", help="Events on a specific date (YYYY-MM-DD)")
    @command.argument("ymd", required=True)
    async def cmd_date(self, evt: MessageEvent, ymd: str) -> None:
        if not self._allowed(evt.sender):
            return
        try:
            target = datetime.strptime(ymd, "%Y-%m-%d").date()
        except ValueError:
            await self._reply_md(evt, "Date format: `YYYY-MM-DD` (e.g. `!gcal date 2026-05-15`).")
            return
        await self._cmd_day_for(evt, target, label=ymd)

    @gcal.subcommand("notify", help="Set pre-meeting reminder lead time in minutes")
    @command.argument("minutes", required=True)
    async def cmd_notify(self, evt: MessageEvent, minutes: str) -> None:
        if not self._allowed(evt.sender):
            return
        if not minutes.isdigit() or not (0 <= int(minutes) <= 1440):
            await self._reply_md(evt, "Minutes must be 0-1440. (`0` = disable reminders.)")
            return
        r = await self.database.execute(
            "UPDATE accounts SET notify_minutes = $1 WHERE mxid = $2",
            int(minutes), evt.sender,
        )
        if "UPDATE 0" in str(r):
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        await self._reply_md(evt, f"Reminder lead time set to **{minutes}** minute(s).")

    @gcal.subcommand("summary", help="Set daily agenda time (HH:MM) or `off`")
    @command.argument("when", required=True)
    async def cmd_summary(self, evt: MessageEvent, when: str) -> None:
        if not self._allowed(evt.sender):
            return
        if when.lower() == "off":
            value = None
        else:
            try:
                datetime.strptime(when, "%H:%M")
                value = when
            except ValueError:
                await self._reply_md(evt, "Format: `HH:MM` (24h) or `off`. e.g. `!gcal summary 08:30`")
                return
        r = await self.database.execute(
            "UPDATE accounts SET summary_time = $1 WHERE mxid = $2",
            value, evt.sender,
        )
        if "UPDATE 0" in str(r):
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        await self._reply_md(
            evt,
            f"Daily summary {'disabled' if value is None else f'set to **{value}** (your timezone)'}."
        )

    @gcal.subcommand("tz", help="Set your IANA timezone (e.g. America/New_York)")
    @command.argument("tz", required=True)
    async def cmd_tz(self, evt: MessageEvent, tz: str) -> None:
        if not self._allowed(evt.sender):
            return
        try:
            ZoneInfo(tz)
        except ZoneInfoNotFoundError:
            await self._reply_md(evt, f"Unknown timezone `{tz}`. Use IANA names like `America/New_York`.")
            return
        r = await self.database.execute(
            "UPDATE accounts SET tz = $1 WHERE mxid = $2", tz, evt.sender,
        )
        if "UPDATE 0" in str(r):
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        await self._reply_md(evt, f"Timezone set to **{tz}**.")

    @gcal.subcommand("time", help="Set time-of-day format: `12`, `24`, or `default`")
    @command.argument("fmt", required=True)
    async def cmd_time(self, evt: MessageEvent, fmt: str) -> None:
        if not self._allowed(evt.sender):
            return
        norm = fmt.strip().lower().rstrip("h")
        if norm in ("12", "12hr", "12hour"):
            value = "12h"
        elif norm in ("24", "24hr", "24hour"):
            value = "24h"
        elif norm in ("default", "reset", "clear"):
            value = None  # fall back to instance default
        else:
            await self._reply_md(
                evt,
                "Format: `12`, `24`, or `default`. e.g. `!gcal time 12`",
            )
            return
        r = await self.database.execute(
            "UPDATE accounts SET time_format = $1 WHERE mxid = $2",
            value, evt.sender,
        )
        if "UPDATE 0" in str(r):
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        if value is None:
            default_tf = self.config["default_time_format"] or "24h"
            await self._reply_md(
                evt,
                f"Time format reset to instance default (**{default_tf}**).",
            )
        else:
            await self._reply_md(evt, f"Time format set to **{value}**.")

    @gcal.subcommand("mute", help="Toggle a mute category")
    @command.argument("category", required=True)
    async def cmd_mute(self, evt: MessageEvent, category: str) -> None:
        if not self._allowed(evt.sender):
            return
        col = {
            "invites": "mute_invites",
            "updates": "mute_updates",
            "cancellations": "mute_cancellations",
            "allday": "mute_allday",
            "reminders": "mute_reminders",
        }.get(category.lower())
        if not col:
            await self._reply_md(
                evt,
                "Categories: `invites`, `updates`, `cancellations`, `allday`, `reminders`."
            )
            return
        row = await self.database.fetchrow(
            f"SELECT {col} FROM accounts WHERE mxid = $1", evt.sender,
        )
        if not row:
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        new_val = not row[col]
        await self.database.execute(
            f"UPDATE accounts SET {col} = $1 WHERE mxid = $2", new_val, evt.sender,
        )
        await self._reply_md(evt, f"`{category}` is now {'muted' if new_val else 'unmuted'}.")

    @gcal.subcommand("settings", help="Show your current settings")
    async def cmd_settings(self, evt: MessageEvent) -> None:
        if not self._allowed(evt.sender):
            return
        row = await self.database.fetchrow(
            "SELECT notify_minutes, summary_time, tz, time_format, "
            "mute_invites, mute_updates, mute_cancellations, "
            "mute_allday, mute_reminders FROM accounts WHERE mxid = $1",
            evt.sender,
        )
        if not row:
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        muted = [
            k.removeprefix("mute_")
            for k in (
                "mute_invites", "mute_updates", "mute_cancellations",
                "mute_allday", "mute_reminders",
            )
            if row[k]
        ]
        default_tf = self.config["default_time_format"] or "24h"
        time_fmt = row["time_format"] or f"{default_tf} (default)"
        body = (
            f"reminder    {row['notify_minutes']} min\n"
            f"summary     {row['summary_time'] or 'off'}\n"
            f"timezone    {row['tz']}\n"
            f"time format {time_fmt}\n"
            f"muted       {', '.join(muted) or '(none)'}"
        )
        # User config is mildly sensitive (timezone reveals location;
        # mute prefs imply org context). Route to DM when invoked from
        # a non-DM room, same pattern as schedule listings.
        await self._reply_private(
            evt, f"**Your gcal settings**\n```\n{body}\n```",
        )

    # --- Web endpoints (OAuth flow) ------------------------------------------

    @webhandler.get("/oauth/callback")
    async def web_oauth_callback(self, req: web.Request) -> web.Response:
        params = req.query
        state = params.get("state", "")
        code = params.get("code", "")
        error = params.get("error", "")
        if error:
            return web.Response(text=f"Google returned an error: {error}", status=400)
        if not state or not code:
            return web.Response(text="Missing state or code.", status=400)

        row = await self.database.fetchrow(
            "DELETE FROM pending_oauth WHERE state = $1 RETURNING mxid, dm_room_id",
            state,
        )
        if not row:
            return web.Response(text="Unknown or expired state.", status=400)
        mxid = row["mxid"]
        dm_room_id = row["dm_room_id"]

        # Exchange code for tokens.
        try:
            async with self.http.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": self.config["oauth.client_id"],
                    "client_secret": self.config["oauth.client_secret"],
                    "redirect_uri": self.redirect_uri,
                    "grant_type": "authorization_code",
                },
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    return web.Response(
                        text=f"Token exchange failed: {resp.status} {body[:300]}",
                        status=502,
                    )
                tok = await resp.json()
        except aiohttp.ClientError as e:
            return web.Response(text=f"Network error talking to Google: {e}", status=502)

        refresh = tok.get("refresh_token")
        access = tok.get("access_token")
        expires_in = int(tok.get("expires_in", 3600))
        if not refresh:
            return web.Response(
                text="Google didn't return a refresh_token. Revoke the existing "
                     "grant in Google Account → Security → Third-party access, "
                     "and retry `!gcal connect`.",
                status=400,
            )

        await self.database.execute(
            """
            INSERT INTO accounts (mxid, refresh_token, access_token, access_expiry,
                                  notify_minutes, tz, dm_room_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (mxid) DO UPDATE SET
              refresh_token = EXCLUDED.refresh_token,
              access_token = EXCLUDED.access_token,
              access_expiry = EXCLUDED.access_expiry,
              dm_room_id = COALESCE(EXCLUDED.dm_room_id, accounts.dm_room_id)
            """,
            mxid,
            refresh,
            access,
            int(time.time()) + expires_in - 60,
            int(self.config["default_notify_minutes"]),
            self.config["default_timezone"],
            dm_room_id,
        )

        # Confirm in the DM where !gcal connect was issued. We captured
        # that room ID in pending_oauth, so no need to create a new DM
        # (which would also error on the .room_id attr -- create_room
        # returns a RoomID string in this mautrix version, not an obj).
        try:
            target_room = dm_room_id or await self._dm_room_for(mxid)
            if target_room:
                await self._reply_md_in(
                    target_room,
                    f"✅ Connected to Google Calendar. Reminder default is "
                    f"**{self.config['default_notify_minutes']}** min before. "
                    f"Use `!gcal settings` to see/change.",
                )
        except Exception:
            self.log.exception("Failed to DM user after connect")

        return web.Response(
            text="Connected. You can close this tab and return to Matrix.",
            status=200,
            content_type="text/plain",
        )

    # --- Reaction handler (RSVP) ---------------------------------------------

    @event.on(EventType.REACTION)
    async def on_reaction(self, evt: ReactionEvent) -> None:
        # TEMP DEBUG -- remove once RSVP-via-reaction is verified.
        self.log.info(
            "on_reaction fired: sender=%s room=%s",
            evt.sender, evt.room_id,
        )
        # Only react to RSVP emoji.
        rel = evt.content.relates_to
        if not rel or not rel.event_id:
            self.log.info("on_reaction: no relates_to/event_id, ignoring")
            return
        # Normalize -- different clients append variation selectors or
        # skin-tone modifiers to the same logical emoji. macOS sends
        # 👍 as U+1F44D U+FE0F; iOS/Android may add U+1F3FB..U+1F3FF.
        # We strip those before looking up the response type.
        emoji = _normalize_emoji(rel.key or "")
        response = RSVP_REACTIONS_NORMALIZED.get(emoji)
        if response is None:
            self.log.info(
                "on_reaction: emoji %r (raw %r) not in RSVP set, ignoring",
                emoji, rel.key,
            )
            return
        if not self._allowed(evt.sender):
            self.log.info("on_reaction: sender %s not allowed", evt.sender)
            return

        # Reactions can land on either a reminder card (`notified`) or
        # an invite-received card (`notified_invites`). Try both; the
        # first match wins. UNION ALL avoids the dedup overhead since
        # the two tables have disjoint matrix_event_ids in practice.
        row = await self.database.fetchrow(
            """
            SELECT event_id, calendar_id FROM notified
              WHERE matrix_event_id = $1 AND mxid = $2
            UNION ALL
            SELECT event_id, calendar_id FROM notified_invites
              WHERE matrix_event_id = $1 AND mxid = $2
            LIMIT 1
            """,
            rel.event_id, evt.sender,
        )
        if not row:
            self.log.info(
                "on_reaction: no matching row for matrix_event_id=%s mxid=%s",
                rel.event_id, evt.sender,
            )
            return  # not one of our cards, or not the recipient
        self.log.info(
            "on_reaction: matched event_id=%s, patching RSVP=%s",
            row["event_id"], response,
        )

        try:
            await self._patch_rsvp(
                evt.sender, row["calendar_id"], row["event_id"], response,
            )
        except Exception as e:
            self.log.exception("RSVP patch failed")
            await self._reply_md_in(evt.room_id, f"⚠️ RSVP failed: `{e}`")

    # --- Background polling --------------------------------------------------

    async def _polling_loop(self) -> None:
        # Brief startup delay so DB / config / client are all ready.
        await asyncio.sleep(5)
        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("polling iteration failed")
            await asyncio.sleep(int(self.config["polling_interval_seconds"]))

    async def _poll_once(self) -> None:
        users = await self.database.fetch(
            "SELECT mxid, primary_calendar, notify_minutes, summary_time, tz, "
            "time_format, mute_invites, mute_updates, mute_cancellations, "
            "mute_allday, mute_reminders FROM accounts"
        )
        now_utc = datetime.now(tz=timezone.utc)
        for u in users:
            try:
                await self._poll_user(u, now_utc)
            except Exception:
                self.log.exception("poll for %s failed", u["mxid"])

    async def _poll_user(self, user: Any, now_utc: datetime) -> None:
        mxid = user["mxid"]

        # New-invite notifications: fired once per event when the user
        # has `responseStatus == needsAction`. Independent of reminder
        # lead time so users see invites as soon as they arrive.
        if not user["mute_invites"]:
            await self._poll_invites(user, now_utc)

        lead = int(user["notify_minutes"])
        if user["mute_reminders"] or lead == 0:
            # Reminders muted entirely; skip the upcoming-event scan.
            pass
        else:
            window = timedelta(minutes=lead + 2)  # +2 min jitter buffer
            events = await self._fetch_events(
                mxid, time_min=now_utc, time_max=now_utc + window, max_results=20,
            ) or []
            for ev in events:
                if self._should_skip_for_mutes(ev, user):
                    continue
                start = self._event_start(ev)
                if start is None:
                    continue
                # Only fire if the event hasn't started yet but is within
                # `lead` minutes. (The wide window above is to absorb
                # polling jitter; the strict filter is here.)
                until = start - now_utc
                if not (timedelta(0) <= until <= timedelta(minutes=lead)):
                    continue
                await self._send_reminder(mxid, ev, user)

        # Daily summary, if configured.
        if user["summary_time"]:
            await self._maybe_send_daily_summary(mxid, user, now_utc)

    def _should_skip_for_mutes(self, ev: dict, user: Any) -> bool:
        # all-day events have `start.date` instead of `start.dateTime`.
        if user["mute_allday"] and "date" in ev.get("start", {}):
            return True
        # Skip events the user hasn't accepted, if mute_invites is on.
        if user["mute_invites"]:
            self_attendee = next(
                (a for a in ev.get("attendees", []) if a.get("self")),
                None,
            )
            if self_attendee and self_attendee.get("responseStatus") == "needsAction":
                return True
        # Skip cancelled events if muted.
        if user["mute_cancellations"] and ev.get("status") == "cancelled":
            return True
        return False

    async def _send_reminder(self, mxid: str, ev: dict, user: Any) -> None:
        already = await self.database.fetchrow(
            "SELECT 1 FROM notified WHERE mxid = $1 AND event_id = $2",
            mxid, ev["id"],
        )
        if already:
            return

        room_id = await self._dm_room_for(mxid)
        if not room_id:
            return
        body, html = self._render_event_card(ev, user["tz"], user["time_format"])
        content = TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            body=body,
            formatted_body=html,
        )
        sent_id = await self.client.send_message(room_id, content)

        await self.database.execute(
            """
            INSERT INTO notified (mxid, event_id, calendar_id, fired_at,
                                  matrix_event_id, matrix_room_id)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (mxid, event_id) DO UPDATE SET
              fired_at = EXCLUDED.fired_at,
              matrix_event_id = EXCLUDED.matrix_event_id,
              matrix_room_id = EXCLUDED.matrix_room_id
            """,
            mxid, ev["id"],
            ev.get("organizer", {}).get("email") or user["primary_calendar"],
            datetime.now(tz=timezone.utc),
            str(sent_id), str(room_id),
        )

    # --- Invite notifications -----------------------------------------------

    async def _poll_invites(self, user: Any, now_utc: datetime) -> None:
        """Scan the next 30 days of events for ones the user has been
        invited to but hasn't responded to. Fire one card per event,
        deduped via `notified_invites`."""
        mxid = user["mxid"]
        # 30-day forward window catches the typical invite-creation horizon
        # without scanning the user's full calendar each minute.
        window = timedelta(days=30)
        events = await self._fetch_events(
            mxid, time_min=now_utc, time_max=now_utc + window, max_results=100,
        ) or []
        for ev in events:
            self_attendee = next(
                (a for a in ev.get("attendees", []) if a.get("self")),
                None,
            )
            if not self_attendee:
                continue
            if self_attendee.get("responseStatus") != "needsAction":
                continue
            if user["mute_cancellations"] and ev.get("status") == "cancelled":
                continue
            already = await self.database.fetchrow(
                "SELECT 1 FROM notified_invites WHERE mxid = $1 AND event_id = $2",
                mxid, ev["id"],
            )
            if already:
                continue
            await self._send_invite_card(mxid, ev, user)

    async def _send_invite_card(self, mxid: str, ev: dict, user: Any) -> None:
        room_id = await self._dm_room_for(mxid)
        if not room_id:
            return
        body, html = self._render_invite_card(ev, user["tz"], user["time_format"])
        content = TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            body=body,
            formatted_body=html,
        )
        sent_id = await self.client.send_message(room_id, content)
        await self.database.execute(
            """
            INSERT INTO notified_invites
                (mxid, event_id, calendar_id, notified_at,
                 matrix_event_id, matrix_room_id)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (mxid, event_id) DO NOTHING
            """,
            mxid, ev["id"],
            ev.get("organizer", {}).get("email") or user["primary_calendar"],
            datetime.now(tz=timezone.utc),
            str(sent_id), str(room_id),
        )

    async def _maybe_send_daily_summary(
        self, mxid: str, user: Any, now_utc: datetime,
    ) -> None:
        try:
            tz = ZoneInfo(user["tz"])
        except ZoneInfoNotFoundError:
            tz = timezone.utc
        local = now_utc.astimezone(tz)
        target_h, target_m = (int(x) for x in user["summary_time"].split(":"))

        # Fire if local time is within the polling interval after target.
        target_local = local.replace(
            hour=target_h, minute=target_m, second=0, microsecond=0,
        )
        delta = (local - target_local).total_seconds()
        interval = int(self.config["polling_interval_seconds"])
        if not (0 <= delta < interval):
            return

        already = await self.database.fetchrow(
            "SELECT 1 FROM summary_log WHERE mxid = $1 AND sent_for_date = $2",
            mxid, local.date(),
        )
        if already:
            return

        # Fetch today's events in the user's TZ.
        day_start = datetime.combine(local.date(), datetime.min.time(), tzinfo=tz)
        day_end = day_start + timedelta(days=1)
        events = await self._fetch_events(
            mxid, time_min=day_start.astimezone(timezone.utc),
            time_max=day_end.astimezone(timezone.utc), max_results=50,
        ) or []

        room_id = await self._dm_room_for(mxid)
        if not room_id:
            return
        plain, html = self._render_agenda(events, tz, user["time_format"])
        content = TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            body=plain,
            formatted_body=html,
        )
        await self.client.send_message(room_id, content)

        await self.database.execute(
            "INSERT INTO summary_log (mxid, sent_for_date) VALUES ($1, $2) "
            "ON CONFLICT DO NOTHING",
            mxid, local.date(),
        )

    # --- DM helper -----------------------------------------------------------

    async def _dm_room_for(self, mxid: str) -> RoomID | None:
        """Get or create a DM room with `mxid`, reusing existing ones.

        Lookup order (cheapest to most-side-effecty):
          1. accounts.dm_room_id -- captured at !gcal connect time when
             the user ran the command in their existing DM with the bot.
             This catches the common case where the user invited the
             bot to a DM (so it's in their m.direct, not ours).
          2. The bot's own m.direct account data, in case some other
             plugin set up the DM.
          3. Create a new DM via create_room(is_direct=True). Persist
             into both m.direct and accounts.dm_room_id so future calls
             skip straight to step 1.
        """
        # 1) DB cache.
        try:
            row = await self.database.fetchrow(
                "SELECT dm_room_id FROM accounts WHERE mxid = $1", mxid,
            )
        except Exception:
            row = None
        if row and row["dm_room_id"]:
            return RoomID(row["dm_room_id"])

        # 2) m.direct.
        try:
            direct = await self.client.get_account_data("m.direct")
        except Exception:
            direct = None
        if isinstance(direct, dict):
            rooms = direct.get(mxid)
            if rooms:
                return RoomID(rooms[0])

        # 3) Create new.
        try:
            resp = await self.client.create_room(
                invitees=[UserID(mxid)], is_direct=True,
            )
            # mautrix versions vary: some return a CreateRoomResponse
            # with .room_id, others return the RoomID string directly.
            room_id = resp.room_id if hasattr(resp, "room_id") else resp
        except Exception:
            self.log.exception("Failed to create DM with %s", mxid)
            return None

        # 4) Persist the mapping. Best-effort -- if either write fails,
        # we still return the room (we'd just hit the cache miss again
        # on the next call, which is wasteful but not broken).
        try:
            direct = await self.client.get_account_data("m.direct")
            if not isinstance(direct, dict):
                direct = {}
            direct.setdefault(mxid, []).append(str(room_id))
            await self.client.set_account_data("m.direct", direct)
        except Exception:
            self.log.warning(
                "Failed to update m.direct after creating DM with %s", mxid,
            )
        try:
            await self.database.execute(
                "UPDATE accounts SET dm_room_id = $1 WHERE mxid = $2",
                str(room_id), mxid,
            )
        except Exception:
            self.log.debug(
                "Failed to cache dm_room_id (user may not be connected yet)",
            )
        return RoomID(room_id) if not isinstance(room_id, RoomID) else room_id

    # --- Day-list commands ---------------------------------------------------

    async def _cmd_day(self, evt: MessageEvent, days_offset: int, label: str) -> None:
        if not self._allowed(evt.sender):
            return
        row = await self.database.fetchrow(
            "SELECT tz FROM accounts WHERE mxid = $1", evt.sender,
        )
        if not row:
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        tz = ZoneInfo(row["tz"]) if row["tz"] else timezone.utc
        target = datetime.now(tz=tz).date() + timedelta(days=days_offset)
        await self._cmd_day_for(evt, target, label=label)

    async def _cmd_day_for(self, evt: MessageEvent, target: ddate, label: str) -> None:
        row = await self.database.fetchrow(
            "SELECT tz FROM accounts WHERE mxid = $1", evt.sender,
        )
        if not row:
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        tz = ZoneInfo(row["tz"]) if row["tz"] else timezone.utc
        day_start = datetime.combine(target, datetime.min.time(), tzinfo=tz)
        day_end = day_start + timedelta(days=1)
        events = await self._fetch_events(
            evt.sender,
            time_min=day_start.astimezone(timezone.utc),
            time_max=day_end.astimezone(timezone.utc),
            max_results=50,
        )
        if events is None:
            await self._reply_md(evt, "You're not connected. Try `!gcal connect`.")
            return
        if not events:
            await self._reply_private(evt, f"No events {label}.")
            return
        await self._post_event_list(
            evt, events, header=f"**Events {label}**", tz=tz,
        )

    async def _post_event_list(
        self, evt: MessageEvent, events: list[dict],
        header: str, tz: ZoneInfo | None = None,
    ) -> None:
        time_format: Optional[str] = None
        if tz is None:
            row = await self.database.fetchrow(
                "SELECT tz, time_format FROM accounts WHERE mxid = $1",
                evt.sender,
            )
            tz = ZoneInfo(row["tz"]) if row and row["tz"] else timezone.utc
            time_format = row["time_format"] if row else None
        else:
            row = await self.database.fetchrow(
                "SELECT time_format FROM accounts WHERE mxid = $1", evt.sender,
            )
            time_format = row["time_format"] if row else None

        # Lists use a more compact "Day HH:MM" rather than the full
        # date string the cards use, so we build a custom strftime.
        compact = (
            "%a %I:%M %p"
            if self._resolve_time_format(time_format) == "12h"
            else "%a %H:%M"
        )

        lines = [header]
        for ev in events:
            t = self._event_start(ev)
            t_str = (
                t.astimezone(tz).strftime(compact)
                if t and "dateTime" in ev.get("start", {})
                else "all day"
            )
            title = ev.get("summary", "(no title)")
            lines.append(f"- {t_str}  {title}")
        body = "\n".join(lines)
        # Schedule data is private -- route to DM and ack in-room when
        # the command was invoked from a multi-user channel.
        await self._reply_private(evt, body)

    # --- Google API ----------------------------------------------------------

    async def _get_access_token(self, mxid: str) -> str | None:
        row = await self.database.fetchrow(
            "SELECT refresh_token, access_token, access_expiry "
            "FROM accounts WHERE mxid = $1", mxid,
        )
        if not row:
            return None
        if row["access_token"] and row["access_expiry"] and row["access_expiry"] > int(time.time()):
            return row["access_token"]
        # Refresh.
        try:
            async with self.http.post(
                GOOGLE_TOKEN_URL,
                data={
                    "refresh_token": row["refresh_token"],
                    "client_id": self.config["oauth.client_id"],
                    "client_secret": self.config["oauth.client_secret"],
                    "grant_type": "refresh_token",
                },
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    self.log.warning("token refresh for %s failed: %s %s",
                                     mxid, resp.status, body[:200])
                    return None
                tok = await resp.json()
        except aiohttp.ClientError as e:
            self.log.warning("token refresh network error: %s", e)
            return None
        access = tok["access_token"]
        expires_in = int(tok.get("expires_in", 3600))
        await self.database.execute(
            "UPDATE accounts SET access_token = $1, access_expiry = $2 "
            "WHERE mxid = $3",
            access, int(time.time()) + expires_in - 60, mxid,
        )
        return access

    async def _fetch_events(
        self, mxid: str, *, time_min: datetime, time_max: datetime,
        max_results: int = 25,
    ) -> list[dict] | None:
        access = await self._get_access_token(mxid)
        if not access:
            return None
        params = {
            "timeMin": time_min.isoformat(),
            "timeMax": time_max.isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": str(max_results),
        }
        try:
            async with self.http.get(
                f"{GOOGLE_API_BASE}/calendars/primary/events",
                params=params,
                headers={"Authorization": f"Bearer {access}"},
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    self.log.warning("events list for %s failed: %s %s",
                                     mxid, resp.status, body[:200])
                    return []
                data = await resp.json()
        except aiohttp.ClientError as e:
            self.log.warning("events list network error: %s", e)
            return []
        return data.get("items", [])

    async def _patch_rsvp(
        self, mxid: str, calendar_id: str, event_id: str, response: str,
    ) -> None:
        access = await self._get_access_token(mxid)
        if not access:
            raise RuntimeError("not connected")
        # Fetch the event so we can rewrite the attendees array.
        async with self.http.get(
            f"{GOOGLE_API_BASE}/calendars/primary/events/{event_id}",
            headers={"Authorization": f"Bearer {access}"},
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(f"fetch event: {resp.status}")
            ev = await resp.json()
        attendees = ev.get("attendees", [])
        for a in attendees:
            if a.get("self"):
                a["responseStatus"] = response
                break
        else:
            raise RuntimeError("you're not an attendee on this event")
        async with self.http.patch(
            f"{GOOGLE_API_BASE}/calendars/primary/events/{event_id}",
            json={"attendees": attendees},
            headers={"Authorization": f"Bearer {access}"},
        ) as resp:
            if resp.status >= 400:
                body = await resp.text()
                raise RuntimeError(f"patch event: {resp.status} {body[:200]}")

    # --- Rendering -----------------------------------------------------------

    @staticmethod
    def _event_start(ev: dict) -> datetime | None:
        s = ev.get("start", {})
        if "dateTime" in s:
            return datetime.fromisoformat(s["dateTime"].replace("Z", "+00:00"))
        if "date" in s:
            return datetime.fromisoformat(s["date"]).replace(tzinfo=timezone.utc)
        return None

    def _render_agenda(
        self, events: list, tz: Any, time_format: Optional[str] = None,
    ) -> tuple[str, str]:
        """Daily-agenda card (plain, html). Mirrors the visual style of
        the reminder/invite cards: emoji header, indented body."""
        if not events:
            plain = "📅 Today's agenda\n  No events."
            html = (
                "📅 <strong>Today's agenda</strong><br>"
                "&nbsp;&nbsp;<em>No events.</em>"
            )
            return plain, html

        time_fmt = self._time_strftime(time_format)
        plain_lines = ["📅 Today's agenda"]
        html_parts = ["📅 <strong>Today's agenda</strong><br>"]
        for ev in events:
            t = self._event_start(ev)
            t_str = (
                t.astimezone(tz).strftime(time_fmt)
                if t and "dateTime" in ev.get("start", {})
                else "all day"
            )
            title = ev.get("summary", "(no title)")
            plain_lines.append(f"  • {t_str}  {title}")
            html_parts.append(
                f"&nbsp;&nbsp;• <code>{_h(t_str)}</code> &nbsp;{_h(title)}<br>"
            )
        return "\n".join(plain_lines), "".join(html_parts)

    def _render_invite_card(
        self, ev: dict, tz_name: str, time_format: Optional[str] = None,
    ) -> tuple[str, str]:
        """Like `_render_event_card` but with an invite-received header.
        Sent once per event when the user is in `needsAction` state."""
        return self._render_card(
            ev, tz_name, time_format,
            head_emoji="📩",
            head_label="You've been invited",
            prompt="React 👍/👎/🤔 to RSVP",
        )

    def _render_event_card(
        self, ev: dict, tz_name: str, time_format: Optional[str] = None,
    ) -> tuple[str, str]:
        """Return (plaintext, html) for an event reminder card.

        React 👍/👎/🤔 to RSVP."""
        return self._render_card(
            ev, tz_name, time_format,
            head_emoji="⏰",
            head_label=None,
            prompt="React 👍/👎/🤔 to RSVP",
        )

    def _render_card(
        self, ev: dict, tz_name: str, time_format: Optional[str],
        head_emoji: str, head_label: str | None, prompt: str,
    ) -> tuple[str, str]:
        """Shared event-card renderer used by both reminders and invite
        notifications. `head_emoji` is the leading icon and `head_label`
        an optional sub-line describing the card's purpose (e.g.
        "You've been invited"); reminders pass None to keep the layout
        compact since the alarm-clock emoji already conveys it."""
        try:
            tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            tz = timezone.utc
        start = self._event_start(ev)
        if start and "dateTime" in ev.get("start", {}):
            when = start.astimezone(tz).strftime(self._datetime_strftime(time_format))
        else:
            when = "all day"
        title = ev.get("summary", "(no title)")
        location = ev.get("location", "")
        join_url = self._extract_join_url(ev)
        attendees = [
            a.get("displayName") or a.get("email") or "?"
            for a in ev.get("attendees", [])
        ]
        attendee_str = ", ".join(attendees[:6])
        if len(attendees) > 6:
            attendee_str += f", +{len(attendees) - 6} more"

        plain_lines = [f"{head_emoji} {title}"]
        if head_label:
            plain_lines.append(f"  ({head_label})")
        plain_lines.append(f"  {when}")
        if location:
            plain_lines.append(f"  📍 {location}")
        if join_url:
            plain_lines.append(f"  🔗 {join_url}")
        if attendee_str:
            plain_lines.append(f"  👥 {attendee_str}")
        plain_lines.append(f"  {prompt}")
        plain = "\n".join(plain_lines)

        html_parts = [
            f"{head_emoji} <strong>{_h(title)}</strong><br>",
        ]
        if head_label:
            html_parts.append(
                f"&nbsp;&nbsp;<em>{_h(head_label)}</em><br>"
            )
        html_parts.append(f"&nbsp;&nbsp;{_h(when)}<br>")
        if location:
            html_parts.append(f"&nbsp;&nbsp;📍 {_h(location)}<br>")
        if join_url:
            html_parts.append(
                f'&nbsp;&nbsp;🔗 <a href="{_h(join_url)}">{_h(join_url)}</a><br>'
            )
        if attendee_str:
            html_parts.append(f"&nbsp;&nbsp;👥 {_h(attendee_str)}<br>")
        html_parts.append(
            f"<em>&nbsp;&nbsp;{_h(prompt)}</em>"
        )
        return plain, "".join(html_parts)

    @staticmethod
    def _extract_join_url(ev: dict) -> str | None:
        # Prefer Google Meet's hangoutLink if present.
        if ev.get("hangoutLink"):
            return ev["hangoutLink"]
        # Otherwise scan conferenceData entries.
        cd = ev.get("conferenceData", {})
        for entry in cd.get("entryPoints", []):
            if entry.get("entryPointType") in ("video", "more"):
                uri = entry.get("uri")
                if uri:
                    return uri
        return None


def _h(s: str) -> str:
    """Minimal HTML-escape so user content can't smuggle markup into our cards."""
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
