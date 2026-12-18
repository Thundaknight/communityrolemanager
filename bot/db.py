"""SQLite storage for the role manager.

All seven tables from the plan are created up front so later phases only add
code, not schema. Every table carries server_id so a multi-server version
needs no restructuring.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import aiosqlite

SCHEMA_VERSION = 29

CHECKERS = ("none", "stfc", "swgoh", "wowforever", "eve")

# Join-form fields per checker. Stored on the game row as JSON so a game's
# form can be changed later without touching code.
DEFAULT_JOIN_FIELDS: dict[str, list[dict[str, Any]]] = {
    "none": [{"key": "name", "label": "In-game name", "required": True}],
    "stfc": [{"key": "name", "label": "STFC player name", "required": True}],
    "swgoh": [
        {"key": "name", "label": "SWGOH player name", "required": True},
        {"key": "ally_code", "label": "Ally code (9 digits)", "required": True},
    ],
    "eve": [{"key": "name", "label": "EVE character name", "required": True}],
    "wowforever": [
        {"key": "name", "label": "Character first name", "required": True},
        {"key": "surname", "label": "Character surname", "required": True},
    ],
}

OFFICER = "officer"
OFFICER_PLUS = "officer_plus"

_SCHEMA_V1 = """
CREATE TABLE settings (
    server_id        INTEGER PRIMARY KEY,
    audit_channel_id INTEGER,
    admin_role_id    INTEGER
);

CREATE TABLE games (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id   INTEGER NOT NULL,
    name        TEXT    NOT NULL COLLATE NOCASE,
    checker     TEXT    NOT NULL DEFAULT 'none',
    join_fields TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    UNIQUE (server_id, name)
);

CREATE TABLE guilds (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id               INTEGER NOT NULL,
    game_id                 INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    name                    TEXT    NOT NULL COLLATE NOCASE,
    member_role_id          INTEGER NOT NULL,
    officer_role_id         INTEGER NOT NULL,
    officer_plus_role_id    INTEGER,
    applications_channel_id INTEGER,
    welcome_channel_id      INTEGER,
    officer_channel_id      INTEGER,
    ingame_link             TEXT,
    welcome_message         TEXT,
    panel_channel_id        INTEGER,
    panel_message_id        INTEGER,
    created_at              TEXT    NOT NULL,
    UNIQUE (server_id, name)
);

CREATE TABLE officers (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    guild_id  INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    user_id   INTEGER NOT NULL,
    level     TEXT    NOT NULL CHECK (level IN ('officer', 'officer_plus')),
    added_by  INTEGER NOT NULL,
    added_at  TEXT    NOT NULL,
    UNIQUE (guild_id, user_id)
);

CREATE TABLE members (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id   INTEGER NOT NULL,
    guild_id    INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    user_id     INTEGER NOT NULL,
    ingame_name TEXT    NOT NULL,
    extra       TEXT    NOT NULL DEFAULT '{}',
    source      TEXT    NOT NULL,
    added_by    INTEGER,
    added_at    TEXT    NOT NULL,
    UNIQUE (guild_id, user_id)
);

CREATE TABLE applications (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id        INTEGER NOT NULL,
    guild_id         INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    user_id          INTEGER NOT NULL,
    details          TEXT    NOT NULL DEFAULT '{}',
    api_result       TEXT,
    status           TEXT    NOT NULL DEFAULT 'pending',
    channel_id       INTEGER,
    message_id       INTEGER,
    decided_by       INTEGER,
    reason           TEXT,
    reminder_sent_at TEXT,
    created_at       TEXT    NOT NULL,
    decided_at       TEXT
);
CREATE INDEX idx_applications_status ON applications (status, created_at);

CREATE TABLE audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id  INTEGER NOT NULL,
    actor_id   INTEGER,
    action     TEXT    NOT NULL,
    target     TEXT,
    details    TEXT,
    created_at TEXT    NOT NULL
);
"""

# v2: the "initiate" role Discord onboarding hands out, removed once a player is approved.
_SCHEMA_V2 = "ALTER TABLE guilds ADD COLUMN initiate_role_id INTEGER;"

# v3: guild names are unique within a game, not across the whole server.
# SQLite can't alter a constraint, so the table is rebuilt. Foreign keys are switched off for
# the swap, otherwise dropping the old table would cascade and delete officers and players.
_SCHEMA_V3 = """
PRAGMA foreign_keys = OFF;
BEGIN;
CREATE TABLE guilds_new (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id               INTEGER NOT NULL,
    game_id                 INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    name                    TEXT    NOT NULL COLLATE NOCASE,
    member_role_id          INTEGER NOT NULL,
    officer_role_id         INTEGER NOT NULL,
    officer_plus_role_id    INTEGER,
    applications_channel_id INTEGER,
    welcome_channel_id      INTEGER,
    officer_channel_id      INTEGER,
    ingame_link             TEXT,
    welcome_message         TEXT,
    panel_channel_id        INTEGER,
    panel_message_id        INTEGER,
    created_at              TEXT    NOT NULL,
    initiate_role_id        INTEGER,
    UNIQUE (game_id, name)
);
INSERT INTO guilds_new (
    id, server_id, game_id, name, member_role_id, officer_role_id, officer_plus_role_id,
    applications_channel_id, welcome_channel_id, officer_channel_id, ingame_link, welcome_message,
    panel_channel_id, panel_message_id, created_at, initiate_role_id
) SELECT
    id, server_id, game_id, name, member_role_id, officer_role_id, officer_plus_role_id,
    applications_channel_id, welcome_channel_id, officer_channel_id, ingame_link, welcome_message,
    panel_channel_id, panel_message_id, created_at, initiate_role_id
FROM guilds;
DROP TABLE guilds;
ALTER TABLE guilds_new RENAME TO guilds;
COMMIT;
PRAGMA foreign_keys = ON;
"""

# v4: the daily roster check can be switched off per guild. Existing guilds keep it on.
_SCHEMA_V4 = "ALTER TABLE guilds ADD COLUMN daily_check_enabled INTEGER NOT NULL DEFAULT 1;"

# v5: remember the 48-hour reminder message so it can be deleted with its application.
_SCHEMA_V5 = "ALTER TABLE applications ADD COLUMN reminder_message_id INTEGER;"

# v6: alts. A player (members row = their main) can register extra characters in the same guild.
_SCHEMA_V6 = """
CREATE TABLE alts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id   INTEGER NOT NULL,
    guild_id    INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    user_id     INTEGER NOT NULL,
    ingame_name TEXT    NOT NULL COLLATE NOCASE,
    extra       TEXT    NOT NULL DEFAULT '{}',
    added_by    INTEGER,
    added_at    TEXT    NOT NULL,
    UNIQUE (guild_id, ingame_name)
);
CREATE INDEX idx_alts_user ON alts (guild_id, user_id);
"""

# v7: the one channel where /player stats may be used (NULL = anywhere).
_SCHEMA_V7 = "ALTER TABLE settings ADD COLUMN stats_channel_id INTEGER;"

# v8: the last in-game roster seen by the daily check, so the next run can tell who left the game guild.
# One row per guild; `link` is the in-game link it was taken from, so relinking starts a fresh baseline.
_SCHEMA_V8 = """
CREATE TABLE roster_snapshots (
    guild_id INTEGER PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    link     TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    entries  TEXT NOT NULL
);
"""

# v9: level-60 announcements. `level_scans` holds the levels seen by the last 15-minute scan (one row per
# guild; `link` is the in-game link it came from, so relinking starts a fresh baseline). `level60` is the
# Hall of Fewest Deaths: one row per character that reached 60 while we were watching, with the death count
# frozen at that moment. `announced` stays 0 until the announcement has actually been posted.
_SCHEMA_V9 = """
CREATE TABLE level_scans (
    guild_id INTEGER PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    link     TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    levels   TEXT NOT NULL
);
CREATE TABLE level60 (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    char_key    TEXT    NOT NULL,
    ingame_name TEXT    NOT NULL,
    deaths      INTEGER NOT NULL,
    quests      INTEGER,
    bg_known    INTEGER NOT NULL DEFAULT 1,
    user_id     INTEGER,
    is_alt      INTEGER NOT NULL DEFAULT 0,
    info        TEXT    NOT NULL DEFAULT '{}',
    reached_at  TEXT    NOT NULL,
    announced   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (guild_id, char_key)
);
"""

# v10: honorable kills before 60, stored with each level-60 record. Characters recorded before this have NULL.
_SCHEMA_V10 = "ALTER TABLE level60 ADD COLUMN honorable_kills INTEGER;"

# v11: Battle.net only lists a battleground-death statistic once it is earned, so a record saved without
# one had no battleground deaths and its death count was already outside them. Earlier versions marked
# those records "includes battleground deaths"; correct the flag.
_SCHEMA_V11 = "UPDATE level60 SET bg_known = 1 WHERE bg_known = 0;"

# v12: champion roles, one per level-60 leaderboard, held by whoever is top of that board.
_SCHEMA_V12 = """
ALTER TABLE guilds ADD COLUMN death_champion_role_id INTEGER;
ALTER TABLE guilds ADD COLUMN quest_champion_role_id INTEGER;
ALTER TABLE guilds ADD COLUMN honor_champion_role_id INTEGER;
"""

# v13: /event. An event tracks chosen statistics of one guild between /event start and /event end.
# `status` goes created -> running -> ended; a cancelled event is deleted. Names are unique per server
# among events that haven't ended, so /event start <name> can find them; an ended name can be reused.
# `event_progress` holds, per character, the totals when the bot first saw it during the event (`start`)
# and the latest totals (`latest`), both JSON {stat: value}.
_SCHEMA_V13 = """
CREATE TABLE events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id    INTEGER NOT NULL,
    guild_id     INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    name         TEXT    NOT NULL,
    stats        TEXT    NOT NULL,
    reward       TEXT,
    sponsor      TEXT,
    status       TEXT    NOT NULL DEFAULT 'created',
    link         TEXT,
    created_by   INTEGER NOT NULL,
    created_at   TEXT    NOT NULL,
    started_at   TEXT,
    ended_at     TEXT,
    refreshed_at TEXT
);
CREATE UNIQUE INDEX events_open_name ON events (server_id, name COLLATE NOCASE) WHERE status != 'ended';
CREATE TABLE event_progress (
    event_id    INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    char_key    TEXT    NOT NULL,
    ingame_name TEXT    NOT NULL,
    start       TEXT    NOT NULL,
    latest      TEXT    NOT NULL,
    PRIMARY KEY (event_id, char_key)
);
"""

# v14: an event's end time (UTC, ISO), set by /event create and /event edit. The bot ends a running event
# automatically once it passes. Events created before this have NULL and only end with /event end.
_SCHEMA_V14 = "ALTER TABLE events ADD COLUMN ends_at TEXT;"

# v15: the WoW: Forever rank ladder. `guilds.ladder_roles` maps rank (2-10, as text) to a Discord role id;
# rank 1 (Frostling) is the guild's member role. `ladder` holds each character's official rank (one row per
# character, linked or not) with the latest GuildOS values; `promoted_at` is the last Saturday promotion and
# `skip_week` the time an officer blocked this week's promotion, both UTC. `joined` is the day time in the
# guild counted from at the last update, so a rejoin can be spotted. `ladder_history` records every change.
_SCHEMA_V15 = """
ALTER TABLE guilds ADD COLUMN ladder_roles TEXT NOT NULL DEFAULT '{}';
CREATE TABLE ladder (
    guild_id    INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    char_key    TEXT    NOT NULL,
    ingame_name TEXT    NOT NULL,
    rank        INTEGER NOT NULL DEFAULT 1,
    rank_since  TEXT,
    promoted_at TEXT,
    skip_week   TEXT,
    joined      TEXT,
    events_led  INTEGER NOT NULL DEFAULT 0,
    class_name  TEXT,
    attendance  REAL,
    last_seen   TEXT,
    imported_at TEXT,
    PRIMARY KEY (guild_id, char_key)
);
CREATE TABLE ladder_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    char_key    TEXT    NOT NULL,
    ingame_name TEXT    NOT NULL,
    old_rank    INTEGER NOT NULL,
    new_rank    INTEGER NOT NULL,
    reason      TEXT    NOT NULL,
    by_user     INTEGER,
    at          TEXT    NOT NULL
);
CREATE INDEX idx_ladder_history ON ladder_history (guild_id, char_key, id);
"""

# v16: the officer web page. `ladder.inactive_since` is set while an officer has marked the character
# inactive there (UTC time).
_SCHEMA_V16 = "ALTER TABLE ladder ADD COLUMN inactive_since TEXT;"

# v17: `ladder.demoted_at` (UTC), the last inactivity drop, so a character drops at most one rank per week.
_SCHEMA_V17 = "ALTER TABLE ladder ADD COLUMN demoted_at TEXT;"

# v18: the daily Weather Report. `weather` holds one row of settings per Discord server; `thresholds` are the
# message counts (comma separated, rising) where the activity reading turns warmer. `roster_changes` keeps
# how many characters joined and left each guild in game at the last daily roster check, and on which day
# (Pacific), so the report can say so without repeating the check.
_SCHEMA_V18 = """
CREATE TABLE weather (
    server_id         INTEGER PRIMARY KEY,
    enabled           INTEGER NOT NULL DEFAULT 0,
    channel_id        INTEGER,
    garden_channel_id INTEGER,
    videos_channel_id INTEGER,
    ai_quips          INTEGER NOT NULL DEFAULT 1,
    thresholds        TEXT    NOT NULL DEFAULT '25,100,300,750'
);
CREATE TABLE roster_changes (
    guild_id   INTEGER PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    day        TEXT    NOT NULL,
    arrivals   INTEGER NOT NULL,
    departures INTEGER NOT NULL
);
"""

# v19: watched channels and categories (pictures, videos and links, or messages) replace the single Garden and videos channels, which become the first
# watches (their columns stay, unused: dropping a column needs a newer SQLite than some images have).
# `weather.excluded` is a JSON list of extra channel or category ids left out of the overall count.
_SCHEMA_V19 = """
CREATE TABLE weather_watches (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    kind      TEXT    NOT NULL CHECK (kind IN ('pictures', 'videos', 'messages')),
    UNIQUE (server_id, target_id, kind)
);
INSERT INTO weather_watches (server_id, target_id, kind)
    SELECT server_id, garden_channel_id, 'pictures' FROM weather WHERE garden_channel_id IS NOT NULL;
INSERT INTO weather_watches (server_id, target_id, kind)
    SELECT server_id, videos_channel_id, 'videos' FROM weather WHERE videos_channel_id IS NOT NULL;
ALTER TABLE weather ADD COLUMN excluded TEXT NOT NULL DEFAULT '[]';
"""

# v20: watches can also count "all" (pictures, videos and links, and messages on one line). SQLite can't change
# a CHECK constraint, so the table is rebuilt; every watch is kept.
_SCHEMA_V20 = """
CREATE TABLE weather_watches_new (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    kind      TEXT    NOT NULL CHECK (kind IN ('pictures', 'videos', 'messages', 'all')),
    UNIQUE (server_id, target_id, kind)
);
INSERT INTO weather_watches_new (id, server_id, target_id, kind) SELECT id, server_id, target_id, kind FROM weather_watches;
DROP TABLE weather_watches;
ALTER TABLE weather_watches_new RENAME TO weather_watches;
"""

# v21: time spent in voice channels, for the Weather Report. One row per stay in one channel; `ended_at` is empty
# while the person is still there. `last_seen` is moved forward every few minutes while the bot runs, so a stay the
# bot missed the end of (a restart) is closed at the last time it was known, not stretched over the downtime.
# Times are UTC ISO strings. Rows older than 30 days are removed by the daily report.
_SCHEMA_V21 = """
CREATE TABLE voice_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id  INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    started_at TEXT    NOT NULL,
    last_seen  TEXT    NOT NULL,
    ended_at   TEXT
);
CREATE INDEX idx_voice_open ON voice_sessions (server_id, ended_at);
"""

# v22: watches can also count "voice" (time spent in voice and how many people). The table is rebuilt for the new
# CHECK, as in v20; every watch is kept.
_SCHEMA_V22 = """
CREATE TABLE weather_watches_new (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    kind      TEXT    NOT NULL CHECK (kind IN ('pictures', 'videos', 'messages', 'all', 'voice')),
    UNIQUE (server_id, target_id, kind)
);
INSERT INTO weather_watches_new (id, server_id, target_id, kind) SELECT id, server_id, target_id, kind FROM weather_watches;
DROP TABLE weather_watches;
ALTER TABLE weather_watches_new RENAME TO weather_watches;
"""

# v23: Saturday updates that were applied, so one can be voided from the officer web page. `at` equals the `at` of
# the run's `ladder_history` rows; `message_ids` are the promotion post's messages in `channel_id` (comma
# separated), kept so a void can delete them. Runs before this version are filled in from the history.
_SCHEMA_V23 = """
CREATE TABLE ladder_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL REFERENCES guilds(id) ON DELETE CASCADE,
    at          TEXT    NOT NULL,
    by_user     INTEGER,
    channel_id  INTEGER,
    message_ids TEXT,
    voided_at   TEXT,
    voided_by   INTEGER,
    UNIQUE (guild_id, at)
);
INSERT INTO ladder_runs (guild_id, at, by_user)
    SELECT guild_id, at, MAX(by_user) FROM ladder_history WHERE reason IN ('promote', 'demote', 'reset') GROUP BY guild_id, at;
"""

# v24: `guilds.promotions_skipped_at` (UTC), set from the officer web page: while it falls in the current promotion
# week, the Saturday update makes no promotions for the guild (inactivity drops still run).
_SCHEMA_V24 = "ALTER TABLE guilds ADD COLUMN promotions_skipped_at TEXT;"

# v26: `weather.livestream_channel_id`: the channel where live streams are posted. When set, the Weather Report counts
# yesterday's new messages there (bots and webhooks included) as live streams.
_SCHEMA_V26 = "ALTER TABLE weather ADD COLUMN livestream_channel_id INTEGER;"

# v25: a GuildOS CSV uploaded on Saturday before noon waits here until noon, then the update runs by itself.
# `attempts` counts failed runs (the bot retries once, 15 minutes after the first failure).
_SCHEMA_V25 = """
CREATE TABLE ladder_pending (
    guild_id     INTEGER PRIMARY KEY REFERENCES guilds(id) ON DELETE CASCADE,
    csv          BLOB    NOT NULL,
    filename     TEXT,
    uploaded_by  INTEGER NOT NULL,
    uploaded_at  TEXT    NOT NULL,
    run_at       TEXT    NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    next_try_at  TEXT
);
"""

# v27: a watch can count any combination of kinds, stored as "messages,voice" (canonical order; "all" = every kind), so
# the kind CHECK is dropped. The table is rebuilt as in v22; every watch is kept.
_SCHEMA_V27 = """
CREATE TABLE weather_watches_new (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    kind      TEXT    NOT NULL,
    UNIQUE (server_id, target_id, kind)
);
INSERT INTO weather_watches_new (id, server_id, target_id, kind) SELECT id, server_id, target_id, kind FROM weather_watches;
DROP TABLE weather_watches;
ALTER TABLE weather_watches_new RENAME TO weather_watches;
"""

# v28: the rank-up bot the Weather Report reads promotions from: `weather.rankup_bot_id` (its user id) and
# `weather.rankup_channel_id` (where it posts). The Promotions line needs both.
_SCHEMA_V28 = """
ALTER TABLE weather ADD COLUMN rankup_bot_id INTEGER;
ALTER TABLE weather ADD COLUMN rankup_channel_id INTEGER;
"""

# v29: the temperature of the last real Weather Report and the day it covered, so the next one can say how much warmer or
# colder it is than the day before.
_SCHEMA_V29 = """
ALTER TABLE weather ADD COLUMN last_temp INTEGER;
ALTER TABLE weather ADD COLUMN last_temp_date TEXT;
"""

MIGRATIONS = {
    1: _SCHEMA_V1, 2: _SCHEMA_V2, 3: _SCHEMA_V3, 4: _SCHEMA_V4,
    5: _SCHEMA_V5, 6: _SCHEMA_V6, 7: _SCHEMA_V7, 8: _SCHEMA_V8, 9: _SCHEMA_V9, 10: _SCHEMA_V10, 11: _SCHEMA_V11, 12: _SCHEMA_V12, 13: _SCHEMA_V13, 14: _SCHEMA_V14,
    15: _SCHEMA_V15, 16: _SCHEMA_V16, 17: _SCHEMA_V17, 18: _SCHEMA_V18, 19: _SCHEMA_V19, 20: _SCHEMA_V20, 21: _SCHEMA_V21, 22: _SCHEMA_V22, 23: _SCHEMA_V23, 24: _SCHEMA_V24, 25: _SCHEMA_V25, 26: _SCHEMA_V26, 27: _SCHEMA_V27, 28: _SCHEMA_V28, 29: _SCHEMA_V29,
}

WEATHER_DEFAULTS: dict[str, Any] = {
    "enabled": 0, "channel_id": None, "ai_quips": 1, "thresholds": "25,100,300,750", "excluded": "[]",
    "livestream_channel_id": None, "rankup_bot_id": None, "rankup_channel_id": None,
    "last_temp": None, "last_temp_date": None,
}
WATCH_KINDS = ("pictures", "videos", "messages", "voice")   # what a watch can count, in any combination


def parse_kinds(kind: str) -> tuple[str, ...]:
    """The kinds a stored watch counts, in canonical order. Stored as one kind ("messages"), a comma separated set
    ("messages,voice"), or the older "all" (all four). Raises ValueError when empty or unknown."""
    parts = WATCH_KINDS if kind == "all" else tuple(p for p in str(kind).split(",") if p)
    if not parts or any(p not in WATCH_KINDS for p in parts):
        raise ValueError(f"unknown watch kind {kind!r}")
    return tuple(k for k in WATCH_KINDS if k in parts)


def join_kinds(kinds: Iterable[str]) -> str:
    """The stored form of a set of kinds: canonical order, and "all" when every kind is ticked."""
    found = parse_kinds(",".join(kinds))
    return "all" if len(found) == len(WATCH_KINDS) else ",".join(found)

# Columns /guild commands are allowed to change.
GUILD_EDITABLE = {
    "member_role_id",
    "officer_role_id",
    "officer_plus_role_id",
    "initiate_role_id",
    "daily_check_enabled",
    "applications_channel_id",
    "welcome_channel_id",
    "officer_channel_id",
    "ingame_link",
    "welcome_message",
    "panel_channel_id",
    "panel_message_id",
    "death_champion_role_id",
    "quest_champion_role_id",
    "honor_champion_role_id",
    "ladder_roles",
    "promotions_skipped_at",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _like(text: str) -> str:
    """A LIKE pattern matching `text` anywhere, with wildcards in the text taken literally."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class Database:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn

    @classmethod
    async def open(cls, path: str) -> "Database":
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        db = cls(conn)
        await db._migrate()
        return db

    async def close(self) -> None:
        await self.conn.close()

    async def _migrate(self) -> None:
        cur = await self.conn.execute("PRAGMA user_version")
        version = (await cur.fetchone())[0]
        for target in range(version + 1, SCHEMA_VERSION + 1):
            await self.conn.executescript(MIGRATIONS[target])
            await self.conn.execute(f"PRAGMA user_version = {target}")
            await self.conn.commit()

    async def _one(self, sql: str, params: Iterable[Any] = ()) -> Optional[aiosqlite.Row]:
        cur = await self.conn.execute(sql, tuple(params))
        return await cur.fetchone()

    async def _all(self, sql: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        cur = await self.conn.execute(sql, tuple(params))
        return list(await cur.fetchall())

    async def _run(self, sql: str, params: Iterable[Any] = ()) -> int:
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur.lastrowid or cur.rowcount

    async def _count(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run a write and return how many rows it changed."""
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur.rowcount

    # ---- settings ---------------------------------------------------------
    async def get_settings(self, server_id: int) -> dict[str, Any]:
        row = await self._one("SELECT * FROM settings WHERE server_id = ?", (server_id,))
        if row is None:
            return {"server_id": server_id, "audit_channel_id": None, "admin_role_id": None, "stats_channel_id": None}
        return dict(row)

    async def set_setting(self, server_id: int, key: str, value: Optional[int]) -> None:
        if key not in ("audit_channel_id", "admin_role_id", "stats_channel_id"):
            raise ValueError(f"unknown setting {key}")
        await self._run(
            f"INSERT INTO settings (server_id, {key}) VALUES (?, ?) "
            f"ON CONFLICT(server_id) DO UPDATE SET {key} = excluded.{key}",
            (server_id, value),
        )

    # ---- games ------------------------------------------------------------
    async def add_game(self, server_id: int, name: str, checker: str) -> int:
        if checker not in CHECKERS:
            raise ValueError(f"unknown checker {checker}")
        return await self._run(
            "INSERT INTO games (server_id, name, checker, join_fields, created_at) VALUES (?, ?, ?, ?, ?)",
            (server_id, name.strip(), checker, json.dumps(DEFAULT_JOIN_FIELDS[checker]), now()),
        )

    async def get_game(self, server_id: int, name: str) -> Optional[aiosqlite.Row]:
        return await self._one(
            "SELECT * FROM games WHERE server_id = ? AND name = ?", (server_id, name.strip())
        )

    async def get_game_by_id(self, game_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM games WHERE id = ?", (game_id,))

    async def list_games(self, server_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT g.*, (SELECT COUNT(*) FROM guilds WHERE game_id = g.id) AS guild_count "
            "FROM games g WHERE g.server_id = ? ORDER BY g.name",
            (server_id,),
        )

    async def update_game(self, game_id: int, name: Optional[str] = None, checker: Optional[str] = None) -> None:
        """Rename a game and/or change its checker. A new checker also resets the join form
        to that checker's fields and clears the game's guild links, whose format is per checker."""
        if name is not None:
            await self._run("UPDATE games SET name = ? WHERE id = ?", (name.strip(), game_id))
        if checker is not None:
            if checker not in CHECKERS:
                raise ValueError(f"unknown checker {checker}")
            await self._run(
                "UPDATE games SET checker = ?, join_fields = ? WHERE id = ?",
                (checker, json.dumps(DEFAULT_JOIN_FIELDS[checker]), game_id),
            )
            await self._run("UPDATE guilds SET ingame_link = NULL WHERE game_id = ?", (game_id,))

    async def count_linked_guilds_in_game(self, game_id: int) -> int:
        row = await self._one(
            "SELECT COUNT(*) FROM guilds WHERE game_id = ? AND ingame_link IS NOT NULL", (game_id,)
        )
        return row[0]

    async def count_guilds_in_game(self, game_id: int) -> int:
        row = await self._one("SELECT COUNT(*) FROM guilds WHERE game_id = ?", (game_id,))
        return row[0]

    async def remove_game(self, game_id: int) -> None:
        await self._run("DELETE FROM games WHERE id = ?", (game_id,))

    # ---- guilds -----------------------------------------------------------
    async def add_guild(
        self,
        server_id: int,
        game_id: int,
        name: str,
        member_role_id: int,
        officer_role_id: int,
        officer_plus_role_id: Optional[int] = None,
        initiate_role_id: Optional[int] = None,
    ) -> int:
        return await self._run(
            "INSERT INTO guilds (server_id, game_id, name, member_role_id, officer_role_id, "
            "officer_plus_role_id, initiate_role_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                server_id, game_id, name.strip(), member_role_id, officer_role_id,
                officer_plus_role_id, initiate_role_id, now(),
            ),
        )

    async def get_guild(self, server_id: int, name: str, game: Optional[str] = None) -> Optional[aiosqlite.Row]:
        """Look a guild up by name. Names are unique within a game, so pass `game` when the
        same name may exist in several; without it the oldest match is returned."""
        sql = (
            "SELECT gu.*, ga.name AS game_name, ga.checker AS checker FROM guilds gu "
            "JOIN games ga ON ga.id = gu.game_id WHERE gu.server_id = ? AND gu.name = ?"
        )
        params: list[Any] = [server_id, name.strip()]
        if game is not None:
            sql += " AND ga.name = ?"
            params.append(game.strip())
        return await self._one(sql + " ORDER BY gu.id", params)

    async def get_guild_by_id(self, guild_id: int) -> Optional[aiosqlite.Row]:
        return await self._one(
            "SELECT gu.*, ga.name AS game_name, ga.checker AS checker FROM guilds gu "
            "JOIN games ga ON ga.id = gu.game_id WHERE gu.id = ?",
            (guild_id,),
        )

    async def list_guilds(self, server_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT gu.*, ga.name AS game_name FROM guilds gu JOIN games ga ON ga.id = gu.game_id "
            "WHERE gu.server_id = ? ORDER BY ga.name, gu.name",
            (server_id,),
        )

    async def update_guild(self, guild_id: int, **fields: Any) -> None:
        unknown = set(fields) - GUILD_EDITABLE
        if unknown:
            raise ValueError(f"cannot edit {sorted(unknown)}")
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        await self._run(f"UPDATE guilds SET {sets} WHERE id = ?", (*fields.values(), guild_id))

    async def remove_guild(self, guild_id: int) -> None:
        await self._run("DELETE FROM guilds WHERE id = ?", (guild_id,))

    # ---- in-game roster snapshots -------------------------------------------
    async def get_snapshot(self, guild_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM roster_snapshots WHERE guild_id = ?", (guild_id,))

    async def save_snapshot(self, guild_id: int, link: str, entries: list[dict[str, Any]]) -> None:
        await self._run(
            "INSERT INTO roster_snapshots (guild_id, link, taken_at, entries) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET link = excluded.link, taken_at = excluded.taken_at, "
            "entries = excluded.entries",
            (guild_id, link, now(), json.dumps(entries)),
        )

    async def save_roster_changes(self, guild_id: int, day: str, arrivals: int, departures: int) -> None:
        await self._run(
            "INSERT INTO roster_changes (guild_id, day, arrivals, departures) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET day = excluded.day, arrivals = excluded.arrivals, "
            "departures = excluded.departures",
            (guild_id, day, arrivals, departures),
        )

    async def list_roster_changes(self, server_id: int, day: str) -> list[aiosqlite.Row]:
        """Guilds of a server whose roster check on `day` (Pacific) found anyone joining or leaving in game."""
        return await self._all(
            "SELECT rc.*, gu.name AS name, ga.name AS game_name FROM roster_changes rc "
            "JOIN guilds gu ON gu.id = rc.guild_id JOIN games ga ON ga.id = gu.game_id "
            "WHERE gu.server_id = ? AND rc.day = ? AND (rc.arrivals > 0 OR rc.departures > 0) "
            "ORDER BY ga.name, gu.name",
            (server_id, day),
        )

    # ---- weather report -------------------------------------------------------
    async def get_weather(self, server_id: int) -> dict[str, Any]:
        row = await self._one("SELECT * FROM weather WHERE server_id = ?", (server_id,))
        return dict(row) if row is not None else {"server_id": server_id, **WEATHER_DEFAULTS}

    async def set_weather(self, server_id: int, **fields: Any) -> None:
        unknown = set(fields) - WEATHER_DEFAULTS.keys()
        if unknown:
            raise ValueError(f"unknown weather settings {sorted(unknown)}")
        if not fields:
            return
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        sets = ", ".join(f"{k} = excluded.{k}" for k in fields)
        await self._run(
            f"INSERT INTO weather (server_id, {cols}) VALUES (?, {marks}) ON CONFLICT(server_id) DO UPDATE SET {sets}",
            (server_id, *fields.values()),
        )

    async def list_watches(self, server_id: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM weather_watches WHERE server_id = ? ORDER BY id", (server_id,))

    async def add_watch(self, server_id: int, target_id: int, kind: str) -> int:
        """Raises sqlite3.IntegrityError if that channel or category already has this watch."""
        kind = join_kinds(parse_kinds(kind))
        return await self._run(
            "INSERT INTO weather_watches (server_id, target_id, kind) VALUES (?, ?, ?)", (server_id, target_id, kind)
        )

    async def change_watch(self, server_id: int, watch_id: int, kind: str) -> int:
        """Change what a watch counts. Raises sqlite3.IntegrityError if its channel already has that kind."""
        kind = join_kinds(parse_kinds(kind))
        return await self._count(
            "UPDATE weather_watches SET kind = ? WHERE server_id = ? AND id = ?", (kind, server_id, watch_id)
        )

    async def remove_watch(self, server_id: int, watch_id: int) -> int:
        return await self._count("DELETE FROM weather_watches WHERE server_id = ? AND id = ?", (server_id, watch_id))

    # ---- voice time ---------------------------------------------------------------------
    async def open_voice(self, server_id: int, channel_id: int, user_id: int, at: str) -> int:
        return await self._run(
            "INSERT INTO voice_sessions (server_id, channel_id, user_id, started_at, last_seen) VALUES (?, ?, ?, ?, ?)",
            (server_id, channel_id, user_id, at, at),
        )

    async def close_voice(self, server_id: int, user_id: int, at: str) -> int:
        """End whatever stay this person has open in this server."""
        return await self._count(
            "UPDATE voice_sessions SET ended_at = ?, last_seen = ? WHERE server_id = ? AND user_id = ? AND ended_at IS NULL",
            (at, at, server_id, user_id),
        )

    async def end_voice_session(self, session_id: int, at: str) -> None:
        await self._run("UPDATE voice_sessions SET ended_at = ? WHERE id = ?", (at, session_id))

    async def open_voice_sessions(self, server_id: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM voice_sessions WHERE server_id = ? AND ended_at IS NULL", (server_id,))

    async def touch_voice(self, at: str) -> None:
        """Mark every open stay as still going at `at` (all servers)."""
        await self._run("UPDATE voice_sessions SET last_seen = ? WHERE ended_at IS NULL", (at,))

    async def voice_sessions_between(self, server_id: int, start: str, end: str) -> list[aiosqlite.Row]:
        """Stays that overlap [start, end): open ones included."""
        return await self._all(
            "SELECT * FROM voice_sessions WHERE server_id = ? AND started_at < ? AND (ended_at IS NULL OR ended_at > ?)",
            (server_id, end, start),
        )

    async def prune_voice(self, before: str) -> int:
        return await self._count("DELETE FROM voice_sessions WHERE ended_at IS NOT NULL AND ended_at < ?", (before,))

    async def new_guild_members(self, server_id: int, start: str, end: str) -> list[aiosqlite.Row]:
        """Players approved or added by an officer between two UTC ISO times, counted per guild.
        /linkname (source "self") is left out: those players already held the guild's role."""
        return await self._all(
            "SELECT gu.name AS name, ga.name AS game_name, COUNT(*) AS joined FROM members m "
            "JOIN guilds gu ON gu.id = m.guild_id JOIN games ga ON ga.id = gu.game_id "
            "WHERE m.server_id = ? AND m.source IN ('application', 'manual') AND m.added_at >= ? AND m.added_at < ? "
            "GROUP BY m.guild_id ORDER BY joined DESC, ga.name, gu.name",
            (server_id, start, end),
        )

    # ---- level 60 -------------------------------------------------------------
    async def get_level_scan(self, guild_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM level_scans WHERE guild_id = ?", (guild_id,))

    async def save_level_scan(self, guild_id: int, link: str, levels: dict[str, int]) -> None:
        await self._run(
            "INSERT INTO level_scans (guild_id, link, taken_at, levels) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET link = excluded.link, taken_at = excluded.taken_at, "
            "levels = excluded.levels",
            (guild_id, link, now(), json.dumps(levels)),
        )

    async def get_level60(self, guild_id: int, char_key: str) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM level60 WHERE guild_id = ? AND char_key = ?", (guild_id, char_key))

    async def add_level60(
        self, guild_id: int, char_key: str, ingame_name: str, deaths: int, quests: Optional[int],
        bg_known: bool, user_id: Optional[int], is_alt: bool, info: dict[str, Any],
        honorable_kills: Optional[int] = None,
    ) -> Optional[int]:
        """Record a character reaching 60. Returns the new row id, or None if it is already recorded."""
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO level60 (guild_id, char_key, ingame_name, deaths, quests, bg_known, user_id, "
            "is_alt, info, reached_at, honorable_kills) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, char_key, ingame_name, deaths, quests, int(bg_known), user_id, int(is_alt), json.dumps(info), now(),
             honorable_kills),
        )
        await self.conn.commit()
        return cur.lastrowid if cur.rowcount else None

    async def level60_board(self, guild_id: int) -> list[aiosqlite.Row]:
        """Everyone who reached 60, fewest deaths first. Equal deaths: whoever got there first ranks higher."""
        return await self._all(
            "SELECT * FROM level60 WHERE guild_id = ? ORDER BY deaths ASC, reached_at ASC, id ASC", (guild_id,)
        )

    async def level60_quest_board(self, guild_id: int) -> list[aiosqlite.Row]:
        """Everyone who reached 60 with a known quest count, most quests first. Equal counts: first to 60 ranks higher."""
        return await self._all(
            "SELECT * FROM level60 WHERE guild_id = ? AND quests IS NOT NULL ORDER BY quests DESC, reached_at ASC, id ASC",
            (guild_id,),
        )

    async def level60_honor_board(self, guild_id: int) -> list[aiosqlite.Row]:
        """Everyone who reached 60 with a known honorable-kill count, most kills first. Equal: first to 60 ranks higher."""
        return await self._all(
            "SELECT * FROM level60 WHERE guild_id = ? AND honorable_kills IS NOT NULL "
            "ORDER BY honorable_kills DESC, reached_at ASC, id ASC",
            (guild_id,),
        )

    async def unannounced_level60(self, guild_id: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM level60 WHERE guild_id = ? AND announced = 0 ORDER BY id", (guild_id,))

    async def mark_level60_announced(self, row_id: int) -> None:
        await self._run("UPDATE level60 SET announced = 1 WHERE id = ?", (row_id,))

    # ---- events ---------------------------------------------------------------
    _EVENT_SELECT = (
        "SELECT e.*, gu.name AS guild_name, gu.welcome_channel_id, ga.name AS game_name FROM events e "
        "JOIN guilds gu ON gu.id = e.guild_id JOIN games ga ON ga.id = gu.game_id "
    )

    async def add_event(
        self, server_id: int, guild_id: int, name: str, stats: list[str], reward: Optional[str], created_by: int,
        sponsor: Optional[str] = None, ends_at: Optional[str] = None,
    ) -> int:
        """`sponsor` is the sponsor's in-game name, stored as text so it is shown even if they later leave.
        `ends_at` is a UTC ISO time in the same format as now(), so it compares as text."""
        return await self._run(
            "INSERT INTO events (server_id, guild_id, name, stats, reward, sponsor, ends_at, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (server_id, guild_id, name.strip(), json.dumps(stats), reward, sponsor, ends_at, created_by, now()),
        )

    async def get_event(self, event_id: int) -> Optional[aiosqlite.Row]:
        return await self._one(self._EVENT_SELECT + "WHERE e.id = ?", (event_id,))

    async def find_open_event(self, server_id: int, name: str) -> Optional[aiosqlite.Row]:
        """The event with this name that hasn't ended (names are unique among those)."""
        return await self._one(
            self._EVENT_SELECT + "WHERE e.server_id = ? AND e.name = ? COLLATE NOCASE AND e.status != 'ended'",
            (server_id, name.strip()),
        )

    async def list_open_events(self, server_id: int, statuses: Iterable[str] = ("created", "running")) -> list[aiosqlite.Row]:
        wanted = tuple(statuses)
        marks = ", ".join("?" for _ in wanted)
        return await self._all(
            self._EVENT_SELECT + f"WHERE e.server_id = ? AND e.status IN ({marks}) ORDER BY e.name COLLATE NOCASE",
            (server_id, *wanted),
        )

    async def running_events(self) -> list[aiosqlite.Row]:
        """Every running event on every server, for the refresh loop."""
        return await self._all(self._EVENT_SELECT + "WHERE e.status = 'running' ORDER BY e.guild_id, e.id")

    async def due_events(self, at: Optional[str] = None) -> list[aiosqlite.Row]:
        """Running events whose end time has passed."""
        return await self._all(
            self._EVENT_SELECT + "WHERE e.status = 'running' AND e.ends_at IS NOT NULL AND e.ends_at <= ? ORDER BY e.ends_at",
            (at or now(),),
        )

    async def set_event_end(self, event_id: int, ends_at: str) -> int:
        return await self._count(
            "UPDATE events SET ends_at = ? WHERE id = ? AND status != 'ended'", (ends_at, event_id)
        )

    async def delete_event(self, event_id: int) -> int:
        return await self._count("DELETE FROM events WHERE id = ?", (event_id,))

    async def _write_progress(self, event_id: int, values: dict[str, tuple[str, dict[str, int]]]) -> None:
        for key, (name, stats) in values.items():
            data = json.dumps(stats)
            await self.conn.execute(
                "INSERT INTO event_progress (event_id, char_key, ingame_name, start, latest) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (event_id, char_key) DO UPDATE SET latest = excluded.latest, ingame_name = excluded.ingame_name",
                (event_id, key, name, data, data),
            )

    async def start_event(self, event_id: int, link: str, values: dict[str, tuple[str, dict[str, int]]]) -> bool:
        """Mark a created event running and store everyone's starting totals. False if it wasn't waiting to start."""
        cur = await self.conn.execute(
            "UPDATE events SET status = 'running', link = ?, started_at = ?, refreshed_at = ? "
            "WHERE id = ? AND status = 'created'",
            (link, now(), now(), event_id),
        )
        if cur.rowcount != 1:
            await self.conn.commit()
            return False
        await self._write_progress(event_id, values)
        await self.conn.commit()
        return True

    async def save_event_progress(self, event_id: int, values: dict[str, tuple[str, dict[str, int]]]) -> bool:
        """Store the latest totals. A character seen for the first time gets them as its starting totals too.
        Does nothing (False) once the event is no longer running."""
        row = await self._one("SELECT status FROM events WHERE id = ?", (event_id,))
        if row is None or row["status"] != "running":
            return False
        await self._write_progress(event_id, values)
        await self.conn.execute("UPDATE events SET refreshed_at = ? WHERE id = ?", (now(), event_id))
        await self.conn.commit()
        return True

    async def end_event(self, event_id: int) -> bool:
        return await self._count(
            "UPDATE events SET status = 'ended', ended_at = ? WHERE id = ? AND status = 'running'", (now(), event_id)
        ) == 1

    async def event_progress(self, event_id: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM event_progress WHERE event_id = ?", (event_id,))

    # ---- rank ladder ----------------------------------------------------------
    async def get_ladder(self, guild_id: int, char_key: str) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM ladder WHERE guild_id = ? AND char_key = ?", (guild_id, char_key))

    async def ladder_rows(self, guild_id: int) -> dict[str, aiosqlite.Row]:
        rows = await self._all("SELECT * FROM ladder WHERE guild_id = ?", (guild_id,))
        return {r["char_key"]: r for r in rows}

    async def _ensure_ladder(self, guild_id: int, char_key: str, ingame_name: str) -> None:
        await self.conn.execute(
            "INSERT INTO ladder (guild_id, char_key, ingame_name) VALUES (?, ?, ?) "
            "ON CONFLICT (guild_id, char_key) DO UPDATE SET ingame_name = excluded.ingame_name",
            (guild_id, char_key, ingame_name),
        )

    async def _write_rank(
        self, guild_id: int, char_key: str, ingame_name: str, new_rank: int, reason: str, by_user: Optional[int],
        promoted: bool = False, at: Optional[str] = None,
    ) -> None:
        at = at or now()
        await self._ensure_ladder(guild_id, char_key, ingame_name)
        row = await self._one("SELECT rank FROM ladder WHERE guild_id = ? AND char_key = ?", (guild_id, char_key))
        old = row["rank"] if row else 1
        # A Saturday promotion or inactivity drop also records when, for the one-change-per-week rule.
        stamp = {"promote": ", promoted_at = ?", "demote": ", demoted_at = ?"}.get(reason, "") if promoted else ""
        await self.conn.execute(
            "UPDATE ladder SET rank = ?, rank_since = ?" + stamp + " WHERE guild_id = ? AND char_key = ?",
            (new_rank, at, *((at,) if stamp else ()), guild_id, char_key),
        )
        await self.conn.execute(
            "INSERT INTO ladder_history (guild_id, char_key, ingame_name, old_rank, new_rank, reason, by_user, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, char_key, ingame_name, old, new_rank, reason, by_user, at),
        )

    async def set_ladder_rank(
        self, guild_id: int, char_key: str, ingame_name: str, new_rank: int, reason: str, by_user: Optional[int],
    ) -> None:
        """A manual rank change (/ladder set). It isn't a Saturday promotion, so `promoted_at` stays as it was."""
        await self._write_rank(guild_id, char_key, ingame_name, new_rank, reason, by_user)
        await self.conn.commit()

    async def set_ladder_skip(self, guild_id: int, char_key: str, ingame_name: str, at: Optional[str]) -> None:
        """Block this week's Saturday promotion (`at` = now) or lift the block (None)."""
        await self._ensure_ladder(guild_id, char_key, ingame_name)
        await self.conn.execute(
            "UPDATE ladder SET skip_week = ? WHERE guild_id = ? AND char_key = ?", (at, guild_id, char_key)
        )
        await self.conn.commit()

    async def set_ladder_inactive(self, guild_id: int, char_key: str, ingame_name: str, at: Optional[str]) -> None:
        """Mark a character inactive from now (`at`, UTC) or clear the mark (None)."""
        await self._ensure_ladder(guild_id, char_key, ingame_name)
        await self.conn.execute(
            "UPDATE ladder SET inactive_since = ? WHERE guild_id = ? AND char_key = ?", (at, guild_id, char_key)
        )
        await self.conn.commit()

    async def add_events_led(self, guild_id: int, char_key: str, ingame_name: str, delta: int) -> int:
        """Change a character's events-led count (never below 0) and return the new count."""
        await self._ensure_ladder(guild_id, char_key, ingame_name)
        await self.conn.execute(
            "UPDATE ladder SET events_led = MAX(0, events_led + ?) WHERE guild_id = ? AND char_key = ?",
            (delta, guild_id, char_key),
        )
        await self.conn.commit()
        row = await self.get_ladder(guild_id, char_key)
        return row["events_led"]

    async def apply_ladder(
        self, guild_id: int, imports: list[dict[str, Any]], changes: list[tuple[str, str, int, str]],
        by_user: Optional[int],
    ) -> None:
        """One Saturday update, in one transaction: the imported values for every roster character
        (dicts with key, name, class_name, attendance, last_seen, joined, and optionally imported_at when an
        earlier import is being reused), then the rank changes as (key, name, new rank, reason). "promote" sets
        `promoted_at` and "demote" sets `demoted_at`. Returns the run's time (its `ladder_runs` row exists when
        anything changed). Microsecond precision, so two runs never share a time (`at` identifies a run)."""
        at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        try:
            for i in imports:
                await self._ensure_ladder(guild_id, i["key"], i["name"])
                await self.conn.execute(
                    "UPDATE ladder SET class_name = COALESCE(?, class_name), attendance = ?, last_seen = ?, "
                    "joined = ?, imported_at = ? WHERE guild_id = ? AND char_key = ?",
                    (i.get("class_name") or None, i.get("attendance"), i.get("last_seen"), i.get("joined"),
                     i.get("imported_at", at), guild_id, i["key"]),
                )
            for key, name, new_rank, reason in changes:
                await self._write_rank(guild_id, key, name, new_rank, reason, by_user, promoted=reason in ("promote", "demote"), at=at)
            if changes:
                await self.conn.execute(
                    "INSERT INTO ladder_runs (guild_id, at, by_user) VALUES (?, ?, ?)", (guild_id, at, by_user))
            await self.conn.commit()
        except Exception:
            await self.conn.rollback()
            raise
        return at

    async def set_run_posts(self, guild_id: int, at: str, channel_id: int, message_ids: list[int]) -> None:
        """Remember the promotion post of the run at `at`, so voiding the run can delete it."""
        await self._run("UPDATE ladder_runs SET channel_id = ?, message_ids = ? WHERE guild_id = ? AND at = ?",
                        (channel_id, ",".join(str(m) for m in message_ids), guild_id, at))

    async def save_pending(self, guild_id: int, csv: bytes, filename: Optional[str], user_id: int,
                           uploaded_at: str, run_at: str) -> None:
        """Hold a CSV until `run_at` (replaces an earlier one)."""
        await self._run(
            "INSERT OR REPLACE INTO ladder_pending (guild_id, csv, filename, uploaded_by, uploaded_at, run_at, attempts, next_try_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, NULL)", (guild_id, csv, filename, user_id, uploaded_at, run_at))

    async def get_pending(self, guild_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM ladder_pending WHERE guild_id = ?", (guild_id,))

    async def clear_pending(self, guild_id: int) -> None:
        await self._run("DELETE FROM ladder_pending WHERE guild_id = ?", (guild_id,))

    async def all_pending(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM ladder_pending")

    async def pending_failed(self, guild_id: int, attempts: int, next_try_at: Optional[str]) -> None:
        await self._run("UPDATE ladder_pending SET attempts = ?, next_try_at = ? WHERE guild_id = ?",
                        (attempts, next_try_at, guild_id))

    async def list_ladder_runs(self, guild_id: int, limit: int = 5) -> list[aiosqlite.Row]:
        """The latest applied Saturday updates, newest first, with how many promotions, drops and resets each made."""
        return await self._all(
            "SELECT r.*, "
            "(SELECT COUNT(*) FROM ladder_history h WHERE h.guild_id = r.guild_id AND h.at = r.at AND h.reason = 'promote') AS promotions, "
            "(SELECT COUNT(*) FROM ladder_history h WHERE h.guild_id = r.guild_id AND h.at = r.at AND h.reason = 'demote') AS drops, "
            "(SELECT COUNT(*) FROM ladder_history h WHERE h.guild_id = r.guild_id AND h.at = r.at AND h.reason = 'reset') AS resets "
            "FROM ladder_runs r WHERE r.guild_id = ? ORDER BY r.id DESC LIMIT ?", (guild_id, limit))

    async def void_ladder_run(self, guild_id: int, at: str, by_user: Optional[int]) -> dict[str, Any]:
        """Void the latest applied Saturday update (only the latest not yet voided, so later runs never build on a
        voided one). Each character it changed goes back to the rank it had, and its promotion and drop marks go
        back to what they were, so the next update can promote it again. A character whose rank has changed
        since (by hand, or by a later update) is left alone. Raises ValueError when the run can't be voided.
        Returns {"reverted": [(key, name, from, to)], "skipped": [name], "channel_id", "message_ids"}."""
        run = await self._one("SELECT * FROM ladder_runs WHERE guild_id = ? AND at = ?", (guild_id, at))
        if run is None:
            raise ValueError("That Saturday update isn't on record.")
        if run["voided_at"]:
            raise ValueError("That Saturday update was already voided.")
        latest = await self._one(
            "SELECT at FROM ladder_runs WHERE guild_id = ? AND voided_at IS NULL ORDER BY id DESC LIMIT 1", (guild_id,))
        if latest["at"] != at:
            raise ValueError("Only the latest Saturday update can be voided. Void the newer one first.")
        rows = await self._all(
            "SELECT * FROM ladder_history WHERE guild_id = ? AND at = ? AND reason IN ('promote', 'demote', 'reset') "
            "ORDER BY id", (guild_id, at))
        changed: dict[str, list] = {}
        for r in rows:
            changed.setdefault(r["char_key"], []).append(r)
        stamp, reverted, skipped = now(), [], []
        try:
            for key, group in changed.items():
                first, last = group[0], group[-1]
                cur = await self._one("SELECT rank FROM ladder WHERE guild_id = ? AND char_key = ?", (guild_id, key))
                if cur is None or cur["rank"] != last["new_rank"]:
                    skipped.append(first["ingame_name"])
                    continue

                async def before(extra: str = ""):
                    row = await self._one(
                        "SELECT at FROM ladder_history WHERE guild_id = ? AND char_key = ? AND at < ? " + extra +
                        "ORDER BY id DESC LIMIT 1", (guild_id, key, at))
                    return row["at"] if row else None
                await self.conn.execute(
                    "UPDATE ladder SET rank = ?, rank_since = ?, promoted_at = ?, demoted_at = ? "
                    "WHERE guild_id = ? AND char_key = ?",
                    (first["old_rank"], await before(), await before("AND reason = 'promote' "),
                     await before("AND reason = 'demote' "), guild_id, key))
                await self.conn.execute(
                    "INSERT INTO ladder_history (guild_id, char_key, ingame_name, old_rank, new_rank, reason, by_user, at) "
                    "VALUES (?, ?, ?, ?, ?, 'void', ?, ?)",
                    (guild_id, key, first["ingame_name"], last["new_rank"], first["old_rank"], by_user, stamp))
                reverted.append((key, first["ingame_name"], last["new_rank"], first["old_rank"]))
            await self.conn.execute(
                "UPDATE ladder_runs SET voided_at = ?, voided_by = ? WHERE id = ?", (stamp, by_user, run["id"]))
            await self.conn.commit()
        except Exception:
            await self.conn.rollback()
            raise
        ids = [int(m) for m in (run["message_ids"] or "").split(",") if m]
        return {"reverted": reverted, "skipped": skipped, "channel_id": run["channel_id"], "message_ids": ids}

    async def ladder_history(self, guild_id: int, char_key: str, limit: int = 3) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM ladder_history WHERE guild_id = ? AND char_key = ? ORDER BY id DESC LIMIT ?",
            (guild_id, char_key, limit),
        )

    # ---- officers ---------------------------------------------------------
    async def get_officer(self, guild_id: int, user_id: int) -> Optional[aiosqlite.Row]:
        return await self._one(
            "SELECT * FROM officers WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )

    async def list_officers(self, guild_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM officers WHERE guild_id = ? ORDER BY level DESC, added_at", (guild_id,)
        )

    async def set_officer(self, server_id: int, guild_id: int, user_id: int, level: str, added_by: int) -> None:
        """Insert an officer, or change the level of an existing one."""
        await self._run(
            "INSERT INTO officers (server_id, guild_id, user_id, level, added_by, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET level = excluded.level",
            (server_id, guild_id, user_id, level, added_by, now()),
        )

    async def remove_officer(self, guild_id: int, user_id: int) -> None:
        await self._run("DELETE FROM officers WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))

    # ---- members ----------------------------------------------------------
    async def list_member_ids(self, guild_id: int) -> list[int]:
        rows = await self._all("SELECT user_id FROM members WHERE guild_id = ?", (guild_id,))
        return [r["user_id"] for r in rows]

    async def count_members(self, guild_id: int) -> int:
        row = await self._one("SELECT COUNT(*) FROM members WHERE guild_id = ?", (guild_id,))
        return row[0]

    async def get_member(self, guild_id: int, user_id: int) -> Optional[aiosqlite.Row]:
        return await self._one(
            "SELECT * FROM members WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )

    async def add_member(
        self,
        server_id: int,
        guild_id: int,
        user_id: int,
        ingame_name: str,
        extra: dict[str, Any],
        source: str,
        added_by: Optional[int],
    ) -> None:
        """Insert a roster entry, or replace the in-game details of an existing one."""
        await self._run(
            "INSERT INTO members (server_id, guild_id, user_id, ingame_name, extra, source, added_by, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET ingame_name = excluded.ingame_name, "
            "extra = excluded.extra, source = excluded.source, added_by = excluded.added_by, "
            "added_at = excluded.added_at",
            (server_id, guild_id, user_id, ingame_name, json.dumps(extra), source, added_by, now()),
        )

    async def remove_member(self, guild_id: int, user_id: int) -> int:
        # Alts hang off the main's registration, so they go with it.
        await self._count("DELETE FROM alts WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
        return await self._count("DELETE FROM members WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))

    # ---- alts ---------------------------------------------------------------
    async def add_alt(
        self, server_id: int, guild_id: int, user_id: int, ingame_name: str, extra: dict[str, Any], added_by: Optional[int]
    ) -> None:
        await self._run(
            "INSERT INTO alts (server_id, guild_id, user_id, ingame_name, extra, added_by, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (server_id, guild_id, user_id, ingame_name, json.dumps(extra), added_by, now()),
        )

    async def get_alt(self, guild_id: int, ingame_name: str) -> Optional[aiosqlite.Row]:
        """An alt by in-game name (names are unique within a guild, ignoring case)."""
        return await self._one("SELECT * FROM alts WHERE guild_id = ? AND ingame_name = ?", (guild_id, ingame_name))

    async def alts_of_member(self, guild_id: int, user_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM alts WHERE guild_id = ? AND user_id = ? ORDER BY ingame_name", (guild_id, user_id)
        )

    async def list_alts(self, guild_id: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM alts WHERE guild_id = ? ORDER BY ingame_name", (guild_id,))

    async def remove_alt(self, guild_id: int, ingame_name: str) -> int:
        return await self._count("DELETE FROM alts WHERE guild_id = ? AND ingame_name = ?", (guild_id, ingame_name))

    async def alts_of_user(self, server_id: int, user_id: int) -> list[aiosqlite.Row]:
        """Every alt a user has on a server, with guild and game names."""
        return await self._all(
            "SELECT a.*, gu.name AS guild_name, ga.name AS game_name FROM alts a "
            "JOIN guilds gu ON gu.id = a.guild_id JOIN games ga ON ga.id = gu.game_id "
            "WHERE a.server_id = ? AND a.user_id = ? ORDER BY ga.name, gu.name, a.ingame_name",
            (server_id, user_id),
        )

    async def memberships_in_game(self, game_id: int, user_id: int) -> list[aiosqlite.Row]:
        """Every guild of one game the user is registered in (used for the one-guild-per-game rule)."""
        return await self._all(
            "SELECT m.*, gu.name AS guild_name, gu.member_role_id, gu.officer_channel_id FROM members m "
            "JOIN guilds gu ON gu.id = m.guild_id WHERE gu.game_id = ? AND m.user_id = ?",
            (game_id, user_id),
        )

    async def list_members(self, guild_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM members WHERE guild_id = ? ORDER BY ingame_name COLLATE NOCASE", (guild_id,)
        )

    async def update_member(self, guild_id: int, user_id: int, ingame_name: str, extra: dict[str, Any]) -> int:
        return await self._count(
            "UPDATE members SET ingame_name = ?, extra = ? WHERE guild_id = ? AND user_id = ?",
            (ingame_name, json.dumps(extra), guild_id, user_id),
        )

    async def memberships_of_user(self, server_id: int, user_id: int) -> list[aiosqlite.Row]:
        """Every roster entry a user has, with guild and game details."""
        return await self._all(
            "SELECT m.*, gu.name AS guild_name, gu.member_role_id, gu.officer_channel_id, "
            "ga.name AS game_name FROM members m JOIN guilds gu ON gu.id = m.guild_id "
            "JOIN games ga ON ga.id = gu.game_id WHERE m.server_id = ? AND m.user_id = ? "
            "ORDER BY ga.name, gu.name",
            (server_id, user_id),
        )

    async def search_members(self, server_id: int, text: str) -> list[aiosqlite.Row]:
        """Roster entries whose in-game name contains `text` (case-insensitive), with guild and game."""
        return await self._all(
            "SELECT m.*, gu.name AS guild_name, gu.member_role_id, gu.officer_channel_id, "
            "ga.name AS game_name FROM members m JOIN guilds gu ON gu.id = m.guild_id "
            "JOIN games ga ON ga.id = gu.game_id WHERE m.server_id = ? AND m.ingame_name LIKE ? ESCAPE '\\' "
            "ORDER BY ga.name, gu.name, m.ingame_name COLLATE NOCASE",
            (server_id, _like(text)),
        )

    async def search_alts(self, server_id: int, text: str) -> list[aiosqlite.Row]:
        """Alts whose in-game name contains `text`, with guild and game names."""
        return await self._all(
            "SELECT a.*, gu.name AS guild_name, ga.name AS game_name FROM alts a "
            "JOIN guilds gu ON gu.id = a.guild_id JOIN games ga ON ga.id = gu.game_id "
            "WHERE a.server_id = ? AND a.ingame_name LIKE ? ESCAPE '\\' "
            "ORDER BY ga.name, gu.name, a.ingame_name COLLATE NOCASE",
            (server_id, _like(text)),
        )

    async def officer_posts_of_user(self, server_id: int, user_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT o.*, gu.name AS guild_name, ga.name AS game_name FROM officers o "
            "JOIN guilds gu ON gu.id = o.guild_id JOIN games ga ON ga.id = gu.game_id "
            "WHERE o.server_id = ? AND o.user_id = ?",
            (server_id, user_id),
        )

    # ---- applications -------------------------------------------------------
    async def create_application(
        self, server_id: int, guild_id: int, user_id: int, details: list[dict], api_result: Optional[dict] = None
    ) -> int:
        return await self._run(
            "INSERT INTO applications (server_id, guild_id, user_id, details, api_result, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (server_id, guild_id, user_id, json.dumps(details), json.dumps(api_result) if api_result else None, now()),
        )

    async def get_application(self, app_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM applications WHERE id = ?", (app_id,))

    async def get_pending_application(self, guild_id: int, user_id: int) -> Optional[aiosqlite.Row]:
        return await self._one(
            "SELECT * FROM applications WHERE guild_id = ? AND user_id = ? AND status = 'pending'",
            (guild_id, user_id),
        )

    async def pending_applications_of_user(self, server_id: int, user_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT a.*, gu.name AS guild_name FROM applications a JOIN guilds gu ON gu.id = a.guild_id "
            "WHERE a.server_id = ? AND a.user_id = ? AND a.status = 'pending'",
            (server_id, user_id),
        )

    async def set_application_message(self, app_id: int, channel_id: int, message_id: int) -> None:
        await self._run(
            "UPDATE applications SET channel_id = ?, message_id = ? WHERE id = ?", (channel_id, message_id, app_id)
        )

    async def delete_application(self, app_id: int) -> None:
        await self._run("DELETE FROM applications WHERE id = ?", (app_id,))

    async def decide_application(
        self, app_id: int, status: str, decided_by: Optional[int], reason: Optional[str] = None
    ) -> bool:
        """Move a pending application to a final status. Returns False if someone else
        already decided it, so two officers clicking at once can't both act."""
        changed = await self._count(
            "UPDATE applications SET status = ?, decided_by = ?, reason = ?, decided_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, decided_by, reason, now(), app_id),
        )
        return changed == 1

    async def applications_needing_reminder(self, created_before: str) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM applications WHERE status = 'pending' AND reminder_sent_at IS NULL "
            "AND created_at <= ? ORDER BY created_at",
            (created_before,),
        )

    async def set_reminder_message(self, app_id: int, message_id: int) -> None:
        await self._run("UPDATE applications SET reminder_message_id = ? WHERE id = ?", (message_id, app_id))

    async def mark_reminder_sent(self, app_id: int) -> None:
        await self._run("UPDATE applications SET reminder_sent_at = ? WHERE id = ?", (now(), app_id))

    # ---- audit ------------------------------------------------------------
    async def add_audit(
        self, server_id: int, actor_id: Optional[int], action: str, target: str = "", details: str = ""
    ) -> int:
        return await self._run(
            "INSERT INTO audit_log (server_id, actor_id, action, target, details, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (server_id, actor_id, action, target, details, now()),
        )

    async def recent_audit(self, server_id: int, limit: int = 20) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM audit_log WHERE server_id = ? ORDER BY id DESC LIMIT ?", (server_id, limit)
        )

    async def audit_page(self, server_id: int, limit: int, offset: int = 0, action: Optional[str] = None) -> list[aiosqlite.Row]:
        """A page of the audit log, newest first, optionally only one action."""
        return await self._all(
            "SELECT * FROM audit_log WHERE server_id = ? AND (? IS NULL OR action = ?) ORDER BY id DESC LIMIT ? OFFSET ?",
            (server_id, action, action, limit, offset),
        )

    async def audit_count(self, server_id: int, action: Optional[str] = None) -> int:
        row = await self._one(
            "SELECT COUNT(*) FROM audit_log WHERE server_id = ? AND (? IS NULL OR action = ?)", (server_id, action, action)
        )
        return row[0]

    async def audit_actions(self, server_id: int) -> list[str]:
        rows = await self._all("SELECT DISTINCT action FROM audit_log WHERE server_id = ? ORDER BY action", (server_id,))
        return [r[0] for r in rows]
