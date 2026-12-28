"""The card's WebSocket API and the services, on a real (test) Home Assistant."""
from datetime import timedelta

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.stock_track.const import DOMAIN


@pytest.fixture
async def entry(hass: HomeAssistant):
    await hass.config.async_set_time_zone("Australia/Brisbane")
    e = MockConfigEntry(domain=DOMAIN, title="Toilet paper", data={"name": "Toilet paper", "unit": "rolls"},
                        options={"icon": "mdi:paper-roll", "low_level": 6})
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    return e


async def _ws(client, **msg):
    await client.send_json_auto_id(msg)
    return await client.receive_json()


async def test_household_start_and_a_roll_taken(hass, hass_ws_client, entry):
    client = await hass_ws_client(hass)
    today = dt_util.now().date()
    two_days_ago = (today - timedelta(days=2)).isoformat()
    r = await _ws(client, type=f"{DOMAIN}/change", entry_id=entry.entry_id, kind="add", delta=8, date=two_days_ago,
                  note="Moved 8 rolls into storage")
    assert r["success"] and r["result"] == {"changed": 8}
    r = await _ws(client, type=f"{DOMAIN}/stocktake", entry_id=entry.entry_id, count=37, note="Inventory")
    assert r["success"] and r["result"] == {"in_storage": 37}
    r = await _ws(client, type=f"{DOMAIN}/overview", entry_id=entry.entry_id, days=7)
    o = r["result"]
    assert o["resource"]["name"] == "Toilet paper" and o["resource"]["unit"] == "rolls"
    assert o["stats"]["in_storage"] == 37 and o["stats"]["last_restock_amount"] == 8
    assert o["series"][-3]["added"] == 8 and o["series"][-1]["count"] == 37
    # A roll out of storage, then undone, then out again.
    for delta, left in ((1, 36), (-1, 37), (1, 36)):
        r = await _ws(client, type=f"{DOMAIN}/change", entry_id=entry.entry_id, kind="take", delta=delta)
        assert r["success"], r
        assert hass.states.get("sensor.toilet_paper_in_storage").state == str(left)
    assert hass.states.get("sensor.toilet_paper_used_today").state == "1"


async def test_undo_never_takes_away_more_than_was_logged(hass, hass_ws_client, entry):
    client = await hass_ws_client(hass)
    await _ws(client, type=f"{DOMAIN}/stocktake", entry_id=entry.entry_id, count=10)
    r = await _ws(client, type=f"{DOMAIN}/change", entry_id=entry.entry_id, kind="take", delta=-3)
    assert r["result"] == {"changed": 0}
    await _ws(client, type=f"{DOMAIN}/change", entry_id=entry.entry_id, kind="take", delta=2)
    r = await _ws(client, type=f"{DOMAIN}/change", entry_id=entry.entry_id, kind="take", delta=-5)
    assert r["result"] == {"changed": -2}
    assert hass.states.get("sensor.toilet_paper_in_storage").state == "10"


async def test_notes_delete_and_export(hass, hass_ws_client, entry):
    client = await hass_ws_client(hass)
    today = dt_util.now().date().isoformat()
    await _ws(client, type=f"{DOMAIN}/stocktake", entry_id=entry.entry_id, count=37)
    r = await _ws(client, type=f"{DOMAIN}/set_note", entry_id=entry.entry_id, date=today, note="  Inventory  ")
    assert r["result"] == {"note": "Inventory"}
    r = await _ws(client, type=f"{DOMAIN}/overview", entry_id=entry.entry_id, days=1)
    day = r["result"]["day"]
    assert day["note"] == "Inventory" and day["events"][0]["kind"] == "count"
    r = await _ws(client, type=f"{DOMAIN}/events", entry_id=entry.entry_id)
    assert r["result"]["notes"] == {today: "Inventory"} and r["result"]["events"][0]["n"] == 37
    r = await _ws(client, type=f"{DOMAIN}/delete_event", entry_id=entry.entry_id, event_id=day["events"][0]["id"])
    assert r["success"]
    assert hass.states.get("sensor.toilet_paper_in_storage").state == "unknown"
    r = await _ws(client, type=f"{DOMAIN}/delete_event", entry_id=entry.entry_id, event_id="nope")
    assert not r["success"] and r["error"]["code"] == "not_found"


async def test_refuses_the_future_and_unknown_resources(hass, hass_ws_client, entry):
    client = await hass_ws_client(hass)
    later = (dt_util.now().date() + timedelta(days=3)).isoformat()
    r = await _ws(client, type=f"{DOMAIN}/change", entry_id=entry.entry_id, kind="take", date=later)
    assert not r["success"] and r["error"]["code"] == "invalid"
    r = await _ws(client, type=f"{DOMAIN}/overview", entry_id="missing")
    assert not r["success"] and r["error"]["code"] == "not_found"
    r = await _ws(client, type=f"{DOMAIN}/change", entry_id=entry.entry_id, kind="count")
    assert not r["success"]


async def test_resources_list(hass, hass_ws_client, entry):
    client = await hass_ws_client(hass)
    r = await _ws(client, type=f"{DOMAIN}/resources")
    assert r["result"] == [{"entry_id": entry.entry_id, "name": "Toilet paper", "unit": "rolls",
                            "icon": "mdi:paper-roll", "low_level": 6}]


async def test_services(hass, entry):
    today = dt_util.now().date()
    await hass.services.async_call(DOMAIN, "restock", {"amount": 8, "date": today - timedelta(days=2),
                                                       "note": "Moved into storage"}, blocking=True)
    await hass.services.async_call(DOMAIN, "stocktake", {"count": 7}, blocking=True)
    await hass.services.async_call(DOMAIN, "take", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.toilet_paper_in_storage").state == "6"
    assert hass.states.get("binary_sensor.toilet_paper_running_low").state == "on"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "take", {"date": today + timedelta(days=5)}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "take", {"entry_id": "nope"}, blocking=True)


async def test_the_resource_list_is_loaded_once(hass: HomeAssistant, hass_ws_client):
    """Registering the card marks the resource list loaded, so the dashboards' own request doesn't load it again."""
    from homeassistant.components.lovelace import LOVELACE_DATA
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "lovelace", {})
    resources = hass.data[LOVELACE_DATA].resources
    loads, load = [], resources.async_load

    async def counted():
        loads.append(1)
        await load()

    resources.async_load = counted
    e = MockConfigEntry(domain=DOMAIN, title="Toilet paper", data={"name": "Toilet paper", "unit": "rolls"})
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    r = await _ws(client, type="lovelace/resources")
    assert [i["url"] for i in r["result"] if i["url"].startswith("/stock_track/")] != []
    assert len(loads) == 1


async def test_pause_and_resume(hass, entry):
    today = dt_util.now().date()
    store = hass.data[DOMAIN][entry.entry_id]["store"]
    await hass.services.async_call(DOMAIN, "stocktake", {"count": 50, "date": today - timedelta(days=20)}, blocking=True)
    for back in range(7, 21):
        await hass.services.async_call(DOMAIN, "take", {"date": today - timedelta(days=back)}, blocking=True)
    await hass.services.async_call(DOMAIN, "pause", {"date": today - timedelta(days=6)}, blocking=True)
    await hass.async_block_till_done()
    assert store.pausing
    assert hass.states.get("sensor.toilet_paper_weekly_use").state == "7.0"
    await hass.services.async_call(DOMAIN, "pause", {}, blocking=True)           # already paused: no second pause
    await hass.services.async_call(DOMAIN, "resume", {}, blocking=True)
    await hass.services.async_call(DOMAIN, "resume", {}, blocking=True)          # not paused: nothing changes
    await hass.async_block_till_done()
    assert store.paused == [{"start": (today - timedelta(days=6)).isoformat(), "end": today.isoformat()}]
    assert hass.states.get("sensor.toilet_paper_weekly_use").state == "7.0"     # the week away still left out
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "pause", {"entry_id": "not-a-resource"}, blocking=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id]["store"].paused == store.paused    # kept over a restart


async def test_paused_switch_shows_and_ends_a_pause(hass, hass_ws_client, entry):
    today = dt_util.now().date()
    store = hass.data[DOMAIN][entry.entry_id]["store"]
    other = MockConfigEntry(domain=DOMAIN, title="Tinned food", data={"name": "Tinned food", "unit": "tins"})
    other.add_to_hass(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)

    async def paused_since():
        return (await _ws(client, type=f"{DOMAIN}/overview", entry_id=entry.entry_id))["result"]["paused_since"]

    def switch(name="toilet_paper"):
        return hass.states.get(f"switch.{name}_paused")

    assert switch().state == "off" and switch().attributes["since"] is None
    assert await paused_since() is None

    # the pause action shows on the switch, with the day it started
    week_ago = (today - timedelta(days=7)).isoformat()
    await hass.services.async_call(DOMAIN, "pause", {"entry_id": entry.entry_id, "date": week_ago}, blocking=True)
    await hass.async_block_till_done()
    assert switch().state == "on" and switch().attributes["since"] == week_ago
    assert await paused_since() == week_ago
    assert switch("tinned_food").state == "off"

    # off resumes: today is the last paused day, as with the resume action
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.toilet_paper_paused"}, blocking=True)
    await hass.async_block_till_done()
    assert switch().state == "off"
    assert store.paused == [{"start": week_ago, "end": today.isoformat()}]
    assert await paused_since() is None

    # on pauses this resource only, from today; on again changes nothing
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.toilet_paper_paused"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.toilet_paper_paused"}, blocking=True)
    await hass.async_block_till_done()
    assert switch().state == "on" and switch().attributes["since"] == today.isoformat()
    assert store.paused[1:] == [{"start": today.isoformat(), "end": None}]
    assert not hass.data[DOMAIN][other.entry_id]["store"].pausing
