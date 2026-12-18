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
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web

from .cogs.guilds import (
    CHANNEL_COLUMNS, ROLE_COLUMNS, apply_channel_changes, apply_role_changes, check_role_changes, post_panel,
    post_problem,
)
from .cogs.ladder import LadderData, owner_of, preview, sync_ladder_roles
from .checkers import normalize_name
from .common import DEFAULT_WELCOME, WELCOME_MAX_LENGTH, WELCOME_PLACEHOLDERS, UNKNOWN_LEVEL, BotError, audit, guild_display, is_admin, render_welcome
from .events import event_zone
from .guildos import MAX_BYTES, ImportError_, parse_roster
from .ladder import RANK_NAMES, in_week, rank_name, week_start
from .level60 import entry_key
from .cogs.weather import (
    HIDDEN_NAME, hidden_reason, is_category, is_forum, is_hidden, is_thread, is_voice, lookup, parse_ids,
)
from .db import WATCH_KINDS, join_kinds, parse_kinds
from .weather import CONDITIONS, parse_thresholds, thresholds_of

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
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font-family:'Hanken Grotesk',system-ui,sans-serif;background:#0a1224;color:#e7f0ff;line-height:1.5;position:relative;min-height:100vh;overflow-x:hidden}
body::before{content:"";position:absolute;left:0;right:0;top:0;height:420px;pointer-events:none;filter:blur(24px);opacity:.85;
background:radial-gradient(460px 200px at 18% 30%,rgba(110,240,200,.42),rgba(110,240,200,0) 70%),radial-gradient(560px 190px at 64% 18%,rgba(142,124,255,.40),rgba(142,124,255,0) 70%),radial-gradient(420px 160px at 92% 40%,rgba(110,240,200,.22),rgba(110,240,200,0) 70%)}
body::after{content:"";position:absolute;left:0;right:0;top:200px;height:240px;pointer-events:none;background:linear-gradient(rgba(10,18,36,0),#0a1224)}
header,main{position:relative;z-index:1;max-width:1120px;margin:0 auto}
header{display:flex;flex-wrap:wrap;gap:16px;align-items:center;justify-content:space-between;padding:26px 32px}
header nav{display:flex;gap:8px}
header .logo{width:36px;height:36px;border-radius:50%;object-fit:cover}
header nav a{min-height:44px;padding:0 12px;display:flex;align-items:center;color:#9fb2d6;text-decoration:none;font-weight:500;box-shadow:inset 0 -2px transparent}
header nav a:hover{color:#fff} header nav a.on{color:#fff;box-shadow:inset 0 -2px #7ff2d2}
header>a{display:flex;align-items:center;gap:12px;font:600 22px 'Sora',system-ui,sans-serif;letter-spacing:.02em;color:#e7f0ff;text-decoration:none}
main{padding:12px 32px 72px}
a{color:#7ff2d2} a:hover{color:#fff}
h1{font:300 44px/1.1 'Sora',system-ui,sans-serif;letter-spacing:-.02em;margin:8px 0 6px}
h2{font:600 22px 'Sora',system-ui,sans-serif;margin:40px 0 12px} h2 a{font:500 14px 'Hanken Grotesk',sans-serif;margin-left:12px}
.muted{color:#9fb2d6} .sub{color:#b7c6e4;max-width:680px;margin:6px 0 20px}
.crumb{color:#9fb2d6;font-size:15px;margin-top:8px}
table{border-collapse:separate;border-spacing:0;width:100%;margin:8px 0 28px;background:#111c36;border:1px solid #223357;border-radius:18px;overflow:hidden;font-size:15px}
th,td{padding:12px 16px;text-align:left;vertical-align:top;border-bottom:1px solid #1b2a4c}
th{font-weight:500;font-size:13px;color:#9fb2d6;border-bottom-color:#223357;white-space:nowrap}
tr:last-child td{border-bottom:0}
tr.inactive td{color:#d9c9ff} tr.inactive td:first-child{box-shadow:inset 3px 0 #8e7cff}
tr.missing td{color:#9fb2d6}
th[data-type]{cursor:pointer;user-select:none} th[data-type]:hover{color:#fff}
th[data-type]::after{content:" \\2195";color:#5f739b} th.asc::after{content:" \\25B2";color:#7ff2d2} th.desc::after{content:" \\25BC";color:#7ff2d2}
.box{background:#0f2a2c;border:1px solid #1f5a52;color:#bff6e8;border-radius:14px;padding:14px 18px;margin:14px 0}
pre{white-space:pre-wrap;background:#111c36;border:1px solid #223357;padding:16px;border-radius:14px}
button,a.btn{font:600 15px 'Hanken Grotesk',sans-serif;min-height:40px;padding:0 18px;border-radius:12px;border:1px solid transparent;background:#7ff2d2;color:#06231c;cursor:pointer;display:inline-flex;align-items:center;text-decoration:none}
button:hover,a.btn:hover{background:#a6f7e1;color:#06231c}
button.plain,a.btn.quiet{background:#1b2a4c;color:#d6e4ff;border-color:#2c4170} button.plain:hover,a.btn.quiet:hover{background:#243659;color:#fff}
button.warn{background:#3a1f2b;color:#ffb3c1;border-color:#6b3347} button.warn:hover{background:#4b2636;color:#fff}
form.inline{display:inline}
:focus-visible{outline:2px solid #fff;outline-offset:2px}
input.search{width:100%;max-width:320px;min-height:44px;padding:0 16px;margin:4px 0 8px;border-radius:12px;border:1px solid #2c4170;background:#0a1224;color:#e7f0ff;font:15px 'Hanken Grotesk',sans-serif}
select,input.text{min-height:44px;padding:0 14px;border-radius:10px;border:1px solid #2c4170;background:#0a1224;color:#e7f0ff;font:15px 'Hanken Grotesk',sans-serif;min-width:260px;max-width:100%}
details.kinds{position:relative;display:inline-block;min-width:260px;max-width:100%}
details.kinds summary{min-height:44px;padding:0 14px;display:flex;align-items:center;border-radius:10px;border:1px solid #2c4170;background:#0a1224;color:#e7f0ff;font:15px 'Hanken Grotesk',sans-serif;cursor:pointer;list-style:none}
details.kinds summary::-webkit-details-marker{display:none}
details.kinds summary::after{content:'▾';margin-left:auto;padding-left:12px}
details.kinds>div{position:fixed;z-index:50;box-sizing:border-box;padding:6px;border-radius:10px;border:1px solid #2c4170;background:#0a1224;box-shadow:0 8px 24px #0008}
details.kinds label{display:flex;align-items:center;gap:10px;min-height:40px;padding:0 10px;border-radius:8px;cursor:pointer}
details.kinds label:hover{background:#16274a}
details.kinds input{width:18px;height:18px;accent-color:#7fb4ff}
nav.tabs{display:flex;flex-wrap:wrap;gap:6px;margin:24px 0}
nav.tabs a{min-height:44px;padding:0 18px;display:flex;align-items:center;border-radius:12px;color:#9fb2d6;text-decoration:none;font-weight:500;border:1px solid transparent}
nav.tabs a:hover{color:#fff}
nav.tabs a.active{background:#111c36;border-color:#2c4170;color:#fff}
nav.tabs.sub{margin-top:0} nav.tabs.sub a{min-height:40px;border-radius:999px;border-color:#223357}
form.settings{background:#111c36;border:1px solid #223357;border-radius:18px;padding:8px 28px 24px}
form.settings h2{margin-top:28px}
.field{display:grid;grid-template-columns:minmax(180px,1fr) 2fr;gap:12px;align-items:center;padding:16px 0;border-top:1px solid #223357}
form.settings button{margin-top:18px} form.hidden-toggle{margin:4px 0 8px} form.hidden-toggle label{display:flex;gap:10px;align-items:center;min-height:44px}
input[type=checkbox]{width:18px;height:18px;accent-color:#7ff2d2}
code{background:#16224a;padding:1px 6px;border-radius:6px}
.tag{display:inline-block;padding:2px 10px;border-radius:8px;font-size:13px;font-weight:500;background:#16314a;color:#9ff5dd}
.tag.warn{background:#3a2a4f;color:#d9c9ff} .tag.off{background:#1b2a4c;color:#9fb2d6} .tag.down{background:#3a1f2b;color:#ffb3c1}
.srv{display:flex;flex-wrap:wrap;gap:12px;align-items:end;justify-content:space-between;margin:40px 0 16px} .srv h2{margin:0}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:16px}
a.card{display:block;background:#111c36;border:1px solid #223357;border-radius:18px;padding:22px;color:#e7f0ff;text-decoration:none}
a.card:hover{border-color:#7ff2d2;color:#e7f0ff} a.card strong{display:block;font:600 22px 'Sora',system-ui,sans-serif;margin:14px 0 4px}
.actions{display:flex;flex-wrap:wrap;gap:8px 12px;justify-content:flex-end;align-items:center}
.actions form{display:flex;gap:8px;align-items:center;margin:0} select.rank{min-width:0;min-height:40px;padding:0 10px}
.panel-rows{display:grid;gap:14px} .panel-row{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center}
.panel-row form{display:flex;gap:10px;align-items:center;margin:0} .panel-row p{margin:0}
.panel-row+.panel-row{border-top:1px solid #1f5a52;padding-top:14px}
.help{position:relative;display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:50%;border:1px solid #2c4170;background:#16233f;color:#9fb2d6;font:600 13px 'Hanken Grotesk',sans-serif;cursor:help;flex:none}
.help:hover,.help:focus{color:#fff;border-color:#7ff2d2;outline:none}
.help::after{content:attr(data-tip);position:absolute;left:50%;bottom:calc(100% + 10px);transform:translateX(-50%);width:max-content;max-width:280px;padding:10px 12px;border-radius:10px;background:#0a1224;border:1px solid #2c4170;color:#e7f0ff;font:400 13px/1.4 'Hanken Grotesk',sans-serif;text-align:left;box-shadow:0 8px 24px rgba(0,0,0,.45);opacity:0;visibility:hidden;transition:opacity .12s;z-index:20;pointer-events:none}
.help:hover::after,.help:focus::after{opacity:1;visibility:visible}
.pair{display:inline-flex;align-items:center;gap:8px}
.discord-preview{background:#313338;color:#dbdee1;border-radius:10px;padding:16px 18px;font:16px/1.4 'Hanken Grotesk',system-ui,sans-serif;white-space:normal;overflow-wrap:anywhere}
.discord-preview .mention{background:rgba(88,101,242,.3);color:#c9cdfb;border-radius:4px;padding:0 3px}
.discord-preview code{background:#1e1f22;color:#dbdee1;padding:1px 5px}
textarea.msg{width:100%;box-sizing:border-box;min-height:160px;padding:12px 14px;border-radius:10px;border:1px solid #2c4170;background:#0a1224;color:#e7f0ff;font:15px/1.5 'Hanken Grotesk',sans-serif;resize:vertical}
ul.placeholders{margin:8px 0;padding-left:20px}
.welcome-grid{display:grid;grid-template-columns:1fr 1fr;gap:20px;align-items:start} .welcome-grid>*{min-width:0}
.pcard{background:#111c36;border:1px solid #223357;border-radius:18px;padding:8px 28px 24px} .pcard h2{margin-top:28px}
.welcome-buttons{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;margin-top:18px} .welcome-buttons form{margin:0}
.welcome-buttons .reset-form{margin-left:auto;display:flex;align-items:center;gap:10px}
button.danger{background:#d92d3f;color:#fff;border-color:#ff6b7a} button.danger:hover{background:#f03e50;color:#fff}
.danger-note{color:#ff9aa6;font-size:13px}
@media(max-width:900px){.welcome-grid{grid-template-columns:1fr} .welcome-buttons .reset-form{margin-left:0}}
.pager{display:flex;gap:12px;align-items:center;margin:0 0 28px}
.filters{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:0 0 16px}
/* Wide screens (16:9 monitors): use the width instead of a 1120px column; smaller screens keep the narrower layout. */
@media (min-width:1280px){header,main{max-width:min(1840px,96vw)}}
@media (min-width:1280px){.welcome-grid{grid-template-columns:minmax(0,1fr) minmax(0,1fr)} textarea.msg{min-height:260px}}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
@media (max-width:640px){main,header{padding-left:16px;padding-right:16px} .field{grid-template-columns:1fr} h1{font-size:34px} th,td{padding:10px 12px}}
"""

FONTS = ('<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
         '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Hanken+Grotesk:wght@400;500;600&family=Sora:wght@300;600&display=swap">')

# Search box and click-to-sort for every table made by table() below. No libraries.
JS = """
document.querySelectorAll('details.kinds').forEach(function(box){
  var summary = box.querySelector('summary');
  // The list is positioned against the window (the tables clip anything that sticks out), under the box or above it when
  // there is no room below.
  box.addEventListener('toggle', function(){
    if (!box.open) return;
    var list = box.querySelector('div'), r = summary.getBoundingClientRect();
    list.style.width = r.width + 'px'; list.style.left = r.left + 'px';
    var below = window.innerHeight - r.bottom;
    if (below >= list.offsetHeight + 8 || r.top < list.offsetHeight + 8) { list.style.top = (r.bottom + 4) + 'px'; list.style.bottom = 'auto'; }
    else { list.style.bottom = (window.innerHeight - r.top + 4) + 'px'; list.style.top = 'auto'; }
  });
  box.addEventListener('change', function(){
    var names = Array.prototype.map.call(box.querySelectorAll('input:checked'), function(i){ return i.parentNode.textContent.trim().toLowerCase(); });
    var text = names.length === 4 ? 'all' : names.length > 1 ? names.slice(0, -1).join(', ') + ' and ' + names[names.length - 1] : names[0] || 'Pick what to count';
    summary.textContent = text.charAt(0).toUpperCase() + text.slice(1);
  });
});
window.addEventListener('scroll', function(){
  document.querySelectorAll('details.kinds[open]').forEach(function(box){ box.open = false; });
}, true);
document.addEventListener('click', function(ev){
  document.querySelectorAll('details.kinds[open]').forEach(function(box){ if (!box.contains(ev.target)) box.open = false; });
});
document.querySelectorAll('input.search').forEach(function(box){
  box.addEventListener('input', function(){
    var q = box.value.trim().toLowerCase();
    document.querySelectorAll('#' + box.dataset.table + ' tbody tr').forEach(function(tr){
      tr.style.display = !q || (tr.dataset.search || '').indexOf(q) !== -1 ? '' : 'none';
    });
  });
});
document.querySelectorAll('table.sortable th[data-type]').forEach(function(th){
  th.addEventListener('click', function(){
    var tbody = th.closest('table').querySelector('tbody'), i = th.cellIndex, num = th.dataset.type === 'num';
    var asc = !th.classList.contains('asc');
    th.parentNode.querySelectorAll('th').forEach(function(h){ h.classList.remove('asc', 'desc'); });
    th.classList.add(asc ? 'asc' : 'desc');
    var rows = Array.prototype.slice.call(tbody.rows);
    rows.sort(function(a, b){
      var x = a.cells[i].dataset.sort, y = b.cells[i].dataset.sort;
      var c = num ? (parseFloat(x) - parseFloat(y)) : x.localeCompare(y, undefined, {sensitivity: 'base'});
      return asc ? c : -c;
    });
    rows.forEach(function(r){ tbody.appendChild(r); });
  });
});
"""


def table(table_id: str, headers: list[tuple[str, Optional[str]]], rows: list[tuple[list[tuple[str, Any]], str]],
          empty: str) -> str:
    """A searchable table whose columns sort when their header is clicked. `headers` are (title, "text" | "num"
    | None for not sortable); each row is ([(cell html, sort value), ...], css class). Cell html must already be
    escaped; sort values are escaped here."""
    head = "".join(f'<th data-type="{kind}">{e(title)}</th>' if kind else f"<th>{e(title)}</th>" for title, kind in headers)
    body = []
    for cells, css in rows:
        search = " ".join(html.unescape(re.sub(r"<[^>]+>", "", h)) for (h, _), (_, kind) in zip(cells, headers) if kind).lower()
        tds = "".join(f'<td data-sort="{e(str(v))}">{h}</td>' for h, v in cells)
        body.append(f'<tr class="{css}" data-search="{e(search)}">{tds}</tr>')
    if not body:
        body.append(f'<tr><td colspan="{len(headers)}" class="muted">{e(empty)}</td></tr>')
    return (f'<input class="search" data-table="{table_id}" type="search" placeholder="Search…" aria-label="Search">'
            f'<table class="sortable" id="{table_id}"><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>')


def page(title: str, body: str, session: Optional[dict] = None, secret: str = "", active: str = "") -> web.Response:
    top = '<a href="/"><img class="logo" src="/logo.png" alt="" onerror="this.remove()">Frostgate</a>'
    if session:
        on = ' class="on" aria-current="page"'
        links = "".join(f'<a href="{href}"{on if key == active else ""}>{label}</a>'
                        for key, href, label in (("guilds", "/", "Guilds"), ("settings", "/settings", "Settings")))
        top += f"<nav>{links}</nav>"
        top += (f'<span>{e(session.get("name", ""))} <form class="inline" method="post" action="/logout">'
                f'<input type="hidden" name="csrf" value="{csrf_token(secret, session)}">'
                '<button class="plain">Log out</button></form></span>')
    text = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{e(title)}</title>'
            f'<link rel="icon" href="/logo.png">{FONTS}<style>{CSS}</style></head>'
            f'<body><header>{top}</header><main>{body}</main><script>{JS}</script></body></html>')
    return web.Response(text=text, content_type="text/html", headers={
        "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
    })


def md_to_text(text: str) -> str:
    return text.replace("**", "")


def member_sort(member) -> str:
    return "" if member is None else f"{member.display_name} {member}"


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
            web.get("/logo.png", self.logo),
            web.get("/login", self.login),
            web.get("/callback", self.callback),
            web.post("/logout", self.logout),
            web.get("/guild/{gid}", self.guild_page),
            web.post("/guild/{gid}/inactive", self.toggle_inactive),
            web.post("/guild/{gid}/rank", self.set_rank),
            web.post("/guild/{gid}/skip", self.skip_promotions),
            web.post("/guild/{gid}/run", self.run_promotions),
            web.post("/guild/{gid}/cancelrun", self.cancel_run),
            web.post("/guild/{gid}/void", self.void_run),
            web.post("/guild/{gid}/upload", self.upload),
            web.post("/guild/{gid}/apply", self.apply),
            web.get("/settings", self.settings_index),
            web.get("/settings/{sid}", self.settings_page),
            web.post("/settings/{sid}/server", self.save_server),
            web.post("/settings/{sid}/weather", self.save_weather),
            web.post("/settings/{sid}/weather/livestream", self.save_livestream),
            web.post("/settings/{sid}/weather/rankups", self.save_rankups),
            web.post("/settings/{sid}/weather/test", self.test_weather),
            web.post("/settings/{sid}/weather/watch", self.add_watch),
            web.post("/settings/{sid}/weather/watch/change", self.change_watch),
            web.post("/settings/{sid}/weather/watch/remove", self.remove_watch),
            web.post("/settings/{sid}/weather/exclude", self.add_exclude),
            web.post("/settings/{sid}/weather/exclude/remove", self.remove_exclude),
            web.post("/settings/{sid}/guild/{gid}", self.save_guild),
            web.post("/settings/{sid}/welcome/{gid}", self.save_welcome),
            web.post("/settings/{sid}/welcome/{gid}/reset", self.reset_welcome),
            web.post("/settings/{sid}/welcome/{gid}/test", self.test_welcome),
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

    def _page(self, title, body, session, active=""):
        return page(title, body, session, self.config.secret, active)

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
        return page("Log in", '<h1 style="font-size:56px;max-width:720px;margin-top:64px">The officer desk for the Arctic Academy</h1>'
                              '<p class="sub" style="font-size:18px">Check rosters, link players to their Discord accounts and run the '
                              'Saturday rank update. Log in with your Discord account to continue.</p>'
                              '<p><a class="btn" href="/login">Log in with Discord</a></p>')

    # ---- login ----
    async def logo(self, request: web.Request) -> web.StreamResponse:
        """The bot's own Discord avatar, for the browser tab and the page header. Fetched from Discord and kept in memory
        until the avatar changes; public, since the login page shows it too."""
        user = getattr(self.bot, "user", None)
        avatar = getattr(user, "display_avatar", None)
        if avatar is None:
            raise web.HTTPNotFound()
        key = getattr(avatar, "key", None) or str(getattr(avatar, "url", ""))
        if getattr(self, "_logo", (None, b""))[0] != key:
            try:
                self._logo = (key, await avatar.with_format("png").with_size(128).read())
            except (discord.HTTPException, ValueError, AttributeError) as exc:
                log.warning("Web page: couldn't fetch the bot's avatar: %s", exc)
                raise web.HTTPNotFound()
        return web.Response(body=self._logo[1], content_type="image/png", headers={"Cache-Control": "public, max-age=3600"})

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
        parts = ['<h1>Guilds</h1><p class="sub">Pick a guild to see its players. Rank updates for WoW guilds run from the guild page.</p>']
        for server, _ in servers:
            rows = await self.bot.db.list_guilds(server.id)
            parts.append(f'<div class="srv"><h2>{e(getattr(server, "name", str(server.id)))}</h2>'
                         f'<span><a class="btn quiet" href="/settings/{server.id}?tab=audit">Audit log</a> '
                         f'<a class="btn quiet" href="/settings/{server.id}">Server settings</a></span></div>')
            if not rows:
                parts.append('<p class="muted">No guilds set up.</p>')
                continue
            items = []
            for r in rows:
                count = await self.bot.db.count_members(r["id"])
                items.append(f'<a class="card" href="/guild/{r["id"]}"><span class="tag">'
                             f'{e(r["game_name"])}</span><strong>{e(r["name"])}</strong>'
                             f'<span class="muted">{count} registered players</span></a>')
            parts.append('<div class="cards">' + "".join(items) + "</div>")
        return self._page("Guilds", "".join(parts), session, "guilds")

    async def guild_page(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            return self._login_page()
        row, server, _ = await self.require_guild(request, session)
        members = await self.bot.db.list_members(row["id"])
        alts = await self.bot.db.list_alts(row["id"])
        parts = ['<div class="crumb"><a href="/">Guilds</a> / ' + e(row["name"]) + "</div>"
                 f'<h1>{e(guild_display(row))}</h1>']
        msg = request.query.get("msg", "")
        if msg:
            parts.append(f'<div class="box">{e(msg)}</div>')
        if row["checker"] == "wowforever":
            parts.append(await self.wow_section(row, server, session, members, alts))
        else:
            parts.append(self.players_table(server, members, alts))
        return self._page(row["name"], "".join(parts), session, "guilds")

    def players_table(self, server, members, alts) -> str:
        by_user: dict[int, list[str]] = {}
        for a in alts:
            by_user.setdefault(a["user_id"], []).append(a["ingame_name"])
        rows = []
        for m in members:
            member = server.get_member(m["user_id"])
            alt_list = sorted(by_user.get(m["user_id"], []), key=str.casefold)
            rows.append(([
                (member_label(member), member_sort(member)),
                (e(m["ingame_name"]), m["ingame_name"]),
                (", ".join(e(n) for n in alt_list) or '<span class="muted">none</span>', ", ".join(alt_list)),
                (e((m["added_at"] or "")[:10]), (m["added_at"] or "")[:10]),
            ], ""))
        return (f"<h2>Registered players ({len(members)})</h2>"
                + table("players", [("Discord", "text"), ("In-game name", "text"), ("Alts", "text"), ("Added", "text")],
                        rows, "Nobody registered yet."))

    async def wow_section(self, row, server, session, members, alts) -> str:
        csrf = csrf_token(self.config.secret, session)
        week = week_start(datetime.datetime.now(datetime.timezone.utc)).date().isoformat()
        parts = [
            '<h2>Saturday update</h2><div class="box panel-rows">'
            + await self._pending_box(row, csrf) +
            '<div class="panel-row">'
            f'<form method="post" enctype="multipart/form-data" action="/guild/{row["id"]}/upload">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            '<input type="file" name="roster" accept=".csv,text/csv" required> '
            "<button>Upload GuildOS Roster CSV</button></form>"
            + self._help("Before Saturday 12:00 PM Pacific the file is held and the update runs by itself at noon. "
                         "After noon it runs as soon as the file is read.") +
            f'<form method="post" action="/guild/{row["id"]}/upload">'
            f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="reuse" value="1">'
            '<button class="plain">Preview with the last import</button></form></div>'
            + self._skip_box(row, csrf) +
            f'<p class="muted" style="margin:0">Current promotion week started {e(week)}.</p></div>'
        ]
        parts.append(await self._runs_section(row, server, csrf))
        if not row["ingame_link"]:
            parts.append('<p class="muted">Not linked to the in-game guild yet (<code>/guild link</code>).</p>')
            parts.append(self.players_table(server, members, alts))
            return "".join(parts)
        try:
            data = await LadderData.load(self.bot, row)
        except BotError as exc:
            parts.append(f'<p class="muted">In-game roster unavailable: {e(str(exc))}</p>')
            parts.append(self.players_table(server, members, alts))
            return "".join(parts)

        main_of = {m["user_id"]: m["ingame_name"] for m in members}
        rows, seen = [], set()
        for entry in data.roster.entries:
            key = entry_key(entry)
            seen.add(normalize_name(entry.name))
            r = data.ladder.get(key)
            since = r["inactive_since"] if r is not None else None
            owner = owner_of(data.owners, entry)
            rank = data.rank_of(entry)
            label, cls = ("Mark active", "plain") if since else ("Mark inactive", "warn")
            options = "".join(f'<option value="{n}"{" selected" if n == rank else ""}>{e(name)}</option>'
                              for n, name in RANK_NAMES.items())
            button = (f'<div class="actions"><form class="inline" method="post" action="/guild/{row["id"]}/rank">'
                      f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="key" value="{e(key)}">'
                      f'<select name="rank" class="rank" aria-label="Rank for {e(entry.name)}">{options}</select> '
                      '<button class="plain">Set rank</button></form>'
                      f'<form class="inline" method="post" action="/guild/{row["id"]}/inactive">'
                      f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="key" value="{e(key)}">'
                      f'<button class="{cls}">{label}</button></form></div>')
            status = f"Inactive since {since[:10]}" if since else "Active"
            rows.append(self._character_row(server, entry.name, owner, main_of, entry.level, rank, status, button,
                                            "inactive" if since else ""))
        # Registered characters Battle.net doesn't list (under level 10, not logged out yet, or left in game).
        for registered, is_alt in [(m, False) for m in members] + [(a, True) for a in alts]:
            name = registered["ingame_name"]
            if normalize_name(name) in seen or "-".join(normalize_name(name).split()) in {entry_key(x) for x in data.roster.entries}:
                continue
            rows.append(self._character_row(server, name, (registered["user_id"], is_alt), main_of, None, None,
                                            "Not on the in-game roster", "", "missing"))
        parts.append(
            f"<h2>Roster ({len(rows)})</h2>"
            '<p class="muted">Every character on the Battle.net roster (level 10+, after logging out) and every '
            "character registered with the bot. A character marked inactive counts as last seen 7 days before the "
            "mark: it can't be promoted, and once that reaches 30+ days it drops one rank per Saturday update "
            "(never below what its level and time in the guild earn). It stays marked until you press Mark active.</p>"
            + table("roster", [("Character", "text"), ("Main / alt", "text"), ("Discord", "text"), ("Level", "num"),
                               ("Rank", "num"), ("Status", "text"), ("", None)], rows, "No characters.")
        )
        return "".join(parts)

    async def _runs_section(self, row, server, csrf: str) -> str:
        runs = await self.bot.db.list_ladder_runs(row["id"])
        if not runs:
            return ""
        latest_open = next((r["at"] for r in runs if not r["voided_at"]), None)
        zone, rows = event_zone(), []
        for r in runs:
            def when(text):
                try:
                    return datetime.datetime.fromisoformat(text).astimezone(zone).strftime("%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    return text or ""
            by = server.get_member(r["by_user"]) if r["by_user"] else None
            counts = ", ".join(x for x in (f'{r["promotions"]} promotion(s)' if r["promotions"] else "",
                                           f'{r["drops"]} drop(s)' if r["drops"] else "",
                                           f'{r["resets"]} reset(s)' if r["resets"] else "") if x) or "no changes"
            if r["voided_at"]:
                voider = server.get_member(r["voided_by"]) if r["voided_by"] else None
                status = f'<span class="tag off">Voided {e(when(r["voided_at"]))}{(" by " + e(voider.display_name)) if voider else ""}</span>'
            else:
                status = '<span class="tag">Applied</span>'
            button = ""
            if r["at"] == latest_open:
                button = (f'<form class="inline" method="post" action="/guild/{row["id"]}/void" '
                          'onsubmit="return confirm(\'Void this Saturday update? Every rank it changed goes back and the '
                          'promotion post is deleted.\')">'
                          f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="at" value="{e(r["at"])}">'
                          '<button class="warn">Void this update</button></form>')
            rows.append(f'<tr><td>{e(when(r["at"]))}</td><td>{member_label(by) if by else "<span class=muted>unknown</span>"}</td>'
                        f'<td>{e(counts)}</td><td>{status}</td><td style="text-align:right">{button}</td></tr>')
        return ('<h2>Applied Saturday updates</h2><p class="sub">Voiding the latest one puts every character it changed back on '
                "their old rank (their Discord roles follow), deletes its promotion post and lets the update be run again. "
                "A character whose rank changed since is left alone. Times are Pacific.</p>"
                '<table><thead><tr><th>When</th><th>Applied by</th><th>Changes</th><th>Status</th><th></th></tr></thead><tbody>'
                + "".join(rows) + "</tbody></table>")

    def _character_row(self, server, name, owner, main_of, level, rank, status, button, css):
        if owner is None:
            kind, kind_sort = '<span class="muted">unlinked</span>', "unlinked"
            who, who_sort = '<span class="muted">unlinked</span>', ""
        else:
            member = server.get_member(owner[0])
            who, who_sort = member_label(member), member_sort(member)
            if owner[1]:
                main = main_of.get(owner[0], "?")
                kind, kind_sort = f"Alt of {e(main)}", f"alt {main}"
            else:
                kind, kind_sort = "Main", "main"
        return ([
            (e(name), name),
            (kind, kind_sort),
            (who, who_sort),
            ("?" if level is None else str(level), -1 if level is None else level),
            ("—" if rank is None else e(rank_name(rank)), 0 if rank is None else rank),
            (f'<span class="tag{" warn" if status.startswith("Inactive") else " off" if css == "missing" else ""}">{e(status)}</span>', status),
            (button, ""),
        ], css)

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

    @staticmethod
    def _help(tip: str) -> str:
        return f'<span class="help" tabindex="0" role="note" aria-label="{e(tip)}" data-tip="{e(tip)}">?</span>'

    async def _pending_box(self, row, csrf: str) -> str:
        pending = await self.bot.db.get_pending(row["id"])
        status = cancel = ""
        if pending is not None:
            when = datetime.datetime.fromisoformat(pending["run_at"]).astimezone(event_zone()).strftime("%a %b %d, %I:%M %p")
            if pending["attempts"] >= 2:
                status = '<span class="tag warn">Failed twice</span><span class="muted">Check the officer channel, then run it by hand.</span>'
            elif pending["attempts"] == 1:
                status = '<span class="tag warn">Retrying</span><span class="muted">The first automatic run failed.</span>'
            else:
                status = f'<span class="tag">Scheduled</span><span class="muted">CSV held, runs {e(when)} Pacific.</span>'
            up = datetime.datetime.fromisoformat(pending["uploaded_at"]).astimezone(event_zone()).strftime("%a %b %d, %I:%M %p")
            status += f'<span class="muted">Uploaded {e(up)} Pacific.</span>'
            cancel = (f'<form method="post" action="/guild/{row["id"]}/cancelrun">'
                      f'<input type="hidden" name="csrf" value="{csrf}"><button class="plain">Cancel held CSV</button></form>')
        run = (f'<form method="post" action="/guild/{row["id"]}/run" onsubmit="return confirm(\'Run promotions now?\')">'
               f'<input type="hidden" name="csrf" value="{csrf}"><button>Run promotions now</button></form>'
               + self._help("Starts this week's promotions immediately, using the held CSV if there is one, "
                            "otherwise the last import."))
        status_html = f'<div class="panel-row">{status}{cancel}</div>' if status else ""
        return f'{status_html}<div class="panel-row">{run}</div>'

    async def run_promotions(self, request: web.Request) -> web.StreamResponse:
        """Start this week's promotions by hand (the held CSV, else the last import). Same as /ladder run."""
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        await self._form(request, session)
        back = f'<p><a href="/guild/{row["id"]}">Back to {e(row["name"])}</a></p>'
        if row["checker"] != "wowforever" or not row["ingame_link"] or row["welcome_channel_id"] is None \
                or row["officer_channel_id"] is None:
            return self._page("Run", "<h1>Run promotions</h1><p>The guild needs a link to its in-game guild, a welcome channel "
                                     "and an officer channel.</p>" + back, session)
        try:
            text = await self.ladder.run_now(server, row, member)
        except (BotError, ImportError_) as exc:
            text = str(exc)
        return self._page("Applied", f"<h1>Saturday update</h1><pre>{e(md_to_text(text))}</pre>" + back, session)

    async def cancel_run(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        await self._form(request, session)
        await self.bot.db.clear_pending(row["id"])
        await audit(self.bot, server, member, "Scheduled Saturday update cancelled", guild_display(row), "from the web page")
        raise web.HTTPFound(f"/guild/{row['id']}?" + urlencode({"msg": "The held CSV was cancelled. Nothing will run automatically."}))

    def _skip_box(self, row, csrf: str) -> str:
        now = datetime.datetime.now(datetime.timezone.utc)
        skipped = in_week(row["promotions_skipped_at"], now)
        ends = (week_start(now) + datetime.timedelta(days=7)).astimezone(event_zone()).strftime("%a %b %d, %I:%M %p")
        status = (f'<span class="tag warn">Promotions skipped</span><span class="muted">until {e(ends)} Pacific</span>'
                  if skipped else "")
        label = "Allow promotions again" if skipped else "Skip all promotions this week"
        tip = ("No one is promoted or dropped for inactivity until the promotion week ends. A preview already made "
               "applies without its promotions and drops." if not skipped else
               "Lifts the skip, so promotions and inactivity drops run normally again this week.")
        return (f'<div class="panel-row">{status}<form method="post" action="/guild/{row["id"]}/skip">'
                f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="skip" value="{0 if skipped else 1}">'
                f'<button class="{"plain" if skipped else "warn"}">{label}</button></form>{self._help(tip)}</div>')

    async def skip_promotions(self, request: web.Request) -> web.StreamResponse:
        """Skip every promotion in the guild for the current promotion week, or lift that. Website only."""
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        form = await self._form(request, session)
        if row["checker"] != "wowforever":
            raise web.HTTPBadRequest(text="Only WoW: Forever guilds have the rank ladder.")
        skip = str(form.get("skip", "")) == "1"
        when = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds") if skip else None
        await self.bot.db.update_guild(row["id"], promotions_skipped_at=when)
        await audit(self.bot, server, member, "Promotions skipped for the week" if skip else "Promotions allowed again",
                    guild_display(row), "from the web page" if skip else "skip lifted, from the web page")
        msg = ("All promotions are skipped for this promotion week." if skip else "Promotions are allowed again this week.")
        raise web.HTTPFound(f"/guild/{row['id']}?" + urlencode({"msg": msg}))

    async def set_rank(self, request: web.Request) -> web.StreamResponse:
        """Set a character's rank by hand: the website's `/ladder set rank`. Not counted as that week's promotion."""
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        form = await self._form(request, session)
        if row["checker"] != "wowforever":
            raise web.HTTPBadRequest(text="Only WoW: Forever guilds have the rank ladder.")
        back = f"/guild/{row['id']}?"
        try:
            rank = int(form.get("rank", ""))
        except ValueError:
            rank = 0
        if rank not in RANK_NAMES:
            raise web.HTTPBadRequest(text="Unknown rank.")
        try:
            data = await LadderData.load(self.bot, row)
        except BotError as exc:
            raise web.HTTPFound(back + urlencode({"msg": str(exc)}))
        key = str(form.get("key", ""))
        entry = next((x for x in data.roster.entries if entry_key(x) == key), None)
        if entry is None:
            raise web.HTTPFound(back + urlencode({"msg": "That character isn't on the in-game roster any more."}))
        old = data.rank_of(entry)
        if rank == old:
            raise web.HTTPFound(back + urlencode({"msg": f"{entry.name} is already {rank_name(rank)}."}))
        async with self.ladder.lock:
            await self.bot.db.set_ladder_rank(row["id"], key, entry.name, rank, "set", member.id)
            data.ladder = await self.bot.db.ladder_rows(row["id"])
            warnings = await sync_ladder_roles(self.bot, server, row, data)
        await audit(self.bot, server, member, "Ladder rank set", entry.name,
                    f"rank {rank_name(old)} → {rank_name(rank)}{VIA}")
        msg = f"{entry.name}: {rank_name(old)} → {rank_name(rank)}."
        if warnings:
            msg += "\n" + "\n".join(plain(w, server) for w in warnings[:5])
        raise web.HTTPFound(back + urlencode({"msg": msg}))

    async def void_run(self, request: web.Request) -> web.StreamResponse:
        """Void the latest applied Saturday update so it can be run again. Website only: there is no command for it."""
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        row, server, member = await self.require_guild(request, session)
        form = await self._form(request, session)
        if row["checker"] != "wowforever":
            raise web.HTTPBadRequest(text="Only WoW: Forever guilds have the rank ladder.")
        back = f"/guild/{row['id']}?"
        async with self.ladder.lock:      # not while an update is being applied
            try:
                result = await self.bot.db.void_ladder_run(row["id"], str(form.get("at", "")), member.id)
            except ValueError as exc:
                raise web.HTTPFound(back + urlencode({"msg": str(exc)}))
            notes = []
            try:
                data = await LadderData.load(self.bot, row)
                notes += [plain(w, server) for w in (await sync_ladder_roles(self.bot, server, row, data))[:5]]
            except BotError as exc:
                notes.append(f"Discord roles weren't updated: {exc}")
        channel = server.get_channel(result["channel_id"]) if result["channel_id"] else None
        deleted = 0
        for message_id in result["message_ids"]:
            try:
                await channel.get_partial_message(message_id).delete()
                deleted += 1
            except (AttributeError, discord.HTTPException):
                pass
        if result["message_ids"] and deleted < len(result["message_ids"]):
            notes.append("The promotion post couldn't be deleted; delete it in Discord by hand.")
        details = f"{len(result['reverted'])} rank(s) put back" + (
            f", {len(result['skipped'])} left alone" if result["skipped"] else "") + (
            f", promotion post deleted" if deleted else "") + VIA
        await audit(self.bot, server, member, "Ladder update voided", guild_display(row), details)
        msg = f"Voided: {len(result['reverted'])} rank(s) put back"
        if result["skipped"]:
            msg += f"; left alone because their rank changed since: {', '.join(result['skipped'][:10])}"
        msg += ". Run the Saturday update again to redo it." + ("".join("\n" + n for n in notes))
        raise web.HTTPFound(back + urlencode({"msg": msg}))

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
        reuse = form.get("reuse") == "1"
        if not reuse and not isinstance(upload, web.FileField):
            return self._page("Upload", "<h1>Upload</h1><p>Choose the Roster CSV first.</p>" + back, session)
        try:
            data = None if reuse else upload.file.read(MAX_BYTES + 1)
            mode, plan = await self.ladder.submit_roster(
                row, data, None if reuse else upload.filename, session["uid"], datetime.datetime.now(datetime.timezone.utc))
        except ImportError_ as exc:
            return self._page("Upload", f"<h1>Upload</h1><p>{e(md_to_text(str(exc)))}</p>" + back, session)
        except BotError as exc:
            return self._page("Upload", f"<h1>Upload</h1><p>{e(md_to_text(str(exc)))}</p>" + back, session)
        if mode == "apply":
            try:
                text = await self.ladder.apply_plan(server, row, plan, member)
            except BotError as exc:
                text = str(exc)
            return self._page("Applied", f"<h1>Saturday update</h1><pre>{e(md_to_text(text))}</pre>" + back, session)
        now = time.time()
        self.plans = {t: p for t, p in self.plans.items() if p[3] > now}
        token = secrets.token_urlsafe(24)
        self.plans[token] = (session["uid"], row["id"], plan, now + PLAN_SECONDS)
        embed, text = preview(row, plan, scheduled=(mode == "scheduled"))
        fields = "".join(f"<h3>{e(f.name)}</h3><p>{e(md_to_text(f.value)).replace(chr(10), '<br>')}</p>" for f in embed.fields)
        csrf = csrf_token(self.config.secret, session)
        body = (f"<h1>{e(embed.title)}</h1><p>{e(md_to_text(embed.description or ''))}</p><div class=\"box\">{fields}</div>"
                + (f'<form method="post" action="/guild/{row["id"]}/cancelrun"><input type="hidden" name="csrf" value="{csrf}">'
                   '<button class="plain">Cancel held CSV</button></form>' if mode == "scheduled" else
                   f'<form method="post" action="/guild/{row["id"]}/apply"><input type="hidden" name="csrf" value="{csrf}">'
                   f'<input type="hidden" name="token" value="{token}"><button>Apply</button> '
                   f'<a href="/guild/{row["id"]}">Cancel</a></form>') +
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

    # ---- settings (bot admins: server settings, Weather Report, guild channels and roles) ----
    async def require_server(self, request: web.Request, session: dict):
        """(Discord server, the user's member object) for /settings/{sid}, if they may use it."""
        try:
            sid = int(request.match_info["sid"])
        except ValueError:
            raise web.HTTPNotFound()
        for server, member in await allowed_servers(self.bot, session["uid"]):
            if server.id == sid:
                return server, member
        raise web.HTTPForbidden(text="You don't have access to this server.")

    def _back(self, server, tab: str, msg: str, **extra) -> web.HTTPFound:
        query = {"tab": tab, **{k: str(v) for k, v in extra.items()}, "msg": msg[:1500]}
        return web.HTTPFound(f"/settings/{server.id}?" + urlencode(query))

    async def settings_index(self, request: web.Request) -> web.StreamResponse:
        """The header's Settings link: straight to the server's settings, or a list when the person manages several."""
        session = self.session(request)
        if session is None:
            return self._login_page()
        servers = await allowed_servers(self.bot, session["uid"])
        if not servers:
            return self._page("No access", "<h1>No access</h1><p>This page is for bot admins and server "
                                           "administrators.</p>", session)
        if len(servers) == 1:
            raise web.HTTPFound(f"/settings/{servers[0][0].id}")
        items = "".join(f'<a class="card" href="/settings/{server.id}"><strong>{e(getattr(server, "name", str(server.id)))}</strong>'
                        '<span class="muted">Settings and audit log</span></a>' for server, _ in servers)
        return self._page("Settings", f'<h1>Settings</h1><p class="sub">Pick a server.</p><div class="cards">{items}</div>',
                          session, "settings")

    async def settings_page(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            return self._login_page()
        server, member = await self.require_server(request, session)
        tab = request.query.get("tab", "server")
        if tab not in SETTINGS_TABS:
            tab = "server"
        csrf = csrf_token(self.config.secret, session)
        # "Show channels the bot can't see": remembered in a cookie so it survives saves and redirects.
        if "hidden" in request.query:
            show_hidden = "1" in request.query.getall("hidden")   # the box sends 0 (always) and 1 (when ticked)
        else:
            show_hidden = request.cookies.get(HIDDEN_COOKIE) == "1"
        hidden_count = sum(1 for c in getattr(server, "text_channels", []) if is_hidden(c))
        keep = {"tab": tab, **({"guild": request.query["guild"]} if "guild" in request.query else {})}
        toggle = (
            f'<form method="get" action="/settings/{server.id}" class="hidden-toggle">'
            + "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in keep.items())
            + '<input type="hidden" name="hidden" value="0">'
            f'<label><input type="checkbox" name="hidden" value="1"{" checked" if show_hidden else ""} '
            'onchange="this.form.submit()"> Show channels the bot can\'t see'
            f' <span class="muted">({hidden_count})</span></label> <noscript><button class="plain">Apply</button></noscript></form>'
        )
        parts = ['<div class="crumb"><a href="/">Guilds</a> / Settings</div>',
                 f"<h1>Settings: {e(getattr(server, 'name', str(server.id)))}</h1>", "" if tab in ("audit", "welcome") else toggle,
                 '<nav class="tabs">']
        for key, label in SETTINGS_TABS.items():
            parts.append(f'<a href="/settings/{server.id}?tab={key}" class="{"active" if key == tab else ""}">{e(label)}</a>')
        parts.append("</nav>")
        msg = request.query.get("msg", "")
        if msg:
            parts.append(f'<div class="box">{e(msg).replace(chr(10), "<br>")}</div>')
        if tab == "server":
            parts.append(await self._server_tab(server, member, csrf, show_hidden))
        elif tab == "weather":
            parts.append(await self._weather_tab(server, csrf, show_hidden))
        elif tab == "audit":
            parts.append(await self._audit_tab(server, request))
        elif tab == "welcome":
            parts.append(await self._welcome_tab(server, member, csrf, request.query.get("guild", "")))
        else:
            parts.append(await self._guilds_tab(server, csrf, request.query.get("guild", ""), show_hidden))
        response = self._page("Settings", "".join(parts), session, "settings")
        if "hidden" in request.query:
            self._cookie(response, HIDDEN_COOKIE, "1" if show_hidden else "0", SESSION_SECONDS)
        return response

    async def _audit_tab(self, server, request: web.Request) -> str:
        """The bot's audit log, newest first: what the audit channel in Discord shows (when, action, who, target,
        details), kept in the database whether or not a channel is set."""
        action = request.query.get("action", "")
        try:
            page_no = max(1, int(request.query.get("page", "1")))
        except ValueError:
            page_no = 1
        actions = await self.bot.db.audit_actions(server.id)
        if action not in actions:
            action = ""
        total = await self.bot.db.audit_count(server.id, action or None)
        pages = max(1, -(-total // AUDIT_PAGE_SIZE))
        page_no = min(page_no, pages)
        entries = await self.bot.db.audit_page(server.id, AUDIT_PAGE_SIZE, (page_no - 1) * AUDIT_PAGE_SIZE, action or None)
        zone = event_zone()
        rows = []
        for r in entries:
            try:
                when = datetime.datetime.fromisoformat(r["created_at"]).astimezone(zone).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                when = r["created_at"] or ""
            member = server.get_member(r["actor_id"]) if r["actor_id"] else None
            who = member_label(member) if r["actor_id"] else '<span class="muted">the bot</span>'
            if r["actor_id"] and member is None:
                who = f'<span class="muted">user {r["actor_id"]} (not in the server)</span>'
            rows.append(([
                (e(when), r["id"]),
                (e(r["action"]), r["action"]),
                (who, member_sort(member) if member else ""),
                (e(plain(r["target"] or "", server)), plain(r["target"] or "", server)),
                (f'<span style="white-space:pre-line">{e(plain(r["details"] or "", server))}</span>', plain(r["details"] or "", server)),
            ], ""))
        options = "".join(f'<option value="{e(a)}"{" selected" if a == action else ""}>{e(a)}</option>' for a in actions)
        base = {"tab": "audit", **({"action": action} if action else {})}

        def link(label, target):
            return f'<a class="btn quiet" href="/settings/{server.id}?{urlencode({**base, "page": target})}">{label}</a>'
        pager = (f'<div class="pager">{link("Newer", page_no - 1) if page_no > 1 else ""}'
                 f'<span class="muted">Page {page_no} of {pages} ({total} entries)</span>'
                 f'{link("Older", page_no + 1) if page_no < pages else ""}</div>')
        return (
            '<p class="sub">Every action the bot records, newest first: the same entries it posts to the audit channel '
            "in Discord. Times are Pacific. Search and sorting apply to this page only.</p>"
            f'<form method="get" action="/settings/{server.id}" class="filters"><input type="hidden" name="tab" value="audit">'
            f'<select name="action" aria-label="Filter by action"><option value="">All actions</option>{options}</select> '
            '<button class="plain">Filter</button></form>'
            + table("audit", [("When", "num"), ("Action", "text"), ("By", "text"), ("Target", "text"), ("Details", "text")],
                    rows, "Nothing recorded yet.")
            + pager
        )

    async def _server_tab(self, server, member, csrf: str, show_hidden: bool = False) -> str:
        s = await self.bot.db.get_settings(server.id)
        channels = channel_options(server, show_hidden)
        admin_role = select("admin_role", role_options(server), s["admin_role_id"], blank="none")
        if not member.guild_permissions.manage_guild:
            admin_role += '<p class="muted">Only members with Manage Server can change this.</p>'
        return (
            f'<form method="post" action="/settings/{server.id}/server" class="settings">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            + field("Audit log channel", "Where every bot action is logged.",
                    select("audit_channel", channels, s["audit_channel_id"], blank=None if s["audit_channel_id"] else "not set"))
            + field("Stats channel", "Limits <code>/player stats</code> to one channel.",
                    select("stats_channel", channels, s["stats_channel_id"], blank="any channel"))
            + field("Admin role", "An extra role that counts as bot admin. Manage Server always does.", admin_role)
            + "<button>Save</button></form>"
        )

    async def _weather_tab(self, server, csrf: str, show_hidden: bool = False) -> str:
        w = await self.bot.db.get_weather(server.id)
        channels = channel_options(server, show_hidden)
        thresholds = ", ".join(str(t) for t in thresholds_of(w))
        has_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())
        intents = getattr(self.bot, "intents", None)
        notes = []
        if not has_key:
            notes.append("No <code>GEMINI_API_KEY</code> is set, so the built-in quips are used.")
        if intents is not None and not intents.message_content:
            notes.append("The Message Content intent is off, so images and links can't be counted.")
        hidden = sum(1 for c in getattr(server, "text_channels", []) if is_hidden(c))
        if hidden:
            notes.append(
                f"<strong>The bot can't see {hidden} text channel{'s' if hidden != 1 else ''}</strong>, so "
                f"{'they aren' if hidden != 1 else 'it isn'}'t counted or listed here (Discord shows them to the bot as "
                "<code>___hidden___</code>). To count them, give the bot's role <em>View Channel</em> and "
                "<em>Read Message History</em> on those channels or their categories. Being able to see them through "
                "another role, such as a guild's member role, doesn't count: the bot needs it for its own role.")
        bands = " · ".join(e(c) for c in CONDITIONS)
        return (
            '<p class="muted">Posts yesterday\'s activity every morning at 8:30 Pacific, as a snowy weather report. '
            "Lines with nothing to report are left out, and nothing is posted on a day with nothing at all.</p>"
            + "".join(f'<p class="muted">{n}</p>' for n in notes)
            + f'<form method="post" action="/settings/{server.id}/weather" class="settings">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            + field("Post the report", "", checkbox("enabled", w["enabled"], "On"))
            + field("Report channel", "Usually #general-chat.",
                    select("channel", channels, w["channel_id"], blank="not set"))
            + field("AI quips", "Gemini writes fresh quips each day (it only sees counts and channel names).",
                    checkbox("ai_quips", w["ai_quips"], "On"))
            + field("Activity thresholds", f"Messages yesterday where the reading turns warmer: {bands}.",
                    f'<input name="thresholds" value="{e(thresholds)}" class="text">')
            + "<button>Save</button></form>"
            + f'<form method="post" action="/settings/{server.id}/weather/test" style="margin-top:12px">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            '<button class="plain">Send a test report now</button> '
            '<span class="muted">Posts yesterday\'s report in the audit log channel.</span></form>'
            + "<h2>Live streams</h2>"
            + f'<form method="post" action="/settings/{server.id}/weather/livestream" class="settings">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            + field("Live stream channel", "Where live streams are posted. Each new message there yesterday counts as one "
                    "live stream. The report only has a live stream line when a channel is set.",
                    select("channel", channels, w["livestream_channel_id"], blank="not set"))
            + "<button>Save</button></form>"
            + "<h2>Promotions</h2>"
            + f'<form method="post" action="/settings/{server.id}/weather/rankups" class="settings">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            + field("Rank-up channel", "Where the rank-up bot announces promotions. Yesterday's announcements there "
                    "become a Promotions line (member → new rank title).",
                    select("channel", channels, w["rankup_channel_id"], blank="not set"))
            + field("Rank-up bot user ID", "The bot's Discord user ID or application ID (right-click it, Copy User ID). Only its "
                    "messages count. The line needs both this and the channel.",
                    f'<input name="bot_id" value="{e(str(w["rankup_bot_id"] or ""))}" class="text" inputmode="numeric">')
            + "<button>Save</button></form>"
            + await self._watch_section(server, csrf, show_hidden)
            + await self._exclude_section(server, csrf, w, show_hidden)
        )

    async def _welcome_tab(self, server, member, csrf: str, wanted: str) -> str:
        """One subtab per guild: a preview of the saved welcome message and an editor for it."""
        rows = await self.bot.db.list_guilds(server.id)
        if not rows:
            return '<p class="muted">No guilds set up yet (<code>/guild add</code>).</p>'
        row = next((r for r in rows if str(r["id"]) == wanted), rows[0])
        row = await self.bot.db.get_guild_by_id(row["id"])
        picker = "".join(
            f'<a href="/settings/{server.id}?tab=welcome&guild={r["id"]}" class="{"active" if r["id"] == row["id"] else ""}">'
            f'{e(guild_display(r))}</a>' for r in rows
        )
        saved = row["welcome_message"]
        channel = server.get_channel(row["welcome_channel_id"]) if row["welcome_channel_id"] else None
        if channel is not None:
            where = f"Posted in <strong>#{e(channel.name)}</strong> when a player is approved."
        else:
            where = ('<span class="tag warn">No welcome channel</span> Nothing is posted when a player is approved. '
                     "Set one on the Guilds tab.")
        placeholders = "".join(f"<li><code>{e(name)}</code> {e(meaning)}</li>" for name, meaning in WELCOME_PLACEHOLDERS)
        base = f"/settings/{server.id}/welcome/{row['id']}"
        hidden = f'<input type="hidden" name="csrf" value="{csrf}">'
        reset = (
            f'<form method="post" action="{base}/reset" class="reset-form" onsubmit="return confirm('
            "'Reset to the standard wording?\\n\\nThis permanently deletes this guild\\'s custom welcome message "
            "and cannot be undone from here. Anyone approved from now on gets the standard wording instead.')\">"
            f'{hidden}<button class="danger">Reset to standard wording</button>'
            '<span class="danger-note">Deletes this guild\'s custom message.</span></form>'
        ) if saved else ""
        return (
            f'<nav class="tabs sub">{picker}</nav>'
            '<div class="welcome-grid">'
            f'<form method="post" action="{base}" class="settings" id="welcome-form">{hidden}<h2>Edit message</h2>'
            f'<ul class="placeholders">{placeholders}</ul>'
            f'<p class="muted">{e(UNKNOWN_LEVEL)} is shown for <code>{{level}}</code> when the roster check can\'t find the player. '
            "Discord formatting works: <code>**bold**</code>, <code>*italic*</code>, <code>__underline__</code>.</p>"
            f'<textarea name="message" class="msg" rows="9" maxlength="{WELCOME_MAX_LENGTH}" '
            f'oninput="document.getElementById(\'wcount\').textContent=this.value.length">'
            f"{e(saved or DEFAULT_WELCOME)}</textarea>"
            f'<p class="muted"><span id="wcount">{len(saved or DEFAULT_WELCOME)}</span> / {WELCOME_MAX_LENGTH} characters. '
            "Saving an empty box, or the standard wording, resets it.</p></form>"
            '<div class="pcard"><h2>Preview</h2>'
            f'<p class="muted">{where} '
            + ("This guild uses its own message." if saved else "This guild uses the standard wording.") + "</p>"
            f'<div class="discord-preview">{welcome_preview(server, row, saved, member)}</div>'
            f'<p class="muted">Sample values: you for <code>{{member}}</code>, "ExamplePlayer", level 42. '
            "Mentions of @everyone and roles don't ping anyone. Shows the saved message; save to refresh it.</p></div>"
            "</div>"
            '<div class="welcome-buttons">'
            '<button form="welcome-form">Save</button>'
            f'<form method="post" action="{base}/test" style="display:inline">{hidden}'
            '<button class="plain">Send a test welcome</button></form>'
            '<span class="muted">Test posts the saved message in the audit log channel, not the welcome channel.</span>'
            f"{reset}</div>"
        )

    async def _welcome_row(self, request: web.Request, server):
        try:
            gid = int(request.match_info["gid"])
        except ValueError:
            raise web.HTTPNotFound()
        row = await self.bot.db.get_guild_by_id(gid)
        if row is None or row["server_id"] != server.id:
            raise web.HTTPNotFound()
        return row

    async def save_welcome(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        row = await self._welcome_row(request, server)
        back = {"guild": row["id"]}
        text = str(form.get("message", "")).replace("\r\n", "\n").replace("\r", "\n").strip()   # browsers send CRLF
        if len(text) > WELCOME_MAX_LENGTH:
            raise self._back(server, "welcome", f"That message is {len(text)} characters; the limit is "
                             f"{WELCOME_MAX_LENGTH}. Nothing was saved.", **back)
        new = None if not text or text == DEFAULT_WELCOME else text
        if new == row["welcome_message"]:
            raise self._back(server, "welcome", "Nothing changed.", **back)
        await self.bot.db.update_guild(row["id"], welcome_message=new)
        await audit(self.bot, server, member, "Welcome message changed" if new else "Welcome message reset",
                    guild_display(row), (new or "") + VIA)
        raise self._back(server, "welcome", f"Welcome message saved for {guild_display(row)}." if new
                         else f"Welcome message reset to the standard wording for {guild_display(row)}.", **back)

    async def reset_welcome(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        await self._form(request, session)
        row = await self._welcome_row(request, server)
        back = {"guild": row["id"]}
        if row["welcome_message"] is None:
            raise self._back(server, "welcome", "Already using the standard wording.", **back)
        await self.bot.db.update_guild(row["id"], welcome_message=None)
        await audit(self.bot, server, member, "Welcome message reset", guild_display(row), VIA.strip())
        raise self._back(server, "welcome", f"Welcome message reset to the standard wording for {guild_display(row)}.", **back)

    async def test_welcome(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        await self._form(request, session)
        row = await self._welcome_row(request, server)
        back = {"guild": row["id"]}
        channel_id = (await self.bot.db.get_settings(server.id))["audit_channel_id"]
        channel = server.get_channel(channel_id) if channel_id else None
        if channel is None:
            raise self._back(server, "welcome", "Set an audit log channel on the Server tab first; the test is posted there.", **back)
        problem = post_problem(channel, server.me)
        if problem:
            raise self._back(server, "welcome", plain(problem, server), **back)
        text = render_welcome(row["welcome_message"], member=member.mention, ingame_name="ExamplePlayer",
                              guild=row["name"], game=row["game_name"], level=42)
        try:
            await channel.send(f"**Test welcome for {guild_display(row)}** (requested on the web page by {member.mention}; "
                               f"nothing was sent to the welcome channel)\n\n{text}",
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            raise self._back(server, "welcome", f"Discord refused the test post: {exc}", **back)
        raise self._back(server, "welcome", f"Test welcome posted in #{channel.name}.", **back)

    async def _guilds_tab(self, server, csrf: str, wanted: str, show_hidden: bool = False) -> str:
        rows = await self.bot.db.list_guilds(server.id)
        if not rows:
            return '<p class="muted">No guilds set up yet (<code>/guild add</code>).</p>'
        row = next((r for r in rows if str(r["id"]) == wanted), rows[0])
        row = await self.bot.db.get_guild_by_id(row["id"])
        picker = "".join(
            f'<a href="/settings/{server.id}?tab=guilds&guild={r["id"]}" class="{"active" if r["id"] == row["id"] else ""}">'
            f'{e(guild_display(r))}</a>' for r in rows
        )
        roles, channels = role_options(server), channel_options(server, show_hidden)

        def channel_field(label, help_text, name, column, blank):
            current = row[column]
            return field(label, help_text, select(name, channels, current, blank=None if current else blank))

        return (
            f'<nav class="tabs sub">{picker}</nav>'
            f'<form method="post" action="/settings/{server.id}/guild/{row["id"]}" class="settings">'
            f'<input type="hidden" name="csrf" value="{csrf}"><h2>Roles</h2>'
            '<p class="muted">Changing a role moves everyone who holds the old one to the new one, as '
            "<code>/guild roles</code> does.</p>"
            + field("Member role", "Given to approved players.", select("member_role", roles, row["member_role_id"]))
            + field("Officer role", "", select("officer_role", roles, row["officer_role_id"]))
            + field("Officer+ role", "", select("officer_plus_role", roles, row["officer_plus_role_id"], blank="none"))
            + field("Initiate role", "Removed when a player is approved.",
                    select("initiate_role", roles, row["initiate_role_id"], blank="none"))
            + "<h2>Channels</h2>"
            + channel_field("Applications", "Where applications are posted for officers.", "applications_channel",
                            "applications_channel_id", "not set")
            + channel_field("Welcome", "Where approved players are welcomed.", "welcome_channel", "welcome_channel_id",
                            "not set")
            + channel_field("Officer", "Where the daily roster check reports.", "officer_channel", "officer_channel_id",
                            "not set")
            + channel_field("Join/Leave panel", "Picking another channel deletes the old panel and posts a new one.",
                            "panel_channel", "panel_channel_id", "no panel")
            + "<button>Save</button></form>"
        )

    def _channel_or_none(self, server, form, name: str):
        value = str(form.get(name, "")).strip()
        if not value:
            return None
        channel = server.get_channel(int(value)) if value.isdigit() else None
        if channel is None or channel not in getattr(server, "text_channels", []):
            raise BotError("That channel doesn't exist any more. Reload the page and try again.")
        if is_hidden(channel):
            raise BotError("The bot can't see that channel, so it can't use it. Give the bot's role View Channel there "
                           "first. Nothing was saved.")
        return channel

    def _role_or_none(self, server, form, name: str):
        value = str(form.get(name, "")).strip()
        if not value:
            return None
        role = server.get_role(int(value)) if value.isdigit() else None
        if role is None or role.is_default() or role.managed:
            raise BotError("That role can't be used. Reload the page and try again.")
        return role

    async def save_server(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        s = await self.bot.db.get_settings(server.id)
        done, problems = [], []
        try:
            audit_channel = self._channel_or_none(server, form, "audit_channel")
            stats_channel = self._channel_or_none(server, form, "stats_channel")
            admin_role = self._role_or_none(server, form, "admin_role")
        except BotError as exc:
            raise self._back(server, "server", str(exc))
        if audit_channel is not None and audit_channel.id != s["audit_channel_id"]:
            problem = post_problem(audit_channel, server.me)
            if problem:
                problems.append(problem)
            else:
                await self.bot.db.set_setting(server.id, "audit_channel_id", audit_channel.id)
                await audit(self.bot, server, member, "Audit log channel set", audit_channel.mention + VIA)
                done.append(f"Audit log: #{audit_channel.name}")
        new_stats = stats_channel.id if stats_channel else None
        if new_stats != s["stats_channel_id"]:
            problem = post_problem(stats_channel, server.me) if stats_channel else None
            if problem:
                problems.append(problem)
            else:
                await self.bot.db.set_setting(server.id, "stats_channel_id", new_stats)
                await audit(self.bot, server, member, "Stats channel set",
                            (stats_channel.mention if stats_channel else "cleared") + VIA)
                done.append(f"Stats channel: {'#' + stats_channel.name if stats_channel else 'any channel'}")
        new_admin = admin_role.id if admin_role else None
        if new_admin != s["admin_role_id"]:
            if not member.guild_permissions.manage_guild:
                problems.append("Only members with Manage Server can change the admin role.")
            else:
                await self.bot.db.set_setting(server.id, "admin_role_id", new_admin)
                await audit(self.bot, server, member, "Admin role set", (admin_role.mention if admin_role else "cleared") + VIA)
                done.append(f"Admin role: {'@' + admin_role.name if admin_role else 'none'}")
        raise self._back(server, "server", report(done, problems, server))

    async def save_livestream(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        try:
            channel = self._channel_or_none(server, form, "channel")
        except BotError as exc:
            raise self._back(server, "weather", str(exc))
        w = await self.bot.db.get_weather(server.id)
        new = channel.id if channel else None
        if new == w["livestream_channel_id"]:
            raise self._back(server, "weather", "Nothing changed.")
        await self.bot.db.set_weather(server.id, livestream_channel_id=new)
        await audit(self.bot, server, member, "Weather Report live stream channel set",
                    (channel.mention if channel else "cleared") + VIA)
        raise self._back(server, "weather", f"Live stream channel: {'#' + channel.name if channel else 'not set'}.")

    async def save_rankups(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        try:
            channel = self._channel_or_none(server, form, "channel")
        except BotError as exc:
            raise self._back(server, "weather", str(exc))
        raw = (form.get("bot_id") or "").strip()
        if raw and not (raw.isascii() and raw.isdigit() and 15 <= len(raw) <= 20):
            raise self._back(server, "weather", "The bot's user ID is a number of 17 to 19 digits. Nothing was saved.")
        bot_id = int(raw) if raw else None
        who = server.get_member(bot_id) if bot_id else None
        if who is not None and not who.bot:
            raise self._back(server, "weather", f"{who.display_name} isn't a bot. Nothing was saved.")
        w = await self.bot.db.get_weather(server.id)
        new = {"rankup_channel_id": channel.id if channel else None, "rankup_bot_id": bot_id}
        changed = {k: v for k, v in new.items() if w.get(k) != v}
        if not changed:
            raise self._back(server, "weather", "Nothing changed.")
        await self.bot.db.set_weather(server.id, **changed)
        bot_text = (who.display_name if who is not None else str(bot_id)) if bot_id else "not set"
        summary = f"Rank-up channel: {'#' + channel.name if channel else 'not set'}\nRank-up bot: {bot_text}"
        await audit(self.bot, server, member, "Weather Report rank-up bot changed", "", summary + VIA)
        notes = ["Saved.", *summary.split("\n")]
        if channel is None or bot_id is None:
            notes.append("The Promotions line stays off until both are set.")
        elif who is None:
            notes.append("That ID isn't a member of this server, so I couldn't check it is the bot.")
        raise self._back(server, "weather", "\n".join(notes))

    async def save_weather(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        try:
            channel = self._channel_or_none(server, form, "channel")
            thresholds = parse_thresholds(form.get("thresholds", ""))
        except (BotError, ValueError) as exc:
            raise self._back(server, "weather", str(exc))
        enabled = form.get("enabled") == "1"
        if enabled and channel is None:
            raise self._back(server, "weather", "Pick a report channel before turning the report on. Nothing was saved.")
        if channel is not None and (problem := post_problem(channel, server.me)):
            raise self._back(server, "weather", plain(problem, server) + " Nothing was saved.")
        warnings: list[str] = []
        new = {
            "enabled": int(enabled), "channel_id": channel.id if channel else None,
            "ai_quips": int(form.get("ai_quips") == "1"), "thresholds": ",".join(str(t) for t in thresholds),
        }
        old = await self.bot.db.get_weather(server.id)
        changed = {k: v for k, v in new.items() if old.get(k) != v}
        if not changed:
            raise self._back(server, "weather", report([], warnings, server) if warnings else "Nothing changed.")
        await self.bot.db.set_weather(server.id, **changed)
        summary = "\n".join(f"{WEATHER_LABELS[k]}: {describe_weather(server, k, v)}" for k, v in changed.items())
        await audit(self.bot, server, member, "Weather Report settings changed", "", summary + VIA)
        raise self._back(server, "weather", report(["Saved.", *summary.split("\n")], warnings, server))

    async def _watch_section(self, server, csrf: str, show_hidden: bool = False) -> str:
        rows = []
        for w in await self.bot.db.list_watches(server.id):
            rows.append(
                f"<tr><td>{e(describe_target(server, w['target_id']))}</td><td>"
                f'<form class="inline" method="post" action="/settings/{server.id}/weather/watch/change">'
                f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="id" value="{w["id"]}">'
                f'{kind_picker(w["kind"])} <button class="plain">Change</button>'
                "</form></td><td>"
                f'<form class="inline" method="post" action="/settings/{server.id}/weather/watch/remove">'
                f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="id" value="{w["id"]}">'
                '<button class="warn">Remove</button></form></td></tr>'
            )
        if not rows:
            rows.append('<tr><td colspan="3" class="muted">Nothing watched yet.</td></tr>')
        return (
            "<h2>Watched channels</h2>"
            '<p class="muted">Each gets its own line in the report, named after the channel, thread, forum or category. '
            "A channel or forum includes its threads and posts; a category includes every channel, thread and forum post "
            "in it (ones added later too), and names the most active one. Threads listed here are the open ones; a watch on "
            "a thread keeps working after it archives. Tick any mix of what to count: Voice is time spent in its voice channels "
            "(🔊) and how many people. One line shows everything ticked.</p>"
            "<table><tr><th>Channel or category</th><th>Counts</th><th></th></tr>" + "".join(rows) + "</table>"
            f'<form method="post" action="/settings/{server.id}/weather/watch">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            + select("target", target_options(server, show_hidden), None, blank="pick a channel or category")
            + f' {kind_picker(None)} <button>Add</button></form>'
        )

    async def _exclude_section(self, server, csrf: str, w, show_hidden: bool = False) -> str:
        always = []
        for r in await self.bot.db.list_guilds(server.id):
            for col, what in (("officer_channel_id", "officer"), ("applications_channel_id", "applications")):
                if r[col]:
                    always.append(f"{describe_target(server, r[col])} ({e(r['name'])} {what})")
        audit_id = (await self.bot.db.get_settings(server.id))["audit_channel_id"]
        if audit_id:
            always.append(f"{describe_target(server, audit_id)} (audit log)")
        rows = []
        for target_id in parse_ids(w["excluded"]):
            rows.append(
                f"<tr><td>{e(describe_target(server, target_id))}</td><td>"
                f'<form class="inline" method="post" action="/settings/{server.id}/weather/exclude/remove">'
                f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="target" value="{target_id}">'
                '<button class="plain">Count it again</button></form></td></tr>'
            )
        if not rows:
            rows.append('<tr><td colspan="2" class="muted">Nothing else excluded.</td></tr>')
        return (
            "<h2>Left out of the overall count</h2>"
            '<p class="muted">Every text channel, thread and forum post the bot can read counts towards the activity reading, '
            "except these. Voice channels (their chat and the time people spend in them) only count when they are public. "
            "Public means @everyone or a guild's member role can see it; the busiest channel and most reacted message only "
            "come from public channels. Stage channels and the AFK channel are never counted.</p>"
            f'<p class="muted">Always left out: {e(", ".join(always)) or "nothing yet"}.</p>'
            "<table><tr><th>Also left out</th><th></th></tr>" + "".join(rows) + "</table>"
            f'<form method="post" action="/settings/{server.id}/weather/exclude">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            + select("target", target_options(server, show_hidden), None, blank="pick a channel or category")
            + " <button>Leave out</button></form>"
        )

    def _target(self, server, form):
        """The channel, thread, forum or category picked in a watch or exclude form."""
        value = str(form.get("target", "")).strip()
        target = lookup(server, int(value)) if value.isdigit() else None
        if target is None or not any(target in getattr(server, attr, [])
                                     for attr in ("text_channels", "categories", "forums", "threads", "voice_channels")):
            raise BotError("Pick a channel or category first.")
        return target

    async def add_watch(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        try:
            target = self._target(server, form)
            kind = form_kind(form)
        except BotError as exc:
            raise self._back(server, "weather", str(exc))
        if any(w["target_id"] == target.id and w["kind"] == kind for w in await self.bot.db.list_watches(server.id)):
            raise self._back(server, "weather", f"{describe_target(server, target.id)} already counts {kinds_text(kind)}.")
        try:
            await self.bot.db.add_watch(server.id, target.id, kind)
        except sqlite3.Error:
            log.exception("Weather Report: couldn't save a watch (%s, %s)", target.id, kind)
            raise self._back(server, "weather", "Couldn't save that watch: the database refused it. It has been logged.")
        name = describe_target(server, target.id)
        await audit(self.bot, server, member, "Weather Report watch added", name, kinds_title(kind) + VIA)
        warnings = []
        if is_hidden(target):
            warnings.append(f"The bot can't see {name} yet, so it counts nothing until its role is given View Channel "
                            "and Read Message History there.")
        else:
            inside = (list(target.text_channels) + list(getattr(target, "forums", []))
                      + list(getattr(target, "voice_channels", []))
                      if target in getattr(server, "categories", []) else [target])
            unseen = sum(1 for c in inside if is_hidden(c))
            if unseen:
                warnings.append(f"The bot can't see {unseen} channel{'s' if unseen != 1 else ''} in {name}; "
                                "those aren't counted until its role can view them.")
            warnings += [f"I can't read #{c.name}. I need View Channel and Read Message History there."
                         for c in inside if not is_hidden(c) and not readable(c, server.me)]
        raise self._back(server, "weather", report([f"Watching {name}: {kinds_text(kind)}."], warnings, server))

    async def change_watch(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        watch_id = str(form.get("id", ""))
        watches = await self.bot.db.list_watches(server.id)
        watch = next((w for w in watches if str(w["id"]) == watch_id), None)
        if watch is None:
            raise self._back(server, "weather", "That watch was removed.")
        try:
            kind = form_kind(form)
        except BotError as exc:
            raise self._back(server, "weather", str(exc))
        name = describe_target(server, watch["target_id"])
        if kind == join_kinds([watch["kind"]]):
            raise self._back(server, "weather", f"{name} already counts {kinds_text(kind)}.")
        if any(w["target_id"] == watch["target_id"] and join_kinds([w["kind"]]) == kind for w in watches):
            raise self._back(server, "weather", f"{name} already has another watch counting {kinds_text(kind)}. "
                                                "Remove one of the two instead.")
        try:
            await self.bot.db.change_watch(server.id, watch["id"], kind)
        except sqlite3.Error:
            log.exception("Weather Report: couldn't change watch %s to %s", watch["id"], kind)
            raise self._back(server, "weather", "Couldn't change that watch: the database refused it. It has been logged.")
        old, new = kinds_text(watch["kind"]), kinds_text(kind)
        await audit(self.bot, server, member, "Weather Report watch changed", name,
                    f"{old.capitalize()} -> {new.capitalize()}{VIA}")
        raise self._back(server, "weather", f"{name} now counts {new} (was {old}).")

    async def remove_watch(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        watch_id = str(form.get("id", ""))
        watch = next((w for w in await self.bot.db.list_watches(server.id) if str(w["id"]) == watch_id), None)
        if watch is None:
            raise self._back(server, "weather", "That watch was already removed.")
        await self.bot.db.remove_watch(server.id, watch["id"])
        name = describe_target(server, watch["target_id"])
        await audit(self.bot, server, member, "Weather Report watch removed", name, kinds_title(watch["kind"]) + VIA)
        raise self._back(server, "weather", f"Stopped watching {name} ({kinds_text(watch['kind'])}).")

    async def add_exclude(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        try:
            target = self._target(server, form)
        except BotError as exc:
            raise self._back(server, "weather", str(exc))
        ids = parse_ids((await self.bot.db.get_weather(server.id))["excluded"])
        name = describe_target(server, target.id)
        if target.id in ids:
            raise self._back(server, "weather", f"{name} is already left out.")
        await self.bot.db.set_weather(server.id, excluded=json.dumps(ids + [target.id]))
        await audit(self.bot, server, member, "Weather Report: left out of the count", name, VIA.strip())
        raise self._back(server, "weather", f"{name} is now left out of the overall count.")

    async def remove_exclude(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        value = str(form.get("target", ""))
        ids = parse_ids((await self.bot.db.get_weather(server.id))["excluded"])
        if not value.isdigit() or int(value) not in ids:
            raise self._back(server, "weather", "That was already counted again.")
        await self.bot.db.set_weather(server.id, excluded=json.dumps([i for i in ids if i != int(value)]))
        name = describe_target(server, int(value))
        await audit(self.bot, server, member, "Weather Report: counted again", name, VIA.strip())
        raise self._back(server, "weather", f"{name} counts towards the overall count again.")

    async def test_weather(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        await self._form(request, session)
        cog = self.bot.get_cog("WeatherReport")
        if cog is None:
            raise self._back(server, "weather", "The Weather Report isn't loaded.")
        try:
            result = await cog.post(server, test=True)
        except discord.HTTPException as exc:
            result = f"Discord refused the test post: {exc}"
        raise self._back(server, "weather", result)

    async def save_guild(self, request: web.Request) -> web.StreamResponse:
        session = self.session(request)
        if session is None:
            raise web.HTTPFound("/")
        server, member = await self.require_server(request, session)
        form = await self._form(request, session)
        try:
            gid = int(request.match_info["gid"])
        except ValueError:
            raise web.HTTPNotFound()
        row = await self.bot.db.get_guild_by_id(gid)
        if row is None or row["server_id"] != server.id:
            raise web.HTTPNotFound()
        back = {"guild": row["id"]}
        try:
            roles = {col: self._role_or_none(server, form, col.removesuffix("_id")) for col in ROLE_COLUMNS}
            channels = {col: self._channel_or_none(server, form, col.removesuffix("_id")) for col in CHANNEL_COLUMNS}
            panel = self._channel_or_none(server, form, "panel_channel")
        except BotError as exc:
            raise self._back(server, "guilds", str(exc), **back)

        done, problems = [], []
        role_changes = {col: (r.id if r else None) for col, r in roles.items() if (r.id if r else None) != row[col]}
        if role_changes:
            try:
                check_role_changes(row, role_changes)
                _, moved, warnings = await apply_role_changes(self.bot, server, member, row, role_changes, via=VIA)
                done += [f"{ROLE_LABELS[c]}: {'@' + roles[c].name if roles[c] else 'none'}" for c in role_changes]
                done.append(f"Role swaps applied to existing holders: {moved}")
                problems += warnings
            except BotError as exc:
                problems.append(f"Roles not saved: {exc}")
        # A channel that is set can only be changed, not cleared (as with /guild channels).
        channel_changes = {col: ch.id for col, ch in channels.items() if ch is not None and ch.id != row[col]}
        if channel_changes:
            _, warnings = await apply_channel_changes(self.bot, server, member, row, channel_changes, via=VIA)
            done += [f"{CHANNEL_LABELS[c]} channel: #{channels[c].name}" for c in channel_changes]
            problems += warnings
        if panel is not None and panel.id != row["panel_channel_id"]:
            fresh = await self.bot.db.get_guild_by_id(row["id"])   # the panel needs the channels saved above
            try:
                problems += await post_panel(self.bot, server, member, fresh, panel, via=VIA)
                done.append(f"Join/Leave panel moved to #{panel.name}")
            except BotError as exc:
                problems.append(f"Panel not moved: {exc}")
        if not done and not problems:
            raise self._back(server, "guilds", "Nothing changed.", **back)
        raise self._back(server, "guilds", report(done, problems, server), **back)


# ---- settings page helpers -----------------------------------------------------------------------
HIDDEN_COOKIE = "fg_show_hidden"
SETTINGS_TABS = {"server": "Server", "weather": "Weather Report", "guilds": "Guilds", "welcome": "Welcome", "audit": "Audit log"}
AUDIT_PAGE_SIZE = 50
VIA = "\n(via the web page)"
ROLE_LABELS = {"member_role_id": "Member role", "officer_role_id": "Officer role",
               "officer_plus_role_id": "Officer+ role", "initiate_role_id": "Initiate role"}
CHANNEL_LABELS = {"applications_channel_id": "Applications", "welcome_channel_id": "Welcome",
                  "officer_channel_id": "Officer"}
WEATHER_LABELS = {"enabled": "Report", "channel_id": "Report channel", "ai_quips": "AI quips",
                  "thresholds": "Activity thresholds"}
WATCH_LABELS = {"pictures": "Images", "videos": "Videos and links", "messages": "Messages", "voice": "Voice"}


def kinds_text(kind: str) -> str:
    """What a watch counts, in words: "images", "messages and voice", "images, messages and voice"; "all" for every kind."""
    names = [WATCH_LABELS[k].lower() for k in parse_kinds(kind)]
    if len(names) == len(WATCH_KINDS):
        return "all"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def kinds_title(kind: str) -> str:
    text = kinds_text(kind)
    return text[:1].upper() + text[1:]


def kind_picker(kind: Optional[str]) -> str:
    """A dropdown of checkboxes (a <details>, so it needs no script to open) for what a watch counts. All the ticked
    boxes are posted as `kind`. `kind` is the stored value, or None for nothing ticked yet."""
    ticked = parse_kinds(kind) if kind else ()
    boxes = "".join(f'<label><input type="checkbox" name="kind" value="{k}"{" checked" if k in ticked else ""}> {e(v)}</label>'
                    for k, v in WATCH_LABELS.items())
    shown = kinds_title(kind) if kind else "Pick what to count"
    return f'<details class="kinds"><summary>{e(shown)}</summary><div>{boxes}</div></details>'


def form_kind(form) -> str:
    """The kinds ticked in a watch form as the stored value. BotError when none are, or one is unknown."""
    try:
        return join_kinds(k for value in form.getall("kind", []) for k in parse_kinds(str(value)))
    except ValueError:
        raise BotError("Pick what to count.")
_MENTION = re.compile(r"<(#|@&|@!?)(\d+)>")


def plain(text: str, server=None) -> str:
    """Bot text (markdown, mentions) as plain text for the page."""
    def name(m):
        kind, ident = m.group(1), int(m.group(2))
        if server is not None:
            obj = server.get_channel(ident) if kind == "#" else server.get_role(ident) if kind == "@&" else server.get_member(ident)
            if obj is not None:
                return ("#" if kind == "#" else "@") + getattr(obj, "name", str(ident))
        return {"#": "#", "@&": "@"}.get(kind, "@") + str(ident)
    return _MENTION.sub(name, text).replace("**", "").replace("`", "")


def report(done: list[str], problems: list[str], server=None) -> str:
    lines = list(done) or ["Nothing was changed."]
    if problems:
        lines += ["", "Needs attention:"] + [f"- {plain(p, server)}" for p in problems]
    return "\n".join(lines)


def describe_weather(server, key: str, value) -> str:
    if key in ("enabled", "ai_quips"):
        return "on" if value else "off"
    if key.endswith("_channel_id") or key == "channel_id":
        channel = server.get_channel(value) if value else None
        return f"#{channel.name}" if channel is not None else "not set"
    return str(value)


def describe_target(server, target_id: int) -> str:
    """"📁 Glacial Garden" for a category, "💬 lfg (forum)" for a forum, "#swgoh › Raids" for a thread,
    "#general-chat" for a channel."""
    target = lookup(server, target_id)
    if target is None:
        return f"thread or channel …{str(target_id)[-4:]} (archived or deleted)"
    if is_hidden(target):
        return hidden_label(target)
    if is_category(target):
        return f"📁 {target.name}"
    if is_forum(target):
        return f"💬 {target.name} (forum)"
    if is_voice(target):
        return f"🔊 {target.name}"
    if is_thread(target):
        parent = getattr(target, "parent", None)
        if parent is None:
            return f"› {target.name}"
        return f"{'💬 ' if is_forum(parent) else '#'}{parent.name} › {target.name}"
    return f"#{target.name}"


def readable(channel, me) -> bool:
    perms = channel.permissions_for(me)
    return bool(perms.view_channel and perms.read_message_history)


def hidden_label(channel) -> str:
    """Discord gives every channel the bot can't see the same name, so the id tells them apart (paste <#id> into a
    Discord message to see which channel it is). A channel only the bot's permission check flags keeps its name."""
    kind = "category" if is_category(channel) else "channel"
    name = "" if getattr(channel, "name", HIDDEN_NAME) == HIDDEN_NAME else f" #{channel.name}"
    return f"🔒 hidden {kind}{name} {channel.id} ({hidden_reason(channel)})"


def target_options(server, show_hidden: bool = False) -> list[tuple[int, str]]:
    """For watches and exclusions: categories first, then text channels and forums together in the server's order
    (each labelled with its category), each followed by its open threads or posts. Ones the bot can't see only
    with `show_hidden`."""
    categories = sorted((c for c in getattr(server, "categories", []) if show_hidden or not is_hidden(c)),
                        key=lambda c: c.position)
    out = [(c.id, hidden_label(c) if is_hidden(c) else f"📁 {c.name} (category)") for c in categories]
    threads: dict[int, list] = {}
    for t in getattr(server, "threads", []):
        if show_hidden or not is_hidden(t):
            threads.setdefault(t.parent_id, []).append(t)
    places = [c for c in list(getattr(server, "text_channels", [])) + list(getattr(server, "forums", []))
              + list(getattr(server, "voice_channels", []))
              if show_hidden or not is_hidden(c)]
    places.sort(key=lambda c: (getattr(getattr(c, "category", None), "position", -1), c.position))
    for c in places:
        category = getattr(c, "category", None)
        where = f"  ({category.name})" if category is not None and not is_hidden(category) else ""
        if is_hidden(c):
            label = hidden_label(c)
        elif is_forum(c):
            label = f"💬 {c.name} (forum)"
        elif is_voice(c):
            label = f"🔊 {c.name} (voice)"
        else:
            label = f"#{c.name}"
        out.append((c.id, label + where))
        out += [(t.id, f"\u00a0\u00a0\u00a0› {t.name}") for t in sorted(threads.get(c.id, []), key=lambda t: t.name.casefold())]
    return out


def channel_options(server, show_hidden: bool = False) -> list[tuple[int, str]]:
    channels = sorted((c for c in getattr(server, "text_channels", []) if show_hidden or not is_hidden(c)),
                      key=lambda c: (getattr(getattr(c, "category", None), "position", -1), c.position))
    out = []
    for c in channels:
        category = getattr(c, "category", None)
        where = f"  ({category.name})" if category is not None and not is_hidden(category) else ""
        out.append((c.id, (hidden_label(c) if is_hidden(c) else f"#{c.name}") + where))
    return out


def role_options(server) -> list[tuple[int, str]]:
    roles = [r for r in getattr(server, "roles", []) if not r.is_default() and not r.managed]
    return [(r.id, f"@{r.name}") for r in sorted(roles, key=lambda r: r.position, reverse=True)]


_ESC_MENTION = re.compile(r"&lt;(#|@&amp;|@!?)(\d+)&gt;")


def discord_markdown(text: str, server=None) -> str:
    """Discord-style text as safe HTML: bold, italic, underline, code, mentions as names, line breaks.
    Everything is escaped first; only the tags added here reach the page."""
    stash: list[str] = []

    def keep(markup: str) -> str:
        stash.append(markup)
        return f"\x00{len(stash) - 1}\x00"

    def mention(m) -> str:
        kind, ident = m.group(1), int(m.group(2))
        obj = None
        if server is not None:
            obj = server.get_channel(ident) if kind == "#" else server.get_role(ident) if kind == "@&amp;" else server.get_member(ident)
        label = ("#" if kind == "#" else "@") + (getattr(obj, "display_name", None) or getattr(obj, "name", None) or str(ident))
        return keep(f'<span class="mention">{e(label)}</span>')

    out = e(text.replace("\x00", ""), quote=False)
    out = re.sub(r"`([^`\n]+)`", lambda m: keep(f"<code>{m[1]}</code>"), out)
    out = _ESC_MENTION.sub(mention, out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out, flags=re.S)
    out = re.sub(r"__(.+?)__", r"<u>\1</u>", out, flags=re.S)
    out = re.sub(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])", r"<em>\1</em>", out)
    out = re.sub(r"(?<!\w)_(?![\s_])(.+?)(?<![\s_])_(?!\w)", r"<em>\1</em>", out)
    out = out.replace("\n", "<br>")
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m[1])], out)


def welcome_preview(server, row, message: Optional[str], member) -> str:
    """The welcome message as the bot would post it, with sample values."""
    text = render_welcome(message, member=f"<@{member.id}>", ingame_name="ExamplePlayer", guild=row["name"],
                          game=row["game_name"], level=42)
    return discord_markdown(text, server)


def select(name: str, options: list[tuple[int, str]], current: Optional[int], blank: Optional[str] = None) -> str:
    """A dropdown. `blank` adds an empty choice with that label (e.g. "none"). A current value that is no
    longer in the server (deleted) is kept as its own choice, so saving the form doesn't silently change it."""
    items = []
    if blank is not None:
        items.append(f'<option value=""{" selected" if current is None else ""}>— {e(blank)} —</option>')
    known = {ident for ident, _ in options}
    if current is not None and current not in known:
        items.append(f'<option value="" selected>missing ({current}), pick another</option>')
    for ident, label in options:
        items.append(f'<option value="{ident}"{" selected" if ident == current else ""}>{e(label)}</option>')
    return f'<select name="{e(name)}">{"".join(items)}</select>'


def checkbox(name: str, value, label: str) -> str:
    return f'<label><input type="checkbox" name="{e(name)}" value="1"{" checked" if value else ""}> {e(label)}</label>'


def field(label: str, help_html: str, control: str) -> str:
    help_part = f'<div class="muted">{help_html}</div>' if help_html else ""
    return f'<div class="field"><div><strong>{e(label)}</strong>{help_part}</div><div>{control}</div></div>'
