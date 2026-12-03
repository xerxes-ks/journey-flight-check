"""Private rehearsal fixtures for authorised fixture-mode /api/check.

Lookup key is normalised ident + origin-local date + origin IATA, on the
existing private Blob/Memory store. Bytes stay outside Git. Bundled
synthetic idents (XX123 / YY456 / XX321) are never relabelled.

This adapter has no HTTP client: it cannot call AeroAPI.
"""

from __future__ import annotations

import re
from typing import Optional
from zoneinfo import ZoneInfo

from .adapters.aeroapi import AeroAPIAdapter
from .exceptions import CheckError
from .model import UTC, Flight, normalize_ident, parse_time
from .store import Storage, StorageNotConfigured, get_store

# Keep in lockstep with flightcheck.mode.fixture_fetch mapping keys.
BUNDLED_IDENTS = frozenset(
    {"XX123", "XXX123", "YY456", "YYY456", "XX321", "XXX321"}
)

PRIVATE_FIXTURE_PREFIX = "private-fixtures"
IDENT_RE = re.compile(r"^[A-Z0-9]{2,8}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
IATA_RE = re.compile(r"^[A-Z]{3}$")


def private_fixture_path(ident: str, date: str, origin: str) -> str:
    """Store path, or empty when the key is not a safe lookup triple."""
    ident_n = normalize_ident(ident)
    day = str(date or "").strip()[:10]
    origin_n = normalize_ident(origin)
    if not IDENT_RE.fullmatch(ident_n) or not DATE_RE.fullmatch(day) or not IATA_RE.fullmatch(origin_n):
        return ""
    if ident_n in BUNDLED_IDENTS:
        return ""
    return f"{PRIVATE_FIXTURE_PREFIX}/{ident_n}/{day}/{origin_n}.json"


def is_bundled_ident(ident: str) -> bool:
    return normalize_ident(ident) in BUNDLED_IDENTS


class PrivateFixtureError(CheckError):
    """Present private-fixture bytes that must not be served."""

    def __init__(self, message: str = "private fixture unavailable"):
        super().__init__(message, code="unavailable")


def _ident_field(value) -> str:
    """Normalise a string ident. Absent is empty; a non-string is malformed."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise PrivateFixtureError("private fixture unavailable")
    return normalize_ident(value)


def _scheduled(value):
    """Parse a scheduled time. Absent is missing; a bad value is malformed."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise PrivateFixtureError("private fixture unavailable")
    try:
        parsed = parse_time(value)
    except (TypeError, ValueError, OverflowError):
        raise PrivateFixtureError("private fixture unavailable") from None
    if parsed is None:
        raise PrivateFixtureError("private fixture unavailable")
    return parsed


def _iata(value) -> str:
    if isinstance(value, dict):
        code = value.get("code_iata")
        if code is None or code == "":
            code = value.get("code")
        return _ident_field(code)
    return _ident_field(value)


def _origin_local_date(flight: dict) -> str:
    """Origin-local calendar date. Invalid timezone data is rejected."""
    t = _scheduled((flight or {}).get("scheduled_out"))
    if t is None:
        return ""
    origin = flight.get("origin") if isinstance(flight.get("origin"), dict) else {}
    tzname = origin.get("timezone")
    if tzname is None or tzname == "":
        return t.astimezone(UTC).date().isoformat()
    if not isinstance(tzname, str):
        raise PrivateFixtureError("private fixture unavailable")
    try:
        tz = ZoneInfo(tzname)
    except Exception:
        raise PrivateFixtureError("private fixture unavailable") from None
    return t.astimezone(tz).date().isoformat()


def _flight_list(body) -> list:
    if not isinstance(body, dict) or "flights" not in body:
        raise PrivateFixtureError("private fixture unavailable")
    flights = body.get("flights")
    if not isinstance(flights, list):
        raise PrivateFixtureError("private fixture unavailable")
    return flights


def matching_private_flight(body, *, ident: str, date: str, origin: str) -> Optional[dict]:
    """Return the one matching row.

    Missing or non-matching documents return None. A present document whose
    ``flights`` value is not a list, whose origin timezone is invalid, whose
    ident or scheduled times are the wrong type or unparseable, or which has
    more than one matching row raises PrivateFixtureError.
    """
    if body is None:
        return None
    flights = _flight_list(body)
    want_ident = normalize_ident(ident)
    want_day = str(date or "").strip()[:10]
    want_origin = normalize_ident(origin)
    if not want_ident or not DATE_RE.fullmatch(want_day) or not IATA_RE.fullmatch(want_origin):
        return None
    if want_ident in BUNDLED_IDENTS:
        return None
    matched = []
    for raw in flights:
        if not isinstance(raw, dict):
            continue
        idents = {
            _ident_field(raw.get("ident_iata")),
            _ident_field(raw.get("ident")),
            _ident_field(raw.get("ident_icao")),
        }
        idents.discard("")
        if want_ident not in idents:
            continue
        if _iata(raw.get("origin")) != want_origin:
            continue
        dest = _iata(raw.get("destination"))
        if not IATA_RE.fullmatch(dest):
            continue
        if _scheduled(raw.get("scheduled_out")) is None:
            continue
        if _scheduled(raw.get("scheduled_in")) is None:
            continue
        if _origin_local_date(raw) != want_day:
            continue
        matched.append(raw)
    if len(matched) > 1:
        raise PrivateFixtureError("private fixture unavailable")
    if len(matched) == 1:
        return matched[0]
    return None


def lookup_private_fixture(
    ident: str,
    date: str,
    origin: str | None,
    store: Storage | None = None,
) -> Optional[dict]:
    """Load one validated private flight row.

    A missing object returns None. A malformed, ambiguous, or
    invalid-timezone document raises PrivateFixtureError. Never AeroAPI.
    """
    if is_bundled_ident(ident):
        return None
    path = private_fixture_path(ident, date, origin or "")
    if not path:
        return None
    if store is None:
        try:
            store = get_store()
        except StorageNotConfigured:
            return None
    try:
        body = store.get_json(path)
    except Exception:
        return None
    return matching_private_flight(body, ident=ident, date=date, origin=origin or "")


def _reject_network(path, params):
    raise RuntimeError("private fixture adapter cannot call AeroAPI")


class PrivateFixtureAdapter:
    """In-memory flight row. No urllib, no AeroAPI host, no spend."""

    name = "private_fixture"

    def __init__(self, raw: dict):
        self._raw = raw
        self.calls: list = []
        self.spent = 0.0
        self.key = None
        self.spend_guard = None
        self.fetch = _reject_network

    def lookup(self, ident, date, *, origin=None, now=None, fetch_inbound=True, **_kw) -> Optional[Flight]:
        raw = matching_private_flight(
            {"flights": [self._raw]},
            ident=ident,
            date=date,
            origin=origin or "",
        )
        if raw is None:
            return None
        return AeroAPIAdapter.to_flight(raw)

    def attach_inbound(self, flight: Flight, *, now=None):
        return flight
