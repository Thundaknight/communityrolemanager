"""Settings > Welcome tab: preview, edit, reset and test-send of each guild's welcome message."""
from bot.common import DEFAULT_WELCOME, WELCOME_MAX_LENGTH
from bot.web import discord_markdown

from .test_phase1 import SERVER, FakeMember, run
from .test_weather import logged_in, settings_world


def test_discord_markdown_escapes_and_formats():
    out = discord_markdown("**bold** *it* __u__ `a*b*` <script>x</script>\nnext")
    assert "<strong>bold</strong>" in out and "<em>it</em>" in out and "<u>u</u>" in out
    assert "<code>a*b*</code>" in out                                  # nothing is formatted inside code
    assert "&lt;script&gt;" in out and "<script>" not in out           # escaped
    assert "<br>next" in out
    assert "snake_case_name" in discord_markdown("snake_case_name")    # underscores inside words stay
    assert "\x00" not in discord_markdown("a\x00b `c` <@5>")           # no stash markers leak


def test_welcome_tab_preview_edit_reset_and_test_send():
    async def go():
        env, row, g, server = await settings_world()
        FakeMember(g, 70)                                              # an ordinary member
        client, _ = await logged_in(env, 70)
        assert (await client.get(f"/settings/{SERVER}?tab=welcome")).status == 403
        await client.close()

        client, csrf = await logged_in(env, env.admin.id)
        text = await (await client.get(f"/settings/{SERVER}?tab=welcome")).text()
        assert 'href="/settings/%s?tab=welcome"' % SERVER in text
        assert "discord-preview" in text and "standard wording" in text and "ExamplePlayer" in text
        assert "Reset to standard wording" not in text                  # nothing custom yet
        base = f"/settings/{SERVER}/welcome/{row['id']}"
        assert (await client.post(base, data={"message": "x"})).status == 403           # no CSRF

        # Save a custom message: stored, audited, shown in the preview with the sample values.
        msg = "Hi {member}! **{ingame_name}** joined {guild} ({game}), level {level}.\r\nSecond <b>line</b>"
        text = await (await client.post(base, data={"csrf": csrf, "message": msg})).text()
        assert "Welcome message saved" in text
        stored = (await env.db.get_guild_by_id(row["id"]))["welcome_message"]
        assert stored == msg.replace("\r\n", "\n")                                       # CRLF normalised
        assert "<strong>ExamplePlayer</strong>" in text and "level 42" in text
        assert "&lt;b&gt;line&lt;/b&gt;" in text and "<b>line</b>" not in text
        assert "Reset to standard wording" in text
        audits = await env.db.audit_page(SERVER, 5, 0, "Welcome message changed")
        assert audits and "(via the web page)" in audits[0]["details"]

        # Same text again: nothing changes. Too long: refused, nothing saved.
        assert "Nothing changed." in await (await client.post(base, data={"csrf": csrf, "message": msg})).text()
        text = await (await client.post(base, data={"csrf": csrf, "message": "x" * (WELCOME_MAX_LENGTH + 1)})).text()
        assert "Nothing was saved" in text
        assert (await env.db.get_guild_by_id(row["id"]))["welcome_message"] == stored

        # Test send needs an audit channel with room to post.
        text = await (await client.post(base + "/test", data={"csrf": csrf})).text()
        assert "Set an audit log channel" in text
        await env.db.set_setting(SERVER, "audit_channel_id", 600)
        g.channels[600].sent.clear()
        text = await (await client.post(base + "/test", data={"csrf": csrf})).text()
        assert "Test welcome posted in #general-chat" in text
        assert len(g.channels[600].sent) == 1 and "ExamplePlayer" in str(g.channels[600].sent[0])
        assert not g.channels[601].sent                                                  # welcome channel untouched

        # Reset via the button, then via an empty box / the default text.
        assert "reset to the standard wording" in await (await client.post(base + "/reset", data={"csrf": csrf})).text()
        assert (await env.db.get_guild_by_id(row["id"]))["welcome_message"] is None
        assert "Already using" in await (await client.post(base + "/reset", data={"csrf": csrf})).text()
        await client.post(base, data={"csrf": csrf, "message": "Custom"})
        await client.post(base, data={"csrf": csrf, "message": "  "})
        assert (await env.db.get_guild_by_id(row["id"]))["welcome_message"] is None
        await client.post(base, data={"csrf": csrf, "message": "Custom"})
        await client.post(base, data={"csrf": csrf, "message": DEFAULT_WELCOME})
        assert (await env.db.get_guild_by_id(row["id"]))["welcome_message"] is None

        # A guild of another server can't be reached from this one.
        other = await env.db.add_guild(999, row["game_id"], "Elsewhere", 1, 2)
        for path in ("", "/reset", "/test"):
            assert (await client.post(f"/settings/{SERVER}/welcome/{other}{path}", data={"csrf": csrf, "message": "x"})).status == 404
        await client.close()
    run(go())


def test_welcome_tab_layout_and_reset_warning():
    async def go():
        env, row, g, server = await settings_world()
        client, csrf = await logged_in(env, env.admin.id)
        base = f"/settings/{SERVER}/welcome/{row['id']}"
        text = await (await client.get(f"/settings/{SERVER}?tab=welcome")).text()
        assert "welcome-grid" in text and text.index("Edit message") < text.index(">Preview<")   # editor left, preview right
        assert 'button form="welcome-form"' in text and "danger" not in text.split("</style>")[-1]  # no reset on the default
        await client.post(base, data={"csrf": csrf, "message": "Custom {member}"})
        text = (await (await client.get(f"/settings/{SERVER}?tab=welcome")).text()).split("</style>")[-1]
        assert 'class="danger">Reset to standard wording' in text and "cannot be undone" in text and "confirm(" in text
        await client.close()
    run(go())


def test_wide_screen_layout_css():
    async def go():
        env, row, g, server = await settings_world()
        client, csrf = await logged_in(env, env.admin.id)
        text = await (await client.get(f"/settings/{SERVER}?tab=welcome")).text()
        assert "@media (min-width:1280px){header,main{max-width:min(1840px,96vw)}}" in text
        assert "@media(max-width:900px){.welcome-grid{grid-template-columns:1fr}" in text      # stacks when narrow
        await client.close()
    run(go())
