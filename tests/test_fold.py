"""Old events folded into daily totals: the numbers stay the same, a version 1 file loads, and a long log stays small."""
import copy
import random
from datetime import date, datetime, timedelta, timezone

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.util import dt as dt_util

from custom_components.stock_track import engine
from custom_components.stock_track.const import DOMAIN, FOLD_EVERY, KEEP_DAYS
from custom_components.stock_track.storage import StockStore

TODAY = date(2026, 10, 14)
BRISBANE = timezone(timedelta(hours=10))
ENTRY_ID = "foldtest"


def start_of(day: date) -> str:
    return datetime(day.year, day.month, day.day, tzinfo=BRISBANE).astimezone(timezone.utc).isoformat(timespec="seconds")


def make_log(seed: int, days: int = 1100, today: date = TODAY, busy: float = 1.0) -> list[dict]:
    """A made-up log in the shape StockStore writes it: takes most days, restocks when it's low, stocktakes
    now and then (some filled in later for the day before), put-backs, notes, the odd take that finds the
    cupboard empty, entries from a phone that's already on tomorrow, and a stretch before the first stocktake."""
    rng = random.Random(seed)
    events: list[dict] = []
    level = None

    def add(day: date, kind: str, n: int, backdated: bool = False, **extra) -> None:
        if backdated:
            when = datetime(day.year, day.month, day.day, 23 if kind == "count" else 12, 59 if kind == "count" else 0,
                            59 if kind == "count" else 0, tzinfo=BRISBANE)
        else:
            when = datetime(day.year, day.month, day.day, rng.randrange(6, 23), rng.randrange(60), rng.randrange(60),
                            tzinfo=BRISBANE)
        event = {"id": "%012x" % rng.getrandbits(48), "seq": len(events) + 1,
                 "ts": when.astimezone(timezone.utc).isoformat(timespec="seconds"), "date": day.isoformat(),
                 "kind": kind, "n": n, **extra}
        if backdated:
            event["backdated"] = True
        events.append(event)

    for back in range(days, -1, -1):
        day = today - timedelta(days=back)
        if back == days - 20:
            add(day, "count", 30, note="First count")
            level = 30
        for _ in range(sum(rng.random() < 0.35 for _ in range(round(3 * busy)))):
            add(day, "take", rng.choice([1, 1, 1, 2]), backdated=rng.random() < 0.1,
                **({"note": "For the visitors"} if rng.random() < 0.02 else {}))
        if rng.random() < 0.03:
            add(day, "add", 1, put_back=True)
        if rng.random() < 0.02 or (level is not None and rng.random() < 0.05):
            add(day, "add", rng.choice([6, 12, 24]), **({"note": "Bulk pack"} if rng.random() < 0.3 else {}))
        if rng.random() < 0.015:
            add(day, "count", rng.randrange(0, 40), backdated=rng.random() < 0.5)
        if rng.random() < 0.004:
            add(day, "take", 60)        # more than there are: the level stops at zero
        if rng.random() < 0.01 and back:
            add(day, rng.choice(["take", "count"]), 2)
            events[-1]["date"] = (day + timedelta(days=1)).isoformat()   # from a phone a time zone ahead: tomorrow's
    return engine.ordered(events)


def numbers(events, folded, today, notes=None):
    """Everything the sensors and the card are given, for comparing a folded log with the whole one."""
    paused = engine.paused_days([{"start": (today - timedelta(days=40)).isoformat(),
                                  "end": (today - timedelta(days=33)).isoformat()}], today)
    return {
        "stats": engine.stats(events, today, 6, paused, folded),
        "stats, no pause": engine.stats(events, today, 0, frozenset(), folded),
        "series": engine.series(events, notes or {}, today, 366, folded),
        "daily": engine.daily(events, folded),
        "replay": engine.replay(events, folded),
        "since": engine.tracking_since(events, folded),
    }


@pytest.mark.parametrize("seed", range(12))
def test_folding_changes_no_number(seed):
    events = make_log(seed)
    whole = numbers(events, None, TODAY)
    before = copy.deepcopy(events)
    for keep in (0, 1, 30, KEEP_DAYS, 700, 1090, 2000):
        folded, kept = engine.fold(events, start_of(TODAY - timedelta(days=keep)))
        if keep == 2000:
            assert folded is None and kept == events        # nothing that old
            continue
        assert len(kept) < len(events) and all(e["ts"] >= folded["until"] for e in kept)
        assert numbers(kept, folded, TODAY) == whole, f"kept {keep} days"
    assert events == before         # the log it was given is left as it was


@pytest.mark.parametrize("seed", range(6))
def test_folding_a_bit_at_a_time_is_the_same_as_all_at_once(seed):
    events = make_log(seed)
    whole = numbers(events, None, TODAY)
    folded, kept = None, events
    for keep in range(1080, 300, -45):
        folded, kept = engine.fold(kept, start_of(TODAY - timedelta(days=keep)), folded)
        assert numbers(kept, folded, TODAY) == whole, f"kept {keep} days"
    at_once, kept_at_once = engine.fold(events, folded["until"])
    assert folded == at_once and kept == kept_at_once


def test_folding_keeps_the_numbers_when_the_log_starts_with_takes_or_restocks_only():
    """No stocktake at all (the level starts unknown, and tracking starts at the first take), then restocks only."""
    takes = [e for e in make_log(3) if e["kind"] == "take"]
    restocks = [e for e in make_log(4) if e["kind"] == "add"]
    for events in (takes, restocks, takes + restocks, []):
        folded, kept = engine.fold(events, start_of(TODAY - timedelta(days=KEEP_DAYS)))
        assert numbers(kept, folded, TODAY) == numbers(events, None, TODAY)


def test_a_folded_day_is_listed_as_its_totals_with_its_notes():
    day = TODAY - timedelta(days=500)
    events = [e for e in make_log(1) if e["date"] != day.isoformat()]
    extra = [{"id": "a", "seq": 9001, "ts": start_of(day)[:11] + "20:00:00+00:00", "date": day.isoformat(), "kind": "add",
              "n": 12, "note": "Bulk pack on special"},
             {"id": "b", "seq": 9002, "ts": start_of(day)[:11] + "21:00:00+00:00", "date": day.isoformat(), "kind": "take", "n": 1},
             {"id": "c", "seq": 9003, "ts": start_of(day)[:11] + "22:00:00+00:00", "date": day.isoformat(), "kind": "take",
              "n": 2, "note": "Visitors"},
             {"id": "d", "seq": 9004, "ts": start_of(day)[:11] + "23:00:00+00:00", "date": day.isoformat(), "kind": "count",
              "n": 20, "note": "Recount"}]
    folded, kept = engine.fold(engine.ordered(events + extra), start_of(TODAY - timedelta(days=KEEP_DAYS)))
    record = engine.day_record(kept, {day.isoformat(): "A day note"}, day, folded)
    assert (record["used"], record["added"], record["count"], record["note"]) == (3, 12, 20, "A day note")
    assert [(e["kind"], e["n"], e.get("note")) for e in record["events"]] == [
        ("add", 12, "Bulk pack on special"), ("take", 3, "Visitors"), ("count", 20, "Recount")]
    assert all(e["folded"] and e["backdated"] and "id" not in e for e in record["events"])
    # ... and in the export, in day order before the events still kept one by one
    listed = engine.folded_events(folded)
    assert [e["date"] for e in listed] == sorted(e["date"] for e in listed)
    assert sum(e["n"] for e in listed if e["kind"] == "take") + sum(e["n"] for e in kept if e["kind"] == "take") \
        == sum(e["n"] for e in events + extra if e["kind"] == "take")


# A change to a day that's already folded -----------------------------------------------------------------

def steady_log(today: date = TODAY) -> list[dict]:
    """Two years where the cupboard never runs out, so the level is the same whichever way it's worked out."""
    events = []

    def add(back: int, kind: str, n: int, hour: int) -> None:
        day = today - timedelta(days=back)
        when = datetime(day.year, day.month, day.day, hour, tzinfo=BRISBANE).astimezone(timezone.utc)
        events.append({"id": f"{back}-{kind}-{hour}", "seq": len(events) + 1, "ts": when.isoformat(timespec="seconds"),
                       "date": day.isoformat(), "kind": kind, "n": n})

    add(730, "count", 500, 8)
    for back in range(729, 0, -1):
        if back % 3 == 0:
            add(back, "take", 1, 9)
        if back % 90 == 0:
            add(back, "add", 12, 15)
        if back in (650, 420):
            add(back, "count", 400, 18)
    return engine.ordered(events)


def backdated(day: date, kind: str, n: int, seq: int, **extra) -> dict:
    """What StockStore writes for something filled in later: midday, or the end of the day for a stocktake."""
    when = datetime(day.year, day.month, day.day, 23 if kind == "count" else 12, 59 if kind == "count" else 0,
                    59 if kind == "count" else 0, tzinfo=BRISBANE).astimezone(timezone.utc)
    return {"id": f"late{seq}", "seq": seq, "ts": when.isoformat(timespec="seconds"), "date": day.isoformat(),
            "kind": kind, "n": n, "backdated": True, **extra}


@pytest.mark.parametrize("back", [725, 651, 650, 649, 500, 421, 420, 419, KEEP_DAYS + 1])
@pytest.mark.parametrize("kind", ["take", "add", "back", "count"])
def test_a_change_to_a_folded_day_gives_what_the_whole_log_would(back, kind):
    events = steady_log()
    day = TODAY - timedelta(days=back)
    late = backdated(day, "add" if kind == "back" else kind, 300 if kind == "count" else 3, 99999,
                     **({"put_back": True} if kind == "back" else {}))
    whole = numbers(engine.ordered(events + [late]), None, TODAY)

    folded, kept = engine.fold(events, start_of(TODAY - timedelta(days=KEEP_DAYS)))
    if kind == "count":
        engine.fold_count(folded, late["date"], late["ts"], late["n"])
    else:
        engine.fold_change(folded, late["kind"], late["date"], late["ts"], late["n"], put_back=kind == "back")
    assert numbers(kept, folded, TODAY) == whole


@pytest.mark.parametrize("back", [720, 651, 648, 420, 402])
def test_undoing_on_a_folded_day_gives_what_the_whole_log_would(back):
    events = steady_log()
    day = (TODAY - timedelta(days=back)).isoformat()
    ts = backdated(TODAY - timedelta(days=back), "take", 1, 0)["ts"]
    without = [e for e in events if not (e["date"] == day and e["kind"] == "take")]
    assert len(without) == len(events) - 1
    folded, kept = engine.fold(events, start_of(TODAY - timedelta(days=KEEP_DAYS)))
    assert engine.fold_undo(folded, "take", day, ts, 5) == 1        # there was only the one to undo
    assert numbers(kept, folded, TODAY) == numbers(without, None, TODAY)
    assert engine.fold_undo(folded, "take", day, ts, 1) == 0

    folded, kept = engine.fold(events, start_of(TODAY - timedelta(days=KEEP_DAYS)))
    assert engine.fold_put_back(folded, day, ts) is True             # the same, as the card's Put one back does it
    assert numbers(kept, folded, TODAY)["stats"].used_total == numbers(without, None, TODAY)["stats"].used_total
    assert engine.fold_put_back(folded, day, ts) is False            # none left to undo: one put back
    assert folded["days"][day]["returned"] >= 1


# The store ----------------------------------------------------------------------------------------------

async def _setup(hass, hass_storage, events, version=1, **data):
    await hass.config.async_set_time_zone("Australia/Brisbane")
    hass_storage[f"{DOMAIN}.{ENTRY_ID}"] = {"version": version, "minor_version": 1, "key": f"{DOMAIN}.{ENTRY_ID}",
                                           "data": {"events": copy.deepcopy(events), "notes": {}, "paused": [], **data}}
    entry = MockConfigEntry(domain=DOMAIN, title="Toilet paper", data={"name": "Toilet paper", "unit": "rolls"},
                            options={"low_level": 6}, entry_id=ENTRY_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, hass.data[DOMAIN][entry.entry_id]["store"]


def states(hass) -> dict:
    return {s.entity_id: (s.state, {k: v for k, v in s.attributes.items()}) for s in hass.states.async_all()
            if "toilet_paper" in s.entity_id}


async def test_a_version_1_log_loads_folds_and_gives_the_same_numbers(hass, hass_storage, hass_ws_client):
    await hass.config.async_set_time_zone("Australia/Brisbane")
    TODAY = dt_util.now().date()        # the real day: the test client's sign-in doesn't survive a frozen clock
    events = make_log(5, today=TODAY - timedelta(days=1))
    whole = engine.stats(events, TODAY, 6)
    entry, store = await _setup(hass, hass_storage, events)

    assert store.stats(TODAY, 6) == whole
    assert store.folded and len(store.events) < len(events) / 2
    assert min(e["date"] for e in store.events) >= (TODAY - timedelta(days=KEEP_DAYS + 1)).isoformat()
    saved = hass_storage[f"{DOMAIN}.{ENTRY_ID}"]
    assert saved["version"] == 2 and saved["data"]["folded"] == store.folded and saved["data"]["events"] == store.events
    assert hass.states.get("sensor.toilet_paper_in_storage").state == str(whole.in_storage)
    assert hass.states.get("sensor.toilet_paper_used_total").state == str(whole.used_total)

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/overview", "entry_id": entry.entry_id, "days": 366})
    overview = (await client.receive_json())["result"]
    assert overview["stats"] == whole.as_dict()
    assert overview["series"] == engine.series(events, {}, TODAY, 366)
    await client.send_json_auto_id({"type": f"{DOMAIN}/events", "entry_id": entry.entry_id})
    export = (await client.receive_json())["result"]["events"]
    assert sum(e["n"] for e in export if e["kind"] == "take") == whole.used_total

    # a restart reads the folded file back to the same numbers, and doesn't fold again
    before, kept = states(hass), list(store.events)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    store = hass.data[DOMAIN][entry.entry_id]["store"]
    assert states(hass) == before and store.events == kept and store.stats(TODAY, 6) == whole


async def test_a_short_version_1_log_is_left_as_it_is(hass, hass_storage, freezer):
    freezer.move_to("2026-10-14 15:00:00+10:00")
    events = make_log(2, days=KEEP_DAYS + FOLD_EVERY - 2)       # not yet a month past what's kept
    entry, store = await _setup(hass, hass_storage, events)
    assert store.folded is None and store.events == events
    assert "folded" not in hass_storage[f"{DOMAIN}.{ENTRY_ID}"]["data"]
    assert store.stats(TODAY, 6) == engine.stats(events, TODAY, 6)


async def test_folding_goes_on_as_the_days_pass(hass, hass_storage, freezer):
    freezer.move_to("2026-10-14 15:00:00+10:00")
    events = make_log(8, days=KEEP_DAYS + FOLD_EVERY - 2)
    entry, store = await _setup(hass, hass_storage, events)
    assert store.folded is None
    for days_on in (1, 45, 80):        # a press now and then: the first is too soon to fold, the others each fold a month
        freezer.move_to(datetime(2026, 10, 14, 15, tzinfo=BRISBANE) + timedelta(days=days_on))
        today = dt_util.now().date()
        await hass.services.async_call("button", "press", {"entity_id": "button.toilet_paper_take_one"}, blocking=True)
        await hass.async_block_till_done()
        whole = engine.stats(events + [store.events[-1]], today, 6)
        events = events + [store.events[-1]]
        assert store.stats(today, 6) == whole
        assert (store.folded is not None) == (days_on > 1)
        assert store.events[0]["ts"] >= start_of(today - timedelta(days=KEEP_DAYS + FOLD_EVERY))
    assert hass_storage[f"{DOMAIN}.{ENTRY_ID}"]["data"]["folded"] == store.folded


async def test_a_large_log_stays_small_and_is_worked_out_once_per_change(hass, hass_storage, freezer, monkeypatch):
    freezer.move_to("2026-10-14 15:00:00+10:00")
    events = make_log(21, days=3650, busy=14.0)      # ten years of a busy household
    assert len(events) > 50_000
    whole = engine.stats(events, TODAY, 6)
    entry, store = await _setup(hass, hass_storage, events)
    assert store.stats(TODAY, 6) == whole
    assert len(store.events) < len(events) / 7       # a little over a year of them left
    assert len(store.folded["days"]) > 3000

    calls = []
    real = engine.stats
    monkeypatch.setattr(engine, "stats", lambda *args, **kwargs: calls.append(1) or real(*args, **kwargs))
    await hass.services.async_call("button", "press", {"entity_id": "button.toilet_paper_take_one"}, blocking=True)
    await hass.async_block_till_done()
    assert len(calls) == 1                           # every sensor from the one working-out
    assert hass.states.get("sensor.toilet_paper_used_total").state == str(whole.used_total + 1)
    assert hass.states.get("sensor.toilet_paper_used_today").state == str(whole.used_today + 1)

    # nothing changed: asking again, from sensors or cards, works nothing out
    for _ in range(5):
        store.stats(TODAY, 6)
    assert len(calls) == 1
    # a new day, or a new running-low level, is worked out afresh
    freezer.move_to("2026-10-15 00:00:06+10:00")
    assert store.stats(dt_util.now().date(), 6).used_today == 0 and len(calls) == 2
    assert store.stats(dt_util.now().date(), 9).low_level == 9 and len(calls) == 3


async def test_the_cache_follows_every_kind_of_change(hass, hass_storage, hass_ws_client):
    entry, store = await _setup(hass, hass_storage, [])
    TODAY = dt_util.now().date()
    client = await hass_ws_client(hass)

    async def ws(**msg):
        await client.send_json_auto_id({"entry_id": entry.entry_id, **msg})
        return (await client.receive_json())["result"]

    def check():
        assert store.stats(TODAY, 6) == engine.stats(store.events, TODAY, 6, store.paused_days(TODAY), store.folded)
        return store.stats(TODAY, 6)

    await ws(type=f"{DOMAIN}/stocktake", count=20)
    assert check().in_storage == 20
    await ws(type=f"{DOMAIN}/change", kind="take", delta=3)
    assert check().in_storage == 17
    await ws(type=f"{DOMAIN}/change", kind="take", delta=-1)
    assert check().used_today == 2
    await ws(type=f"{DOMAIN}/put_back")
    assert check().used_today == 1
    await ws(type=f"{DOMAIN}/change", kind="add", delta=6)
    assert check().in_storage == 25
    await ws(type=f"{DOMAIN}/delete_event", event_id=store.events[-1]["id"])
    assert check().in_storage == 19
    await hass.services.async_call(DOMAIN, "pause", {}, blocking=True)
    assert check().paused
    await hass.services.async_call(DOMAIN, "resume", {}, blocking=True)
    hass.config_entries.async_update_entry(entry, options={"low_level": 19})
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.toilet_paper_running_low").state == "on"


async def test_changes_to_a_folded_day_through_the_store(hass, hass_storage, hass_ws_client):
    await hass.config.async_set_time_zone("Australia/Brisbane")
    TODAY = dt_util.now().date()
    events = steady_log(TODAY)
    entry, store = await _setup(hass, hass_storage, events)
    kept = len(store.events)
    old = TODAY - timedelta(days=500)       # nothing logged that day
    client = await hass_ws_client(hass)

    async def ws(**msg):
        await client.send_json_auto_id({"entry_id": entry.entry_id, "date": old.isoformat(), **msg})
        return (await client.receive_json())["result"]

    def whole(*late):
        return engine.stats(engine.ordered(events + list(late)), TODAY, 6)

    assert (await ws(type=f"{DOMAIN}/change", kind="take", delta=2, note="Found the receipt")) == {"changed": 2}
    take = backdated(old, "take", 2, 9001)
    assert store.stats(TODAY, 6) == whole(take) and len(store.events) == kept
    day = (await ws(type=f"{DOMAIN}/overview"))["day"]
    assert day["used"] == 2 and [(e["kind"], e["n"], e["note"]) for e in day["events"]] == [("take", 2, "Found the receipt")]

    assert (await ws(type=f"{DOMAIN}/change", kind="take", delta=-1)) == {"changed": -1}
    take["n"] = 1
    assert store.stats(TODAY, 6) == whole(take)

    await ws(type=f"{DOMAIN}/stocktake", count=300)
    count = backdated(old, "count", 300, 9002)
    assert store.stats(TODAY, 6) == whole(take, count)
    assert (await ws(type=f"{DOMAIN}/put_back")) == {"undone": True}
    assert store.stats(TODAY, 6).used_total == whole(count).used_total
    assert (await ws(type=f"{DOMAIN}/change", kind="take", delta=-5)) == {"changed": 0}      # nothing left to undo
    assert len(store.events) == kept and hass_storage[f"{DOMAIN}.{ENTRY_ID}"]["data"]["folded"] == store.folded

    # new entries carry on numbering after the folded ones
    await hass.services.async_call("button", "press", {"entity_id": "button.toilet_paper_take_one"}, blocking=True)
    assert store.events[-1]["seq"] == max(e["seq"] for e in events) + 1
