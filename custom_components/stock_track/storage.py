"""Per-resource storage: the event log and day notes, kept in Home Assistant's .storage.

The file holds `events` (see engine.py), `notes`, `paused` and, from storage version 2, `folded`: the daily
totals of events more than KEEP_DAYS old, which are no longer kept one by one. A version 1 file has every
event and no `folded`; it loads as it is and is folded then.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import engine
from .const import DOMAIN, FOLD_EVERY, KEEP_DAYS, KIND_ADD, KIND_COUNT, KIND_TAKE, MAX_NOTE, MAX_UNITS
from .engine import ordered, paused_days

STORAGE_VERSION = 2
EARLIEST = date(2000, 1, 1)


class InvalidEntry(ValueError):
    """Raised when a change contains something the tracker can't store."""


def check_day(day: date, today: date) -> None:
    """Tomorrow is allowed, to forgive a phone that's a time zone ahead of Home Assistant."""
    if day > today + timedelta(days=1):
        raise InvalidEntry("That day hasn't happened yet")
    if day < EARLIEST:
        raise InvalidEntry("Dates go back as far as 1 January 2000")


def _clean_note(note: str | None) -> str:
    note = (note or "").strip()
    if len(note) > MAX_NOTE:
        raise InvalidEntry(f"Notes can be up to {MAX_NOTE} characters")
    return note


def _check_amount(n: int) -> int:
    n = int(n)
    if not 0 <= n <= MAX_UNITS:
        raise InvalidEntry(f"Amounts must be between 0 and {MAX_UNITS:,}")
    return n


def timestamp(day: date, today: date, kind: str) -> str:
    """When an event happened, as far as anyone can tell.

    Today (or tomorrow, from a phone a time zone ahead): now. An earlier day: midday on it, the same each
    time, so things filled in later keep the order they were logged in. A stocktake for an earlier day is
    the count at the end of that day, so it comes after everything else logged for it."""
    if day >= today:
        when = dt_util.utcnow()
    else:
        when = datetime.combine(day, time(23, 59, 59) if kind == KIND_COUNT else time(12), dt_util.DEFAULT_TIME_ZONE)
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def _key(event: dict[str, Any]) -> tuple:
    return (event["ts"], event.get("seq", 0), event.get("id", ""))


def _start_of_day(day: date) -> str:
    """The moment a local day starts, as events are stamped."""
    return datetime.combine(day, time(), dt_util.DEFAULT_TIME_ZONE).astimezone(timezone.utc).isoformat(timespec="seconds")


class _Store(Store):
    async def _async_migrate_func(self, old_major_version: int, old_minor_version: int, old_data: dict) -> dict:
        return old_data     # version 1 is version 2 with nothing folded yet


class StockStore:
    """Read-change-write is serialised, so two people taking a roll at once can't lose one."""

    folded: dict[str, Any] | None = None    # events from long ago, as daily totals (see engine.fold)
    _stats: tuple[tuple, engine.Stats] | None = None

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")
        self._lock = asyncio.Lock()
        self.events: list[dict[str, Any]] = []
        self.notes: dict[str, str] = {}
        self.paused: list[dict[str, str | None]] = []   # [{"start": "2026-11-22", "end": "2026-11-29" or None}]

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.events = ordered(data.get("events") or [])
        self.notes = data.get("notes") or {}
        self.paused = data.get("paused") or []
        self.folded = data.get("folded") or None
        self._stats = None
        if self._fold():
            await self._save()

    async def _save(self) -> None:
        self._stats = None      # before anything else: whatever is asked for from here on is worked out afresh
        self._fold()
        data = {"events": self.events, "notes": self.notes, "paused": self.paused}
        if self.folded:
            data["folded"] = self.folded
        await self._store.async_save(data)

    def _fold(self) -> bool:
        """Fold the events more than KEEP_DAYS old into daily totals, once the oldest is FOLD_EVERY days past
        that, so it's done a month's worth at a time and not on every press. True when something was folded."""
        today = dt_util.now().date()
        if not self.events or self.events[0]["ts"] >= _start_of_day(today - timedelta(days=KEEP_DAYS + FOLD_EVERY)):
            return False
        self.folded, self.events = engine.fold(self.events, _start_of_day(today - timedelta(days=KEEP_DAYS)), self.folded)
        self._stats = None
        return True

    def _is_folded(self, ts: str) -> bool:
        """Whether something at `ts` belongs among what's already folded, not in the event list."""
        return self.folded is not None and ts < self.folded["until"]

    def stats(self, today: date, low_level: int = 0) -> engine.Stats:
        """The numbers for `today`, worked out once per change (and per day, and per running-low level) however
        many sensors and cards ask."""
        key = (today, low_level)
        if self._stats is None or self._stats[0] != key:
            self._stats = (key, engine.stats(self.events, today, low_level, self.paused_days(today), self.folded))
        return self._stats[1]

    @property
    def in_storage(self) -> int | None:
        return engine.replay(self.events, self.folded)[0]

    def day_record(self, day: date) -> dict[str, Any]:
        return engine.day_record(self.events, self.notes, day, self.folded)

    def series(self, today: date, count: int) -> list[dict[str, Any]]:
        return engine.series(self.events, self.notes, today, count, self.folded)

    def export(self, start: str = "", end: str = "9999-12-31") -> list[dict[str, Any]]:
        """Everything logged in a range of days, oldest first; folded days as one entry per kind."""
        return [*engine.folded_events(self.folded, start=start, end=end),
                *(e for e in self.events if start <= e["date"] <= end)]

    @property
    def pausing(self) -> bool:
        return any(p.get("end") is None for p in self.paused)

    @property
    def paused_since(self) -> str | None:
        """The first day of the pause that's still going, or None when there isn't one."""
        return next((p["start"] for p in self.paused if p.get("end") is None), None)

    def paused_days(self, today: date) -> frozenset[date]:
        return paused_days(self.paused, today)

    async def async_pause(self, day: date) -> None:
        """Start a pause on `day`. Pausing while already paused changes nothing."""
        async with self._lock:
            if not self.pausing:
                self.paused.append({"start": day.isoformat(), "end": None})
                await self._save()

    async def async_resume(self, day: date) -> None:
        """End the pause on `day` (that day is still paused). Resuming when not paused changes nothing."""
        async with self._lock:
            for period in self.paused:
                if period.get("end") is None:
                    period["end"] = max(day.isoformat(), period["start"])
                    await self._save()

    async def async_remove(self) -> None:
        await self._store.async_remove()

    def _new(self, kind: str, n: int, day: date, today: date, note: str, user_id: str | None,
             put_back: bool = False) -> dict[str, Any]:
        seq = max((e.get("seq", 0) for e in self.events), default=self.folded["seq"] if self.folded else 0) + 1
        event = {"id": uuid4().hex[:12], "seq": seq, "ts": timestamp(day, today, kind), "date": day.isoformat(),
                 "kind": kind, "n": n}
        if put_back:
            event["put_back"] = True
        if day < today:
            event["backdated"] = True       # filled in later: its time is a stand-in, not when it happened
        if note:
            event["note"] = note
        if user_id:
            event["by"] = user_id
        return event

    async def async_change(self, kind: str, day: date, today: date, delta: int, note: str | None = None,
                           user_id: str | None = None) -> int:
        """Take (kind "take") or restock (kind "add") `delta` more on `day`; a negative delta undoes that many of
        the day's latest takes or restocks. Undoing never goes below what was logged. Returns what changed."""
        if kind not in (KIND_TAKE, KIND_ADD):
            raise InvalidEntry("Only takes and restocks can be added or undone")
        delta = int(delta)
        if abs(delta) > MAX_UNITS:
            raise InvalidEntry(f"Amounts must be between 0 and {MAX_UNITS:,}")
        note = _clean_note(note)
        async with self._lock:
            if delta > 0:
                event = self._new(kind, delta, day, today, note, user_id)
                if self._is_folded(event["ts"]):
                    engine.fold_change(self.folded, kind, event["date"], event["ts"], delta, note)
                else:
                    self.events = ordered([*self.events, event])
                await self._save()
                return delta
            if delta == 0:
                return 0
            left = -delta
            for event in reversed(list(self.events)):
                if left == 0:
                    break
                if event["kind"] != kind or event["date"] != day.isoformat():
                    continue
                if event["n"] <= left:
                    left -= event["n"]
                    self.events.remove(event)
                else:
                    event["n"] -= left
                    left = 0
            if left and self.folded:
                left -= engine.fold_undo(self.folded, kind, day.isoformat(), timestamp(day, today, kind), left)
            undone = -delta - left
            if undone:
                await self._save()
            return -undone

    async def async_put_back(self, day: date, today: date, user_id: str | None = None) -> bool:
        """One goes back into storage. If one was taken that day it wasn't used after all, so that take is
        undone (True); otherwise it's recorded as put back (False), which isn't a restock.

        When a stocktake came between the take and now, it was counted while this one was out, so undoing
        the take alone wouldn't change what's in storage: it's also put back after the stocktake."""
        async with self._lock:
            key = day.isoformat()
            take = next((e for e in reversed(self.events) if e["kind"] == KIND_TAKE and e["date"] == key), None)
            back = self._new(KIND_ADD, 1, day, today, "", user_id, put_back=True)
            if take is None and self._is_folded(back["ts"]):
                undone = engine.fold_put_back(self.folded, key, back["ts"])
                await self._save()
                return undone
            if take is not None:
                counted_since = any(e["kind"] == KIND_COUNT and _key(take) < _key(e) < _key(back) for e in self.events)
                if take["n"] > 1:
                    take["n"] -= 1
                else:
                    self.events.remove(take)
                if counted_since:
                    self.events = ordered([*self.events, back])
            else:
                self.events = ordered([*self.events, back])
            await self._save()
            return take is not None

    async def async_stocktake(self, count: int, day: date, today: date, note: str | None = None,
                              user_id: str | None = None) -> None:
        """There are exactly `count` in storage."""
        count, note = _check_amount(count), _clean_note(note)
        async with self._lock:
            event = self._new(KIND_COUNT, count, day, today, note, user_id)
            if self._is_folded(event["ts"]):
                engine.fold_count(self.folded, event["date"], event["ts"], count, note)
            else:
                self.events = ordered([*self.events, event])
            await self._save()

    async def async_set_note(self, day: date, note: str) -> str:
        note = _clean_note(note)
        async with self._lock:
            if note:
                self.notes[day.isoformat()] = note
            elif self.notes.pop(day.isoformat(), None) is None:
                return note
            await self._save()
        return note

    async def async_delete(self, event_id: str) -> bool:
        async with self._lock:
            kept = [e for e in self.events if e["id"] != event_id]
            if len(kept) == len(self.events):
                return False
            self.events = kept
            await self._save()
        return True
