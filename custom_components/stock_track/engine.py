"""The numbers behind Stock Track: what's in storage, what's been used, and how fast.

Pure Python, no Home Assistant imports, so it can be tested on its own.

The log is a list of events, each `{"id", "seq", "ts", "date", "kind", "n", "note"?}`:

* `take`: `n` came out of storage to be used. Usage rates count these.
* `add`: `n` went into storage: a restock, or with `"put_back": true` one put back that wasn't used after all.
* `count`: a stocktake. There were exactly `n` in storage at that moment.

`ts` is a UTC timestamp (ISO 8601), so the events sort into the order they happened; `backdated` marks one
filled in later for an earlier day, whose `ts` is a stand-in (midday, or the end of the day for a
stocktake) rather than when it happened. `date` is the
local day they belong to. The level in storage replays them in order: a stocktake sets it, a restock
adds to it and a take subtracts from it (never below zero). It's unknown until the first stocktake or
restock: takes alone don't say how many are left.

Usage is measured from the first stocktake (or the first take, if there's never been a stocktake):
days before that weren't tracked, so they mustn't count as days nothing was used. Rates appear once
a week has been tracked, and look back at most 30 days.

Paused days (from the pause and resume actions, say while you're away and nothing is used) are left out
of the rates altogether: the rate is over the last 30 days that weren't paused, and a pause doesn't count
towards the week before rates appear. Anything taken on a paused day still counts in the totals and the level.

So the log doesn't grow for ever, events from long ago are folded (`fold`) into `folded`:

    {"until": ts,                 # everything logged before this moment is in here, not in the event list
     "days": {date: {"used", "added", "returned", "count",   # the day's totals, as `daily` gives them
                     "level",                                 # in storage at the end of the day, as `replay` gives it
                     "count_ts"?, "notes"?}},                 # when its last stocktake was; the events' notes by kind
     "level": n or None,          # in storage after the last of them: where the replay of the event list starts
     "seq": n, "last_taken": ts or None, "last_count": {"date", "n", "ts"} or None}

Every function here that takes the events also takes `folded`, and gives the same answer as it would for the
whole log. What's lost is each old event on its own: a folded day is listed as one line per kind.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Any

from .const import KIND_ADD, KIND_COUNT, KIND_TAKE, MIN_RATE_DAYS, RATE_WINDOW

Events = list[dict[str, Any]]
Notes = dict[str, str]
Folded = dict[str, Any]


def ordered(events: Events) -> Events:
    """In the order they happened; things logged in the same second keep the order they were logged in."""
    return sorted(events, key=lambda e: (e["ts"], e.get("seq", 0), e.get("id", "")))


def is_restock(event: dict[str, Any]) -> bool:
    """An `add` that brought more in, as opposed to one put back that wasn't used after all."""
    return event["kind"] == KIND_ADD and not event.get("put_back")


def replay(events: Events, folded: Folded | None = None) -> tuple[int | None, dict[str, int | None]]:
    """The level in storage now, and at the end of each day that has events. None until it's known: the
    first stocktake or restock sets it, and takes or put-backs before then can't say how many are left."""
    return _replay(ordered(events), folded)


def _replay(events: Events, folded: Folded | None = None) -> tuple[int | None, dict[str, int | None]]:
    """`replay` for events already in order."""
    level: int | None = folded["level"] if folded else None
    ends: dict[str, int | None] = {d: r["level"] for d, r in folded["days"].items()} if folded else {}
    for event in events:
        n = int(event["n"])
        if event["kind"] == KIND_COUNT:
            level = n
        elif is_restock(event):
            level = (level or 0) + n
        elif level is not None:         # a put-back or a take only moves a level that's known
            level = level + n if event["kind"] == KIND_ADD else max(0, level - n)
        ends[event["date"]] = level
    return level, ends


def empty_day() -> dict[str, Any]:
    return {"used": 0, "added": 0, "returned": 0, "count": None}


def daily(events: Events, folded: Folded | None = None) -> dict[str, dict[str, Any]]:
    """Per day: how many were taken, restocked and put back, and the last stocktake's count (None if none)."""
    return _daily(ordered(events), folded)


def _daily(events: Events, folded: Folded | None = None) -> dict[str, dict[str, Any]]:
    """`daily` for events already in order."""
    out: dict[str, dict[str, Any]] = {}
    if folded:
        out = {d: {k: r[k] for k in ("used", "added", "returned", "count")} for d, r in folded["days"].items()}
    for event in events:
        day = out.setdefault(event["date"], empty_day())
        if event["kind"] == KIND_TAKE:
            day["used"] += int(event["n"])
        elif event["kind"] == KIND_ADD:
            day["added" if is_restock(event) else "returned"] += int(event["n"])
        elif event["kind"] == KIND_COUNT:
            day["count"] = int(event["n"])
    return out


def tracking_since(events: Events, folded: Folded | None = None) -> date | None:
    """The first stocktake's day; failing that, the first take's. Restocks alone don't start tracking."""
    for kind in (KIND_COUNT, KIND_TAKE):
        days = [e["date"] for e in events if e["kind"] == kind]
        if folded:
            days += [d for d, r in folded["days"].items() if (r["count"] is not None if kind == KIND_COUNT else r["used"])]
        if days:
            return date.fromisoformat(min(days))
    return None


def paused_days(periods: list[dict[str, Any]], today: date) -> frozenset[date]:
    """Every day inside a pause, from its start to its end (both included); one still going runs to today."""
    out: set[date] = set()
    for period in periods:
        start = date.fromisoformat(period["start"])
        end = date.fromisoformat(period["end"]) if period.get("end") else today
        while start <= end:
            out.add(start)
            start += timedelta(days=1)
    return frozenset(out)


def used(days: dict[str, dict[str, Any]], start: date, end: date) -> int:
    """Taken from `start` to `end`, both included."""
    if end < start:
        return 0
    lo, hi = start.isoformat(), end.isoformat()
    return sum(r["used"] for d, r in days.items() if lo <= d <= hi)


@dataclass(frozen=True)
class Stats:
    in_storage: int | None
    used_today: int
    used_yesterday: int
    used_last_7_days: int
    used_last_30_days: int
    used_this_month: int
    used_total: int
    tracking_since: date | None
    tracked_days: int
    per_day: float | None            # average taken a day over the last 30 days (or since tracking began)
    per_week: float | None
    days_between: float | None       # on average, one taken every this many days
    days_left: int | None            # how long what's in storage lasts at that rate
    last_taken: str | None           # UTC timestamp
    last_restock: date | None
    last_restock_amount: int
    last_stocktake: date | None
    last_stocktake_count: int | None
    low_level: int
    running_low: bool
    paused: bool = False             # today is inside a pause

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        for key in ("tracking_since", "last_restock", "last_stocktake"):
            out[key] = out[key].isoformat() if out[key] else None
        return out


def stats(events: Events, today: date, low_level: int = 0, paused: frozenset[date] = frozenset(),
          folded: Folded | None = None) -> Stats:
    events = ordered(events)        # once, for everything below
    level, _ = _replay(events, folded)
    days = _daily(events, folded)
    since = tracking_since(events, folded)
    # Days tracked that weren't paused, newest first.
    tracked_list: list[date] = []
    day = today
    while since is not None and day >= since:
        if day not in paused:
            tracked_list.append(day)
        day -= timedelta(days=1)
    tracked = len(tracked_list)

    # The rate as a fraction, window_used / window_days, so what's derived from it isn't skewed by rounding.
    window_used = window_days = 0
    if tracked >= MIN_RATE_DAYS:
        window = tracked_list[:RATE_WINDOW]
        window_used = sum(days.get(d.isoformat(), empty_day())["used"] for d in window)
        window_days = len(window)
    per_day = round(window_used / window_days, 3) if window_days else None

    takes = [e for e in events if e["kind"] == KIND_TAKE]
    adds = [e for e in events if is_restock(e)]
    last_count = next((e for e in reversed(events) if e["kind"] == KIND_COUNT), None)
    restock_days = [e["date"] for e in adds]
    used_before, taken_before = 0, []
    if folded:      # what was folded came before every event still listed
        last_count = last_count or folded["last_count"]
        restock_days += [d for d, r in folded["days"].items() if r["added"]]
        used_before = sum(r["used"] for r in folded["days"].values())
        taken_before = [folded["last_taken"]] if folded["last_taken"] else []
    last_restock = max(restock_days, default=None)
    return Stats(
        in_storage=level,
        used_today=used(days, today, today),
        used_yesterday=used(days, today - timedelta(days=1), today - timedelta(days=1)),
        used_last_7_days=used(days, today - timedelta(days=6), today),
        used_last_30_days=used(days, today - timedelta(days=29), today),
        used_this_month=used(days, today.replace(day=1), today),
        used_total=used_before + sum(int(e["n"]) for e in takes),
        tracking_since=since,
        tracked_days=tracked,
        per_day=per_day,
        per_week=round(window_used * 7 / window_days, 2) if window_days else None,
        days_between=round(window_days / window_used, 1) if window_used else None,
        days_left=level * window_days // window_used if window_used and level is not None else None,
        last_taken=max([e["ts"] for e in takes] + taken_before, default=None),
        last_restock=date.fromisoformat(last_restock) if last_restock else None,
        last_restock_amount=days[last_restock]["added"] if last_restock else 0,
        last_stocktake=date.fromisoformat(last_count["date"]) if last_count else None,
        last_stocktake_count=int(last_count["n"]) if last_count else None,
        low_level=low_level,
        running_low=bool(low_level > 0 and level is not None and level <= low_level),
        paused=today in paused,
    )


def day_record(events: Events, notes: Notes, day: date, folded: Folded | None = None) -> dict[str, Any]:
    """One day as the card shows it: totals, the note, and each thing logged that day (a folded day's as one
    line per kind, with no id: there's nothing left to delete one by one)."""
    key = day.isoformat()
    events = ordered(events)
    totals = _daily(events, folded).get(key, empty_day())
    return {
        "date": key, **totals, "note": notes.get(key, ""),
        "events": [{k: e[k] for k in ("id", "kind", "n", "ts", "note", "put_back", "backdated", "folded") if k in e}
                   for e in [*folded_events(folded, key), *events] if e["date"] == key],
    }


def series(events: Events, notes: Notes, today: date, count: int, folded: Folded | None = None) -> list[dict[str, Any]]:
    """The last `count` days, oldest first: what was taken, restocked and put back, any stocktake, and the level
    at the day's end. Days before tracking began have no level, so a restock logged before the first stocktake
    doesn't draw a jump."""
    events = ordered(events)
    days = _daily(events, folded)
    _, ends = _replay(events, folded)
    since = tracking_since(events, folded)
    first = today - timedelta(days=count - 1)
    # The level at the end of the day before the range, carried forward through days with no events.
    earlier = [d for d in ends if d < first.isoformat()]
    level = ends[max(earlier)] if earlier else None
    out = []
    for back in range(count - 1, -1, -1):
        day = today - timedelta(days=back)
        key = day.isoformat()
        if key in ends:
            level = ends[key]
        record = days.get(key, empty_day())
        tracked = bool(since and day >= since)
        out.append({"date": key, **record, "note": notes.get(key, ""), "level": level if tracked else None,
                    "tracked": tracked})
    return out


# Folding ------------------------------------------------------------------------------------------------

def _note_kind(event: dict[str, Any]) -> str:
    return "back" if event["kind"] == KIND_ADD and event.get("put_back") else event["kind"]


def _add_note(record: dict[str, Any], kind: str, note: str | None) -> None:
    if note:
        notes = record.setdefault("notes", {})
        notes[kind] = f"{notes[kind]}; {note}" if notes.get(kind) else note


def fold(events: Events, until: str, folded: Folded | None = None) -> tuple[Folded | None, Events]:
    """Fold every event logged before `until` (a UTC timestamp, as in `ts`) into `folded`, which isn't changed.
    Returns the new `folded` and the events that are left; with nothing to fold, what it was given."""
    events = ordered(events)
    old = [e for e in events if e["ts"] < until]
    if not old:
        return folded, events
    level, ends = _replay(old, folded)
    days = {d: dict(r) for d, r in folded["days"].items()} if folded else {}
    for d, totals in _daily(old).items():
        record = days.setdefault(d, empty_day())
        for key in ("used", "added", "returned"):
            record[key] += totals[key]
        if totals["count"] is not None:
            record["count"] = totals["count"]
        record["level"] = ends[d]
    for event in old:
        record = days[event["date"]]
        if event["kind"] == KIND_COUNT:
            record["count_ts"] = event["ts"]
        if event.get("note"):
            record["notes"] = dict(record.get("notes") or {})
            _add_note(record, _note_kind(event), event["note"])
    takes = [e["ts"] for e in old if e["kind"] == KIND_TAKE]
    count = next((e for e in reversed(old) if e["kind"] == KIND_COUNT), None)
    return {
        "until": max(until, folded["until"]) if folded else until,
        "days": days,
        "level": level,
        "seq": max([e.get("seq", 0) for e in old] + [folded["seq"] if folded else 0]),
        "last_taken": max(takes) if takes else (folded["last_taken"] if folded else None),
        "last_count": ({"date": count["date"], "n": int(count["n"]), "ts": count["ts"]} if count
                       else folded["last_count"] if folded else None),
    }, [e for e in events if e["ts"] >= until]


def folded_events(folded: Folded | None, day: str | None = None, start: str = "", end: str = "9999-12-31") -> Events:
    """The folded days (or just `day`) as events again, one for each kind a day has, oldest day first: for the
    day's list on the card and for the export. Their times are stand-ins, so they're marked backdated."""
    if not folded:
        return []
    out = []
    for key in [day] if day else sorted(d for d in folded["days"] if start <= d <= end):
        record = folded["days"].get(key)
        if not record:
            continue
        notes = record.get("notes") or {}
        for kind, field, note_kind in ((KIND_ADD, "added", KIND_ADD), (KIND_ADD, "returned", "back"),
                                       (KIND_TAKE, "used", KIND_TAKE), (KIND_COUNT, "count", KIND_COUNT)):
            n = record[field]
            if n is None or (not n and kind != KIND_COUNT):
                continue
            event = {"date": key, "ts": record.get("count_ts") if kind == KIND_COUNT else None, "kind": kind, "n": n,
                     "backdated": True, "folded": True}
            event["ts"] = event["ts"] or f"{key}T12:00:00+00:00"
            if note_kind == "back":
                event["put_back"] = True
            if notes.get(note_kind):
                event["note"] = notes[note_kind]
            out.append(event)
    return out


# A change to a day that's already folded. There are no events left to put it among, so it moves the day's
# totals, and the level from that day on up to the next stocktake (which set the level whatever came before
# it). That's what replaying the whole log would give, except where the level ran down to zero in between.

def _folded_day(folded: Folded, day: str) -> dict[str, Any]:
    days = folded["days"]
    if day not in days:
        earlier = [d for d in days if d < day]
        days[day] = {**empty_day(), "level": days[max(earlier)]["level"] if earlier else None}
    return days[day]


def _drop_if_empty(folded: Folded, day: str) -> None:
    record = folded["days"][day]
    if not (record["used"] or record["added"] or record["returned"]) and record["count"] is None:
        del folded["days"][day]


def _shift(folded: Folded, day: str, ts: str, move) -> None:
    days = folded["days"]
    for key in sorted(d for d in days if d >= day):
        record = days[key]
        if record["count"] is not None and (key > day or record.get("count_ts", "") > ts):
            return
        record["level"] = move(record["level"])
    folded["level"] = move(folded["level"])


def fold_change(folded: Folded, kind: str, day: str, ts: str, n: int, note: str | None = None,
                put_back: bool = False) -> None:
    """`n` more taken (kind "take"), restocked (kind "add") or put back on a folded day, at `ts`."""
    record = _folded_day(folded, day)
    if kind == KIND_TAKE:
        record["used"] += n
        folded["last_taken"] = max(ts, folded["last_taken"] or "")
        _shift(folded, day, ts, lambda level: None if level is None else max(0, level - n))
    elif put_back:
        record["returned"] += n
        _shift(folded, day, ts, lambda level: None if level is None else level + n)
    else:
        record["added"] += n
        _shift(folded, day, ts, lambda level: (level or 0) + n)
    _add_note(record, "back" if put_back else kind, note)


def fold_undo(folded: Folded, kind: str, day: str, ts: str, n: int) -> int:
    """Undo up to `n` of a folded day's takes or restocks. Returns how many there were to undo."""
    record = folded["days"].get(day)
    key = "used" if kind == KIND_TAKE else "added"
    n = min(n, record[key]) if record else 0
    if not n:
        return 0
    record[key] -= n
    if kind == KIND_TAKE:
        _shift(folded, day, ts, lambda level: None if level is None else level + n)
    else:
        _shift(folded, day, ts, lambda level: None if level is None else max(0, level - n))
    _drop_if_empty(folded, day)
    return n


def fold_put_back(folded: Folded, day: str, ts: str) -> bool:
    """One back into storage on a folded day: one of its takes undone (True), or with none, one put back (False).
    As for a day that isn't folded, a take undone after the day's stocktake is put back after it too."""
    record = folded["days"].get(day)
    if not record or not record["used"]:
        fold_change(folded, KIND_ADD, day, ts, 1, put_back=True)
        return False
    record["used"] -= 1
    if record["count"] is not None and record.get("count_ts", "") < ts:
        record["returned"] += 1
    _shift(folded, day, ts, lambda level: None if level is None else level + 1)
    return True


def fold_count(folded: Folded, day: str, ts: str, n: int, note: str | None = None) -> None:
    """A stocktake on a folded day, at `ts`: the level is `n` then, and moves with each later folded day's totals
    up to the next stocktake."""
    record = _folded_day(folded, day)
    _add_note(record, KIND_COUNT, note)
    if record["count"] is not None and record.get("count_ts", "") > ts:
        return                      # the day already has a later stocktake, which is the one that stands
    record["count"], record["count_ts"], record["level"] = n, ts, n
    last = folded["last_count"]
    if last is None or last["ts"] <= ts:
        folded["last_count"] = {"date": day, "n": n, "ts": ts}
    level = n
    for key in sorted(d for d in folded["days"] if d > day):
        later = folded["days"][key]
        if later["count"] is not None:
            return
        level = max(0, level + later["added"] + later["returned"] - later["used"])
        later["level"] = level
    folded["level"] = level
