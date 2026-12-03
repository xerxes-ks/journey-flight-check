"""Generic private-fixture lookup. Synthetic ZZ* only; no live trip bytes."""

from __future__ import annotations

import json

import pytest

from flightcheck.model import parse_time
from flightcheck.private_fixtures import (
    BUNDLED_IDENTS,
    PrivateFixtureAdapter,
    PrivateFixtureError,
    lookup_private_fixture,
    matching_private_flight,
    private_fixture_path,
)
from flightcheck.store import MemoryStore, use_store
from tests.test_contract import SCHEMA_PATH, validator as schema_validator


TOKEN = "fixture-token"
IDENT = "ZZ100"
DATE = "2027-06-01"
ORIGIN = "ZZA"
DEST = "ZZB"
STD = "2027-06-01T09:00:00Z"
STA = "2027-06-01T12:30:00Z"
NEAR = "2027-06-01T06:00:00Z"


def _body(**overrides):
    flight = {
        "ident": IDENT,
        "ident_iata": IDENT,
        "origin": {"code_iata": ORIGIN, "timezone": "UTC"},
        "destination": {"code_iata": DEST, "timezone": "UTC"},
        "scheduled_out": STD,
        "scheduled_in": STA,
        "estimated_out": STD,
        "estimated_in": STA,
        "status": "Scheduled",
        "cancelled": False,
        "diverted": False,
    }
    flight.update(overrides)
    return {"flights": [flight]}


def _auth(extra=None):
    h = {"Authorization": f"Bearer {TOKEN}"}
    if extra:
        h.update(extra)
    return h


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("FLIGHTCHECK_TOKEN", TOKEN)
    monkeypatch.setenv("FLIGHTCHECK_STORAGE", "memory")
    monkeypatch.delenv("BLOB_READ_WRITE_TOKEN", raising=False)
    monkeypatch.delenv("FLIGHTAWARE_AEROAPI_KEY", raising=False)
    mem = MemoryStore()
    use_store(mem)
    yield mem
    use_store(None)


def test_path_is_ident_date_origin():
    assert private_fixture_path("zz 100", DATE, "zza") == (
        f"private-fixtures/{IDENT}/{DATE}/{ORIGIN}.json"
    )
    assert private_fixture_path("XX123", DATE, ORIGIN) == ""
    assert private_fixture_path("../tracks", DATE, ORIGIN) == ""
    assert private_fixture_path(IDENT, "not-a-date", ORIGIN) == ""
    assert private_fixture_path(IDENT, DATE, "ZZ") == ""


def test_matching_requires_destination_and_scheduled_times():
    good = matching_private_flight(
        _body(), ident=IDENT, date=DATE, origin=ORIGIN
    )
    assert good is not None
    assert matching_private_flight(
        _body(destination={"code_iata": "", "timezone": "UTC"}),
        ident=IDENT,
        date=DATE,
        origin=ORIGIN,
    ) is None
    assert matching_private_flight(
        _body(scheduled_in=None),
        ident=IDENT,
        date=DATE,
        origin=ORIGIN,
    ) is None
    assert matching_private_flight(
        _body(scheduled_out="2027-06-02T09:00:00Z"),
        ident=IDENT,
        date=DATE,
        origin=ORIGIN,
    ) is None
    assert matching_private_flight(
        _body(), ident="XX123", date=DATE, origin=ORIGIN
    ) is None


def test_bundled_idents_are_not_private_keys():
    for ident in BUNDLED_IDENTS:
        assert private_fixture_path(ident, DATE, ORIGIN) == ""


def test_lookup_uses_store_key(store):
    path = private_fixture_path(IDENT, DATE, ORIGIN)
    store.put_json(path, _body())
    row = lookup_private_fixture(IDENT, DATE, ORIGIN, store=store)
    assert row["destination"]["code_iata"] == DEST
    assert row["scheduled_out"] == STD
    assert row["scheduled_in"] == STA
    assert lookup_private_fixture("XX123", "2027-03-15", "XXA", store=store) is None


def test_adapter_lookup_rejects_network(store):
    adapter = PrivateFixtureAdapter(_body()["flights"][0])
    with pytest.raises(RuntimeError, match="cannot call AeroAPI"):
        adapter.fetch("/flights/ZZ100", {})
    flight = adapter.lookup(IDENT, DATE, origin=ORIGIN, now=parse_time(NEAR))
    assert flight is not None
    assert flight.destination == DEST
    assert flight.origin == ORIGIN
    assert flight.sched_out == parse_time(STD)
    assert flight.sched_in == parse_time(STA)
    assert adapter.lookup("YY456", DATE, origin=ORIGIN) is None
    assert adapter.spent == 0.0


def test_check_private_fixture_matches_route_and_times(store, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("network")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    store.put_json(private_fixture_path(IDENT, DATE, ORIGIN), _body())
    from api.check import handle

    status, payload = handle(
        "POST",
        _auth({"X-Flightcheck-Mode": "fixtures"}),
        {},
        {
            "flight": IDENT,
            "date": DATE,
            "origin": ORIGIN,
            "now": NEAR,
        },
    )
    assert status == 200, payload
    assert payload["ok"] is True
    assert payload["flight"]["origin"] == ORIGIN
    assert payload["flight"]["destination"] == DEST
    assert payload["flight"]["scheduled_out"]["local"].startswith(DATE)
    assert payload["flight"]["scheduled_in"]["local"].startswith(DATE)
    assert payload["cost_usd_est"] == 0.0
    with open(SCHEMA_PATH) as fh:
        schema_validator(json.load(fh)).validate(payload)


def test_check_does_not_relabel_bundled_xx123(store, monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network")),
    )
    store.put_json(
        "private-fixtures/XX123/2027-03-15/XXA.json",
        _body(ident="XX123", ident_iata="XX123", origin={"code_iata": "XXA", "timezone": "UTC"}),
    )
    from api.check import handle

    status, payload = handle(
        "POST",
        _auth({"X-Flightcheck-Mode": "fixtures"}),
        {},
        {
            "flight": "XX123",
            "date": "2027-03-15",
            "origin": "XXA",
            "now": "2027-03-15T16:30:00Z",
        },
    )
    assert status == 200, payload
    assert payload["flight"]["ident_iata"] == "XX123"
    assert payload["flight"]["destination"] == "XXB"
    assert payload["flight"]["destination"] != DEST


def test_live_check_ignores_private_fixture(store, monkeypatch):
    store.put_json(private_fixture_path(IDENT, DATE, ORIGIN), _body())
    seen = {}
    from api import check as check_mod
    orig = check_mod.flightcheck_svc.check_flight

    def wrapped(req, **kw):
        seen["adapter"] = kw.get("adapter")
        seen["fetch"] = kw.get("fetch")
        seen["now"] = kw.get("now")
        return orig(req, **kw)

    monkeypatch.setattr(check_mod.flightcheck_svc, "check_flight", wrapped)
    from api.check import handle

    status, payload = handle(
        "POST",
        _auth(),
        {},
        {
            "flight": IDENT,
            "date": DATE,
            "origin": ORIGIN,
            "now": NEAR,
        },
    )
    assert status == 200, payload
    assert seen.get("adapter") is None
    assert seen.get("fetch") is None
    assert seen.get("now") is None
    assert (payload.get("flight") or {}).get("destination") != DEST


def _check(store_unused, body, **payload):
    del store_unused
    from api.check import handle

    return handle(
        "POST",
        _auth({"X-Flightcheck-Mode": "fixtures"}),
        {},
        {"flight": IDENT, "date": DATE, "origin": ORIGIN, "now": NEAR, **payload},
    )


def test_two_matching_rows_are_unavailable(store, monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network")),
    )
    first = _body()["flights"][0]
    second = dict(first)
    second["destination"] = {"code_iata": "ZZC", "timezone": "UTC"}
    body = {"flights": [first, second]}
    with pytest.raises(PrivateFixtureError):
        matching_private_flight(body, ident=IDENT, date=DATE, origin=ORIGIN)
    store.put_json(private_fixture_path(IDENT, DATE, ORIGIN), body)
    status, payload = _check(store, body)
    assert status == 200
    assert payload == {
        "ok": False,
        "error": {
            "code": "unavailable",
            "message": "private fixture unavailable",
            "retryable": False,
        },
    }
    assert "destination" not in payload


def test_one_of_several_rows_still_matches():
    other = dict(_body()["flights"][0])
    other["scheduled_out"] = "2027-06-02T09:00:00Z"
    other["scheduled_in"] = "2027-06-02T12:30:00Z"
    other["destination"] = {"code_iata": "ZZC", "timezone": "UTC"}
    row = matching_private_flight(
        {"flights": [other, _body()["flights"][0]]},
        ident=IDENT,
        date=DATE,
        origin=ORIGIN,
    )
    assert row["destination"]["code_iata"] == DEST
    assert row["scheduled_out"] == STD


def test_malformed_flights_is_unavailable(store, monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network")),
    )
    body = {"flights": 23}
    with pytest.raises(PrivateFixtureError):
        matching_private_flight(body, ident=IDENT, date=DATE, origin=ORIGIN)
    store.put_json(private_fixture_path(IDENT, DATE, ORIGIN), body)
    status, payload = _check(store, body)
    assert status == 200
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unavailable"
    assert payload["error"]["retryable"] is False


def test_invalid_origin_timezone_is_unavailable(store, monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network")),
    )
    body = _body(origin={"code_iata": ORIGIN, "timezone": "Not/AZone"})
    with pytest.raises(PrivateFixtureError):
        matching_private_flight(body, ident=IDENT, date=DATE, origin=ORIGIN)
    store.put_json(private_fixture_path(IDENT, DATE, ORIGIN), body)
    status, payload = _check(store, body)
    assert status == 200
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unavailable"
    assert payload.get("flight", {}).get("destination") != DEST


def _assert_unavailable(store, monkeypatch, body):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network")),
    )
    with pytest.raises(PrivateFixtureError):
        matching_private_flight(body, ident=IDENT, date=DATE, origin=ORIGIN)
    store.put_json(private_fixture_path(IDENT, DATE, ORIGIN), body)
    status, payload = _check(store, body)
    assert status == 200
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unavailable"
    assert payload["error"]["retryable"] is False
    assert "flight" not in payload


def test_invalid_scheduled_out_is_unavailable(store, monkeypatch):
    _assert_unavailable(store, monkeypatch, _body(scheduled_out="not-a-time"))


def test_invalid_scheduled_in_is_unavailable(store, monkeypatch):
    _assert_unavailable(store, monkeypatch, _body(scheduled_in="not-a-time"))


def test_non_string_ident_is_unavailable(store, monkeypatch):
    _assert_unavailable(store, monkeypatch, _body(ident=12))


def test_invalid_private_fixture_does_not_call_aeroapi(store, monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network")),
    )
    store.put_json(
        private_fixture_path(IDENT, DATE, ORIGIN),
        _body(scheduled_in=None),
    )
    from api.check import handle

    status, payload = handle(
        "POST",
        _auth({"X-Flightcheck-Mode": "fixtures"}),
        {},
        {
            "flight": IDENT,
            "date": DATE,
            "origin": ORIGIN,
            "now": NEAR,
        },
    )
    assert payload["ok"] is False
    assert (payload.get("error") or {}).get("code") in ("flight_not_found", "not_found")
    assert status in (200, 404)
