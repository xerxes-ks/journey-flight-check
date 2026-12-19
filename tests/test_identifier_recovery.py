"""Synthetic provider responses only. No credentials, network or trip records."""
import datetime as dt

import pytest

from flightcheck import check_flight
from flightcheck.model import parse_time
from flightcheck.store import MemoryStore
from flightcheck.track import list_event_log, load_track, start_track, tick

NOW = parse_time("2027-03-15T01:00:00Z")
REQUEST = {"flight": "JL913", "date": "2027-03-15", "origin": "HND"}
EMPTY = (200, {"flights": []})


def response(ident="JAL913", origin="HND", **extra):
    return 200, {"flights": [{
        "ident_icao": ident, "origin": {"code_iata": origin, "timezone": "Asia/Tokyo"},
        "destination": {"code_iata": "OKA", "timezone": "Asia/Tokyo"},
        "scheduled_out": "2027-03-15T06:00:00Z", "scheduled_in": "2027-03-15T09:00:00Z",
        **extra,
    }]}


def provider(calls, replies):
    def fetch(path, params):
        calls.append(path)
        return replies.get(path, EMPTY)
    return fetch


def subscribe(store, fetch, **options):
    return start_track(
        {**REQUEST, "webhook_url": "https://example.test/alerts", **options},
        now=NOW, store=store, fetch=fetch, deliver=ack,
    )["tracking_id"]


def ack(*args, **kwargs):
    return {"ok": True}


@pytest.mark.parametrize("ticket,lookup", [
    ("JL913", "JAL913"), ("JL754", "JAL754"), ("JL910", "JAL910"),
    ("AM123", "AMX123"), ("BA123", "BAW123"), ("Y4123", "VOI123"), ("GK123", "JJP123"),
])
def test_icao_first_preserves_ticket_even_when_iata_missing(ticket, lookup):
    calls = []
    result = check_flight({**REQUEST, "flight": ticket}, now=NOW,
                          fetch=provider(calls, {"/flights/" + lookup: response(lookup)}))
    assert calls == ["/flights/" + lookup]
    assert result.ok and result.flight.ident_iata == result.flight.ident == ticket
    assert ticket in result.summary
    assert result.cost_usd_est == 0.005


@pytest.mark.parametrize("miss", [
    EMPTY, (404, {}), response(scheduled_out="2027-03-16T06:00:00Z"),
    response(origin="NRT"), response("JAL123"),
])
def test_fallback_persists_across_ticks_and_switches_back_on_miss(miss):
    store, calls = MemoryStore(), []
    replies = {"/flights/JAL913": miss, "/flights/JL913": response()}
    fetch = provider(calls, replies)
    tid = subscribe(store, fetch)
    assert calls == ["/flights/JAL913", "/flights/JL913"]
    assert list_event_log(store, tid)[0]["flight"] == "JL913"
    assert load_track(store, tid)["last_snapshot"]["cost_usd_est"] == 0.01
    for expected in (["/flights/JL913"], ["/flights/JL913", "/flights/JAL913"], ["/flights/JAL913"]):
        calls.clear()
        due = parse_time(load_track(store, tid)["next_check_at"])
        tick(store=store, now=due, fetch=fetch, deliver=ack)
        assert calls == expected
        replies.clear()
        replies["/flights/JAL913"] = response()
    assert load_track(store, tid)["flight"] == "JL913"


@pytest.mark.parametrize("status", [401, 429, 503])
def test_provider_errors_do_not_double_spend(status):
    calls = []
    result = check_flight(REQUEST, now=NOW, fetch=provider(calls, {"/flights/JAL913": (status, {})}))
    assert not result.ok and calls == ["/flights/JAL913"]


def test_fallback_obeys_request_and_daily_limits():
    calls = []
    result = check_flight({**REQUEST, "budget_usd": 0.005}, now=NOW, fetch=provider(calls, {}))
    assert result.error["code"] == "budget_exceeded"
    assert calls == ["/flights/JAL913"]
    calls.clear()
    store = MemoryStore()
    start_track({**REQUEST, "webhook_url": "https://example.test/hook"}, now=NOW,
                store=store, budget=0.005, fetch=provider(calls, {}), deliver=ack)
    assert calls == ["/flights/JAL913"]


def test_repeated_misses_signal_once_and_expire_without_spend(caplog):
    store, calls = MemoryStore(), []
    fetch = provider(calls, {})
    tid = subscribe(store, fetch)
    for hour in (1, 2, 3):
        tick(store=store, now=NOW + dt.timedelta(hours=hour), fetch=fetch, deliver=ack)
    assert [e["event"] for e in reversed(list_event_log(store, tid))] == ["tracking_started", "check_failed"]
    calls.clear()
    assert caplog.messages == ["flight_lookup_missed_three_checks"]
    for day in (17, 18):
        tick(store=store, now=parse_time(f"2027-03-{day}T00:00:00+09:00"), fetch=fetch,
             deliver=ack, budget=0)
    rec = load_track(store, tid)
    assert rec["ended"] and rec["next_check_at"] is None and not calls
    assert rec["last_snapshot"]["status"] == "unknown"
    assert rec["last_snapshot"]["final"] and rec["last_snapshot"]["calls"] == []
    assert [e["event"] for e in reversed(list_event_log(store, tid))][2:] == ["tracking_ended"]


def test_arrival_deadline_survives_a_missing_snapshot():
    store, calls = MemoryStore(), []
    tid = subscribe(store, provider(calls, {"/flights/JAL913": response(estimated_in="2027-03-15T12:00:00Z")}))
    calls.clear()
    fetch = provider(calls, {})
    tick(store=store, now=parse_time("2027-03-15T21:05:00Z"), fetch=fetch, deliver=ack)
    assert calls and not load_track(store, tid)["ended"]
    calls.clear()
    tick(store=store, now=parse_time("2027-03-16T00:00:00Z"), fetch=fetch, deliver=ack)
    assert not calls and load_track(store, tid)["ended"]


def test_no_wrong_flight_and_no_unverified_prefix_guess():
    calls = []
    wrong = response("JAL999")
    result = check_flight(REQUEST, now=NOW, fetch=provider(calls, {
        "/flights/JAL913": wrong, "/flights/JL913": wrong,
    }))
    assert not result.ok and result.error["code"] == "flight_not_found"
    calls.clear()
    check_flight({**REQUEST, "flight": "XX999"}, now=NOW, fetch=provider(calls, {}))
    assert calls == ["/flights/XX999"]


def test_recovery_resets_misses_and_subscribers_share_fallback():
    store, calls = MemoryStore(), []
    replies = {}
    fetch = provider(calls, replies)
    tid = subscribe(store, fetch)
    subscribe(store, fetch, webhook_url="https://example.test/second")
    calls.clear()
    replies["/flights/JL913"] = response()
    tick(store=store, now=NOW + dt.timedelta(hours=1), fetch=fetch, deliver=ack)
    assert calls == ["/flights/JAL913", "/flights/JL913"]
    assert load_track(store, tid)["fail_count"] == 0
    replies.clear()
    for _ in range(2):
        due = parse_time(load_track(store, tid)["next_check_at"])
        tick(store=store, now=due, fetch=fetch, deliver=ack)
    assert load_track(store, tid)["fail_count"] == 2
    assert "check_failed" not in [e["event"] for e in list_event_log(store, tid)]


@pytest.mark.parametrize("field,alias", [("codeshares", "JAL913"), ("codeshares_iata", "JL913")])
def test_codeshare_matches_ticket_without_losing_operating_carrier(field, alias):
    store, calls = MemoryStore(), []
    partner = response("XXA42", ident_iata="XX42", **{field: ["YY99", alias]})
    tid = subscribe(store, provider(calls, {"/flights/JAL913": partner}))
    assert calls == ["/flights/JAL913"]
    event = list_event_log(store, tid)[0]
    flight = event["snapshot"]["flight"]
    assert event["flight"] == flight["ident"] == flight["ident_iata"] == "JL913"
    assert flight["ident_icao"] == "XXA42" and flight["live"]


@pytest.mark.parametrize("partner", [
    response("XXA42", codeshares=["JAL9130"], codeshares_iata=None),
    response("XXA42", codeshares_iata="JL913"),
    response("XXA42", origin="NRT", codeshares=["JAL913"]),
    response("XXA42", scheduled_out="2027-03-16T06:00:00Z", codeshares_iata=["JL913"]),
])
def test_codeshare_still_requires_exact_alias_origin_and_date(partner):
    result = check_flight(REQUEST, now=NOW, fetch=provider([], {
        "/flights/JAL913": partner, "/flights/JL913": partner,
    }))
    assert not result.ok and not result.flight.live


def airborne_track(store):
    delayed = response(actual_off="2027-03-15T07:00:00Z", estimated_in="2027-03-15T10:00:00Z",
                       gate_origin="A1")
    tid = start_track(
        {**REQUEST, "webhook_url": "https://example.test/airborne"},
        now=parse_time("2027-03-15T07:05:00Z"), store=store, deliver=ack,
        fetch=provider([], {"/flights/JAL913": delayed}),
    )["tracking_id"]
    snapshot = load_track(store, tid)["last_snapshot"]
    assert snapshot["phase"] == "airborne" and snapshot["flight"]["gate_origin"] == "A1"
    assert "delay_likely" in [e["event"] for e in list_event_log(store, tid)]
    return tid


def test_expiring_delayed_airborne_snapshot_only_emits_tracking_ended():
    store, calls = MemoryStore(), []
    tid = airborne_track(store)
    before = len(list_event_log(store, tid))
    tick(store=store, now=parse_time("2027-03-17T00:00:00+09:00"), fetch=provider(calls, {}), deliver=ack)
    events = list(reversed(list_event_log(store, tid)))[before:]
    assert [event["event"] for event in events] == ["tracking_ended"]
    assert events[0]["snapshot"]["status"] == "unknown" and not calls


def test_airborne_protection_survives_missing_updates_until_day_bound():
    store, calls = MemoryStore(), []
    tid = airborne_track(store)
    for when in ("2027-03-15T21:00:00Z", "2027-03-15T23:00:00Z"):
        tick(store=store, now=parse_time(when), fetch=provider(calls, {}), deliver=ack)
        assert not load_track(store, tid)["ended"]
    assert len(calls) == 4
    tick(store=store, now=parse_time("2027-03-17T00:00:00+09:00"), fetch=provider(calls, {}), deliver=ack)
    assert load_track(store, tid)["ended"] and len(calls) == 4


def test_blocked_fallback_counts_as_one_miss_but_skipped_checks_do_not():
    store, calls = MemoryStore(), []
    fetch = provider(calls, {})
    tid = subscribe(store, fetch, budget_usd=0.005)
    assert load_track(store, tid)["fail_count"] == 1
    for hour, cap, expected in [(1, 0.005, 1), (2, 0.010, 2), (3, 0.015, 3), (4, 0.020, 4)]:
        tick(store=store, now=NOW + dt.timedelta(hours=hour), fetch=fetch, deliver=ack, budget=cap)
        rec = load_track(store, tid)
        assert rec["fail_count"] == expected
        assert rec["last_snapshot"]["error"]["code"] == "budget_exceeded"
        assert calls == ["/flights/JAL913"] * expected
    assert [e["event"] for e in list_event_log(store, tid)].count("check_failed") == 1


def test_previous_flight_spend_cannot_turn_an_unattempted_lookup_into_a_miss():
    store, calls = MemoryStore(), []
    fetch = provider(calls, {})
    ids = [subscribe(store, fetch, flight=f) for f in ("XX100", "XX200")]
    calls.clear()
    # Two registration calls already cost 0.010. Only one more fits.
    result = tick(store=store, now=NOW + dt.timedelta(hours=1), fetch=fetch, deliver=ack, budget=0.016)
    assert len(calls) == 1 and result["skipped_budget"] == 1
    assert sorted(load_track(store, tid)["fail_count"] for tid in ids) == [1, 2]
