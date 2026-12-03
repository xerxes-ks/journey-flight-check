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


def _iata(value) -> str:
    if isinstance(value, dict):
        return normalize_ident(value.get("code_iata") or value.get("code") or "")
    return normalize_ident(value)


def _origin_local_date(flight: dict) -> str:
    t = parse_time((flight or {}).get("scheduled_out"))
    if t is None:
        return ""
    tzname = ((flight.get("origin") or {}) if isinstance(flight.get("origin"), dict) else {}).get("timezone")
    if tzname:
        try:
            return t.astimezone(ZoneInfo(str(tzname))).date().isoformat()
        except Exception:
            pass
    return t.astimezone(UTC).date().isoformat()


def matching_private_flight(body, *, ident: str, date: str, origin: str) -> Optional[dict]:
    """Return the matching flights[] row, or None if the document is unusable."""
    if not isinstance(body, dict):
        return None
    want_ident = normalize_ident(ident)
    want_day = str(date or "").strip()[:10]
    want_origin = normalize_ident(origin)
    if not want_ident or not DATE_RE.fullmatch(want_day) or not IATA_RE.fullmatch(want_origin):
        return None
    if want_ident in BUNDLED_IDENTS:
        return None
    for raw in body.get("flights") or []:
        if not isinstance(raw, dict):
            continue
        idents = {
            normalize_ident(raw.get("ident_iata") or ""),
            normalize_ident(raw.get("ident") or ""),
            normalize_ident(raw.get("ident_icao") or ""),
        }
        idents.discard("")
        if want_ident not in idents:
            continue
        if _iata(raw.get("origin")) != want_origin:
            continue
        dest = _iata(raw.get("destination"))
        if not IATA_RE.fullmatch(dest):
            continue
        if parse_time(raw.get("scheduled_out")) is None:
            continue
        if parse_time(raw.get("scheduled_in")) is None:
            continue
        if _origin_local_date(raw) != want_day:
            continue
        return raw
    return None


def lookup_private_fixture(
    ident: str,
    date: str,
    origin: str | None,
    store: Storage | None = None,
) -> Optional[dict]:
    """Load a validated private flight row. Miss/invalid → None. Never AeroAPI."""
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
