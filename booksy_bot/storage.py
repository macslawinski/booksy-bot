"""SQLite state: monitors and the slots seen in the last check (to notify only about newly appeared slots)."""
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import NamedTuple

DAY_END = 24 * 60

# The tables as they were at user_version 1; later changes are steps in MIGRATIONS (a new file runs them all).
SCHEMA = """
create table if not exists monitor(
    id integer primary key,
    chat_id integer not null,
    business_id integer not null,
    business_name text not null,
    business_url text not null,
    variant_id integer not null,
    service_name text not null,
    staffer_id integer not null default -1,
    days integer not null default 14,         -- rolling window from today, used when date_from is null
    active integer not null default 1,
    checked_at text,
    created_at text not null default current_timestamp
);
create table if not exists current_slot(
    monitor_id integer not null references monitor(id),
    slot text not null,
    primary key (monitor_id, slot)
);
create table if not exists booking_attempt(   -- one booking per salon and start time, ever (no double booking)
    business_id integer not null,
    slot text not null,                       -- ISO start, Europe/Warsaw
    status text not null,                     -- pending / confirmed / failed / unknown / cancelled
    appointment_uid text,
    updated_at text not null default current_timestamp,
    primary key (business_id, slot)
);
create table if not exists user(              -- friends (joined with BOT_PASSWORD); the owner only after their own /token
    chat_id integer primary key,
    name text not null default '',
    token text,                               -- their own Booksy X-Access-Token (one account per person: Booksy terms)
    fingerprint text not null,                -- their own X-Fingerprint, so accounts do not share one device id
    token_set_at text,                        -- UTC; to learn how long a Booksy token lives
    created_at text not null default current_timestamp
);
create table if not exists blocked(           -- strangers locked out after too many wrong bot passwords
    chat_id integer primary key,
    created_at text not null default current_timestamp
);
create table if not exists join_attempt(      -- strangers asked for the bot password (in the DB: a restart gives no new tries)
    chat_id integer primary key,
    tries_left integer not null
);
"""
# Columns added before migrations were numbered; only `_before_versioning` reads this (FROZEN).
# A new column = a new step appended to MIGRATIONS, never an entry here: databases at user_version >= 1 skip this list.
NEW_COLUMNS = {
    "date_from": "text",                                  # fixed window (ISO dates), null = rolling `days`
    "date_to": "text",
    "time_from": "integer not null default 0",            # slot start, minutes after midnight, inclusive
    "time_to": f"integer not null default {DAY_END}",
    "autobook": "integer not null default 0",             # 1 = book the first free slot without asking
}


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in db.execute(f"pragma table_info({table})")}


def _before_versioning(db: sqlite3.Connection) -> None:
    """Everything added before user_version was used; checks each column, so it is safe on any older file."""
    cols = _columns(db, "monitor")
    for name, ddl in NEW_COLUMNS.items():
        if name not in cols:
            db.execute(f"alter table monitor add column {name} {ddl}")
    if "hour_from" in cols:  # short-lived whole-hour window -> minutes
        db.execute("update monitor set time_from = hour_from * 60, time_to = hour_to * 60")
        db.execute("alter table monitor drop column hour_from")
        db.execute("alter table monitor drop column hour_to")
    if "chat_id" not in _columns(db, "booking_attempt"):
        db.execute("alter table booking_attempt add column chat_id integer")   # null = before friends: counts for everyone
    if "token_set_at" not in _columns(db, "user"):
        db.execute("alter table user add column token_set_at text")


def _staffer_in_booking_key(db: sqlite3.Connection) -> None:
    """Two staffers can have a visit at the same time. staffer_id: -1 = any, 0 = unknown (rows from before this step)."""
    db.execute("alter table booking_attempt rename to booking_attempt_old")
    db.execute("create table booking_attempt(business_id integer not null, staffer_id integer not null default 0, slot text not null, "
               "status text not null, appointment_uid text, updated_at text not null default current_timestamp, chat_id integer, "
               "primary key (business_id, slot, staffer_id))")
    db.execute("insert into booking_attempt(business_id, slot, status, appointment_uid, updated_at, chat_id) "
               "select business_id, slot, status, appointment_uid, updated_at, chat_id from booking_attempt_old")
    db.execute("drop table booking_attempt_old")


def _env_token(db: sqlite3.Connection) -> None:
    """The token .env held when the owner sent /token: a different one there later means .env is newer."""
    db.execute("alter table user add column env_token text")


# Append only; never edit or reorder a step that has shipped (user_version = number of steps done).
MIGRATIONS = [_before_versioning, _staffer_in_booking_key, _env_token]


class Attempt(NamedTuple):
    staffer_id: int
    slot: str
    status: str
    appointment_uid: str | None
    updated_at: str


@dataclass
class Monitor:
    id: int
    chat_id: int
    business_id: int
    business_name: str
    business_url: str
    variant_id: int
    service_name: str
    staffer_id: int
    days: int
    date_from: str | None = None
    date_to: str | None = None
    time_from: int = 0
    time_to: int = DAY_END
    autobook: int = 0


COLUMNS = ("id, chat_id, business_id, business_name, business_url, variant_id, service_name, staffer_id, days, "
           "date_from, date_to, time_from, time_to, autobook")


class Storage:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Run the MIGRATIONS this file has not had yet; `pragma user_version` counts the ones done."""
        done = self.db.execute("pragma user_version").fetchone()[0]
        for n, step in enumerate(MIGRATIONS[done:], done + 1):
            self.db.execute("begin")               # whole step or nothing: sqlite3 does not open one for DDL by itself
            step(self.db)
            self.db.execute(f"pragma user_version = {n}")
            self.db.commit()

    # ---------- friends ----------

    def add_user(self, chat_id: int, name: str) -> None:
        """Registered friend with their own fingerprint (one device id per Booksy account)."""
        self.db.execute("insert or ignore into user(chat_id, name, fingerprint) values (?, ?, ?)", (chat_id, name, str(uuid.uuid4())))
        self.db.commit()

    def block(self, chat_id: int) -> None:
        self.db.execute("insert or ignore into blocked(chat_id) values (?)", (chat_id,))
        self.db.commit()

    def join_tries(self, chat_id: int) -> int | None:
        """Password tries left for a stranger who sent /start; None = not asked."""
        row = self.db.execute("select tries_left from join_attempt where chat_id = ?", (chat_id,)).fetchone()
        return row and row[0]

    def set_join_tries(self, chat_id: int, tries_left: int | None) -> None:
        if tries_left is None:
            self.db.execute("delete from join_attempt where chat_id = ?", (chat_id,))
        else:
            self.db.execute("insert or replace into join_attempt(chat_id, tries_left) values (?, ?)", (chat_id, tries_left))
        self.db.commit()

    def is_blocked(self, chat_id: int) -> bool:
        return self.db.execute("select 1 from blocked where chat_id = ?", (chat_id,)).fetchone() is not None

    def user(self, chat_id: int) -> tuple[str, str | None, str] | None:
        """(name, token, fingerprint) of a registered friend."""
        return self.db.execute("select name, token, fingerprint from user where chat_id = ?", (chat_id,)).fetchone()

    def users(self) -> list[tuple[int, str, bool]]:
        return [(r[0], r[1], r[2] is not None) for r in self.db.execute("select chat_id, name, token from user order by created_at")]

    def set_token(self, chat_id: int, token: str, env_token: str | None = None) -> None:
        """env_token (owner only): what .env holds right now, see newer_token."""
        self.db.execute("insert or ignore into user(chat_id, fingerprint) values (?, ?)", (chat_id, str(uuid.uuid4())))
        self.db.execute("update user set token = ?, env_token = ?, token_set_at = current_timestamp where chat_id = ?",
                        (token, env_token, chat_id))
        self.db.commit()

    def newer_token(self, chat_id: int, env_token: str | None) -> str | None:
        """The owner's /token, or None once .env got another token after it (the old /token is then forgotten).
        Not the file's date: editing any other line of .env would bring its old token back."""
        row = self.db.execute("select token, env_token from user where chat_id = ?", (chat_id,)).fetchone()
        if not row or not row[0]:
            return None
        if env_token and row[1] is None:           # /token sent before env_token was recorded
            self.db.execute("update user set env_token = ? where chat_id = ?", (env_token, chat_id))
            self.db.commit()
        elif env_token and env_token != row[1]:
            self.db.execute("update user set token = null, token_set_at = null where chat_id = ?", (chat_id,))
            self.db.commit()
            return None
        return row[0]

    def token_set_at(self, chat_id: int) -> datetime | None:
        row = self.db.execute("select token_set_at from user where chat_id = ?", (chat_id,)).fetchone()
        return datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc) if row and row[0] else None

    def remove_user(self, chat_id: int) -> bool:
        """Forget the friend and their token; their monitors stop (booking history stays: no double booking)."""
        cur = self.db.execute("delete from user where chat_id = ?", (chat_id,))
        self.db.execute("update monitor set active = 0 where chat_id = ?", (chat_id,))
        self.db.commit()
        return cur.rowcount == 1

    def add_monitor(self, chat_id: int, business_id: int, business_name: str, business_url: str, variant_id: int,
                    service_name: str, staffer_id: int, days: int, date_from: str | None = None,
                    date_to: str | None = None, time_from: int = 0, time_to: int = DAY_END, autobook: bool = False) -> Monitor:
        m = Monitor(0, chat_id, business_id, business_name, business_url, variant_id, service_name, staffer_id, days,
                    date_from, date_to, time_from, time_to, int(autobook))
        values = list(vars(m).values())[1:]
        cur = self.db.execute(
            f"insert into monitor({COLUMNS.removeprefix('id, ')}) values ({','.join('?' * len(values))})", values)
        self.db.commit()
        assert cur.lastrowid is not None
        m.id = cur.lastrowid
        return m

    def _monitors(self, where: str, args: tuple) -> list[Monitor]:
        rows = self.db.execute(f"select {COLUMNS} from monitor where {where} order by id", args)
        return [Monitor(*r) for r in rows]

    def active_monitors(self) -> list[Monitor]:
        return self._monitors("active = 1", ())

    def chat_monitors(self, chat_id: int) -> list[Monitor]:
        return self._monitors("active = 1 and chat_id = ?", (chat_id,))

    def deactivate(self, chat_id: int, monitor_id: int) -> bool:
        cur = self.db.execute("update monitor set active = 0 where id = ? and chat_id = ? and active = 1", (monitor_id, chat_id))
        self.db.execute("delete from current_slot where monitor_id = ?", (monitor_id,))
        self.db.commit()
        return cur.rowcount == 1

    def update_slots(self, monitor_id: int, current: set[str]) -> tuple[list[str], bool]:
        """Replace the stored slot set; return (slots not present in the previous check, is_first_check).

        A slot that disappears and later reappears (someone cancelled) counts as new again — that is the point of the bot.
        """
        first = self.db.execute("select checked_at is null from monitor where id = ?", (monitor_id,)).fetchone()[0] == 1
        previous = {r[0] for r in self.db.execute("select slot from current_slot where monitor_id = ?", (monitor_id,))}
        self.db.execute("delete from current_slot where monitor_id = ?", (monitor_id,))
        self.db.executemany("insert into current_slot(monitor_id, slot) values (?, ?)", [(monitor_id, s) for s in current])
        self.db.execute("update monitor set checked_at = current_timestamp where id = ?", (monitor_id,))
        self.db.commit()
        return sorted(current - previous), first

    def blocking(self, business_id: int, staffer_id: int, slot: str, chat_id: int | None) -> str | None:
        """Status of an earlier attempt that rules out booking this slot: this person's (one visit at a time, whoever does it)
        or anyone's with the same staffer. 'failed' and 'cancelled' rule out nothing: no visit exists."""
        row = self.db.execute("select status from booking_attempt where business_id = ? and slot = ? "
                              "and status not in ('failed', 'cancelled') "
                              "and (staffer_id in (?, 0) or chat_id is ? or chat_id is null)",
                              (business_id, slot, staffer_id, chat_id)).fetchone()
        return row and row[0]

    def start_booking(self, business_id: int, staffer_id: int, slot: str, chat_id: int | None = None) -> str | None:
        """Claim the slot for one booking attempt. Returns None when claimed, else the blocking status."""
        if blocked := self.blocking(business_id, staffer_id, slot, chat_id):
            return blocked
        self.db.execute("insert or replace into booking_attempt(business_id, staffer_id, slot, status, chat_id) "
                        "values (?, ?, ?, 'pending', ?)", (business_id, staffer_id, slot, chat_id))
        self.db.commit()
        return None

    def stop_autobook(self, monitor_id: int) -> None:
        self.db.execute("update monitor set autobook = 0 where id = ?", (monitor_id,))
        self.db.commit()

    def booked_months(self, business_id: int, chat_id: int | None = None) -> set[str]:
        """'YYYY-MM' of this person's bot bookings in this salon that did or may have succeeded (unknown counts)."""
        rows = self.db.execute("select substr(slot, 1, 7) from booking_attempt where business_id = ? and status not in ('failed', 'cancelled') "
                               "and (chat_id is ? or chat_id is null)", (business_id, chat_id))
        return {r[0] for r in rows}

    def booking_status(self, business_id: int, staffer_id: int, slot: str) -> tuple[str, int | None] | None:
        """(status, chat_id) of the bot's attempt for this slot, whoever made it."""
        return self.db.execute("select status, chat_id from booking_attempt where business_id = ? and staffer_id = ? and slot = ?",
                               (business_id, staffer_id, slot)).fetchone()

    def cancelled(self, chat_id: int, appointment_uid: str) -> None:
        self.db.execute("update booking_attempt set status = 'cancelled', updated_at = current_timestamp "
                        "where chat_id = ? and appointment_uid = ?", (chat_id, appointment_uid))
        self.db.commit()

    def finish_booking(self, business_id: int, staffer_id: int, slot: str, status: str, appointment_uid: str | None = None) -> None:
        self.db.execute("update booking_attempt set status = ?, appointment_uid = ?, updated_at = current_timestamp "
                        "where business_id = ? and staffer_id = ? and slot = ?", (status, appointment_uid, business_id, staffer_id, slot))
        self.db.commit()

    def unsettled(self, business_id: int, chat_id: int | None) -> list[Attempt]:
        """This person's attempts to compare with Booksy: 'confirmed' ones, and those without a clear outcome for 30 min
        (long after any request of theirs could still be running)."""
        return [Attempt(*r) for r in self.db.execute(
            "select staffer_id, slot, status, appointment_uid, updated_at from booking_attempt where business_id = ? and chat_id = ? "
            "and (status = 'confirmed' or status in ('pending', 'unknown') and updated_at <= datetime('now', '-30 minutes'))",
            (business_id, chat_id))]

    def settle(self, business_id: int, a: Attempt, status: str, appointment_uid: str | None) -> None:
        """Change the record only if nobody touched it since it was read (a new attempt may have started meanwhile)."""
        self.db.execute("update booking_attempt set status = ?, appointment_uid = ?, updated_at = current_timestamp "
                        "where business_id = ? and staffer_id = ? and slot = ? and status = ? and updated_at = ?",
                        (status, appointment_uid, business_id, a.staffer_id, a.slot, a.status, a.updated_at))
        self.db.commit()
