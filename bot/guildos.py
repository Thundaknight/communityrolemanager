"""Reading the GuildOS addon's Roster export (CSV).

Only three columns are used: Name ("First Surname", matched to the Battle.net roster), Attendance% and
LastSeen. Class is kept for display. An empty LastSeen means the addon hasn't seen the character, which is
"unknown", never "inactive".
"""
from __future__ import annotations

import csv
import datetime
import io
from dataclasses import dataclass
from typing import Optional

from .checkers import normalize_name

MAX_BYTES = 2_000_000
REQUIRED = ("Name", "Attendance%", "LastSeen")


class ImportError_(ValueError):
    """The file can't be used. The text is shown to the officer who uploaded it."""


@dataclass
class GuildOSRow:
    name: str
    class_name: str = ""
    attendance: Optional[float] = None
    last_seen: Optional[datetime.date] = None


def _date(text: str) -> Optional[datetime.date]:
    text = (text or "").strip().lstrip("~").strip()
    if not text:
        return None
    try:
        return datetime.date.fromisoformat(text[:10])
    except ValueError:
        return None


def _percent(text: str) -> Optional[float]:
    text = (text or "").strip().rstrip("%").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if 0 <= value <= 100 else None


def parse_roster(data: bytes) -> dict[str, GuildOSRow]:
    """Rows keyed by normalized name. Raises ImportError_ when the file isn't a GuildOS Roster export."""
    if len(data) > MAX_BYTES:
        raise ImportError_("That file is too big for a GuildOS roster export.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportError_("That file isn't UTF-8 text. Upload the Roster CSV exported by GuildOS.")
    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip() for h in reader.fieldnames or []]
    missing = [c for c in REQUIRED if c not in headers]
    if missing:
        raise ImportError_(
            "That doesn't look like the GuildOS **Roster** export: no "
            + ", ".join(f"`{c}`" for c in missing) + " column. (The Attendance export isn't needed.)"
        )
    rows: dict[str, GuildOSRow] = {}
    for raw in reader:
        row = {(k or "").strip(): (v or "") for k, v in raw.items()}
        name = row.get("Name", "").strip()
        if not name:
            continue
        rows[normalize_name(name)] = GuildOSRow(
            name=name,
            class_name=row.get("Class", "").strip().title(),
            attendance=_percent(row.get("Attendance%", "")),
            last_seen=_date(row.get("LastSeen", "")),
        )
    if not rows:
        raise ImportError_("That CSV has no characters in it.")
    return rows
