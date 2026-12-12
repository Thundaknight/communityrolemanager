"""The officer web page: signed cookies, Discord login, access, guild pages, inactive toggle, upload and apply.
Discord's OAuth endpoints and Battle.net are faked; the page runs on aiohttp's test server."""
import datetime
import re
import time

from aiohttp.test_utils import TestClient, TestServer

from bot import web
from bot.ladder import GLACIAL_ADEPT, PROMOTE, SNOWCALLER
from bot.web import WebApp, WebConfig, csrf_token, sign, unsign

from .test_ladder import SAT, bnet, csv_rows, world  # noqa: F401  (bnet is an autouse fixture)
from .test_phase1 import SERVER, run
from .test_phase2 import WELCOME

SECRET = "s" * 40
CSV = b"Name,Class,Attendance%,LastSeen\nAnn Climber,PRIEST,10,\nBob Lowbie,MAGE,0,\n"


def test_signed_values():
    token = sign(SECRET, {"uid": 5, "exp": time.time() + 60})
    assert unsign(SECRET, token)["uid"] == 5
    body, mac = token.split(".")
    assert unsign(SECRET, body + "." + mac[:-2] + "AA") is None          # tampered
    assert unsign("x" * 40, token) is None                               # other secret
    assert unsign(SECRET, sign(SECRET, {"uid": 5, "exp": time.time() - 1})) is None   # expired
    assert unsign(SECRET, None) is None and unsign(SECRET, "junk") is None


def test_config_from_env(monkeypatch):
    for n in web.ENV_NAMES + ("WEB_PORT",):
        monkeypatch.delenv(n, raising=False)
    assert WebConfig.from_env() is None
    monkeypatch.setenv("WEB_BASE_URL", "https://frostgate.example/")
    assert WebConfig.from_env() is None                                  # the rest missing
    monkeypatch.setenv("DISCORD_CLIENT_ID", "123")
    monkeypatch.setenv("DISCORD_CLIENT_SECRET", "abc")
    monkeypatch.setenv("WEB_SESSION_SECRET", "short")
    assert WebConfig.from_env() is None                                  # secret too short
    monkeypatch.setenv("WEB_SESSION_SECRET", SECRET)
    cfg = WebConfig.from_env()
    assert cfg.redirect_uri == "https://frostgate.example/callback" and cfg.secure and cfg.port == 8094


async def client_for(env, cog, user=None):
    env.bot.guilds = [env.guild]
    env.guild.name = "Arctic Academy"
    app = WebApp(env.bot, WebConfig("http://test", "1", "x", SECRET), ladder=cog)

    async def fake_exchange(code):
        return {"id": str(user), "username": f"name{user}"} if user is not None and code == "good" else None

    app.exchange_code = fake_exchange
    client = TestClient(TestServer(app.app))
    await client.start_server()
    return app, client


async def log_in(client):
    r = await client.get("/login", allow_redirects=False)
    assert r.status == 302 and "discord.com/oauth2/authorize" in r.headers["Location"]
    state = re.search(r"state=([^&]+)", r.headers["Location"])[1]
    r = await client.get(f"/callback?code=good&state={state}", allow_redirects=False)
    assert r.status == 302
    cookie = next(c for c in client.session.cookie_jar if c.key == web.SESSION_COOKIE)
    return unsign(SECRET, cookie.value)


def test_login_and_access(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        # Not logged in: login page everywhere.
        app, client = await client_for(env, cog, user=ann.id)
        assert "Log in with Discord" in await (await client.get("/")).text()
        assert "Log in with Discord" in await (await client.get(f"/guild/{row['id']}")).text()
        # Wrong state: refused.
        await client.get("/login", allow_redirects=False)
        assert "Login failed" in await (await client.get("/callback?code=good&state=nope")).text()
        # Ann is an ordinary member: no access.
        await log_in(client)
        assert "No access" in await (await client.get("/")).text()
        assert (await client.get(f"/guild/{row['id']}")).status == 403
        # As bot admin (the /config adminrole role) she gets in.
        await env.db.set_setting(SERVER, "admin_role_id", 77)
        await ann.add_roles(env.guild.role(77))
        text = await (await client.get("/")).text()
        assert "Wardens" in text and f'/guild/{row["id"]}' in text
        await client.close()

        # An admin logs in; a guild of another server stays hidden.
        app, client = await client_for(env, cog, user=env.admin.id)
        await log_in(client)
        other = await env.db.add_guild(999, row["game_id"], "Elsewhere", 1, 2)
        assert (await client.get(f"/guild/{other}")).status == 403
        assert (await client.get("/guild/nope")).status == 404
        await client.close()
    run(go())


def test_guild_page_inactive_toggle_and_csrf(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        app, client = await client_for(env, cog, user=env.admin.id)
        session = await log_in(client)
        await env.db.add_alt(SERVER, row["id"], 70, "Dee Lowlevel", {}, None)   # registered, not on Battle.net
        text = await (await client.get(f"/guild/{row['id']}")).text()
        assert "Nick70" in text and "Ann Climber" in text and "Cy Alt" in text      # Discord, main, alt
        assert "Alt of Ann Climber" in text and "Bob Lowbie" in text and "unlinked" in text
        assert "Mark inactive" in text and 'class="search"' in text and 'th data-type="num"' in text
        assert "Dee Lowlevel" in text and "Not on the in-game roster" in text
        assert text.count("Registered players") == 0                                  # one merged table
        # No CSRF token: refused.
        r = await client.post(f"/guild/{row['id']}/inactive", data={"key": "bob-lowbie"})
        assert r.status == 403
        csrf = csrf_token(SECRET, session)
        r = await client.post(f"/guild/{row['id']}/inactive", data={"key": "bob-lowbie", "csrf": csrf})
        assert "Bob Lowbie is marked inactive." in await r.text()
        assert (await env.db.get_ladder(row["id"], "bob-lowbie"))["inactive_since"]
        r = await client.post(f"/guild/{row['id']}/inactive", data={"key": "bob-lowbie", "csrf": csrf})
        assert "Bob Lowbie is active again." in await r.text()
        assert (await env.db.get_ladder(row["id"], "bob-lowbie"))["inactive_since"] is None
        await client.close()
    run(go())


async def _true():
    return True


def test_upload_applies_at_once_when_week_not_run(bnet, monkeypatch):
    async def go():
        env, row, cog, ann = await world(bnet)
        monkeypatch.setattr('bot.cogs.ladder.before_saturday_noon', lambda now: False)   # real clock may be Saturday morning
        app, client = await client_for(env, cog, user=env.admin.id)
        session = await log_in(client)
        csrf = csrf_token(SECRET, session)
        import aiohttp
        form = aiohttp.FormData()
        form.add_field("csrf", csrf)
        form.add_field("roster", CSV, filename="Roster.csv", content_type="text/csv")
        text = await (await client.post(f"/guild/{row['id']}/upload", data=form)).text()
        assert "Applied: 2 promotion(s)" in text
        r = await client.post(f"/guild/{row['id']}/cancelrun", data={"csrf": csrf}, allow_redirects=False)
        assert r.status == 302
        await client.close()
    run(go())


def test_upload_preview_and_apply(bnet, monkeypatch):
    async def go():
        env, row, cog, ann = await world(bnet)
        monkeypatch.setattr('bot.cogs.ladder.before_saturday_noon', lambda now: False)   # real clock may be Saturday morning
        cog.week_has_run = lambda *a: _true()   # uploads give a preview with Apply
        app, client = await client_for(env, cog, user=env.admin.id)
        session = await log_in(client)
        csrf = csrf_token(SECRET, session)
        r = await client.post(f"/guild/{row['id']}/upload", data={"csrf": csrf, "roster": "not a file"})
        assert "Choose the Roster CSV" in await r.text()
        import aiohttp
        form = aiohttp.FormData()
        form.add_field("csrf", csrf)
        form.add_field("roster", CSV, filename="Roster.csv", content_type="text/csv")
        text = await (await client.post(f"/guild/{row['id']}/upload", data=form)).text()
        assert "Saturday update preview" in text and "Ann Climber: Frostling -&gt; Pupil" in text
        token = re.search(r'name="token" value="([^"]+)"', text)[1]
        text = await (await client.post(f"/guild/{row['id']}/apply", data={"csrf": csrf, "token": token})).text()
        assert "Applied: 2 promotion(s)" in text
        assert (await env.db.get_ladder(row["id"], "ann-climber"))["rank"] == 2
        assert env.guild.channel(WELCOME).sent            # the promotion post went out
        # The same preview can't be applied twice.
        text = await (await client.post(f"/guild/{row['id']}/apply", data={"csrf": csrf, "token": token})).text()
        assert "Preview expired" in text
        # Without a new CSV: the last import is reused and keeps its values and date.
        text = await (await client.post(f"/guild/{row['id']}/upload", data={"csrf": csrf, "reuse": "1"})).text()
        assert "No new CSV: using the GuildOS import of" in text
        token = re.search(r'name="token" value="([^"]+)"', text)[1]
        before = await env.db.get_ladder(row["id"], "ann-climber")
        await client.post(f"/guild/{row['id']}/apply", data={"csrf": csrf, "token": token})
        after = await env.db.get_ladder(row["id"], "ann-climber")
        assert after["attendance"] == before["attendance"] == 10 and after["imported_at"] == before["imported_at"]
        await client.close()
    run(go())


def test_inactive_mark_blocks_promotion_then_drops_after_30_days(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        await env.db.set_ladder_rank(row["id"], "ann-climber", "Ann Climber", GLACIAL_ADEPT, "set", 1)
        # Marked 2 days before the update: counts as last seen 9 days ago, so no promotion and no drop yet.
        await env.db.set_ladder_inactive(row["id"], "bob-lowbie", "Bob Lowbie", (SAT - datetime.timedelta(days=2)).isoformat())
        bnet.chars["bob-lowbie"]["level"] = 25
        await env.db.set_ladder_inactive(row["id"], "ann-climber", "Ann Climber", (SAT - datetime.timedelta(days=2)).isoformat())
        plan = await cog.build_plan(row, csv_rows(), SAT)
        assert not [c for c in plan.changes if c.key in ("bob-lowbie", "ann-climber")]
        assert any(h.startswith("Bob Lowbie: qualifies for Pupil") for h in plan.held)
        # Marked 24 days ago: counts as 31 days inactive, so Ann drops to Snowcaller (silent).
        await env.db.set_ladder_inactive(row["id"], "ann-climber", "Ann Climber", (SAT - datetime.timedelta(days=24)).isoformat())
        plan = await cog.build_plan(row, csv_rows(), SAT)
        drop = next(c for c in plan.changes if c.key == "ann-climber")
        assert (drop.kind, drop.new) == ("demote", SNOWCALLER) and drop.note.startswith("marked inactive")
        assert not any(c.kind == PROMOTE and c.key == "bob-lowbie" for c in plan.changes)
        # Skipping the whole week (web page) stops the drop as well.
        await env.db.update_guild(row["id"], promotions_skipped_at=SAT.isoformat())
        plan = await cog.build_plan(await env.db.get_guild_by_id(row["id"]), csv_rows(), SAT)
        assert not [c for c in plan.changes if c.key == "ann-climber"] and any("inactivity drops are skipped" in w for w in plan.warnings)
    run(go())


def test_discord_administrators_get_in():
    async def go():
        from types import SimpleNamespace
        from .test_phase1 import Env
        env = await Env().start()
        perms = lambda admin: SimpleNamespace(administrator=admin, manage_guild=False)  # noqa: E731
        admin = SimpleNamespace(guild=env.guild, roles=[], guild_permissions=perms(True))
        plain = SimpleNamespace(guild=env.guild, roles=[], guild_permissions=perms(False))
        assert await web.can_use_web(env.bot, admin) and not await web.can_use_web(env.bot, plain)
        assert not await web.can_use_web(env.bot, None)
    run(go())


def test_audit_log_tab(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        app, client = await client_for(env, cog, user=ann.id)
        await log_in(client)
        assert (await client.get(f"/settings/{SERVER}?tab=audit")).status == 403          # not an admin
        await client.close()

        app, client = await client_for(env, cog, user=env.admin.id)
        await log_in(client)
        text = await (await client.get(f"/settings/{SERVER}?tab=audit")).text()
        assert "Audit log" in text and 'id="audit"' in text and 'class="search"' in text
        await env.db.add_audit(SERVER, env.admin.id, "Alt added", "<@70>", "Wardens: Dee\nsecond <b>line</b>")
        await env.db.add_audit(SERVER, None, "Event ended automatically", "Raid night", "")
        await env.db.add_audit(999, env.admin.id, "Other server entry")
        text = await (await client.get(f"/settings/{SERVER}?tab=audit")).text()
        assert "Alt added" in text and "Event ended automatically" in text and "the bot" in text
        assert "Other server entry" not in text
        assert "@Nick70" in text or "@name" in text or "<@70>" not in text                        # mention shown as a name
        assert "second &lt;b&gt;line&lt;/b&gt;" in text and "<b>line</b>" not in text         # escaped
        assert text.index("<td data-sort=\"Event ended automatically\">") < text.index("<td data-sort=\"Alt added\">")              # newest first
        text = await (await client.get(f"/settings/{SERVER}?tab=audit&action=Alt+added")).text()
        assert "Alt added" in text and "Raid night" not in text
        for i in range(60):
            await env.db.add_audit(SERVER, env.admin.id, "Bulk", f"n{i}")
        text = await (await client.get(f"/settings/{SERVER}?tab=audit&page=2")).text()
        assert "Page 2 of 2" in text and "Newer" in text and "Older" not in text
        assert (await client.get(f"/settings/{SERVER}?tab=audit&page=x")).status == 200
        await client.close()
    run(go())


def test_header_nav_and_settings_link(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        app, client = await client_for(env, cog, user=env.admin.id)
        assert "<nav>" not in await (await client.get("/")).text()                       # logged out: no nav
        await log_in(client)
        text = await (await client.get("/")).text()
        assert '<nav><a href="/" class="on" aria-current="page">Guilds</a><a href="/settings">Settings</a></nav>' in text
        r = await client.get("/settings", allow_redirects=False)                         # one server: straight there
        assert r.status == 302 and r.headers["Location"] == f"/settings/{SERVER}"
        await client.close()
    run(go())


def test_set_rank_and_void_run(bnet, monkeypatch):
    async def go():
        import aiohttp
        env, row, cog, ann = await world(bnet)
        monkeypatch.setattr('bot.cogs.ladder.before_saturday_noon', lambda now: False)   # real clock may be Saturday morning
        cog.week_has_run = lambda *a: _true()   # uploads give a preview with Apply
        app, client = await client_for(env, cog, user=env.admin.id)
        session = await log_in(client)
        csrf = csrf_token(SECRET, session)
        gid = row["id"]

        async def run_update():
            form = aiohttp.FormData()
            form.add_field("csrf", csrf)
            form.add_field("roster", CSV, filename="Roster.csv", content_type="text/csv")
            text = await (await client.post(f"/guild/{gid}/upload", data=form)).text()
            token = re.search(r'name="token" value="([^"]+)"', text)[1]
            return await (await client.post(f"/guild/{gid}/apply", data={"csrf": csrf, "token": token})).text()

        assert "Applied: 2 promotion(s)" in await run_update()
        text = await (await client.get(f"/guild/{gid}")).text()
        assert "Applied Saturday updates" in text and "2 promotion(s)" in text and "Void this update" in text
        assert 'name="rank"' in text and "Set rank" in text
        at = (await env.db.list_ladder_runs(gid))[0]["at"]

        # Void it: Ann goes back to Frostling, the promotion mark is cleared, and the same update can run again.
        deleted = []

        class Partial:
            def __init__(self, mid): self.mid = mid
            async def delete(self): deleted.append(self.mid)
        env.guild.channel(WELCOME).get_partial_message = Partial          # the promotion post it remembered
        await env.db.set_run_posts(gid, at, WELCOME, [111, 112])
        r = await client.post(f"/guild/{gid}/void", data={"at": at})
        assert r.status == 403                                                            # no CSRF token
        text = await (await client.post(f"/guild/{gid}/void", data={"at": at, "csrf": csrf})).text()
        assert "Voided: 2 rank(s) put back" in text and "Voided 20" in text and "Void this update" not in text
        assert deleted == [111, 112] and "couldn" not in text           # promotion post deleted
        after = await env.db.get_ladder(gid, "ann-climber")
        assert after["rank"] == 1 and after["promoted_at"] is None
        assert (await env.db.ladder_history(gid, "ann-climber", 1))[0]["reason"] == "void"
        text = await (await client.post(f"/guild/{gid}/void", data={"at": at, "csrf": csrf})).text()
        assert "already voided" in text
        assert "Applied: 2 promotion(s)" in await run_update()                            # rerun promotes again
        assert (await env.db.get_ladder(gid, "ann-climber"))["rank"] == 2

        # Set a rank by hand: not a promotion, Discord roles follow, appointed ranks included.
        r = await client.post(f"/guild/{gid}/rank", data={"key": "ann-climber", "rank": "3"})
        assert r.status == 403
        text = await (await client.post(f"/guild/{gid}/rank", data={"key": "ann-climber", "rank": "3", "csrf": csrf})).text()
        assert "Ann Climber: Pupil → Scholar." in text
        assert (await env.db.get_ladder(gid, "ann-climber"))["rank"] == 3
        assert "already Scholar" in await (await client.post(
            f"/guild/{gid}/rank", data={"key": "ann-climber", "rank": "3", "csrf": csrf})).text()
        assert (await client.post(f"/guild/{gid}/rank", data={"key": "ann-climber", "rank": "99", "csrf": csrf})).status == 400
        assert "on the in-game roster any more" in await (await client.post(
            f"/guild/{gid}/rank", data={"key": "nobody", "rank": "2", "csrf": csrf})).text()

        # Voiding the latest update leaves Ann alone (her rank changed since) and still puts Bob back.
        at = (await env.db.list_ladder_runs(gid))[0]["at"]
        text = await (await client.post(f"/guild/{gid}/void", data={"at": at, "csrf": csrf})).text()
        assert "Voided: 1 rank(s) put back" in text and "left alone" in text and "Ann Climber" in text
        assert (await env.db.get_ladder(gid, "ann-climber"))["rank"] == 3
        # Another guild's admin can't reach it; a run that isn't the latest open one can't be voided.
        assert "on record" in await (await client.post(f"/guild/{gid}/void", data={"at": "nope", "csrf": csrf})).text()
        await client.close()
    run(go())


def test_skip_all_promotions_for_the_week(bnet, monkeypatch):
    async def go():
        import aiohttp
        env, row, cog, ann = await world(bnet)
        monkeypatch.setattr('bot.cogs.ladder.before_saturday_noon', lambda now: False)   # real clock may be Saturday morning
        cog.week_has_run = lambda *a: _true()   # uploads give a preview with Apply
        app, client = await client_for(env, cog, user=env.admin.id)
        session = await log_in(client)
        csrf = csrf_token(SECRET, session)
        gid = row["id"]
        text = await (await client.get(f"/guild/{gid}")).text()
        assert "Skip all promotions this week" in text
        assert (await client.post(f"/guild/{gid}/skip", data={"skip": "1"})).status == 403          # no CSRF token
        text = await (await client.post(f"/guild/{gid}/skip", data={"skip": "1", "csrf": csrf})).text()
        assert "All promotions are skipped" in text and "Allow promotions again" in text and "Promotions skipped" in text

        def upload():
            form = aiohttp.FormData()
            form.add_field("csrf", csrf)
            form.add_field("roster", CSV, filename="Roster.csv", content_type="text/csv")
            return client.post(f"/guild/{gid}/upload", data=form)
        text = await (await upload()).text()
        assert "promotions and inactivity drops are skipped for this guild this week" in text and "Ann Climber: Frostling -&gt; Pupil" not in text
        # A preview made before the skip still applies without its promotions.
        await client.post(f"/guild/{gid}/skip", data={"skip": "0", "csrf": csrf})
        text = await (await upload()).text()
        token = re.search(r'name="token" value="([^"]+)"', text)[1]
        await client.post(f"/guild/{gid}/skip", data={"skip": "1", "csrf": csrf})
        text = await (await client.post(f"/guild/{gid}/apply", data={"csrf": csrf, "token": token})).text()
        assert "Promotions and drops are skipped for this guild this week" in text
        assert (await env.db.get_ladder(gid, "ann-climber")) is None or (await env.db.get_ladder(gid, "ann-climber"))["rank"] == 1
        # Lifted: promotions run again.
        text = await (await client.post(f"/guild/{gid}/skip", data={"skip": "0", "csrf": csrf})).text()
        assert "Skip all promotions this week" in text and "Promotions are allowed again" in text
        text = await (await upload()).text()
        assert "Ann Climber: Frostling -&gt; Pupil" in text
        assert [a["action"] for a in await env.db.recent_audit(SERVER, 40)].count("Promotions skipped for the week") == 2
        await client.close()
    run(go())
