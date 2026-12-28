# Copyright 2026 Kinu Garage Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Google Maps Routes/Places client, offline static/mock ETA providers, and URL builder."""

import calendar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error
from urllib.parse import quote_plus
import urllib.request

from .eta_policy import compute_target_eta_minutes

ROUTES_API_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
PLACES_TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"


class UnresolvedLocationError(ValueError):
    """Raised when a physical driving stop cannot be resolved to an address."""

    def __init__(self, summary: str, source: str = "", time_hint: str = ""):
        self.summary = summary
        self.source = source
        self.time_hint = time_hint
        details = ", ".join(p for p in [source, time_hint] if p)
        suffix = f" ({details})" if details else ""
        super().__init__(
            f"Unable to resolve physical venue address for '{summary}'{suffix}"
        )


@dataclass(frozen=True)
class EtaResult:
    """Driving ETA calculation result and deep-link URL for a single leg."""

    lower_mins: float
    upper_mins: float
    target_mins: int
    origin: str
    destination: str
    anchor_time: datetime
    anchor_type: str  # "depart_at" or "arrive_by"
    maps_url: str
    verified: bool = True


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_gmaps_directions_url(
    origin: str,
    destination: str,
    target_dt: datetime,
    anchor: str = "depart_at",
    official_only: bool = False,
) -> str:
    """Construct a Google Maps driving directions URL with optional time-of-day anchor.

    When ``official_only`` is False (default), encodes ``!6e0`` (depart at) or
    ``!6e1`` (arrive by) and ``!8j<pseudo_epoch>`` (local wall-clock time treated
    as UTC, matching Google Maps web ``/data=`` links).
    """
    orig_enc = quote_plus(origin)
    dest_enc = quote_plus(destination)
    if official_only:
        return (
            "https://www.google.com/maps/dir/?api=1"
            f"&origin={orig_enc}&destination={dest_enc}&travelmode=driving"
        )
    anchor_code = 1 if anchor == "arrive_by" else 0
    local_naive = target_dt.replace(tzinfo=None)
    pseudo_epoch = calendar.timegm(local_naive.timetuple())
    return (
        f"https://www.google.com/maps/dir/{orig_enc}/{dest_enc}"
        f"/data=!4m6!4m5!2m3!6e{anchor_code}!7e2!8j{pseudo_epoch}!3e0"
    )


def _bucket_dt(dt: datetime, bucket_minutes: int = 5) -> datetime:
    """Round datetime down to nearest ``bucket_minutes`` for cache deduplication."""
    minute_bucket = (dt.minute // bucket_minutes) * bucket_minutes
    return dt.replace(minute=minute_bucket, second=0, microsecond=0)


def _parse_duration_seconds(duration_str: str) -> float:
    """Parse Google Routes API duration string (e.g. ``'900s'`` or ``'123.4s'``)."""
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)s\s*$", str(duration_str))
    if not m:
        raise ValueError(f"Invalid Routes API duration format: {duration_str!r}")
    return float(m.group(1))


class EtaProvider:
    """Abstract base interface for driving ETA and place address lookup."""

    def __init__(self, official_urls: bool = False):
        self.official_urls = official_urls

    def get_drive_eta_depart_at(
        self, origin: str, destination: str, depart_dt: datetime
    ) -> EtaResult:
        raise NotImplementedError

    def get_drive_eta_arrive_by(
        self, origin: str, destination: str, arrive_dt: datetime
    ) -> EtaResult:
        raise NotImplementedError

    def resolve_place_address(
        self, query: str, bias_origin: Optional[str] = None
    ) -> Optional[str]:
        return None


class MockEtaProvider(EtaProvider):
    """Deterministic offline ETA provider for tests and --mock-eta dry-runs."""

    def __init__(
        self,
        overrides: Optional[Dict[Tuple[str, str], Tuple[float, float]]] = None,
        default_range: Tuple[float, float] = (12.0, 20.0),
        official_urls: bool = False,
    ):
        super().__init__(official_urls=official_urls)
        self.overrides: Dict[Tuple[str, str], Tuple[float, float]] = {}
        for (a, b), rng in (overrides or {}).items():
            self.overrides[(a.lower().strip(), b.lower().strip())] = rng
        self.default_range = default_range

    def _lookup_range(self, origin: str, destination: str) -> Tuple[float, float]:
        o_key = origin.lower().strip()
        d_key = destination.lower().strip()
        if (o_key, d_key) in self.overrides:
            return self.overrides[(o_key, d_key)]
        if (d_key, o_key) in self.overrides:
            return self.overrides[(d_key, o_key)]
        for (k_a, k_b), rng in self.overrides.items():
            if (k_a in o_key and k_b in d_key) or (k_b in o_key and k_a in d_key):
                return rng
        if o_key == d_key:
            return (0.0, 0.0)
        return self.default_range

    def get_drive_eta_depart_at(
        self, origin: str, destination: str, depart_dt: datetime
    ) -> EtaResult:
        lower, upper = self._lookup_range(origin, destination)
        target = compute_target_eta_minutes(lower, upper)
        url = build_gmaps_directions_url(
            origin,
            destination,
            depart_dt,
            anchor="depart_at",
            official_only=self.official_urls,
        )
        return EtaResult(
            lower_mins=lower,
            upper_mins=upper,
            target_mins=target,
            origin=origin,
            destination=destination,
            anchor_time=depart_dt,
            anchor_type="depart_at",
            maps_url=url,
        )

    def get_drive_eta_arrive_by(
        self, origin: str, destination: str, arrive_dt: datetime
    ) -> EtaResult:
        lower, upper = self._lookup_range(origin, destination)
        target = compute_target_eta_minutes(lower, upper)
        url = build_gmaps_directions_url(
            origin,
            destination,
            arrive_dt,
            anchor="arrive_by",
            official_only=self.official_urls,
        )
        return EtaResult(
            lower_mins=lower,
            upper_mins=upper,
            target_mins=target,
            origin=origin,
            destination=destination,
            anchor_time=arrive_dt,
            anchor_type="arrive_by",
            maps_url=url,
        )


def _parse_hhmm_to_mins(val: str) -> int:
    """Parse time string (``'16:30'``, ``'4:30p'``, ``'430p'``, ``'4p'``) to minutes since midnight."""
    s = str(val).strip().lower()
    m_24 = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m_24:
        hour, minute = int(m_24.group(1)), int(m_24.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"Invalid 24-hour time: {val!r}")
        return hour * 60 + minute

    m_12 = re.match(r"^(\d{1,2})(?::?(\d{2}))?\s*([ap])m?$", s)
    if m_12:
        hour = int(m_12.group(1))
        minute = int(m_12.group(2) or 0)
        ampm = m_12.group(3)
        if not (1 <= hour <= 12 and 0 <= minute <= 59):
            raise ValueError(f"Invalid 12-hour time: {val!r}")
        if ampm == "a":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return hour * 60 + minute

    raise ValueError(f"Unrecognized time format for static ETA rule: {val!r}")


@dataclass(frozen=True)
class StaticEtaRule:
    """Time- and direction-aware static driving ETA rule for a frequent segment."""

    origin: str
    destination: str
    lower_mins: float
    upper_mins: float
    anchor: str = "any"  # "arrive_by", "depart_at", or "any"
    days: str = "any"  # "weekday", "weekend", or "any"
    time_start_mins: Optional[int] = None
    time_end_mins: Optional[int] = None
    rep_time_mins: Optional[int] = None
    rep_half_window_mins: int = 30
    bidirectional: bool = False
    reference_url: Optional[str] = None


class StaticEtaProvider(EtaProvider):
    """Offline static segment ETA provider with time-window and specificity resolution."""

    def __init__(
        self,
        rules: Sequence[StaticEtaRule],
        location_aliases: Optional[Dict[str, Sequence[str]]] = None,
        default_range: Tuple[float, float] = (12.0, 20.0),
        official_urls: bool = False,
    ):
        super().__init__(official_urls=official_urls)
        self.rules: List[StaticEtaRule] = list(rules)
        self.default_range = default_range
        self._exact_alias_map: Dict[str, str] = {}
        self._substr_aliases: List[Tuple[str, str]] = []
        for canonical, aliases in (location_aliases or {}).items():
            canon_norm = canonical.strip().lower()
            if not canon_norm:
                continue
            self._exact_alias_map[canon_norm] = canon_norm
            self._substr_aliases.append((canon_norm, canon_norm))
            for alias in aliases:
                alias_norm = str(alias).strip().lower()
                if alias_norm:
                    self._exact_alias_map[alias_norm] = canon_norm
                    self._substr_aliases.append((alias_norm, canon_norm))
        # Longest alias first so specific venue strings win over short tokens.
        self._substr_aliases.sort(key=lambda pair: len(pair[0]), reverse=True)

    @classmethod
    def from_json_file(
        cls,
        json_path: Path,
        location_aliases: Optional[Dict[str, Sequence[str]]] = None,
        official_urls: bool = False,
    ) -> "StaticEtaProvider":
        raw = json.loads(Path(json_path).read_text(encoding="utf-8"))
        default_raw = raw.get("default_range")
        if isinstance(default_raw, list) and len(default_raw) == 2:
            default_range = (float(default_raw[0]), float(default_raw[1]))
        elif "default_minutes" in raw:
            dm = float(raw["default_minutes"])
            default_range = (dm, dm)
        else:
            default_range = (12.0, 20.0)

        rules: List[StaticEtaRule] = []
        for entry in raw.get("segments", []):
            mins_val = entry["minutes"]
            if isinstance(mins_val, list) and len(mins_val) == 2:
                lower_m, upper_m = float(mins_val[0]), float(mins_val[1])
            else:
                lower_m = upper_m = float(mins_val)
            time_start = (
                _parse_hhmm_to_mins(entry["time_start"])
                if entry.get("time_start") is not None
                else None
            )
            time_end = (
                _parse_hhmm_to_mins(entry["time_end"])
                if entry.get("time_end") is not None
                else None
            )
            rep_time = (
                _parse_hhmm_to_mins(entry["time"])
                if entry.get("time") is not None
                else None
            )
            rules.append(
                StaticEtaRule(
                    origin=str(entry["origin"]),
                    destination=str(entry["destination"]),
                    lower_mins=lower_m,
                    upper_mins=upper_m,
                    anchor=str(entry.get("anchor", "any")).strip().lower(),
                    days=str(entry.get("days", "any")).strip().lower(),
                    time_start_mins=time_start,
                    time_end_mins=time_end,
                    rep_time_mins=rep_time,
                    rep_half_window_mins=int(entry.get("rep_half_window_mins", 30)),
                    bidirectional=bool(entry.get("bidirectional", False)),
                    reference_url=entry.get("reference_url"),
                )
            )
        return cls(
            rules=rules,
            location_aliases=location_aliases,
            default_range=default_range,
            official_urls=official_urls,
        )

    def _exact_canonical(self, raw: str) -> Optional[str]:
        norm = raw.strip().lower()
        return self._exact_alias_map.get(norm)

    def _canonicalize(self, raw: str) -> str:
        norm = raw.strip().lower()
        exact = self._exact_alias_map.get(norm)
        if exact is not None:
            return exact
        for alias_norm, canon_norm in self._substr_aliases:
            if re.search(
                rf"(?<![a-z0-9]){re.escape(alias_norm)}(?![a-z0-9])", norm
            ):
                return canon_norm
        return norm

    def _is_same_location(self, origin: str, destination: str) -> bool:
        o_norm = origin.strip().lower()
        d_norm = destination.strip().lower()
        if o_norm == d_norm:
            return True
        o_exact = self._exact_canonical(origin)
        d_exact = self._exact_canonical(destination)
        return o_exact is not None and o_exact == d_exact

    def _match_segment(
        self, rule: StaticEtaRule, o_canon: str, d_canon: str
    ) -> Optional[int]:
        ro = self._canonicalize(rule.origin)
        rd = self._canonicalize(rule.destination)
        if ro == o_canon and rd == d_canon:
            return 0
        if rule.bidirectional and ro == d_canon and rd == o_canon:
            return 1
        return None

    @staticmethod
    def _day_matches(rule: StaticEtaRule, dt: datetime) -> Tuple[bool, int]:
        is_weekday = dt.weekday() < 5
        if rule.days == "any":
            return True, 1
        if rule.days == "weekday":
            return is_weekday, 0
        if rule.days == "weekend":
            return (not is_weekday), 0
        return True, 1

    @staticmethod
    def _anchor_rank(rule: StaticEtaRule, anchor: str) -> int:
        if rule.anchor == anchor:
            return 0
        if rule.anchor == "any":
            return 1
        return 2

    @staticmethod
    def _time_metrics(rule: StaticEtaRule, q_mins: int) -> Tuple[bool, int, int]:
        if rule.time_start_mins is not None and rule.time_end_mins is not None:
            covered = rule.time_start_mins <= q_mins <= rule.time_end_mins
            span = max(0, rule.time_end_mins - rule.time_start_mins)
            if covered:
                dist = 0
            else:
                dist = min(
                    abs(q_mins - rule.time_start_mins),
                    abs(q_mins - rule.time_end_mins),
                )
            return covered, span, dist
        if rule.rep_time_mins is not None:
            win_start = rule.rep_time_mins - rule.rep_half_window_mins
            win_end = rule.rep_time_mins + rule.rep_half_window_mins
            covered = win_start <= q_mins < win_end
            span = 2 * rule.rep_half_window_mins
            dist = abs(q_mins - rule.rep_time_mins)
            return covered, span, dist
        return True, 1440, 0

    def _lookup_rule_range(
        self, origin: str, destination: str, dt: datetime, anchor: str
    ) -> Optional[Tuple[float, float]]:
        if self._is_same_location(origin, destination):
            return (0.0, 0.0)
        o_canon = self._canonicalize(origin)
        d_canon = self._canonicalize(destination)

        q_mins = dt.hour * 60 + dt.minute
        tier1: List[Tuple[Tuple[int, int, int, int, int], StaticEtaRule]] = []
        tier2: List[Tuple[Tuple[int, int, int, int], StaticEtaRule]] = []
        tier3: List[Tuple[Tuple[int, int, int, int], StaticEtaRule]] = []

        for rule in self.rules:
            dir_rank = self._match_segment(rule, o_canon, d_canon)
            if dir_rank is None:
                continue
            day_ok, day_rank = self._day_matches(rule, dt)
            anchor_rank = self._anchor_rank(rule, anchor)
            covered, span, dist = self._time_metrics(rule, q_mins)
            if day_ok and covered:
                tier1.append(((dir_rank, anchor_rank, day_rank, span, dist), rule))
            elif day_ok:
                tier2.append(((dir_rank, anchor_rank, dist, span), rule))
            else:
                tier3.append(((dir_rank, anchor_rank, dist, span), rule))

        if tier1:
            tier1.sort(key=lambda item: item[0])
            best = tier1[0][1]
            return (best.lower_mins, best.upper_mins)
        if tier2:
            tier2.sort(key=lambda item: item[0])
            best = tier2[0][1]
            return (best.lower_mins, best.upper_mins)
        if tier3:
            tier3.sort(key=lambda item: item[0])
            best = tier3[0][1]
            return (best.lower_mins, best.upper_mins)
        return None

    def has_matching_rule(
        self, origin: str, destination: str, dt: datetime, anchor: str
    ) -> bool:
        """Return True if a static rule matches this segment (or origin == destination)."""
        return self._lookup_rule_range(origin, destination, dt, anchor) is not None

    def _lookup_range(
        self, origin: str, destination: str, dt: datetime, anchor: str
    ) -> Tuple[float, float]:
        matched = self._lookup_rule_range(origin, destination, dt, anchor)
        return matched if matched is not None else self.default_range

    def get_drive_eta_depart_at(
        self, origin: str, destination: str, depart_dt: datetime
    ) -> EtaResult:
        lower, upper = self._lookup_range(origin, destination, depart_dt, "depart_at")
        target = compute_target_eta_minutes(lower, upper)
        url = build_gmaps_directions_url(
            origin,
            destination,
            depart_dt,
            anchor="depart_at",
            official_only=self.official_urls,
        )
        return EtaResult(
            lower_mins=lower,
            upper_mins=upper,
            target_mins=target,
            origin=origin,
            destination=destination,
            anchor_time=depart_dt,
            anchor_type="depart_at",
            maps_url=url,
        )

    def get_drive_eta_arrive_by(
        self, origin: str, destination: str, arrive_dt: datetime
    ) -> EtaResult:
        lower, upper = self._lookup_range(origin, destination, arrive_dt, "arrive_by")
        target = compute_target_eta_minutes(lower, upper)
        url = build_gmaps_directions_url(
            origin,
            destination,
            arrive_dt,
            anchor="arrive_by",
            official_only=self.official_urls,
        )
        return EtaResult(
            lower_mins=lower,
            upper_mins=upper,
            target_mins=target,
            origin=origin,
            destination=destination,
            anchor_time=arrive_dt,
            anchor_type="arrive_by",
            maps_url=url,
        )


class HybridEtaProvider(EtaProvider):
    """Consults StaticEtaProvider first and falls back to another provider for unconfigured segments.

    Any configured segment rule (including nearest-time / alternate-day fallbacks)
    is served from ``static_provider`` to avoid unexpected API usage; completely
    unconfigured origin/destination pairs delegate to ``fallback_provider``.
    """

    def __init__(
        self,
        static_provider: StaticEtaProvider,
        fallback_provider: EtaProvider,
        official_urls: bool = False,
    ):
        super().__init__(official_urls=official_urls)
        self.static_provider = static_provider
        self.fallback_provider = fallback_provider

    def _select_provider(
        self, origin: str, destination: str, dt: datetime, anchor: str
    ) -> EtaProvider:
        if self.static_provider.has_matching_rule(origin, destination, dt, anchor):
            return self.static_provider
        return self.fallback_provider

    def _with_url_policy(self, res: EtaResult) -> EtaResult:
        url = build_gmaps_directions_url(
            res.origin,
            res.destination,
            res.anchor_time,
            anchor=res.anchor_type,
            official_only=self.official_urls,
        )
        if res.maps_url == url:
            return res
        return replace(res, maps_url=url)

    def get_drive_eta_depart_at(
        self, origin: str, destination: str, depart_dt: datetime
    ) -> EtaResult:
        provider = self._select_provider(origin, destination, depart_dt, "depart_at")
        return self._with_url_policy(
            provider.get_drive_eta_depart_at(origin, destination, depart_dt)
        )

    def get_drive_eta_arrive_by(
        self, origin: str, destination: str, arrive_dt: datetime
    ) -> EtaResult:
        provider = self._select_provider(origin, destination, arrive_dt, "arrive_by")
        return self._with_url_policy(
            provider.get_drive_eta_arrive_by(origin, destination, arrive_dt)
        )

    def resolve_place_address(
        self, query: str, bias_origin: Optional[str] = None
    ) -> Optional[str]:
        return self.fallback_provider.resolve_place_address(
            query, bias_origin=bias_origin
        )


class GoogleMapsClient(EtaProvider):
    """Google Maps Routes API v2 & Places API (New) client with caching."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        official_urls: bool = False,
        timeout: float = 15.0,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        super().__init__(official_urls=official_urls)
        self.api_key = api_key or os.getenv("GOOGLE_MAPS_API_KEY", "")
        if not self.api_key:
            raise ValueError(
                "GOOGLE_MAPS_API_KEY is required when using GoogleMapsClient."
            )
        self.timeout = timeout
        self._now_fn: Callable[[], datetime] = now_fn or (
            lambda: datetime.now(timezone.utc)
        )
        self._eta_cache: Dict[Tuple[str, str, str], Tuple[float, float]] = {}
        self._place_cache: Dict[str, Optional[str]] = {}

    def _post_json(
        self, url: str, payload: Dict[str, Any], field_mask: str
    ) -> Dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Goog-Api-Key": self.api_key,
                "X-Goog-FieldMask": field_mask,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Google Maps API HTTP {e.code} error from {url}: {err_body}"
            ) from e

    def _query_route_minutes(
        self, origin: str, destination: str, depart_dt: datetime, traffic_model: str
    ) -> float:
        if depart_dt.tzinfo is None:
            dep_utc = depart_dt.replace(tzinfo=timezone.utc)
        else:
            dep_utc = depart_dt.astimezone(timezone.utc)
        payload = {
            "origin": {"address": origin},
            "destination": {"address": destination},
            "travelMode": "DRIVE",
            "routingPreference": "TRAFFIC_AWARE_OPTIMAL",
            "trafficModel": traffic_model,
            "departureTime": dep_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        data = self._post_json(ROUTES_API_URL, payload, "routes.duration")
        routes = data.get("routes") or []
        if not routes:
            raise RuntimeError(
                f"No driving route returned for '{origin}' -> '{destination}'"
            )
        secs = _parse_duration_seconds(routes[0]["duration"])
        return secs / 60.0

    def _get_range_at_departure(
        self, origin: str, destination: str, depart_dt: datetime
    ) -> Tuple[float, float]:
        if origin.strip().lower() == destination.strip().lower():
            return (0.0, 0.0)
        bucket = _bucket_dt(depart_dt).isoformat()
        cache_key = (origin.strip(), destination.strip(), bucket)
        if cache_key in self._eta_cache:
            return self._eta_cache[cache_key]

        lower = self._query_route_minutes(
            origin, destination, depart_dt, "OPTIMISTIC"
        )
        upper = self._query_route_minutes(
            origin, destination, depart_dt, "PESSIMISTIC"
        )
        if upper < lower:
            lower, upper = upper, lower
        self._eta_cache[cache_key] = (lower, upper)
        return (lower, upper)

    def get_drive_eta_depart_at(
        self, origin: str, destination: str, depart_dt: datetime
    ) -> EtaResult:
        lower, upper = self._get_range_at_departure(origin, destination, depart_dt)
        target = compute_target_eta_minutes(lower, upper)
        url = build_gmaps_directions_url(
            origin,
            destination,
            depart_dt,
            anchor="depart_at",
            official_only=self.official_urls,
        )
        return EtaResult(
            lower_mins=lower,
            upper_mins=upper,
            target_mins=target,
            origin=origin,
            destination=destination,
            anchor_time=depart_dt,
            anchor_type="depart_at",
            maps_url=url,
        )

    def get_drive_eta_arrive_by(
        self, origin: str, destination: str, arrive_dt: datetime
    ) -> EtaResult:
        """Estimate drive duration for an arrive-by target using a bounded verified solver."""
        url = build_gmaps_directions_url(
            origin,
            destination,
            arrive_dt,
            anchor="arrive_by",
            official_only=self.official_urls,
        )
        latest_now_utc = _to_utc(self._now_fn())
        is_future_arrival = _to_utc(arrive_dt) > latest_now_utc
        max_steps = 6
        depart_cand = arrive_dt - timedelta(minutes=20)
        best_feasible: Optional[Tuple[datetime, float, float]] = None
        seen_probes = set()
        last_probe: Optional[Tuple[float, float, int]] = None

        for _ in range(max_steps):
            was_clamped = False
            if is_future_arrival:
                now_utc = _to_utc(self._now_fn())
                if now_utc > latest_now_utc:
                    latest_now_utc = now_utc
                min_depart_utc = latest_now_utc + timedelta(seconds=60)
                if min_depart_utc > _to_utc(arrive_dt):
                    break
                if _to_utc(depart_cand) < min_depart_utc:
                    probe_dt = (
                        min_depart_utc.astimezone(arrive_dt.tzinfo)
                        if arrive_dt.tzinfo is not None
                        else min_depart_utc.replace(tzinfo=None)
                    )
                    was_clamped = True
                else:
                    probe_dt = depart_cand
            else:
                probe_dt = depart_cand

            probe_key = _to_utc(probe_dt).replace(second=0, microsecond=0)
            if probe_key in seen_probes:
                break
            seen_probes.add(probe_key)

            lower, upper = self._get_range_at_departure(origin, destination, probe_dt)
            eta = compute_target_eta_minutes(lower, upper)
            last_probe = (lower, upper, eta)
            arrival_at_probe = probe_dt + timedelta(minutes=eta)
            needed_depart = arrive_dt - timedelta(minutes=eta)

            if arrival_at_probe <= arrive_dt:
                if best_feasible is None or probe_dt > best_feasible[0]:
                    best_feasible = (probe_dt, lower, upper)
                if probe_dt == needed_depart:
                    break
                depart_cand = needed_depart
            else:
                if was_clamped:
                    break
                depart_cand = min(needed_depart, probe_dt - timedelta(minutes=5))

        if best_feasible is not None:
            best_dep, best_l, best_u = best_feasible
            effective_mins = max(
                0, math.ceil((arrive_dt - best_dep).total_seconds() / 60.0)
            )
            encoded_depart = arrive_dt - timedelta(minutes=effective_mins)

            if is_future_arrival:
                if _to_utc(encoded_depart) < latest_now_utc:
                    return EtaResult(
                        lower_mins=best_l,
                        upper_mins=best_u,
                        target_mins=effective_mins,
                        origin=origin,
                        destination=destination,
                        anchor_time=arrive_dt,
                        anchor_type="arrive_by",
                        maps_url=url,
                        verified=False,
                    )
                refresh_utc = _to_utc(self._now_fn())
                if refresh_utc > latest_now_utc:
                    latest_now_utc = refresh_utc
                if _to_utc(encoded_depart) < latest_now_utc:
                    return EtaResult(
                        lower_mins=best_l,
                        upper_mins=best_u,
                        target_mins=effective_mins,
                        origin=origin,
                        destination=destination,
                        anchor_time=arrive_dt,
                        anchor_type="arrive_by",
                        maps_url=url,
                        verified=False,
                    )

            if _bucket_dt(encoded_depart) != _bucket_dt(best_dep):
                if is_future_arrival and _to_utc(encoded_depart) < latest_now_utc + timedelta(seconds=60):
                    return EtaResult(
                        lower_mins=best_l,
                        upper_mins=best_u,
                        target_mins=effective_mins,
                        origin=origin,
                        destination=destination,
                        anchor_time=arrive_dt,
                        anchor_type="arrive_by",
                        maps_url=url,
                        verified=False,
                    )
                enc_l, enc_u = self._get_range_at_departure(
                    origin, destination, encoded_depart
                )
                enc_eta = compute_target_eta_minutes(enc_l, enc_u)
                if is_future_arrival:
                    refresh_utc = _to_utc(self._now_fn())
                    if refresh_utc > latest_now_utc:
                        latest_now_utc = refresh_utc
                    if _to_utc(encoded_depart) < latest_now_utc:
                        return EtaResult(
                            lower_mins=enc_l,
                            upper_mins=enc_u,
                            target_mins=effective_mins,
                            origin=origin,
                            destination=destination,
                            anchor_time=arrive_dt,
                            anchor_type="arrive_by",
                            maps_url=url,
                            verified=False,
                        )
                if encoded_depart + timedelta(minutes=enc_eta) <= arrive_dt:
                    return EtaResult(
                        lower_mins=enc_l,
                        upper_mins=enc_u,
                        target_mins=effective_mins,
                        origin=origin,
                        destination=destination,
                        anchor_time=arrive_dt,
                        anchor_type="arrive_by",
                        maps_url=url,
                        verified=True,
                    )
                return EtaResult(
                    lower_mins=enc_l,
                    upper_mins=enc_u,
                    target_mins=enc_eta,
                    origin=origin,
                    destination=destination,
                    anchor_time=arrive_dt,
                    anchor_type="arrive_by",
                    maps_url=url,
                    verified=False,
                )

            return EtaResult(
                lower_mins=best_l,
                upper_mins=best_u,
                target_mins=effective_mins,
                origin=origin,
                destination=destination,
                anchor_time=arrive_dt,
                anchor_type="arrive_by",
                maps_url=url,
                verified=True,
            )

        if last_probe is not None:
            last_l, last_u, last_eta = last_probe
        else:
            last_l = last_u = 0.0
            last_eta = 0
        return EtaResult(
            lower_mins=last_l,
            upper_mins=last_u,
            target_mins=last_eta,
            origin=origin,
            destination=destination,
            anchor_time=arrive_dt,
            anchor_type="arrive_by",
            maps_url=url,
            verified=False,
        )

    def resolve_place_address(
        self, query: str, bias_origin: Optional[str] = None
    ) -> Optional[str]:
        q_norm = query.strip()
        if not q_norm:
            return None
        cache_key = f"{q_norm}|{bias_origin or ''}"
        if cache_key in self._place_cache:
            return self._place_cache[cache_key]

        text_query = f"{q_norm} near {bias_origin}" if bias_origin else q_norm
        payload = {"textQuery": text_query, "maxResultCount": 1}
        data = self._post_json(
            PLACES_TEXT_SEARCH_URL,
            payload,
            "places.displayName,places.formattedAddress",
        )
        places = data.get("places") or []
        addr = places[0].get("formattedAddress") if places else None
        self._place_cache[cache_key] = addr
        return addr
