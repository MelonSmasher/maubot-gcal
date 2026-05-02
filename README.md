# maubot-gcal

A [Maubot](https://github.com/maubot/maubot) plugin that brings Google Calendar
into Matrix: invite cards, pre-meeting reminders, daily agenda, & RSVP.

Each user connects their own Google Calendar via OAuth. The bot DMs them
when an invite arrives (once), again right before the event, and (optionally)
a daily agenda; users RSVP by reacting 👍 / 👎 / 🤔 to any of those cards.

## Privacy model

**Calendar data is never posted into a
multi-user room**. Even when you invoke a command from a channel, the
bot routes the actual response to your DM and posts a brief
"📬 Sent to your DM" acknowledgment in the originating room.

| Command kind                                            | Where the response lands                      |
| ------------------------------------------------------- | --------------------------------------------- |
| Schedule listings (`today`, `tomorrow`, `next`, `date`)   | DM (with in-room ack if invoked elsewhere)    |
| `settings` (display)                                      | DM (with in-room ack if invoked elsewhere)    |
| `connect`                                                 | **DM-only** — refuses to run elsewhere        |
| Invite cards, reminder cards, daily summary               | DM (always — the bot initiates them)          |
| Config writes (`notify`, `summary`, `tz`, `time`, `mute`) | In-place reply (only "OK"-style confirmation) |
| `setup`, `disconnect`                                     | In-place reply (no calendar data revealed)    |

Matrix has no native ephemeral-message primitive, so DM redirection is used.

## Commands

All commands work in DM with the bot. `!gcal connect` and `!gcal setup`
**must** be run in DM (the connect URL contains a one-time secret).

### Connection

- `!gcal setup` — admin-only: shows the OAuth callback URL to paste into
  Google Cloud Console
- `!gcal connect` — start the OAuth flow (opens a Google consent URL)
- `!gcal disconnect` — revoke the token at Google + drop your stored data

### Schedule

- `!gcal next [N]` — next N upcoming events (default 1, max 10)
- `!gcal today` — today's events
- `!gcal tomorrow` — tomorrow's events
- `!gcal date YYYY-MM-DD` — events on a specific day

### Settings

- `!gcal notify <minutes>` — set pre-meeting reminder lead time (0–1440;
  0 disables reminders without disconnecting)
- `!gcal summary HH:MM` — schedule a daily agenda DM at HH:MM (your timezone)
- `!gcal summary off` — disable the daily summary
- `!gcal tz <Area/City>` — set your IANA timezone (`America/New_York`,
  `Europe/London`, etc.)
- `!gcal time <12|24|default>` — set time-of-day format. `12` shows
  `1:45 PM`, `24` shows `13:45`, `default` falls back to the instance's
  `default_time_format`. Applies to invite cards, reminder cards, daily
  agenda, and schedule listings.
- `!gcal mute <category>` — toggle muting per category. Categories:
  `invites`, `updates`, `cancellations`, `allday`, `reminders`. When
  `invites` is muted you stop getting both the new-invite cards AND
  reminder cards for events you haven't accepted.
- `!gcal settings` — show your current settings

### RSVP

React to a reminder card OR an invite-received card with:

- 👍 → mark you as **accepted**
- 👎 → mark you as **declined**
- 🤔 → mark you as **tentative**

The bot writes the response back to Google Calendar via API. Reactions
are normalized across platforms — variation selectors (`U+FE0F` from
macOS/iOS) and skin-tone modifiers don't break matching.

### What you get DM'd, and when

- **Invite card** — fired once per event the moment the bot sees you in
  `responseStatus = needsAction`. Lets you RSVP from Matrix without
  opening Calendar.
- **Reminder card** — fired `notify_minutes` before the event starts.
- **Daily agenda** — fired at your `summary_time` once per day, listing
  every event on today's calendar.

All three card types render with proper HTML formatting (Element X /
Element Web don't auto-render markdown; the plugin sends `formatted_body`
explicitly).

## Build

The `tzdata` Python package is vendored into the `.mbp` at build time
(maubot's Alpine container doesn't ship system tzdata, and Python's
`zoneinfo` falls back to importing the `tzdata` package if it's not
on the system). All other code is stdlib + maubot's bundled `aiohttp`
and `mautrix.util.async_db`.

Set up a venv (the build script needs `pip` available; `mbc` is not
required since the script zips the `.mbp` directly), then build:

```bash
python3 -m venv venv
source venv/bin/activate
pip install maubot
./build.sh
```

Produces `com.melonsmasher.gcal-v0.1.0.mbp` in the project root. To
bump the bundled `tzdata`, edit `TZDATA_VERSION` in `build.sh` and
rebuild.

## Google Cloud Console setup (one-time, admin)

1. Open <https://console.cloud.google.com/apis/credentials>. Pick or
   create a project.
2. Click **Create Credentials → OAuth client ID**.
   - Application type: **Web application**
   - Name: `Matrix gcal bot` (or whatever)
3. Don't add the redirect URI yet — you need the bot to tell you what it
   should be (it's instance-id-dependent). Save the client. Copy
   **Client ID** and **Client Secret**.
4. Enable the Google Calendar API for the project:
   <https://console.cloud.google.com/apis/library/calendar-json.googleapis.com>
5. Configure the **OAuth consent screen**. For a small team the easiest
   path is **Internal** (Google Workspace org), which doesn't require app
   verification. Add scopes:
   `https://www.googleapis.com/auth/calendar.events`
6. Install the plugin in Maubot (next section), create the instance, then
   in a DM with the bot run `!gcal setup`. Paste the callback URL it
   prints into the OAuth client's **Authorized redirect URIs**.

### About the scope

This plugin requests `auth/calendar.events` (read+write to events).
Google has no narrower scope that allows updating your attendee response
on events you don't own — so we ask for the broader scope and let the
plugin only ever touch your `responseStatus` field. If your org requires
a narrower scope, you can drop the RSVP feature and switch to
`auth/calendar.events.readonly` — edit `GOOGLE_SCOPES` in `gcal.py`.

## Install

In the Maubot UI:

1. **Plugins** tab → upload the `.mbp`. `com.melonsmasher.gcal` appears.
2. **Instances** tab → New →
   - **ID**: `gcal`
   - **Type**: `com.melonsmasher.gcal`
   - **Primary user**: your bot account
   - **Enabled**: yes
3. Edit the instance config: paste your `oauth.client_id` and
   `oauth.client_secret`. Set `allowed_users` to your team's MXIDs.
4. In a DM with the bot, run `!gcal setup`. Copy the URL into Google
   Cloud Console as an Authorized redirect URI.
5. Each user runs `!gcal connect` (in a DM with the bot) to link their
   own calendar.

## Database

Stored per user (asyncpg / SQLite, via Maubot's plugin database):

- `accounts` — OAuth refresh token, settings (notify lead time,
  summary time, timezone, **time format preference**, mute toggles),
  cached DM room ID
- `notified` — reminder cards already sent, with the Matrix event ID of
  the card (so reactions on it can drive RSVP)
- `notified_invites` — invite cards already sent, separate table so
  invite + reminder for the same event don't dedup against each other
- `pending_oauth` — short-lived state tokens for in-flight OAuth handshakes
- `summary_log` — which dates a daily summary was already sent for

Schema migrations live in the `upgrade_table` at the top of `gcal.py`.

## Limitations / out-of-scope (deliberate)

- **No status sync.** Matrix has no custom status; the closest
  is presence (online/away) and the in-flight MSC4144 status spec.
- **No channel-mode shared calendars.** Per-user only.
- **No event creation from chat.** The bot only reads + RSVPs; create
  events in Google Calendar's UI.
- **One Google account per Matrix user.** Multi-calendar from one
  account is supported (events from any calendar visible to the
  primary calendar are picked up by `events.list?calendarId=primary`).

## Config

| Key                          | Default  | Description                                                        |
| ---------------------------- | -------- | ------------------------------------------------------------------ |
| `oauth.client_id`            | `""`     | Google Cloud OAuth Client ID                                       |
| `oauth.client_secret`        | `""`     | Google Cloud OAuth Client Secret                                   |
| `default_notify_minutes`     | `5`      | Lead time used for new connections (overridable per-user)          |
| `default_timezone`           | `"UTC"`  | IANA timezone used for new connections                             |
| `default_time_format`        | `"24h"`  | Default time-of-day format (`"12h"` or `"24h"`); per-user overridable |
| `polling_interval_seconds`   | `60`     | How often the bot polls Google Calendar for upcoming events        |
| `allowed_users`              | `[]`     | Allowlist of Matrix user IDs; empty = unrestricted                 |

## License

MIT — see [LICENSE](LICENSE).
