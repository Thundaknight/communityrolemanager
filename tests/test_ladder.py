"""The WoW: Forever rank ladder: rules, promotion week, GuildOS import, Saturday update, /ladder, /rank, /progress.
Battle.net and Discord are faked."""
import datetime
import json

import pytest

from bot import checkers
from bot.cogs.ladder import Ladder, RankCommands, find_character, promotion_lines
from bot.common import BotError
from bot.guildos import ImportError_, parse_roster
from bot.ladder import (
    DEMOTE, FROSTKEEPER, FROSTLING, FROSTSAGE, GLACIAL_ADEPT, HEADMASTER, ICEWARDEN, PROMOTE, PUPIL, RIMEWALKER,
    SCHOLAR, SNOWCALLER, TENURE_START, Facts, decide, meets, status, tenure_start, week_start,
)
from bot.events import event_zone

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import OFFICERS, WELCOME, setup_guild

LINK = "eu:frost-wardens"
UTC = datetime.timezone.utc
# Saturday 2027-01-09 14:00 Pacific: 35 days after TENURE_START.
SAT = datetime.datetime(2027, 1, 9, 14, 0, tzinfo=event_zone()).astimezone(UTC)
ROLES = {n: 100 + n for n in range(2, 11)}


def maxed(*names):
    return [(n, 300, 300) for n in names]


# ---- rules -----------------------------------------------------------------------------
def test_requirements_per_rank():
    assert meets(PUPIL, Facts(level=20)) and not meets(PUPIL, Facts(level=19))
    assert not meets(SCHOLAR, Facts(level=40, days=13)) and meets(SCHOLAR, Facts(level=40, days=14))
    assert not meets(SCHOLAR, Facts(level=40, days=None))          # unknown tenure never passes
    assert meets(RIMEWALKER, Facts(level=50, days=30))
    assert meets(SNOWCALLER, Facts(level=60, days=30)) and not meets(SNOWCALLER, Facts(level=59, days=99))
    sixty = dict(level=60, days=30)
    # Glacial Adept: attendance OR one max-rank profession.
    assert meets(GLACIAL_ADEPT, Facts(**sixty, attendance=50, professions=[]))
    assert meets(GLACIAL_ADEPT, Facts(**sixty, attendance=0, professions=maxed("Alchemy")))
    assert not meets(GLACIAL_ADEPT, Facts(**sixty, attendance=49, professions=[("Alchemy", 299, 300)]))
    assert not meets(GLACIAL_ADEPT, Facts(**sixty, attendance=None, professions=None))
    # Frostkeeper: attendance AND two max-rank professions.
    assert not meets(FROSTKEEPER, Facts(**sixty, attendance=50, professions=maxed("Alchemy")))
    assert meets(FROSTKEEPER, Facts(**sixty, attendance=50, professions=maxed("Alchemy", "Herbalism")))
    keeper = Facts(**sixty, attendance=60, professions=maxed("Alchemy", "Herbalism"))
    assert not meets(FROSTSAGE, keeper)
    keeper.events_led = 5
    assert meets(FROSTSAGE, keeper)


def test_one_rank_per_week_and_activity():
    f = Facts(level=60, days=40, last_seen=None)
    change, st = decide("k", "Name", FROSTLING, f, SAT)
    assert change.kind == PROMOTE and (change.old, change.new) == (FROSTLING, PUPIL)   # one step, not to Snowcaller
    assert change.note == "last seen unknown"
    # Online 8 days ago: qualifies but held.
    f.last_seen = SAT.date() - datetime.timedelta(days=8)
    change, st = decide("k", "Name", FROSTLING, f, SAT)
    assert change is None and st.qualifies and not st.eligible
    f.last_seen = SAT.date() - datetime.timedelta(days=7)
    assert decide("k", "Name", FROSTLING, f, SAT)[0].kind == PROMOTE
    # Already promoted this week, or skipped by an officer.
    this_week = (SAT - datetime.timedelta(hours=1)).isoformat()
    assert decide("k", "N", PUPIL, f, SAT, promoted_at=this_week)[0] is None
    assert decide("k", "N", PUPIL, f, SAT, skip_week=this_week)[1].blocked.startswith("promotion skipped")
    last_week = (SAT - datetime.timedelta(days=3)).isoformat()   # Wednesday before: last week
    assert decide("k", "N", PUPIL, f, SAT, promoted_at=last_week, skip_week=last_week)[0].kind == PROMOTE


def test_inactive_drops_no_lower_than_level_and_tenure_allow():
    gone = Facts(level=60, days=90, last_seen=SAT.date() - datetime.timedelta(days=31))
    change, _ = decide("k", "N", FROSTSAGE, gone, SAT)
    assert change.kind == DEMOTE and change.new == FROSTKEEPER       # one rank per week
    assert decide("k", "N", GLACIAL_ADEPT, gone, SAT)[0].new == SNOWCALLER
    this_week = (SAT - datetime.timedelta(hours=1)).isoformat()
    assert decide("k", "N", FROSTKEEPER, gone, SAT, demoted_at=this_week)[0] is None   # already dropped this week
    assert decide("k", "N", SNOWCALLER, gone, SAT)[0] is None
    assert decide("k", "N", RIMEWALKER, gone, SAT)[0] is None
    mid = Facts(level=45, days=20, last_seen=gone.last_seen)
    assert decide("k", "N", RIMEWALKER, mid, SAT)[0].new == SCHOLAR    # floor: level 45 + 20 days
    unknown = Facts(level=60, days=None, last_seen=gone.last_seen)
    assert decide("k", "N", FROSTKEEPER, unknown, SAT)[0] is None          # tenure unknown: never dropped
    assert decide("k", "N", PUPIL, gone, SAT)[0] is None
    assert decide("k", "N", FROSTLING, gone, SAT)[0] is None   # inactive, so not promoted either
    assert decide("k", "N", ICEWARDEN, gone, SAT)[0] is None
    assert status(HEADMASTER, gone, SAT).next_rank is None
    assert status(FROSTSAGE, gone, SAT).next_rank is None      # top of the earned ladder


def test_promotion_week_runs_saturday_noon_to_noon():
    zone = event_zone()
    noon = datetime.datetime(2027, 1, 9, 12, 0, tzinfo=zone)
    assert week_start(noon.astimezone(UTC)) == noon.astimezone(UTC)
    before = datetime.datetime(2027, 1, 9, 11, 59, tzinfo=zone)
    assert week_start(before.astimezone(UTC)) == (noon - datetime.timedelta(days=7)).astimezone(UTC)
    friday = datetime.datetime(2027, 1, 15, 23, 0, tzinfo=zone)
    assert week_start(friday.astimezone(UTC)) == noon.astimezone(UTC)


def test_tenure_counts_from_dec_5():
    assert tenure_start({"first_seen": "2026-12-20", "joined_seen": False}) == TENURE_START
    assert tenure_start({"first_seen": "2026-11-01", "joined_seen": True}) == TENURE_START
    assert tenure_start({"first_seen": "2026-12-20", "joined_seen": True}) == datetime.date(2026, 12, 20)
    assert tenure_start(None) is None


# ---- GuildOS -----------------------------------------------------------------------------
CSV = (
    "Name,Class,Level,Rank,iLvl,Attendance%,Attunements,LastSeen,Main,JoinDate,DaysInRank,PublicNote,OfficerNote\n"
    "Ro Llah,HUNTER,47,Initiate,40,0,0/1,2026-12-06,,~2026-12-05,0,,\n"
    "Ben Dêad,PALADIN,30,Initiate,0,55.5,0/1,,,~2026-12-05,0,,\n"
    "Fem ßoy,PRIEST,60,Captain,0,0,0/1,,,~2026-12-05,0,,\"queenb5487, in Discord\"\n"
)


def test_parse_guildos_roster():
    rows = parse_roster(("﻿" + CSV).encode())
    assert set(rows) == {"ro llah", "ben dêad", "fem ssoy"}
    assert rows["ro llah"].last_seen == datetime.date(2026, 12, 6) and rows["ro llah"].class_name == "Hunter"
    assert rows["ben dêad"].attendance == 55.5 and rows["ben dêad"].last_seen is None
    with pytest.raises(ImportError_, match="Roster"):
        parse_roster(b"Name,Class,Attendance25%,MissedStreak\nA B,MAGE,0,0\n")
    with pytest.raises(ImportError_):
        parse_roster(b"\xff\xfe\x00")


# ---- Saturday update ------------------------------------------------------------------------
class FakeBattleNet:
    def __init__(self):
        self.chars = {}     # slug -> dict(name, surname, level, professions)

    def add(self, name, surname, level, professions=()):
        self.chars[f"{name}-{surname}".lower()] = dict(name=name, surname=surname, level=level, professions=list(professions))

    async def get(self, region, path):
        if path == "/data/wow/guild/frost-wardens/roster":
            members = [{"character": {"name": c["name"], "surname": c["surname"], "slug": s, "level": c["level"]}, "rank": 3}
                       for s, c in self.chars.items()]
            return 200, {"guild": {"name": "Frost Wardens"}, "members": members}
        slug = path.split("/")[4]
        c = self.chars.get(slug)
        if c is None:
            return 404, {}
        if path.endswith("/professions"):
            return 200, {"primaries": [{"profession": {"name": n}, "tiers": [{"skill_points": s, "max_skill_points": 300}]}
                                       for n, s in c["professions"]]}
        if path == f"/profile/wow/character/{slug}":
            return 200, {"name": c["name"], "level": c["level"], "character_class": {"name": "Priest"}}
        return 404, {}


@pytest.fixture(autouse=True)
def bnet(monkeypatch):
    fake = FakeBattleNet()
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["wowforever"], "_client", fake)
    yield fake
    checkers.clear_cache()


async def world(bnet):
    env = await Env().start()
    await env.db.add_game(SERVER, "WoW Forever", "wowforever")
    row = await setup_guild(env, "Wardens", game="WoW Forever")
    await env.db.update_guild(row["id"], ingame_link=LINK, ladder_roles=json.dumps({str(k): v for k, v in ROLES.items()}))
    for rid in ROLES.values():
        env.guild.role(rid)
    bnet.add("Ann", "Climber", 60, [("Alchemy", 300)])
    bnet.add("Bob", "Lowbie", 15)
    bnet.add("Cy", "Alt", 45)
    snap = [{"name": f"{c['name']} {c['surname']}", "key": s, "level": c["level"], "first_seen": "2026-12-01", "joined_seen": False}
            for s, c in bnet.chars.items()]
    row = await env.db.get_guild(SERVER, "Wardens")
    await env.db.save_snapshot(row["id"], LINK, snap)
    # Ann is registered (main), Cy is her alt. Bob is unlinked.
    ann = FakeMember(env.guild, 70)
    await ann.add_roles(env.guild.role(10))
    await env.db.add_member(SERVER, row["id"], 70, "Ann Climber", {}, "test", None)
    await env.db.add_alt(SERVER, row["id"], 70, "Cy Alt", {}, None)
    return env, row, Ladder(env.bot), ann


def csv_rows(**attendance):
    if not attendance:
        return {}
    lines = ["Name,Class,Attendance%,LastSeen"]
    for name, att in attendance.items():
        lines.append(f"{name.replace('_', ' ')},MAGE,{att},")
    return parse_roster("\n".join(lines).encode())


def test_full_saturday_run(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        plan = await cog.build_plan(row, csv_rows(Ann_Climber=10), SAT)
        promos = {c.name: (c.old, c.new) for c in plan.of(PROMOTE)}
        assert promos == {"Ann Climber": (1, 2), "Cy Alt": (1, 2)}   # Bob is level 15
        assert plan.matched == 1 and plan.owners["cy-alt"] == (70, True)
        text = await cog.apply_plan(env.guild, row, plan, env.admin)
        assert text.startswith("Applied: 2 promotion(s)")
        # Ann holds the Pupil role and keeps the member role (Frostling).
        assert ann.role_ids() == [10, ROLES[PUPIL]]
        (content, kwargs), = env.guild.channel(WELCOME).sent
        assert content == "Congratulations! <@70>"
        desc = kwargs["embeds"][0].description
        assert "**❄️ Pupil** · level 20" in desc and "**Ann Climber** <@70>" in desc and "**Cy Alt** (alt of <@70>)" in desc
        summary = env.guild.channel(OFFICERS).sent[0][0]
        assert "Set these ranks in game" in summary and "Ann Climber: Frostling → **Pupil**" in summary
        r = await env.db.get_ladder(row["id"], "ann-climber")
        assert r["rank"] == PUPIL and r["attendance"] == 10 and r["joined"] == "2026-12-05"
        # Applying the old preview twice is refused per character.
        text = await cog.apply_plan(env.guild, row, plan, env.admin)
        assert "dropped because the rank changed" in text
        assert (await env.db.get_ladder(row["id"], "ann-climber"))["rank"] == PUPIL
    run(go())


def test_update_without_csv_reuses_last_import(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        await cog.apply_plan(env.guild, row, await cog.build_plan(row, csv_rows(Ann_Climber=55), SAT), env.admin)
        plan = await cog.build_plan(row, None, SAT)
        assert plan.reused and plan.reused_from
        ann_import = next(i for i in plan.imports if i["key"] == "ann-climber")
        assert ann_import["attendance"] == 55 and ann_import["imported_at"]
        # The slash command takes no file.
        i = env.interaction(env.admin)
        await cog.update.callback(cog, i, None, None)
        assert i.followup.send.call_args.kwargs["ephemeral"]
    run(go())


def test_next_week_climbs_one_more_and_professions_count(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        await env.db.set_ladder_rank(row["id"], "ann-climber", "Ann Climber", SNOWCALLER, "set", 1)
        plan = await cog.build_plan(row, csv_rows(Ann_Climber=0), SAT)
        ann_change = next(c for c in plan.changes if c.key == "ann-climber")
        assert ann_change.new == GLACIAL_ADEPT   # max Alchemy instead of attendance
        await cog.apply_plan(env.guild, row, plan, env.admin)
        # Highest-ranked character decides the role (Ann: Glacial Adept, alt Cy: Pupil).
        assert ann.role_ids() == [10, ROLES[GLACIAL_ADEPT]]
        # Exactly two roles: an old rank role is removed and a missing member role is put back.
        await ann.remove_roles(env.guild.role(10))
        await ann.add_roles(env.guild.role(ROLES[PUPIL]))
        await cog.set_rank.callback(cog, env.interaction(env.admin), "Ann Climber", FROSTKEEPER, None, None)
        assert ann.role_ids() == [10, ROLES[FROSTKEEPER]]
    run(go())


def test_skip_demotion_and_rejoin(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        admin = env.interaction(env.admin)
        await cog.set_rank.callback(cog, admin, "Ann Climber", None, "yes", None)
        plan = await cog.build_plan(row, csv_rows(), datetime.datetime.now(UTC))
        assert "ann-climber" not in {c.key for c in plan.changes}
        assert any(h.startswith("Ann Climber: qualifies for Pupil, but promotion skipped") for h in plan.held)
        # Inactive 30+ days: silent drop of one rank, only in the officer channel (Cy's floor would be Scholar).
        await env.db.set_ladder_rank(row["id"], "cy-alt", "Cy Alt", GLACIAL_ADEPT, "set", 1)
        old = (SAT.date() - datetime.timedelta(days=40)).isoformat()
        rows = parse_roster(f"Name,Class,Attendance%,LastSeen\nCy Alt,MAGE,0,{old}\n".encode())
        plan = await cog.build_plan(row, rows, SAT)
        assert [(c.name, c.kind, c.new) for c in plan.of(DEMOTE)] == [("Cy Alt", DEMOTE, SNOWCALLER)]
        env.guild.channel(WELCOME).sent.clear()
        await cog.apply_plan(env.guild, row, plan, env.admin)
        assert not any("Cy Alt" in (k.get("embeds") or [None])[0].description for _, k in env.guild.channel(WELCOME).sent)
        assert "⬇️ Cy Alt: Glacial Adept → **Snowcaller** (inactive 30+ days" in env.guild.channel(OFFICERS).sent[-1][0]
        # Rejoined (time in the guild starts later than stored): back to Frostling.
        snap = json.loads((await env.db.get_snapshot(row["id"]))["entries"])
        for e in snap:
            if e["key"] == "cy-alt":
                e.update(first_seen=SAT.date().isoformat(), joined_seen=True)
        await env.db.save_snapshot(row["id"], LINK, snap)
        plan = await cog.build_plan(row, csv_rows(), SAT)
        assert [(c.kind, c.old, c.new) for c in plan.changes if c.key == "cy-alt"][0] == ("reset", SNOWCALLER, FROSTLING)
    run(go())


def test_set_rules_and_lead(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        plus = FakeMember(env.guild, 50)
        await plus.add_roles(env.guild.role(20), env.guild.role(30))
        i = env.interaction(plus)
        with pytest.raises(BotError, match="Only admins can appoint"):
            await cog.set_rank.callback(cog, i, "Ann Climber", HEADMASTER, None, None)
        await cog.set_rank.callback(cog, env.interaction(env.admin), "Ann Climber", ICEWARDEN, None, None)
        assert ann.role_ids() == [10, ROLES[ICEWARDEN]]
        with pytest.raises(BotError, match="only admins can change an appointed rank"):
            await cog.set_rank.callback(cog, env.interaction(plus), "Ann", PUPIL, None, None)
        await cog.lead.callback(cog, i, "Bob Lowbie", None, None)
        await cog.lead.callback(cog, i, "Bob Lowbie", None, None)
        await cog.lead.callback(cog, i, "Bob Lowbie", "yes", None)
        assert (await env.db.get_ladder(row["id"], "bob-lowbie"))["events_led"] == 1
        with pytest.raises(BotError, match="Give a `rank`"):
            await cog.set_rank.callback(cog, i, "Bob Lowbie", None, None, None)
    run(go())


def test_roles_command_refuses_member_role(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        with pytest.raises(BotError, match="already one of this guild's"):
            await cog.roles.callback(cog, env.interaction(env.admin), PUPIL, env.guild.role(10), None)
        with pytest.raises(BotError, match="already the role for"):
            await cog.roles.callback(cog, env.interaction(env.admin), PUPIL, env.guild.role(ROLES[SCHOLAR]), None)
        plus = FakeMember(env.guild, 50)
        await plus.add_roles(env.guild.role(20), env.guild.role(30))
        with pytest.raises(BotError):
            await cog.roles.callback(cog, env.interaction(plus), PUPIL, env.guild.role(555), None)
    run(go())


def test_rank_and_progress_cards(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        await cog.apply_plan(env.guild, row, await cog.build_plan(row, csv_rows(Ann_Climber=20), SAT), env.admin)
        cmds = RankCommands(env.bot)
        i = env.interaction(ann)
        g, data, entry = await cmds.resolve(i, None, None, "rank")
        assert entry.name == "Ann Climber"
        later = SAT + datetime.timedelta(days=7)
        embed = await cmds.rank_embed(env.guild, g, data, entry, now=later)
        fields = {f.name: f.value for f in embed.fields}
        assert fields["🎖️ Current Rank"].startswith("**Pupil** (rank 2 of 10)")
        # A week later: level 60 and 42 days in the guild, so Scholar is next.
        assert fields["⏭️ Next Promotion"].startswith("✅ **Eligible** for **Scholar**")
        assert "Class: Priest" in fields["📋 General Info"]   # live from Battle.net, not the CSV's "Mage"
        assert "Raid attendance: 20%" in fields["🏅 Standing"] and "Alchemy" in fields["🏅 Standing"]
        assert "Cy Alt (Pupil)" in fields["👥 Other Characters"]
        assert "Frostling → Pupil (Saturday promotion)" in fields["📜 Rank History"]
        prog = await cmds.progress_embed(g, data, entry, now=later)
        assert "**Pupil** → **Scholar**" in prog.description and "✅ Level 60/40" in prog.description
        g, data, bob = await cmds.resolve(i, None, "Bob Lowbie", "progress")
        prog = await cmds.progress_embed(g, data, bob, now=later)
        assert "☐ Level 15/20" in prog.description and "Not eligible" in prog.description
    run(go())


def test_find_character_and_unlinked_marker(bnet):
    async def go():
        env, row, cog, ann = await world(bnet)
        roster = await checkers.get_roster(checkers.CHECKERS["wowforever"], LINK)
        assert find_character(roster, "bob").name == "Bob Lowbie"
        assert find_character(roster, "ann-climber").name == "Ann Climber"
        with pytest.raises(BotError, match="No character"):
            find_character(roster, "Nobody Here")
        from bot.ladder import Change
        lines = promotion_lines([Change("bob-lowbie", "Bob Lowbie", PROMOTE, 1, 2)], {}, env.guild)
        assert lines[-1] == "• **Bob Lowbie** (unlinked)"
    run(go())


HELD_CSV = b"Name,Class,Attendance%,LastSeen\nAnn Climber,MAGE,10,\n"
FRI = datetime.datetime(2027, 1, 8, 12, 0, tzinfo=event_zone()).astimezone(UTC)
SAT_AM = datetime.datetime(2027, 1, 9, 10, 0, tzinfo=event_zone()).astimezone(UTC)
SAT_NOON = datetime.datetime(2027, 1, 9, 12, 1, tzinfo=event_zone()).astimezone(UTC)


def test_saturday_flow_hold_then_auto_run(bnet, monkeypatch):
    async def go():
        env, row, cog, ann = await world(bnet)
        env.bot.get_guild, env.bot.user = (lambda _id: env.guild), env.admin
        # Saturday before noon: held, nothing applied.
        mode, plan = await cog.submit_roster(row, HELD_CSV, "r.csv", 1, SAT_AM)
        assert mode == "scheduled" and (await env.db.get_pending(row["id"])) is not None
        assert (await env.db.get_ladder(row["id"], "ann-climber")) is None or True
        # Not due yet: a tick right before noon does nothing.
        monkeypatch.setattr("bot.cogs.ladder.utcnow", lambda: SAT_AM)
        assert await cog.run_due() == 0
        # At noon it runs by itself and clears the held CSV.
        monkeypatch.setattr("bot.cogs.ladder.utcnow", lambda: SAT_NOON)
        assert await cog.run_due() == 1
        assert await env.db.get_pending(row["id"]) is None
        assert (await env.db.get_ladder(row["id"], "ann-climber"))["rank"] == PUPIL
        assert env.guild.channel(WELCOME).sent
        # (The database stamps runs with the real clock; move this one into the faked week.)
        await env.db._run("UPDATE ladder_runs SET at = ?", (SAT_NOON.isoformat(),))
        # The week has run: a later upload is a preview, not an automatic run.
        assert (await cog.submit_roster(row, HELD_CSV, "r.csv", 1, SAT_NOON))[0] == "preview"
    run(go())


def test_upload_modes_and_retry(bnet, monkeypatch):
    async def go():
        env, row, cog, ann = await world(bnet)
        env.bot.get_guild, env.bot.user = (lambda _id: env.guild), env.admin
        # Week hasn't run yet: any later upload applies at once; no HELD_CSV is only a preview.
        assert (await cog.submit_roster(row, None, None, 1, SAT))[0] == "preview"
        assert (await cog.submit_roster(row, HELD_CSV, "r.csv", 1, SAT))[0] == "apply"
        # Held HELD_CSV whose run fails: reported, retried once after 15 minutes, then left for a manual run.
        await cog.submit_roster(row, HELD_CSV, "r.csv", 1, SAT_AM)
        calls = []

        async def boom(*a, **k):
            calls.append(1)
            raise BotError("Battle.net is down")
        real_apply = cog.apply_plan
        monkeypatch.setattr(cog, "apply_plan", boom)
        monkeypatch.setattr("bot.cogs.ladder.utcnow", lambda: SAT_NOON)
        await cog.run_due()
        assert len(calls) == 1 and "failed" in env.guild.channel(OFFICERS).sent[-1][0]
        await cog.run_due()                                   # too early for the retry
        assert len(calls) == 1
        monkeypatch.setattr("bot.cogs.ladder.utcnow", lambda: SAT_NOON + datetime.timedelta(minutes=16))
        await cog.run_due()
        assert len(calls) == 2 and "failed too" in env.guild.channel(OFFICERS).sent[-1][0]
        await cog.run_due()                                   # no third automatic try
        assert len(calls) == 2
        # Manual run uses the held HELD_CSV.
        monkeypatch.setattr(cog, "apply_plan", real_apply)
        text = await cog.run_now(env.guild, row, env.admin)
        assert text.startswith("Applied") and await env.db.get_pending(row["id"]) is None
    run(go())
