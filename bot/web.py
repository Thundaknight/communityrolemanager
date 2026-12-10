"""The officer web page: guild rosters, and for WoW: Forever the GuildOS upload and the inactive toggle.

It runs inside the bot (aiohttp, already installed with discord.py) so it shares the database, Discord's member
cache and the slash commands' rules. Login is Discord OAuth2 with only the `identify` scope: Discord tells us who
the person is, and on every request the bot checks them in each server it is in. Bot admins (Manage Server or
`/config adminrole`) and members with the Administrator permission get in; everyone else sees "no access".

Sessions are signed cookies (HMAC-SHA256 with WEB_SESSION_SECRET), HttpOnly, SameSite=Lax and Secure when
WEB_BASE_URL is https. Every form carries a CSRF token tied to the session.

Needs WEB_BASE_URL, DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET and WEB_SESSION_SECRET; WEB_PORT defaults to 8094.
Without them the page doesn't start.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web

from .cogs.ladder import LadderData, owner_of, preview
from .common import BotError, audit, guild_display, is_admin
from .guildos import MAX_BYTES, ImportError_, parse_roster
from .ladder import rank_name, week_start
from .level60 import entry_key

log = logging.getLogger("rolebot")

SESSION_COOKIE = "fg_session"
STATE_COOKIE = "fg_state"
SESSION_SECONDS = 7 * 24 * 3600
STATE_SECONDS = 600
PLAN_SECONDS = 15 * 60
DEFAULT_PORT = 8094
DISCORD_API = "https://discord.com/api/v10"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
ENV_NAMES = ("WEB_BASE_URL", "DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET", "WEB_SESSION_SECRET")


@dataclass
class WebConfig:
    base_url: str
    client_id: str
    client_secret: str
    secret: str
    port: int = DEFAULT_PORT

    @property
    def redirect_uri(self) -> str:
        return self.base_url + "/callback"

    @property
    def secure(self) -> bool:
        return self.base_url.startswith("https://")

    @classmethod
    def from_env(cls) -> Optional["WebConfig"]:
        values = {n: os.environ.get(n, "").strip() for n in ENV_NAMES}
        if not any(values.values()):
            return None
        missing = [n for n, v in values.items() if not v]
        if missing:
            log.warning("Web page not started: %s not set", ", ".join(missing))
            return None
        if len(values["WEB_SESSION_SECRET"]) < 32:
            log.warning("Web page not started: WEB_SESSION_SECRET must be at least 32 characters")
            return None
        try:
            port = int(os.environ.get("WEB_PORT") or DEFAULT_PORT)
        except ValueError:
            log.warning("Web page not started: WEB_PORT isn't a number")
            return None
        return cls(values["WEB_BASE_URL"].rstrip("/"), values["DISCORD_CLIENT_ID"], values["DISCORD_CLIENT_SECRET"],
                   values["WEB_SESSION_SECRET"], port)


# ---- signed values ------------------------------------------------------------------------
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(secret: str, payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    mac = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def unsign(secret: str, token: Optional[str]) -> Optional[dict]:
    """The payload of a signed value, or None if it is missing, forged or expired (`exp`)."""
    if not token or token.count(".") != 1:
        return None
    body, mac = token.split(".")
    want = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, want):
        return None
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("exp", 0) < time.time():
        return None
    return payload


def csrf_token(secret: str, session: dict) -> str:
    return hmac.new(secret.encode(), f"csrf:{session['uid']}:{session['exp']}".encode(), hashlib.sha256).hexdigest()


# ---- access -------------------------------------------------------------------------------
async def can_use_web(bot, member) -> bool:
    if member is None:
        return False
    if getattr(member.guild_permissions, "administrator", False):
        return True
    return await is_admin(bot, member)


async def allowed_servers(bot, user_id: int) -> list[tuple[discord.Guild, Any]]:
    """(server, member) for every server the bot is in where this user may use the page."""
    out = []
    for guild in list(getattr(bot, "guilds", [])):
        member = guild.get_member(user_id)
        if await can_use_web(bot, member):
            out.append((guild, member))
    return out


# ---- HTML -------------------------------------------------------------------------------------
e = html.escape

CSS = """
body{font-family:system-ui,sans-serif;margin:0;background:#0f1720;color:#e6edf3}
header{display:flex;justify-content:space-between;align-items:center;padding:12px 20px;background:#16212c;border-bottom:1px solid #2b3a48}
header a{color:#9fd3f0;text-decoration:none;font-weight:600}
main{padding:20px;max-width:1100px;margin:auto}
h1,h2{color:#bfe6ff} a{color:#9fd3f0}
table{border-collapse:collapse;width:100%;margin:8px 0 24px}
th,td{border-bottom:1px solid #2b3a48;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#16212c} tr.inactive td{color:#f2b8b5}
.muted{color:#8b9bab} .box{background:#16212c;border:1px solid #2b3a48;border-radius:8px;padding:12px 16px;margin:12px 0}
button{background:#2f6f9f;color:#fff;border:0;border-radius:6px;padding:6px 12px;cursor:pointer}
button.warn{background:#8f3b3b} button.plain{background:#3a4a5a}
pre{white-space:pre-wrap;background:#0b1118;padding:12px;border-radius:6px}
form.inline{display:inline}
"""


def page(title: str, body: str, session: Optional[dict] = None, secret: str = "") -> web.Response:
    top = '<a href="/">Frostgate</a>'
    if session:
        top += (f'<span>{e(session.get("name", ""))} <form class="inline" method="post" action="/logout">'
                f'<input type="hidden" name="csrf" value="{csrf_token(secret, session)}">'
                '<button class="plain">Log out</button></form></span>')
    text = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{e(title)}</title><style>{CSS}</style></head>'
            f'<body><header>{top}</header><main>{body}</main></body></html>')
    return web.Response(text=text, content_type="text/html", headers={
        "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
    })


def md_to_text(text: str) -> str:
    return text.replace("**", "")


def member_label(member) -> str:
    if member is None:
        return '<span class="muted">not in the server</span>'
    return f"{e(member.display_name)} <span class=\"muted\">({e(str(member))})</span>"


# ---- the app --------------------------------------------------------------------------------
class WebApp:
    def __init__(self, bot, config: WebConfig, ladder=None):
        self.bot, self.config = bot, config
        self._ladder = ladder
        self.plans: dict[str, tuple[int, int, Any, float]] = {}   # token -> (user id, guild row id, plan, expires)
        self.app = web.Application(client_max_size=MAX_BYTES + 200_000)
        self.app.add_routes([
            web.get("/", self.home),
            web.get("/login", self.login),
            web.get("/callback", self.callback),
            web.post("/logout", self.logout),
            web.get("/guild/{gid}", self.guild_page),
            web.post("/guild/{gid}/inactive", self.toggle_inactive),
            web.post("/guild/{gid}/upload", self.upload),
            web.post("/guild/{gid}/apply", self.apply),
        ])
        self.runner: Optional[web.AppRunner] = None

    @property
    def ladder(self):
        return self._ladder or self.bot.get_cog("Ladder")

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", self.config.port).start()
        log.info("Officer web page listening on port %d (%s)", self.config.port, self.config.base_url)

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    # ---- sessions ----
    def session(self, request: web.Request) -> Optional[dict]:
        return unsign(self.config.secret, request.cookies.get(SESSION_COOKIE))

    def _cookie(self, response: web.StreamResponse, name: str, value: str, max_age: int) -> None:
        response.set_cookie(name, value, max_age=max_age, httponly=True, secure=self.config.secure,
                            samesite="Lax", path="/")

    async def _form(self, request: web.Request, session: dict):
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf", "")), csrf_token(self.config.secret, session)):
            raise web.HTTPForbidden(text="This form has expired. Go back, reload the page and try again.")
        return form

    def _page(self, title, body, session):
        return page(title, body, session, self.config.secret)

    async def require_guild(self, request: web.Request, session: dict):
        """(guild row, Discord server, the user's member object) for /guild/{gid}, if they may see it."""
        try:
            gid = int(request.match_info["gid"])
        except ValueError:
            raise web.HTTPNotFound()
        row = await self.bot.db.get_guild_by_id(gid)
        if row is None:
            raise web.HTTPNotFound()
        for server, member in await allowed_servers(self.bot, session["uid"]):
            if server.id == row["server_id"]:
                return row, server, member
        raise web.HTTPForbidden(text="You don't have access to this guild.")

    def _login_page(self):
        return page("Log in", '<h1>Officer page</h1><p>Log in with your Discord account to continue.</p>'
                              '<p><a href="/login"><button>Log in with Discord</button></a></p>')

    # ---- login ----
    async def login(self, request: web.Request) -> web.StreamResponse:
        state = secrets.token_urlsafe(24)
        query = urlencode({
            "client_id": self.config.client_id, "redirect_uri": self.config.redirect_uri, "response_type": "code",
            "scope": "identify", "state": state,
        })
        response = web.HTTPFound(f"{AUTHORIZE_URL}?{query}")
        self._cookie(response, STATE_COOKIE, sign(self.config.secret, {"state": state, "exp": time.time() + STATE_SECONDS}),
                     STATE_SECONDS)
        raise response

    async def exchange_code(self, code: str) -> Optional[dict]:
        """Discord's user object for an OAuth2 code, or None if Discord refuses."""
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.post(f"{DISCORD_API}/oauth2/token", data={
                "client_id": self.config.client_id, "client_secret": self.config.client_secret,
                "grant_type": "authorization_code", "code": code, "redirect_uri": self.config.redirect_uri,
            }) as resp:
                if resp.status != 200:
                    log.warning("Discord login: token exchange answered HTTP %s", resp.status)
                    return None
                token = (await resp.json()).get("access_token")
            if not token:
                return None
            async with http.get(f"{DISCORD_API}/users/@me", headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status != 200:
                    log.warning("Discord login: /users/@me answered HTTP %s", resp.status)
                    return None
                return await resp.json()

    async def callback(self, request: web.Request) -> web.StreamResponse:
        saved = unsign(self.config.secret, request.cookies.get(STATE_COOKIE))
        state, code = request.query.get("state", ""), request.query.get("code", "")
        if saved is None or not code or not hmac.compare_digest(str(saved.get("state", "")), state):
            return page("Login failed", '<h1>Login failed</h1><p>The login link expired or didn\'t match. '
                                        '<a href="/login">Try again</a>.</p>')
        try:
            user = await self.exchange_code(code)
        except (aiohttp.ClientError, TimeoutError):
            user = None
        if not user or not str(user.get("id", "")).isdigit():
            return page("Login failed", '<h1>Login failed</h1><p>Discord didn\'t confirm the login. '
                                        '<a href="/login">Try again</a>.</p>')
        name = user.get("global_name") or user.get("username") or "?"
        session = {"uid": int(user["id"]), "name": str(name)[:64], "exp": int(time.time()) + SESSION_SECONDS}
        response = web.HTTPFound("/")
        self._cookie(response, SESSION_COOKIE, sign(self.config.secret, session), SESSION_SECONDS)
        response.del_cookie(STATE_COOKIE, path="/")
        log.info("Web login: %s (%s)", name, user["id"])
        raise response

    async def logout(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session:
            await self._form(request, session)
        response = web.HTTPFound("/")
        response.del_cookie(SESSION_COOKIE, path="/")
        raise response

    # ---- pages ----
    async def home(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            return self._login_page()
        servers = await allowed_servers(self.bot, session["uid"])
        if not servers:
            return self._page("No access", "<h1>No access</h1><p>This page is for bot admins and server "
                                           "administrators.</p>", session)
        parts = ["<h1>Guilds</h1>"]
        for server, _ in servers:
            rows = await self.bot.db.list_guilds(server.id)
            parts.append(f"<h2>{e(getattr(server, 'name', str(server.id)))}</h2>")
            if not rows:
                parts.append('<p class="muted">No guilds set up.</p>')
                continue
            items = []
            for r in rows:
                count = await self.bot.db.count_members(r["id"])
                items.append(f'<tr><td><a href="/guild/{r["id"]}">{e(r["name"])}</a></td><td>{e(r["game_name"])}</td>'
                             f'<td>{count}</td></tr>')
            parts.append("<table><tr><th>Guild</th><th>Game</th><th>Registered players</th></tr>" + "".join(items) + "</table>")
        return self._page("Guilds", "".join(parts), session)

    async def guild_page(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            return self._login_page()
        row, server, _ = await self.require_guild(request, session)
        parts = [f"<h1>{e(guild_display(row))}</h1>", self.players_table(server, await self.bot.db.list_members(row["id"]),
                                                                          await self.bot.db.list_alts(row["id"]))]
        if row["checker"] == "wowforever":
            parts.append(await self.wow_section(row, server, session, request.query.get("msg", "")))
        return self._page(row["name"], "".join(parts), session)

    def players_table(self, server, members, alts) -> str:
        by_user: dict[int, list[str]] = {}
        for a in alts:
            by_user.setdefault(a["user_id"], []).append(a["ingame_name"])
        rows = []
        for m in members:
            alt_names = ", ".join(e(n) for n in sorted(by_user.get(m["user_id"], []), key=str.casefold)) or '<span class="muted">none</span>'
            rows.append(f"<tr><td>{member_label(server.get_member(m['user_id']))}</td><td>{e(m['ingame_name'])}</td>"
                        f"<td>{alt_names}</td><td>{e((m['added_at'] or '')[:10])}</td></tr>")
        body = "".join(rows) or '<tr><td colspan="4" class="muted">Nobody registered yet.</td></tr>'
        return (f"<h2>Registered players ({len(members)})</h2><table><tr><th>Discord</th><th>In-game name</th>"
                f"<th>Alts</th><th>Added</th></tr>{body}</table>")

    async def wow_section(self, row, server, session, msg: str) -> str:
        csrf = csrf_token(self.config.secret, session)
        week = week_start(datetime.datetime.now(datetime.timezone.utc)).date().isoformat()
        parts = []
        if msg:
            parts.append(f'<div class="box">{e(msg)}</div>')
        parts.append(
            '<h2>Saturday update</h2><div class="box"><form method="post" enctype="multipart/form-data" '
            f'action="/guild/{row["id"]}/upload"><input type="hidden" name="csrf" value="{csrf}">'
            '<p>Upload the <b>Roster</b> CSV exported by GuildOS. You\'ll see a preview first; nothing changes until '
            'you press Apply. Run it after 12:00 PM Pacific on Saturday.</p>'
            '<input type="file" name="roster" accept=".csv,text/csv" required> <button>Preview</button></form>'
            f'<p class="muted">Current promotion week started {e(week)}.</p></div>'
        )
        if not row["ingame_link"]:
            parts.append('<p class="muted">Not linked to the in-game guild yet (<code>/guild link</code>).</p>')
            return "".join(parts)
        try:
            data = await LadderData.load(self.bot, row)
        except BotError as exc:
            parts.append(f'<p class="muted">In-game roster unavailable: {e(str(exc))}</p>')
            return "".join(parts)
        entries = sorted(data.roster.entries, key=lambda x: (-data.rank_of(x), x.name.casefold()))
        rows = []
        for entry in entries:
            key = entry_key(entry)
            r = data.ladder.get(key)
            since = r["inactive_since"] if r is not None else None
            owner = owner_of(data.owners, entry)
            if owner is None:
                who = '<span class="muted">unlinked</span>'
            else:
                who = ("alt of " if owner[1] else "") + member_label(server.get_member(owner[0]))
            status = f"Inactive since {e(since[:10])}" if since else "Active"
            label, cls = ("Mark active", "plain") if since else ("Mark inactive", "warn")
            rank = data.rank_of(entry)
            button = (f'<form class="inline" method="post" action="/guild/{row["id"]}/inactive">'
                      f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="key" value="{e(key)}">'
                      f'<button class="{cls}">{label}</button></form>')
            rows.append(f'<tr class="{"inactive" if since else ""}"><td>{e(entry.name)}</td>'
                        f'<td>{entry.level if entry.level is not None else "?"}</td><td>{e(rank_name(rank))}</td>'
                        f'<td>{who}</td><td>{status}</td><td>{button}</td></tr>')
        parts.append(
            f"<h2>In-game roster ({len(entries)})</h2>"
            '<p class="muted">From Battle.net (level 10+, after logging out). A character marked inactive counts as '
            "last seen 7 days before the mark: it can't be promoted, and once that reaches 30+ days it drops back at "
            "the Saturday update (never below what its level and time in the guild earn). It stays marked until you "
            "press Mark active.</p>"
            "<table><tr><th>Character</th><th>Level</th><th>Rank</th><th>Discord</th><th>Status</th><th></th></tr>"
            + "".join(rows) + "</table>"
        )
        return "".join(parts)

    # ---- actions ----
    async def toggle_inactive(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        form = await self._form(request, session)
        if row["checker"] != "wowforever":
            raise web.HTTPBadRequest(text="Only WoW: Forever guilds have the rank ladder.")
        key = str(form.get("key", ""))
        try:
            data = await LadderData.load(self.bot, row)
        except BotError as exc:
            raise web.HTTPFound(f"/guild/{row['id']}?" + urlencode({"msg": str(exc)}))
        entry = next((x for x in data.roster.entries if entry_key(x) == key), None)
        if entry is None:
            raise web.HTTPFound(f"/guild/{row['id']}?" + urlencode({"msg": "That character isn't on the in-game roster any more."}))
        r = data.ladder.get(key)
        on = not (r is not None and r["inactive_since"])
        when = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds") if on else None
        await self.bot.db.set_ladder_inactive(row["id"], key, entry.name, when)
        await audit(self.bot, server, member, "Marked inactive" if on else "Marked active", entry.name,
                    f"{guild_display(row)}, from the web page")
        msg = f"{entry.name} is marked inactive." if on else f"{entry.name} is active again."
        raise web.HTTPFound(f"/guild/{row['id']}?" + urlencode({"msg": msg}))

    async def upload(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        form = await self._form(request, session)
        back = f'<p><a href="/guild/{row["id"]}">Back to {e(row["name"])}</a></p>'
        if row["checker"] != "wowforever" or not row["ingame_link"]:
            return self._page("Upload", "<h1>Upload</h1><p>This guild has no linked WoW: Forever roster.</p>" + back, session)
        if row["welcome_channel_id"] is None or row["officer_channel_id"] is None:
            return self._page("Upload", "<h1>Upload</h1><p>The guild needs a welcome channel and an officer channel "
                                        "(<code>/guild channels</code>).</p>" + back, session)
        upload = form.get("roster")
        if not isinstance(upload, web.FileField):
            return self._page("Upload", "<h1>Upload</h1><p>Choose the Roster CSV first.</p>" + back, session)
        try:
            rows = parse_roster(upload.file.read(MAX_BYTES + 1))
            plan = await self.ladder.build_plan(row, rows, datetime.datetime.now(datetime.timezone.utc))
        except ImportError_ as exc:
            return self._page("Upload", f"<h1>Upload</h1><p>{e(md_to_text(str(exc)))}</p>" + back, session)
        except BotError as exc:
            return self._page("Upload", f"<h1>Upload</h1><p>{e(md_to_text(str(exc)))}</p>" + back, session)
        now = time.time()
        self.plans = {t: p for t, p in self.plans.items() if p[3] > now}
        token = secrets.token_urlsafe(24)
        self.plans[token] = (session["uid"], row["id"], plan, now + PLAN_SECONDS)
        embed, text = preview(row, plan)
        fields = "".join(f"<h3>{e(f.name)}</h3><p>{e(md_to_text(f.value)).replace(chr(10), '<br>')}</p>" for f in embed.fields)
        csrf = csrf_token(self.config.secret, session)
        body = (f"<h1>{e(embed.title)}</h1><p>{e(md_to_text(embed.description or ''))}</p><div class=\"box\">{fields}</div>"
                f'<form method="post" action="/guild/{row["id"]}/apply"><input type="hidden" name="csrf" value="{csrf}">'
                f'<input type="hidden" name="token" value="{token}"><button>Apply</button> '
                f'<a href="/guild/{row["id"]}">Cancel</a></form>'
                f"<h2>Every change</h2><pre>{e(text)}</pre>")
        return self._page("Preview", body, session)

    async def apply(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        form = await self._form(request, session)
        held = self.plans.pop(str(form.get("token", "")), None)
        back = f'<p><a href="/guild/{row["id"]}">Back to {e(row["name"])}</a></p>'
        if held is None or held[0] != session["uid"] or held[1] != row["id"] or held[3] < time.time():
            return self._page("Expired", "<h1>Preview expired</h1><p>Upload the CSV again for a fresh preview.</p>" + back, session)
        try:
            text = await self.ladder.apply_plan(server, row, held[2], member)
        except BotError as exc:
            text = str(exc)
        return self._page("Applied", f"<h1>Saturday update</h1><pre>{e(md_to_text(text))}</pre>" + back, session)
