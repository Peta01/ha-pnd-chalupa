"""Úložiště čtvrthodin v SQLite (mimo databázi recorderu HA).

Synchronní – z HA volat přes hass.async_add_executor_job.
Časy se ukládají jako UTC text 'YYYY-MM-DDTHH:MM:SSZ' (řaditelný).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime

from .pnd import QUARTER, Interval

SCHEMA = """
CREATE TABLE IF NOT EXISTS interval (
    elm        TEXT NOT NULL,
    ts_start   TEXT NOT NULL,          -- začátek čtvrthodiny, UTC
    kwh        REAL,                   -- NULL = bez hodnoty
    status     INTEGER,                -- stav 's' z PND
    ean        TEXT,                   -- doplní se, až bude známá struktura definition
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (elm, ts_start)
);
"""
FMT = "%Y-%m-%dT%H:%M:%SZ"


def to_text(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime(FMT)


def from_text(s: str) -> datetime:
    return datetime.strptime(s, FMT).replace(tzinfo=UTC)


class IntervalStore:
    def __init__(self, path: str) -> None:
        self._path = path

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path)

    def init(self) -> None:
        with self._conn() as c:
            c.executescript(SCHEMA)

    def upsert(self, elm: str, intervals: Iterable[Interval]) -> int:
        """Idempotentní zápis; novější stažení přepíše starší (např. odhad -> měření)."""
        now = to_text(datetime.now(UTC))
        rows = [(elm, to_text(i.start), i.kwh, i.status, now) for i in intervals]
        with self._conn() as c:
            c.executemany(
                """INSERT INTO interval (elm, ts_start, kwh, status, fetched_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (elm, ts_start) DO UPDATE SET
                     kwh = excluded.kwh, status = excluded.status,
                     fetched_at = excluded.fetched_at""",
                rows,
            )
        return len(rows)

    def last_end(self, elm: str) -> datetime | None:
        """Konec poslední čtvrthodiny s hodnotou."""
        with self._conn() as c:
            (ts,) = c.execute(
                "SELECT MAX(ts_start) FROM interval WHERE elm = ? AND kwh IS NOT NULL",
                (elm,),
            ).fetchone()
        return None if ts is None else from_text(ts) + QUARTER

    def sum_between(self, elm: str, start: datetime, end: datetime) -> float:
        with self._conn() as c:
            (total,) = c.execute(
                """SELECT COALESCE(SUM(kwh), 0) FROM interval
                   WHERE elm = ? AND ts_start >= ? AND ts_start < ?""",
                (elm, to_text(start), to_text(end)),
            ).fetchone()
        return float(total)

    def sum_overlap(self, elm: str, start: datetime, end: datetime) -> float:
        """kWh za [start, end); hraniční čtvrthodiny poměrně podle minut."""
        with self._conn() as c:
            rows = c.execute(
                """SELECT ts_start, kwh FROM interval
                   WHERE elm = ? AND ts_start > ? AND ts_start < ? AND kwh IS NOT NULL""",
                (elm, to_text(start - QUARTER), to_text(end)),
            ).fetchall()
        total = 0.0
        for ts, kwh in rows:
            q_start = from_text(ts)
            overlap = min(q_start + QUARTER, end) - max(q_start, start)
            if overlap.total_seconds() > 0:
                total += kwh * (overlap / QUARTER)
        return total

    def rows_between(self, elm: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        """Čtvrthodiny s hodnotou, které se překrývají s [start, end)."""
        with self._conn() as c:
            rows = c.execute(
                """SELECT ts_start, kwh FROM interval
                   WHERE elm = ? AND ts_start > ? AND ts_start < ? AND kwh IS NOT NULL
                   ORDER BY ts_start""",
                (elm, to_text(start - QUARTER), to_text(end)),
            ).fetchall()
        return [(from_text(ts), kwh) for ts, kwh in rows]

    def hourly_since(self, elm: str, start: datetime) -> tuple[float, list[tuple[datetime, float]]]:
        """(součet před `start`, [(začátek hodiny UTC, kWh), ...] od `start`)."""
        s = to_text(start)
        with self._conn() as c:
            (base,) = c.execute(
                "SELECT COALESCE(SUM(kwh), 0) FROM interval WHERE elm = ? AND ts_start < ?",
                (elm, s),
            ).fetchone()
            rows = c.execute(
                """SELECT substr(ts_start, 1, 13) AS h, SUM(kwh), COUNT(kwh)
                   FROM interval WHERE elm = ? AND ts_start >= ?
                   GROUP BY h ORDER BY h""",
                (elm, s),
            ).fetchall()
        hours = [
            (datetime.strptime(h, "%Y-%m-%dT%H").replace(tzinfo=UTC), float(total))
            for h, total, n in rows
            if n  # hodiny jen s NULL hodnotami vynechat
        ]
        return float(base), hours
