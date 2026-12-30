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

"""Generic afternoon stop classifier, route optimizer, and Markdown renderer."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import itertools
import re
from typing import Dict, List, Optional, Sequence, Tuple

from .eta_policy import format_event_time, format_leg_time
from .gmaps_client import EtaProvider, EtaResult, UnresolvedLocationError
from .sprint_daily_parser import ScheduleEvent


@dataclass(frozen=True)
class VenueRule:
    """Known destination address, aliases, and optional per-venue dwell overrides."""

    name: str
    address: str
    aliases: Tuple[str, ...] = ()
    dropoff_dwell_mins: Optional[int] = None
    pickup_dwell_mins: Optional[int] = None


@dataclass(frozen=True)
class ActivityDwellRule:
    """Regex-matched dwell override for specific activity keywords."""

    pattern: str
    dropoff_dwell_mins: Optional[int] = None
    pickup_dwell_mins: Optional[int] = None


@dataclass
class PlannerConfig:
    """Configuration supplied by the caller (all private venues live outside this package)."""

    home_name: str = "Home"
    home_address: str = ""
    dest_name: str = "Home"
    dest_address: str = ""
    default_dwell_mins: int = 5
    min_dwell_mins: int = 5
    post_dropoff_leave_buffer_mins: int = 5
    min_home_stay_mins: int = 20
    venues: List[VenueRule] = field(default_factory=list)
    activity_dwell_rules: List[ActivityDwellRule] = field(default_factory=list)
    person_aliases: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    person_default_pickup_venue: Dict[str, str] = field(default_factory=dict)
    no_drive_patterns: Tuple[str, ...] = ()
    virtual_patterns: Tuple[str, ...] = (
        "meet.google.com",
        "zoom.us",
        "teams.microsoft.com",
    )


@dataclass
class ClassifiedStop:
    """An event classified into NO_DRIVE, VIRTUAL, PICKUP, or ACTIVITY."""

    event: ScheduleEvent
    kind: str  # "NO_DRIVE", "VIRTUAL", "PICKUP", "ACTIVITY"
    venue_name: str = ""
    venue_address: str = ""
    persons: Tuple[str, ...] = ()
    dropoff_dwell_mins: int = 5
    pickup_dwell_mins: int = 5
    is_pickup: bool = False


@dataclass
class VenueCluster:
    """One or more co-located physical stops merged into a single venue stay."""

    stops: List[ClassifiedStop]
    venue_name: str
    venue_address: str
    cluster_start: Optional[datetime]
    cluster_end: Optional[datetime]
    dropoff_dwell_mins: int
    pickup_dwell_mins: int
    is_pickup: bool
    persons: Tuple[str, ...]

    @property
    def anchor_time(self) -> datetime:
        if self.cluster_start is not None:
            return self.cluster_start
        assert self.cluster_end is not None
        return self.cluster_end


MAX_EXACT_PICKUP_PERMUTATIONS = 6
MAX_HEURISTIC_CANDIDATES = 64
MAX_PICKUP_ALTERNATIVES = 5


@dataclass
class ReturnHomeWindow:
    """Optional round-trip home opportunity during an on-site wait gap."""

    wait_on_site_mins: int
    to_home_leg: Optional[EtaResult] = None
    to_home_depart: Optional[datetime] = None
    to_home_arrive: Optional[datetime] = None
    back_to_venue_leg: Optional[EtaResult] = None
    back_depart: Optional[datetime] = None
    back_arrive: Optional[datetime] = None
    possible_dwell_mins: int = -1
    unavailable_reason: str = ""


@dataclass
class DriveLeg:
    """A single driving segment between two venues."""

    origin_name: str
    dest_name: str
    depart_time: datetime
    arrive_time: datetime
    eta_result: EtaResult
    passengers: Tuple[str, ...] = ()
    label: str = ""
    has_conflict: bool = False


@dataclass
class TimelineItem:
    """Ordered item rendered in the daily logistics checklist."""

    kind: str  # "LEG", "NO_DRIVE", "PICKUP_NOTE", "CLUSTER"
    sort_time: datetime
    leg: Optional[DriveLeg] = None
    no_drive_stop: Optional[ClassifiedStop] = None
    pickup_note_text: str = ""
    cluster: Optional[VenueCluster] = None
    return_home_window: Optional[ReturnHomeWindow] = None


@dataclass
class PlanAlternative:
    """Summary metrics for comparing recommended vs. alternative route options."""

    name: str
    away_from_home_mins: int
    driving_mins: int
    summary: str
    is_recommended: bool = False


@dataclass
class LogisticsPlan:
    """Complete daily logistics plan and alternatives for rendering."""

    target_date: date
    timeline: List[TimelineItem]
    alternatives: List[PlanAlternative]
    virtual_constraints: List[ClassifiedStop] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CONFERENCE_HOSTS = ("meet.google.com", "zoom.us", "teams.microsoft.com", "webex.com")


def _is_physical_location(loc: str) -> bool:
    s = loc.strip()
    if not s:
        return False
    low = s.lower()
    if any(host in low for host in _CONFERENCE_HOSTS):
        return False
    if low.startswith("http://") or low.startswith("https://"):
        return False
    return True


def _extract_persons(event: ScheduleEvent, config: PlannerConfig) -> Tuple[str, ...]:
    found: List[str] = []
    seen = set()

    def _add_names(names: Sequence[str]) -> None:
        for n in names:
            if n not in seen:
                found.append(n)
                seen.add(n)

    # 1. Check ATTENDEE CN / email matches
    for att in event.attendees:
        haystack = f"{att.get('cn', '')} {att.get('email', '')}".lower()
        for alias, mapped in config.person_aliases.items():
            if re.search(rf"\b{re.escape(alias.lower())}\b", haystack):
                _add_names(mapped)

    # 2. Check summary tokens in appearance order
    tokens = re.findall(r"[A-Za-z0-9]+", event.summary)
    for tok in tokens:
        mapped = config.person_aliases.get(tok.lower())
        if mapped:
            _add_names(mapped)

    return tuple(found)


def _match_exact_venue_rule(text: str, config: PlannerConfig) -> Optional[VenueRule]:
    norm = text.strip().lower()
    if not norm:
        return None
    for vr in config.venues:
        for cand in (vr.name, vr.address, *vr.aliases):
            if cand and cand.strip().lower() == norm:
                return vr
    return None


def _match_venue_rule(text: str, config: PlannerConfig) -> Optional[VenueRule]:
    exact = _match_exact_venue_rule(text, config)
    if exact is not None:
        return exact
    low = text.lower()
    candidates: List[Tuple[int, str, VenueRule]] = []
    for vr in config.venues:
        for cand in (vr.name, vr.address, *vr.aliases):
            if cand:
                c_low = cand.strip().lower()
                if c_low:
                    candidates.append((len(c_low), c_low, vr))
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, c_low, vr in candidates:
        if re.search(rf"(?<![a-z0-9]){re.escape(c_low)}(?![a-z0-9])", low):
            return vr
    return None


def _resolve_dwell(
    summary: str,
    venue_rule: Optional[VenueRule],
    config: PlannerConfig,
) -> Tuple[int, int]:
    drop_dwell = config.default_dwell_mins
    pick_dwell = config.default_dwell_mins

    if venue_rule is not None:
        if venue_rule.dropoff_dwell_mins is not None:
            drop_dwell = venue_rule.dropoff_dwell_mins
        if venue_rule.pickup_dwell_mins is not None:
            pick_dwell = venue_rule.pickup_dwell_mins

    for rule in config.activity_dwell_rules:
        if re.search(rule.pattern, summary, re.IGNORECASE):
            if rule.dropoff_dwell_mins is not None:
                drop_dwell = rule.dropoff_dwell_mins
            if rule.pickup_dwell_mins is not None:
                pick_dwell = rule.pickup_dwell_mins

    drop_dwell = max(config.min_dwell_mins, drop_dwell)
    pick_dwell = max(config.min_dwell_mins, pick_dwell)
    return drop_dwell, pick_dwell


def _is_pickup_summary(summary: str) -> bool:
    return bool(re.search(r"\b(?:pick\s*up|picked\s+up)\b", summary, re.IGNORECASE))


def _strip_pickup_action_words(summary: str, persons: Tuple[str, ...]) -> str:
    cleaned = re.sub(
        r"\b(?:pick\s*up|picked\s+up|to\s+be\s+picked\s+up|drop\s*off|move\s+to|at|from)\b",
        " ",
        summary,
        flags=re.IGNORECASE,
    )
    for p in persons:
        cleaned = re.sub(rf"\b{re.escape(p)}\b", " ", cleaned, flags=re.IGNORECASE)
    return " ".join(cleaned.split())


def classify_event(
    event: ScheduleEvent,
    config: PlannerConfig,
    eta_provider: EtaProvider,
) -> ClassifiedStop:
    """Classify an event and resolve its physical venue address if driving is required."""
    combined_text = f"{event.summary} {event.location} {event.description}".lower()
    persons = _extract_persons(event, config)

    for pat in config.no_drive_patterns:
        if re.search(pat, combined_text, re.IGNORECASE):
            return ClassifiedStop(event=event, kind="NO_DRIVE", persons=persons)

    for pat in config.virtual_patterns:
        if re.search(pat, combined_text, re.IGNORECASE):
            if not _is_physical_location(event.location):
                return ClassifiedStop(event=event, kind="VIRTUAL", persons=persons)

    is_pickup = _is_pickup_summary(event.summary)
    venue_rule: Optional[VenueRule] = None
    venue_name = ""
    venue_addr = ""

    # Tier 1: Explicit physical LOCATION from calendar (exact match only)
    if _is_physical_location(event.location):
        venue_rule = _match_exact_venue_rule(event.location, config)
        if venue_rule is not None:
            venue_name = venue_rule.name
            venue_addr = venue_rule.address
        else:
            venue_name = event.location.strip()
            venue_addr = event.location.strip()

    # Tier 2: Private venue alias match on summary or person default pickup venue
    if not venue_addr:
        venue_rule = _match_venue_rule(event.summary, config)
        if venue_rule is not None:
            venue_name = venue_rule.name
            venue_addr = venue_rule.address
        elif is_pickup and persons:
            for p in persons:
                default_vname = config.person_default_pickup_venue.get(p.lower())
                if default_vname:
                    venue_rule = _match_exact_venue_rule(default_vname, config)
                    if venue_rule is not None:
                        venue_name = venue_rule.name
                        venue_addr = venue_rule.address
                        break

    # Tier 3: Google Places fallback
    if not venue_addr:
        query = _strip_pickup_action_words(event.summary, persons)
        resolved = eta_provider.resolve_place_address(
            query or event.summary,
            bias_origin=config.home_address or None,
        )
        if resolved:
            venue_name = query or event.summary
            venue_addr = resolved

    # Tier 4: Fail loudly if physical stop cannot be resolved
    if not venue_addr:
        time_hint = ""
        if event.sort_dt is not None:
            time_hint = format_event_time(event.sort_dt)
        raise UnresolvedLocationError(
            summary=event.summary,
            source=event.source,
            time_hint=time_hint,
        )

    drop_dwell, pick_dwell = _resolve_dwell(event.summary, venue_rule, config)
    return ClassifiedStop(
        event=event,
        kind="PICKUP" if is_pickup else "ACTIVITY",
        venue_name=venue_name,
        venue_address=venue_addr,
        persons=persons,
        dropoff_dwell_mins=drop_dwell,
        pickup_dwell_mins=pick_dwell,
        is_pickup=is_pickup,
    )


def _merge_colocated_stops(stops: List[ClassifiedStop]) -> List[VenueCluster]:
    """Group overlapping or adjacent same-venue ACTIVITY stops into VenueClusters."""
    clusters: List[VenueCluster] = []
    for stop in stops:
        ev = stop.event
        can_merge = (
            clusters
            and not stop.is_pickup
            and not clusters[-1].is_pickup
            and clusters[-1].venue_address.lower() == stop.venue_address.lower()
            and ev.start is not None
            and clusters[-1].cluster_end is not None
            and ev.start <= clusters[-1].cluster_end + timedelta(minutes=30)
        )
        if can_merge:
            prev = clusters[-1]
            prev.stops.append(stop)
            if ev.start is not None and (
                prev.cluster_start is None or ev.start < prev.cluster_start
            ):
                prev.cluster_start = ev.start
            if ev.end is not None and (
                prev.cluster_end is None or ev.end > prev.cluster_end
            ):
                prev.cluster_end = ev.end
            prev.dropoff_dwell_mins = max(
                prev.dropoff_dwell_mins, stop.dropoff_dwell_mins
            )
            prev.pickup_dwell_mins = max(
                prev.pickup_dwell_mins, stop.pickup_dwell_mins
            )
            combined_persons = list(prev.persons)
            for p in stop.persons:
                if p not in combined_persons:
                    combined_persons.append(p)
            prev.persons = tuple(combined_persons)
        else:
            clusters.append(
                VenueCluster(
                    stops=[stop],
                    venue_name=stop.venue_name,
                    venue_address=stop.venue_address,
                    cluster_start=ev.start,
                    cluster_end=ev.end,
                    dropoff_dwell_mins=stop.dropoff_dwell_mins,
                    pickup_dwell_mins=stop.pickup_dwell_mins,
                    is_pickup=stop.is_pickup,
                    persons=stop.persons,
                )
            )
    return clusters


def _format_cluster_event_label(cluster: VenueCluster) -> str:
    parts: List[str] = []
    for stop in cluster.stops:
        ev = stop.event
        if ev.time_kind == "range" and ev.start and ev.end:
            parts.append(
                f"{format_event_time(ev.start)}-{format_event_time(ev.end)} {ev.summary}"
            )
        elif ev.time_kind == "point" and ev.start:
            parts.append(f"{format_event_time(ev.start)} {ev.summary}")
        else:
            parts.append(ev.summary)
    return ", ".join(parts)


def _compute_return_home_window(
    cluster: VenueCluster,
    config: PlannerConfig,
    eta_provider: EtaProvider,
) -> Optional[ReturnHomeWindow]:
    if (
        cluster.is_pickup
        or cluster.cluster_start is None
        or cluster.cluster_end is None
        or cluster.cluster_end <= cluster.cluster_start
    ):
        return None

    wait_mins = int((cluster.cluster_end - cluster.cluster_start).total_seconds() // 60)
    if wait_mins <= 0:
        return None

    home_addr = config.home_address or config.home_name
    to_home_depart = cluster.cluster_start + timedelta(
        minutes=config.post_dropoff_leave_buffer_mins
    )
    try:
        to_home_eta = eta_provider.get_drive_eta_depart_at(
            cluster.venue_address, home_addr, to_home_depart
        )
        to_home_arrive = to_home_depart + timedelta(minutes=to_home_eta.target_mins)

        back_eta = eta_provider.get_drive_eta_arrive_by(
            home_addr, cluster.venue_address, cluster.cluster_end
        )
    except Exception as exc:
        return ReturnHomeWindow(
            wait_on_site_mins=wait_mins,
            unavailable_reason=str(exc) or exc.__class__.__name__,
        )
    if not to_home_eta.verified or not back_eta.verified:
        return ReturnHomeWindow(
            wait_on_site_mins=wait_mins,
            unavailable_reason="unverified ETA estimate for round-trip detour",
        )
    back_depart = cluster.cluster_end - timedelta(minutes=back_eta.target_mins)
    possible_dwell = int((back_depart - to_home_arrive).total_seconds() // 60)

    return ReturnHomeWindow(
        wait_on_site_mins=wait_mins,
        to_home_leg=to_home_eta,
        to_home_depart=to_home_depart,
        to_home_arrive=to_home_arrive,
        back_to_venue_leg=back_eta,
        back_depart=back_depart,
        back_arrive=cluster.cluster_end,
        possible_dwell_mins=possible_dwell,
    )


def _split_into_trips(
    clusters: List[VenueCluster],
    no_drive_stops: List[ClassifiedStop],
    config: PlannerConfig,
    eta_provider: EtaProvider,
) -> Tuple[List[List[VenueCluster]], List[str]]:
    """Split away clusters into separate trips when returning home between them fits."""
    if not clusters:
        return [], []
    home_addr = config.home_address or config.home_name
    trips: List[List[VenueCluster]] = [[clusters[0]]]
    conflicts: List[str] = []

    for nxt in clusters[1:]:
        prev = trips[-1][-1]
        prev_end = prev.cluster_end or prev.cluster_start
        nxt_start = nxt.cluster_start or nxt.cluster_end
        if prev_end is None or nxt_start is None:
            trips[-1].append(nxt)
            continue

        home_events_between = [
            nd
            for nd in no_drive_stops
            if nd.event.sort_dt is not None
            and prev_end <= nd.event.sort_dt <= nxt_start
        ]

        # Always compute optional home-detour travel times before splitting;
        # if detour lookup fails, retain the continuous primary trip.
        prev_depart = prev_end + timedelta(minutes=prev.pickup_dwell_mins)
        nxt_target_arr = (
            nxt_start
            if nxt.is_pickup
            else nxt_start - timedelta(minutes=nxt.dropoff_dwell_mins)
        )
        try:
            to_home = eta_provider.get_drive_eta_depart_at(
                prev.venue_address, home_addr, prev_depart
            )
            home_arr = prev_depart + timedelta(minutes=to_home.target_mins)
            from_home = eta_provider.get_drive_eta_arrive_by(
                home_addr, nxt.venue_address, nxt_target_arr
            )
            nxt_depart = nxt_target_arr - timedelta(minutes=from_home.target_mins)
        except Exception as exc:
            for nd in home_events_between:
                ev_start = nd.event.start or nd.event.sort_dt
                assert ev_start is not None
                conflicts.append(
                    f"Home commitment '{nd.event.summary}' at {format_event_time(ev_start)} "
                    f"could not be scheduled between {prev.venue_name} and {nxt.venue_name} "
                    f"(home detour unavailable: {exc})"
                )
            trips[-1].append(nxt)
            continue

        home_stay = int((nxt_depart - home_arr).total_seconds() // 60)
        if home_events_between:
            any_fits = False
            for nd in home_events_between:
                ev_start = nd.event.start or nd.event.sort_dt
                ev_end = nd.event.end or ev_start
                assert ev_start is not None and ev_end is not None
                if home_arr <= nxt_depart and home_arr <= ev_start and ev_end <= nxt_depart:
                    any_fits = True
                else:
                    conflicts.append(
                        f"Home commitment '{nd.event.summary}' at {format_event_time(ev_start)} "
                        f"does not fit between {prev.venue_name} (home arrival "
                        f"{format_leg_time(home_arr)}) and {nxt.venue_name} "
                        f"(depart home {format_leg_time(nxt_depart)})"
                    )
            if (any_fits and home_arr <= nxt_depart) or home_stay >= config.min_home_stay_mins:
                trips.append([nxt])
            else:
                trips[-1].append(nxt)
            continue

        if home_stay >= config.min_home_stay_mins:
            trips.append([nxt])
        else:
            trips[-1].append(nxt)

    return trips, conflicts


def _generate_pickup_candidates(
    start_addr: str,
    depart_dt: datetime,
    pickups: List[VenueCluster],
    eta_provider: EtaProvider,
    max_exact_stops: int,
) -> List[Tuple[int, ...]]:
    n = len(pickups)
    if n <= max_exact_stops:
        return list(itertools.permutations(range(n)))

    # Seed 1: earliest anchor first
    seed_anchor = tuple(
        sorted(range(n), key=lambda i: (pickups[i].anchor_time, pickups[i].venue_name))
    )

    # Seed 2: greedy nearest-neighbor using drive ETAs
    remaining = list(range(n))
    nn_order: List[int] = []
    cur_addr = start_addr
    cur_t = depart_dt
    while remaining:
        best_idx = remaining[0]
        best_mins = 10**9
        best_arr = cur_t
        for i in remaining:
            eta = eta_provider.get_drive_eta_depart_at(
                cur_addr, pickups[i].venue_address, cur_t
            )
            if (eta.target_mins, pickups[i].anchor_time) < (
                best_mins,
                pickups[best_idx].anchor_time,
            ):
                best_mins = eta.target_mins
                best_idx = i
                best_arr = cur_t + timedelta(minutes=eta.target_mins)
        nn_order.append(best_idx)
        remaining.remove(best_idx)
        cur_addr = pickups[best_idx].venue_address
        cur_t = best_arr + timedelta(minutes=pickups[best_idx].pickup_dwell_mins)
    seed_nn = tuple(nn_order)

    candidates: List[Tuple[int, ...]] = []
    seen = set()

    def _add(order: Tuple[int, ...]) -> None:
        if order not in seen and len(candidates) < MAX_HEURISTIC_CANDIDATES:
            seen.add(order)
            candidates.append(order)

    _add(seed_anchor)
    _add(seed_nn)
    _add(tuple(reversed(seed_nn)))
    for base in (seed_anchor, seed_nn):
        for i in range(n - 1):
            swapped = list(base)
            swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
            _add(tuple(swapped))
    return candidates


def _add_unique_persons(target: List[str], persons: Sequence[str]) -> None:
    for p in persons:
        if p not in target:
            target.append(p)


def _record_home_return(
    children_at_home_since: Dict[str, datetime],
    persons: Sequence[str],
    arr_time: datetime,
    is_last_trip: bool,
    trip_end_name: str,
    home_name: str,
) -> None:
    if not is_last_trip or trip_end_name.lower() == home_name.lower():
        for p in persons:
            prev_since = children_at_home_since.get(p)
            if prev_since is None or arr_time < prev_since:
                children_at_home_since[p] = arr_time


def _simulate_pickup_order(
    start_name: str,
    start_addr: str,
    depart_dt: datetime,
    perm: Sequence[VenueCluster],
    dest_name: str,
    dest_addr: str,
    eta_provider: EtaProvider,
    initial_passengers: Tuple[str, ...] = (),
) -> Tuple[List[DriveLeg], int, int, int, bool]:
    legs: List[DriveLeg] = []
    cur_name = start_name
    cur_addr = start_addr
    cur_t = depart_dt
    drive_mins = 0
    max_lateness_secs = 0
    all_verified = True
    onboard: List[str] = list(initial_passengers)

    for p_cluster in perm:
        eta = eta_provider.get_drive_eta_depart_at(
            cur_addr, p_cluster.venue_address, cur_t
        )
        arr_t = cur_t + timedelta(minutes=eta.target_mins)
        lateness = max(0, int((arr_t - p_cluster.anchor_time).total_seconds()))
        if lateness > max_lateness_secs:
            max_lateness_secs = lateness
        if not eta.verified:
            all_verified = False
        legs.append(
            DriveLeg(
                origin_name=cur_name,
                dest_name=p_cluster.venue_name,
                depart_time=cur_t,
                arrive_time=arr_t,
                eta_result=eta,
                passengers=tuple(onboard),
                label=p_cluster.stops[0].event.summary,
                has_conflict=(lateness > 0) or (not eta.verified),
            )
        )
        _add_unique_persons(onboard, p_cluster.persons)
        drive_mins += eta.target_mins
        cur_name = p_cluster.venue_name
        cur_addr = p_cluster.venue_address
        cur_t = arr_t + timedelta(minutes=p_cluster.pickup_dwell_mins)

    back_eta = eta_provider.get_drive_eta_depart_at(cur_addr, dest_addr, cur_t)
    final_arr = cur_t + timedelta(minutes=back_eta.target_mins)
    if not back_eta.verified:
        all_verified = False
    legs.append(
        DriveLeg(
            origin_name=cur_name,
            dest_name=dest_name,
            depart_time=cur_t,
            arrive_time=final_arr,
            eta_result=back_eta,
            passengers=tuple(onboard),
            label=(
                "Going back home"
                if dest_name.lower() == "home"
                else f"Drive to {dest_name}"
            ),
            has_conflict=not back_eta.verified,
        )
    )
    drive_mins += back_eta.target_mins
    away_mins = int((final_arr - depart_dt).total_seconds() // 60)
    is_feasible = (max_lateness_secs == 0) and all_verified
    return legs, away_mins, drive_mins, max_lateness_secs, is_feasible


def _evaluate_unordered_pickups(
    start_name: str,
    start_addr: str,
    depart_dt: datetime,
    pickups: List[VenueCluster],
    dest_name: str,
    dest_addr: str,
    eta_provider: EtaProvider,
    can_depart_earlier: bool = False,
    min_depart_time: Optional[datetime] = None,
    max_exact_stops: int = MAX_EXACT_PICKUP_PERMUTATIONS,
    max_alternatives: int = MAX_PICKUP_ALTERNATIVES,
    initial_passengers: Tuple[str, ...] = (),
) -> Tuple[List[DriveLeg], int, int, str, List[Tuple[str, int, int]], bool]:
    """Evaluate bounded pickup orders, prioritizing deadline-feasible routes."""
    candidate_indices = _generate_pickup_candidates(
        start_addr, depart_dt, pickups, eta_provider, max_exact_stops
    )
    ranked: List[
        Tuple[Tuple[int, int, int, int], str, List[DriveLeg], int, int, bool]
    ] = []

    for idx_tuple in candidate_indices:
        perm = [pickups[i] for i in idx_tuple]
        cand_depart = depart_dt
        if can_depart_earlier:
            first_eta = eta_provider.get_drive_eta_arrive_by(
                start_addr, perm[0].venue_address, perm[0].anchor_time
            )
            cand_depart = perm[0].anchor_time - timedelta(minutes=first_eta.target_mins)
            if min_depart_time is not None and cand_depart < min_depart_time:
                cand_depart = min_depart_time

        legs, away_mins, drive_mins, max_lateness_secs, is_feasible = (
            _simulate_pickup_order(
                start_name,
                start_addr,
                cand_depart,
                perm,
                dest_name,
                dest_addr,
                eta_provider,
                initial_passengers=initial_passengers,
            )
        )
        if can_depart_earlier and max_lateness_secs > 0:
            shifted_depart = cand_depart - timedelta(seconds=max_lateness_secs)
            if min_depart_time is not None and shifted_depart < min_depart_time:
                shifted_depart = min_depart_time
            if shifted_depart != cand_depart:
                legs, away_mins, drive_mins, max_lateness_secs, is_feasible = (
                    _simulate_pickup_order(
                        start_name,
                        start_addr,
                        shifted_depart,
                        perm,
                        dest_name,
                        dest_addr,
                        eta_provider,
                        initial_passengers=initial_passengers,
                    )
                )

        order_label = " → ".join(c.venue_name for c in perm)
        score = (0 if is_feasible else 1, max_lateness_secs, away_mins, drive_mins)
        ranked.append((score, order_label, legs, away_mins, drive_mins, is_feasible))

    ranked.sort(key=lambda item: item[0])
    _, best_order, best_legs, best_away, best_drive, best_is_feasible = ranked[0]
    alt_summaries = [
        (order_label, away_m, drive_m)
        for _, order_label, _, away_m, drive_m, _ in ranked[1 : 1 + max_alternatives]
    ]
    return (
        best_legs,
        best_away,
        best_drive,
        best_order,
        alt_summaries,
        best_is_feasible,
    )


def _resolve_departure_passengers(
    depart_time: datetime,
    trip_anchor: datetime,
    trip_persons: Sequence[str],
    children_at_home_since: Dict[str, datetime],
    home_pickup_events: Sequence[ClassifiedStop],
) -> Tuple[Tuple[str, ...], List[str], List[str]]:
    """Determine who is actually home at ``depart_time`` and report missing riders."""
    available_with_time: List[Tuple[datetime, int, str]] = []
    missing: List[str] = []
    conflicts: List[str] = []
    seen = set()
    for idx, p in enumerate(trip_persons):
        if p in seen:
            continue
        seen.add(p)
        candidate_times: List[datetime] = []
        home_since = children_at_home_since.get(p)
        if home_since is not None and home_since <= depart_time:
            candidate_times.append(home_since)
        matching_bus = [
            nd
            for nd in home_pickup_events
            if p in nd.persons and nd.event.sort_dt is not None
        ]
        for nd in matching_bus:
            if nd.event.sort_dt is not None and nd.event.sort_dt <= depart_time:
                candidate_times.append(nd.event.sort_dt)
        if candidate_times:
            available_with_time.append((min(candidate_times), idx, p))
            continue
        late_bus = next(
            (
                nd
                for nd in matching_bus
                if depart_time < nd.event.sort_dt <= trip_anchor  # type: ignore[operator]
            ),
            None,
        )
        if late_bus is not None and late_bus.event.sort_dt is not None:
            missing.append(p)
            conflicts.append(
                f"{p} is not yet home at {format_leg_time(depart_time)} departure "
                f"(home pickup at {format_event_time(late_bus.event.sort_dt)})"
            )
    available_with_time.sort(key=lambda item: (item[0], item[1]))
    available = tuple(p for _, _, p in available_with_time)
    return available, missing, conflicts


def plan_daily_logistics(
    events: List[ScheduleEvent],
    target_date: date,
    config: PlannerConfig,
    eta_provider: EtaProvider,
) -> LogisticsPlan:
    """Build an optimized daily transport plan and alternatives from afternoon events."""
    home_addr = config.home_address or config.home_name
    dest_addr = config.dest_address or home_addr
    dest_name = config.dest_name or config.home_name

    classified = [classify_event(ev, config, eta_provider) for ev in events]
    virtual_constraints = [c for c in classified if c.kind == "VIRTUAL"]
    no_drive_stops = [c for c in classified if c.kind == "NO_DRIVE"]
    physical_stops = [c for c in classified if c.kind in ("PICKUP", "ACTIVITY")]
    physical_stops.sort(key=lambda s: (s.event.sort_dt or datetime.max, s.event.summary))

    clusters = _merge_colocated_stops(physical_stops)
    trips, conflicts = _split_into_trips(clusters, no_drive_stops, config, eta_provider)

    timeline: List[TimelineItem] = []
    for nd in no_drive_stops:
        if nd.event.sort_dt is not None:
            timeline.append(
                TimelineItem(kind="NO_DRIVE", sort_time=nd.event.sort_dt, no_drive_stop=nd)
            )

    # Track children brought home chronologically by prior trips or home events
    children_at_home_since: Dict[str, datetime] = {}
    home_pickup_events = [
        nd for nd in no_drive_stops if _is_pickup_summary(nd.event.summary)
    ]

    total_away_mins = 0
    total_driving_mins = 0
    pending_pickup_alts: List[Tuple[str, int, int, str]] = []
    rh_windows: List[Tuple[VenueCluster, ReturnHomeWindow]] = []
    prev_trip_return_time: Optional[datetime] = None

    for trip_idx, trip in enumerate(trips):
        is_last_trip = trip_idx == len(trips) - 1
        trip_end_name = dest_name if is_last_trip else config.home_name
        trip_end_addr = dest_addr if is_last_trip else home_addr

        trip_anchor = trip[0].anchor_time
        trip_persons = [p for cl in trip for p in cl.persons]

        # Case A: [leading deadline/point pickup] -> [fixed cluster] (e.g. pickup -> activity)
        # Or general sequence of stops in one trip
        if len(trip) == 1 and trip[0].is_pickup:
            cl = trip[0]
            target_arr = cl.anchor_time
            inbound = eta_provider.get_drive_eta_arrive_by(
                home_addr, cl.venue_address, target_arr
            )
            depart_home = target_arr - timedelta(minutes=inbound.target_mins)
            overlaps_prev = (
                prev_trip_return_time is not None and depart_home < prev_trip_return_time
            )
            if overlaps_prev:
                conflicts.append(
                    f"Trip to {cl.venue_name} departs {format_leg_time(depart_home)} "
                    f"before previous trip returns at {format_leg_time(prev_trip_return_time)}"  # type: ignore[arg-type]
                )
            if not inbound.verified:
                conflicts.append(
                    f"Unverified ETA for {config.home_name} -> {cl.venue_name} "
                    f"(arrive by {format_leg_time(target_arr)})"
                )
            in_leg = DriveLeg(
                origin_name=config.home_name,
                dest_name=cl.venue_name,
                depart_time=depart_home,
                arrive_time=target_arr,
                eta_result=inbound,
                label=cl.stops[0].event.summary,
                has_conflict=overlaps_prev or (not inbound.verified),
            )
            timeline.append(TimelineItem(kind="LEG", sort_time=depart_home, leg=in_leg))

            depart_venue = target_arr + timedelta(minutes=cl.pickup_dwell_mins)
            outbound = eta_provider.get_drive_eta_depart_at(
                cl.venue_address, trip_end_addr, depart_venue
            )
            arr_end = depart_venue + timedelta(minutes=outbound.target_mins)
            if not outbound.verified:
                conflicts.append(
                    f"Unverified ETA for {cl.venue_name} -> {trip_end_name} "
                    f"(depart {format_leg_time(depart_venue)})"
                )
            out_leg = DriveLeg(
                origin_name=cl.venue_name,
                dest_name=trip_end_name,
                depart_time=depart_venue,
                arrive_time=arr_end,
                eta_result=outbound,
                passengers=cl.persons,
                label="Going back home",
                has_conflict=not outbound.verified,
            )
            timeline.append(TimelineItem(kind="LEG", sort_time=depart_venue, leg=out_leg))

            total_away_mins += int((arr_end - depart_home).total_seconds() // 60)
            total_driving_mins += inbound.target_mins + outbound.target_mins
            prev_trip_return_time = arr_end
            _record_home_return(
                children_at_home_since,
                cl.persons,
                arr_end,
                is_last_trip,
                trip_end_name,
                config.home_name,
            )
            continue

        # Find first non-pickup fixed cluster (if any) and optional trailing pickups
        first_fixed_idx = next(
            (i for i, c in enumerate(trip) if not c.is_pickup), None
        )
        if first_fixed_idx is None:
            # All items in trip are pickups (evaluate bounded orders from Home -> ... -> Home)
            earliest = min(c.anchor_time for c in trip)
            legs, away_m, drive_m, best_order, perm_summaries, is_feasible = (
                _evaluate_unordered_pickups(
                    config.home_name,
                    home_addr,
                    earliest,
                    trip,
                    trip_end_name,
                    trip_end_addr,
                    eta_provider,
                    can_depart_earlier=True,
                    min_depart_time=prev_trip_return_time,
                )
            )
            if not is_feasible:
                conflicts.append(
                    f"Pickup sequence '{best_order}' cannot meet all deadlines with verified ETAs"
                )
            for leg in legs:
                timeline.append(TimelineItem(kind="LEG", sort_time=leg.depart_time, leg=leg))
            total_away_mins += away_m
            total_driving_mins += drive_m
            prev_trip_return_time = legs[-1].arrive_time
            _record_home_return(
                children_at_home_since,
                legs[-1].passengers,
                legs[-1].arrive_time,
                is_last_trip,
                trip_end_name,
                config.home_name,
            )
            for order_label, p_away, p_drive in perm_summaries:
                pending_pickup_alts.append(
                    (
                        f"Pickup order: {order_label}",
                        p_away - away_m,
                        p_drive - drive_m,
                        f"Alternate pickup sequence ({order_label})",
                    )
                )
            continue

        fixed_cl = trip[first_fixed_idx]
        leading_pickups = trip[:first_fixed_idx]
        trailing_stops = trip[first_fixed_idx + 1 :]

        fixed_target_arr = fixed_cl.anchor_time - timedelta(
            minutes=fixed_cl.dropoff_dwell_mins
        )

        # Backward chain through leading_pickups into fixed_cl
        trip_start_time = fixed_target_arr
        trip_onboard: List[str] = []
        if leading_pickups:
            # Backward solve from fixed_target_arr through leading pickups
            chained_legs: List[DriveLeg] = []
            pickup_notes: List[Tuple[datetime, str]] = []
            next_addr = fixed_cl.venue_address
            next_name = fixed_cl.venue_name
            next_target_arr = fixed_target_arr
            carry_after_last = True

            for idx in range(len(leading_pickups) - 1, -1, -1):
                pk = leading_pickups[idx]
                leg_eta = eta_provider.get_drive_eta_arrive_by(
                    pk.venue_address, next_addr, next_target_arr
                )
                dep_pk = next_target_arr - timedelta(minutes=leg_eta.target_mins)
                if not leg_eta.verified:
                    conflicts.append(
                        f"Unverified ETA for {pk.venue_name} -> {next_name} "
                        f"(arrive by {format_leg_time(next_target_arr)})"
                    )
                chained_legs.append(
                    DriveLeg(
                        origin_name=pk.venue_name,
                        dest_name=next_name,
                        depart_time=dep_pk,
                        arrive_time=next_target_arr,
                        eta_result=leg_eta,
                        label="" if carry_after_last else pk.stops[0].event.summary,
                        has_conflict=not leg_eta.verified,
                    )
                )
                carry_after_last = False
                deadline_t = pk.anchor_time
                pulled_arr = min(
                    deadline_t, dep_pk - timedelta(minutes=pk.pickup_dwell_mins)
                )
                note_person = ", ".join(pk.persons) if pk.persons else "pickup"
                pickup_notes.append(
                    (
                        pulled_arr,
                        f"-{format_leg_time(pulled_arr).lstrip('0')} {pk.stops[0].event.summary}",
                    )
                )
                total_driving_mins += leg_eta.target_mins
                next_addr = pk.venue_address
                next_name = pk.venue_name
                next_target_arr = pulled_arr

            first_eta = eta_provider.get_drive_eta_arrive_by(
                home_addr, next_addr, next_target_arr
            )
            dep_home = next_target_arr - timedelta(minutes=first_eta.target_mins)
            overlaps_prev = (
                prev_trip_return_time is not None and dep_home < prev_trip_return_time
            )
            if overlaps_prev:
                conflicts.append(
                    f"Trip to {next_name} departs {format_leg_time(dep_home)} "
                    f"before previous trip returns at {format_leg_time(prev_trip_return_time)}"  # type: ignore[arg-type]
                )
            if not first_eta.verified:
                conflicts.append(
                    f"Unverified ETA for {config.home_name} -> {next_name} "
                    f"(arrive by {format_leg_time(next_target_arr)})"
                )
            starting_passengers, _, missing_conflicts = _resolve_departure_passengers(
                dep_home,
                trip_anchor,
                trip_persons,
                children_at_home_since,
                home_pickup_events,
            )
            conflicts.extend(missing_conflicts)
            first_pk = leading_pickups[0]
            first_person = ", ".join(first_pk.persons)
            first_label = (
                f"Move to pickup {first_person}"
                if first_person
                else first_pk.stops[0].event.summary
            )
            chained_legs.append(
                DriveLeg(
                    origin_name=config.home_name,
                    dest_name=next_name,
                    depart_time=dep_home,
                    arrive_time=next_target_arr,
                    eta_result=first_eta,
                    passengers=starting_passengers,
                    label=first_label,
                    has_conflict=bool(missing_conflicts)
                    or overlaps_prev
                    or (not first_eta.verified),
                )
            )
            total_driving_mins += first_eta.target_mins
            trip_start_time = dep_home
            _add_unique_persons(trip_onboard, starting_passengers)
            for pk in leading_pickups:
                _add_unique_persons(trip_onboard, pk.persons)
            _add_unique_persons(trip_onboard, fixed_cl.persons)

            for leg in reversed(chained_legs):
                timeline.append(TimelineItem(kind="LEG", sort_time=leg.depart_time, leg=leg))
            for note_t, note_txt in pickup_notes:
                timeline.append(
                    TimelineItem(
                        kind="PICKUP_NOTE",
                        sort_time=note_t,
                        pickup_note_text=note_txt,
                    )
                )
        else:
            in_eta = eta_provider.get_drive_eta_arrive_by(
                home_addr, fixed_cl.venue_address, fixed_target_arr
            )
            dep_home = fixed_target_arr - timedelta(minutes=in_eta.target_mins)
            overlaps_prev = (
                prev_trip_return_time is not None and dep_home < prev_trip_return_time
            )
            if overlaps_prev:
                conflicts.append(
                    f"Trip to {fixed_cl.venue_name} departs {format_leg_time(dep_home)} "
                    f"before previous trip returns at {format_leg_time(prev_trip_return_time)}"  # type: ignore[arg-type]
                )
            if not in_eta.verified:
                conflicts.append(
                    f"Unverified ETA for {config.home_name} -> {fixed_cl.venue_name} "
                    f"(arrive by {format_leg_time(fixed_target_arr)})"
                )
            starting_passengers, missing_names, missing_conflicts = (
                _resolve_departure_passengers(
                    dep_home,
                    trip_anchor,
                    trip_persons,
                    children_at_home_since,
                    home_pickup_events,
                )
            )
            conflicts.extend(missing_conflicts)
            fallback_riders = tuple(
                p for p in fixed_cl.persons if p not in missing_names
            )
            passengers = starting_passengers or fallback_riders
            person_list = ", ".join(fixed_cl.persons)
            in_leg = DriveLeg(
                origin_name=config.home_name,
                dest_name=fixed_cl.venue_name,
                depart_time=dep_home,
                arrive_time=fixed_target_arr,
                eta_result=in_eta,
                passengers=passengers,
                label=f"Drop off {person_list}" if person_list else fixed_cl.stops[0].event.summary,
                has_conflict=bool(missing_conflicts)
                or overlaps_prev
                or (not in_eta.verified),
            )
            timeline.append(TimelineItem(kind="LEG", sort_time=dep_home, leg=in_leg))
            total_driving_mins += in_eta.target_mins
            trip_start_time = dep_home
            _add_unique_persons(trip_onboard, passengers)
            _add_unique_persons(trip_onboard, fixed_cl.persons)

        # Fixed cluster block + Wait & Return-Home Round-Trip Window
        rh_win = _compute_return_home_window(fixed_cl, config, eta_provider)
        if rh_win is not None:
            rh_windows.append((fixed_cl, rh_win))
        cluster_sort_t = fixed_cl.cluster_start or fixed_target_arr
        timeline.append(
            TimelineItem(
                kind="CLUSTER",
                sort_time=cluster_sort_t,
                cluster=fixed_cl,
                return_home_window=rh_win,
            )
        )

        # Departure after fixed_cl
        cluster_end_t = fixed_cl.cluster_end or fixed_cl.anchor_time
        depart_after_fixed = cluster_end_t + timedelta(minutes=fixed_cl.pickup_dwell_mins)

        if trailing_stops and all(t.is_pickup for t in trailing_stops):
            legs, selected_tail_away, perm_drive, best_order, perm_summaries, is_feasible = (
                _evaluate_unordered_pickups(
                    fixed_cl.venue_name,
                    fixed_cl.venue_address,
                    depart_after_fixed,
                    trailing_stops,
                    trip_end_name,
                    trip_end_addr,
                    eta_provider,
                    can_depart_earlier=False,
                    initial_passengers=tuple(trip_onboard),
                )
            )
            if not is_feasible:
                conflicts.append(
                    f"Trailing pickup sequence '{best_order}' cannot meet all deadlines with verified ETAs"
                )
            for leg in legs:
                timeline.append(TimelineItem(kind="LEG", sort_time=leg.depart_time, leg=leg))
            trip_end_time = legs[-1].arrive_time
            prev_trip_return_time = trip_end_time
            _record_home_return(
                children_at_home_since,
                legs[-1].passengers,
                trip_end_time,
                is_last_trip,
                trip_end_name,
                config.home_name,
            )
            total_driving_mins += perm_drive
            trip_away_mins = int((trip_end_time - trip_start_time).total_seconds() // 60)
            total_away_mins += trip_away_mins
            for order_label, p_away, p_drive in perm_summaries:
                pending_pickup_alts.append(
                    (
                        f"Pickup order: {order_label}",
                        p_away - selected_tail_away,
                        p_drive - perm_drive,
                        f"Alternate trailing pickup sequence ({order_label})",
                    )
                )
        else:
            cur_name = fixed_cl.venue_name
            cur_addr = fixed_cl.venue_address
            cur_t = depart_after_fixed
            for nxt_cl in trailing_stops:
                if nxt_cl.is_pickup:
                    leg_eta = eta_provider.get_drive_eta_depart_at(
                        cur_addr, nxt_cl.venue_address, cur_t
                    )
                    arr_t = cur_t + timedelta(minutes=leg_eta.target_mins)
                    is_late = arr_t > nxt_cl.anchor_time
                    if is_late:
                        conflicts.append(
                            f"Pickup at {nxt_cl.venue_name} arrives {format_leg_time(arr_t)} "
                            f"after {format_leg_time(nxt_cl.anchor_time)} deadline"
                        )
                    if not leg_eta.verified:
                        conflicts.append(
                            f"Unverified ETA for {cur_name} -> {nxt_cl.venue_name} "
                            f"(depart {format_leg_time(cur_t)})"
                        )
                    timeline.append(
                        TimelineItem(
                            kind="LEG",
                            sort_time=cur_t,
                            leg=DriveLeg(
                                origin_name=cur_name,
                                dest_name=nxt_cl.venue_name,
                                depart_time=cur_t,
                                arrive_time=arr_t,
                                eta_result=leg_eta,
                                passengers=tuple(trip_onboard),
                                label=nxt_cl.stops[0].event.summary,
                                has_conflict=is_late or (not leg_eta.verified),
                            ),
                        )
                    )
                    _add_unique_persons(trip_onboard, nxt_cl.persons)
                    total_driving_mins += leg_eta.target_mins
                    cur_name = nxt_cl.venue_name
                    cur_addr = nxt_cl.venue_address
                    cur_t = arr_t + timedelta(minutes=nxt_cl.pickup_dwell_mins)
                else:
                    nxt_target_arr = nxt_cl.anchor_time - timedelta(
                        minutes=nxt_cl.dropoff_dwell_mins
                    )
                    leg_eta = eta_provider.get_drive_eta_arrive_by(
                        cur_addr, nxt_cl.venue_address, nxt_target_arr
                    )
                    dep_t = nxt_target_arr - timedelta(minutes=leg_eta.target_mins)
                    arr_t = nxt_target_arr
                    nxt_end = nxt_cl.cluster_end or nxt_cl.anchor_time
                    earliest_unshifted_arr = cur_t + timedelta(
                        minutes=leg_eta.target_mins
                    )
                    has_conflict = (
                        (dep_t < cur_t)
                        or (earliest_unshifted_arr > nxt_end)
                        or (not leg_eta.verified)
                    )
                    if dep_t < cur_t:
                        conflicts.append(
                            f"Leave {cur_name} early at {format_leg_time(dep_t)} "
                            f"(before {format_leg_time(cur_t)}) to arrive at {nxt_cl.venue_name} "
                            f"by {format_leg_time(arr_t)}"
                        )
                    if earliest_unshifted_arr > nxt_end:
                        conflicts.append(
                            f"Departing {cur_name} at {format_leg_time(cur_t)} reaches "
                            f"{nxt_cl.venue_name} at {format_leg_time(earliest_unshifted_arr)}, "
                            f"after activity ends at {format_leg_time(nxt_end)}"
                        )
                    if not leg_eta.verified:
                        conflicts.append(
                            f"Unverified ETA for {cur_name} -> {nxt_cl.venue_name} "
                            f"(arrive by {format_leg_time(nxt_target_arr)})"
                        )
                    timeline.append(
                        TimelineItem(
                            kind="LEG",
                            sort_time=dep_t,
                            leg=DriveLeg(
                                origin_name=cur_name,
                                dest_name=nxt_cl.venue_name,
                                depart_time=dep_t,
                                arrive_time=arr_t,
                                eta_result=leg_eta,
                                passengers=nxt_cl.persons,
                                label=nxt_cl.stops[0].event.summary,
                                has_conflict=has_conflict,
                            ),
                        )
                    )
                    _add_unique_persons(trip_onboard, nxt_cl.persons)
                    nxt_rh = _compute_return_home_window(nxt_cl, config, eta_provider)
                    if nxt_rh is not None:
                        rh_windows.append((nxt_cl, nxt_rh))
                    timeline.append(
                        TimelineItem(
                            kind="CLUSTER",
                            sort_time=nxt_cl.cluster_start or arr_t,
                            cluster=nxt_cl,
                            return_home_window=nxt_rh,
                        )
                    )
                    total_driving_mins += leg_eta.target_mins
                    cur_name = nxt_cl.venue_name
                    cur_addr = nxt_cl.venue_address
                    cur_t = max(nxt_end, earliest_unshifted_arr) + timedelta(
                        minutes=nxt_cl.pickup_dwell_mins
                    )

            out_eta = eta_provider.get_drive_eta_depart_at(
                cur_addr, trip_end_addr, cur_t
            )
            trip_end_time = cur_t + timedelta(minutes=out_eta.target_mins)
            if not out_eta.verified:
                conflicts.append(
                    f"Unverified ETA for {cur_name} -> {trip_end_name} "
                    f"(depart {format_leg_time(cur_t)})"
                )
            out_leg = DriveLeg(
                origin_name=cur_name,
                dest_name=trip_end_name,
                depart_time=cur_t,
                arrive_time=trip_end_time,
                eta_result=out_eta,
                passengers=tuple(trip_onboard),
                label="Going back home" if trip_end_name.lower() == "home" else f"Drive to {trip_end_name}",
                has_conflict=not out_eta.verified,
            )
            timeline.append(
                TimelineItem(kind="LEG", sort_time=cur_t, leg=out_leg)
            )
            prev_trip_return_time = trip_end_time
            _record_home_return(
                children_at_home_since,
                out_leg.passengers,
                trip_end_time,
                is_last_trip,
                trip_end_name,
                config.home_name,
            )
            total_driving_mins += out_eta.target_mins
            total_away_mins += int((trip_end_time - trip_start_time).total_seconds() // 60)

    timeline.sort(key=lambda item: (item.sort_time, 0 if item.kind == "LEG" else 1))

    # Build primary vs. return-home gap alternatives summary
    base_alt = PlanAlternative(
        name="A. Recommended (Wait on site during activity)",
        away_from_home_mins=total_away_mins,
        driving_mins=total_driving_mins,
        summary="Wait on site / run nearby errands during activity window",
        is_recommended=True,
    )
    all_alts = [base_alt]
    for cl, win in rh_windows:
        if (
            not win.unavailable_reason
            and win.possible_dwell_mins > 0
            and win.to_home_leg is not None
            and win.back_to_venue_leg is not None
            and win.to_home_arrive is not None
            and win.back_depart is not None
        ):
            extra_drive = win.to_home_leg.target_mins + win.back_to_venue_leg.target_mins
            reduced_away = max(0, total_away_mins - win.possible_dwell_mins)
            all_alts.append(
                PlanAlternative(
                    name=f"B. Return home during {cl.venue_name} wait",
                    away_from_home_mins=reduced_away,
                    driving_mins=total_driving_mins + extra_drive,
                    summary=(
                        f"{win.possible_dwell_mins}m at home "
                        f"({format_leg_time(win.to_home_arrive)}–{format_leg_time(win.back_depart)})"
                    ),
                    is_recommended=False,
                )
            )
    for alt_name, delta_away, delta_drive, alt_summary in pending_pickup_alts:
        all_alts.append(
            PlanAlternative(
                name=alt_name,
                away_from_home_mins=max(0, total_away_mins + delta_away),
                driving_mins=max(0, total_driving_mins + delta_drive),
                summary=alt_summary,
                is_recommended=False,
            )
        )
    return LogisticsPlan(
        target_date=target_date,
        timeline=timeline,
        alternatives=all_alts,
        virtual_constraints=virtual_constraints,
        conflicts=conflicts,
    )


def _format_minutes_hm(mins: int) -> str:
    h, m = divmod(max(0, mins), 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}m"


def render_logistics_markdown(plan: LogisticsPlan) -> str:
    """Render a ``LogisticsPlan`` into the target daily Markdown checklist + alternatives."""
    header = plan.target_date.strftime("%-m/%-d %a")
    lines: List[str] = [f"- {header}"]

    for item in plan.timeline:
        if item.kind == "LEG" and item.leg is not None:
            leg = item.leg
            t_from = format_leg_time(leg.depart_time)
            t_to = format_leg_time(leg.arrive_time)
            link_txt = f"[{t_from} {leg.origin_name} --> {t_to} {leg.dest_name}]({leg.eta_result.maps_url})"
            suffix_parts: List[str] = []
            if leg.passengers:
                suffix_parts.append(f"w/{', '.join(leg.passengers)}")
            if leg.label:
                if suffix_parts:
                    suffix_parts[-1] = f"{suffix_parts[-1]}: {leg.label}"
                else:
                    suffix_parts.append(f": {leg.label}")
            suffix = (" " if leg.passengers else "") + "".join(suffix_parts)
            prefix = "❓ " if leg.has_conflict else ""
            lines.append(f"   - [ ] {prefix}{link_txt}{suffix}")

        elif item.kind == "NO_DRIVE" and item.no_drive_stop is not None:
            ev = item.no_drive_stop.event
            if ev.time_kind == "range" and ev.start and ev.end:
                lines.append(
                    f"   - [ ] {format_event_time(ev.start)}-{format_event_time(ev.end)} {ev.summary}"
                )
            elif ev.time_kind == "deadline" and ev.end:
                lines.append(f"   - [ ] -{format_event_time(ev.end)} {ev.summary}")
            elif ev.time_kind == "point" and ev.start:
                lines.append(f"   - [ ] {format_event_time(ev.start)} {ev.summary}")
            else:
                lines.append(f"   - [ ] {ev.summary}")

        elif item.kind == "PICKUP_NOTE":
            lines.append(f"   - [ ] {item.pickup_note_text}")

        elif item.kind == "CLUSTER" and item.cluster is not None:
            cl = item.cluster
            lines.append(f"   - [ ] {_format_cluster_event_label(cl)}")
            win = item.return_home_window
            if win is not None:
                lines.append(f"      - Wait on site: {win.wait_on_site_mins} mins")
                if win.unavailable_reason:
                    lines.append(
                        f"      - Return-Home Round-Trip Window: unavailable ({win.unavailable_reason})"
                    )
                elif (
                    win.possible_dwell_mins > 0
                    and win.to_home_leg is not None
                    and win.to_home_depart is not None
                    and win.to_home_arrive is not None
                    and win.back_to_venue_leg is not None
                    and win.back_depart is not None
                    and win.back_arrive is not None
                ):
                    lines.append("      - Return-Home Round-Trip Window:")
                    lines.append(
                        f"         - [{format_leg_time(win.to_home_depart)} {cl.venue_name} --> "
                        f"{format_leg_time(win.to_home_arrive)} Home]({win.to_home_leg.maps_url})"
                    )
                    lines.append(
                        f"         - [{format_leg_time(win.back_depart)} Home --> "
                        f"{format_leg_time(win.back_arrive)} {cl.venue_name}]({win.back_to_venue_leg.maps_url})"
                    )
                    lines.append(
                        f"         - Possible dwell amount: {win.possible_dwell_mins} mins"
                    )
                else:
                    lines.append(
                        "      - Return-Home Round-Trip Window: not feasible (round-trip drive exceeds wait)"
                    )

    if plan.conflicts:
        lines.append("")
        lines.append("### Conflicts")
        for conflict in plan.conflicts:
            lines.append(f"- ❓ {conflict}")

    if plan.virtual_constraints:
        lines.append("")
        lines.append("### Home-Bound / Virtual Constraints")
        for vc in plan.virtual_constraints:
            ev = vc.event
            if ev.start and ev.end:
                lines.append(
                    f"- {format_event_time(ev.start)}-{format_event_time(ev.end)} {ev.summary}"
                )
            else:
                lines.append(f"- {ev.summary}")

    if plan.alternatives:
        lines.append("")
        lines.append("### Alternatives")
        lines.append("| Option | Away From Home | Driving Time | Summary |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for alt in plan.alternatives:
            lines.append(
                f"| {alt.name} | {_format_minutes_hm(alt.away_from_home_mins)} | "
                f"{alt.driving_mins}m | {alt.summary} |"
            )

    return "\n".join(lines) + "\n"
