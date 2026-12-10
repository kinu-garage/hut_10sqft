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

"""Parsers for sprint planning ## Daily checklists and iCalendar feeds."""

from dataclasses import dataclass, field
from datetime import date, datetime, time
import re
from typing import Dict, List, Optional, Tuple
import zoneinfo

from hut_10sqft_lib.calendar_util import (
    extract_occurrences_in_window,
    parse_ical_vevents,
)
from hut_10sqft_lib.markdown_checklist import (
    extract_section_bounds,
    normalize_checklist_text,
)


@dataclass
class ScheduleEvent:
    """Normalized afternoon schedule item from a sprint issue or calendar feed."""

    summary: str
    raw_line: str
    start: Optional[datetime]
    end: Optional[datetime]
    time_kind: str  # "range", "point", "deadline", "all_day"
    source: str
    location: str = ""
    attendees: List[Dict[str, str]] = field(default_factory=list)
    description: str = ""

    @property
    def sort_dt(self) -> Optional[datetime]:
        return self.start if self.start is not None else self.end


def _to_24h(hour: int, minute: int, ampm: str) -> time:
    ampm_l = ampm.lower()
    if hour == 12:
        hour_24 = 0 if ampm_l == "a" else 12
    else:
        hour_24 = hour + (12 if ampm_l == "p" else 0)
    return time(hour_24, minute)


def _clean_markdown_summary(text: str) -> str:
    cleaned = re.sub(r"<!--.*?-->", "", text).strip()
    cleaned = re.sub(r"</?(?:s|del)\b[^>]*>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    return " ".join(cleaned.split())


def _parse_time_prefixed_text(
    text: str, target_date: date, tz: zoneinfo.ZoneInfo
) -> Tuple[Optional[datetime], Optional[datetime], str, str]:
    """Parse ``345p-445p Title``, ``-510p Title``, or ``3p Title``."""
    range_re = re.compile(
        r"^\s*(\d{1,2})(?::?(\d{2}))?([ap])\s*[-–]\s*"
        r"(\d{1,2})(?::?(\d{2}))?([ap])\s+(.+)$",
        re.IGNORECASE,
    )
    m = range_re.match(text)
    if m:
        s_t = _to_24h(int(m.group(1)), int(m.group(2) or 0), m.group(3))
        e_t = _to_24h(int(m.group(4)), int(m.group(5) or 0), m.group(6))
        start_dt = datetime.combine(target_date, s_t, tzinfo=tz)
        end_dt = datetime.combine(target_date, e_t, tzinfo=tz)
        return start_dt, end_dt, "range", m.group(7).strip()

    deadline_re = re.compile(
        r"^\s*-\s*(\d{1,2})(?::?(\d{2}))?([ap])\s+(.+)$",
        re.IGNORECASE,
    )
    m = deadline_re.match(text)
    if m:
        e_t = _to_24h(int(m.group(1)), int(m.group(2) or 0), m.group(3))
        end_dt = datetime.combine(target_date, e_t, tzinfo=tz)
        return None, end_dt, "deadline", m.group(4).strip()

    point_re = re.compile(
        r"^\s*(\d{1,2})(?::?(\d{2}))?([ap])\s+(.+)$",
        re.IGNORECASE,
    )
    m = point_re.match(text)
    if m:
        s_t = _to_24h(int(m.group(1)), int(m.group(2) or 0), m.group(3))
        start_dt = datetime.combine(target_date, s_t, tzinfo=tz)
        return start_dt, None, "point", m.group(4).strip()

    return None, None, "all_day", text.strip()


def parse_daily_block_for_date(
    markdown_body: str,
    target_date: date,
    tz: zoneinfo.ZoneInfo,
    source: str = "sprint_op",
) -> List[ScheduleEvent]:
    """Extract unchecked items for ``target_date`` from a sprint ``## Daily`` block."""
    if not markdown_body or not markdown_body.strip():
        return []

    lines = markdown_body.splitlines()
    sec_idx, end_idx = extract_section_bounds(lines, r"Daily")
    scan_lines = lines[sec_idx + 1 : end_idx] if sec_idx is not None else lines

    date_re = re.compile(r"^\s*[-*+]\s+(\d{1,2})/(\d{1,2})\b")
    target_md = (target_date.month, target_date.day)
    block_lines: List[str] = []
    in_target = False
    for line in scan_lines:
        m = date_re.match(line)
        if m:
            if (int(m.group(1)), int(m.group(2))) == target_md:
                in_target = True
                continue
            if in_target:
                break
        elif in_target:
            block_lines.append(line)

    if not block_lines:
        return []

    bullet_re = re.compile(r"^(\s*)[-*+]\s+(?:\[([ xX])\]\s+)?(.*)$")
    indents = [
        len(m.group(1))
        for line in block_lines
        for m in [bullet_re.match(line)]
        if m is not None
    ]
    if not indents:
        return []
    min_indent = min(indents)

    events: List[ScheduleEvent] = []
    for line in block_lines:
        m = bullet_re.match(line)
        if not m or len(m.group(1)) > min_indent:
            continue
        check_state = (m.group(2) or "").strip().lower()
        if check_state == "x":
            continue
        body_text = _clean_markdown_summary(m.group(3))
        if not body_text:
            continue
        start_dt, end_dt, time_kind, summary = _parse_time_prefixed_text(
            body_text, target_date, tz
        )
        events.append(
            ScheduleEvent(
                summary=summary,
                raw_line=line.rstrip(),
                start=start_dt,
                end=end_dt,
                time_kind=time_kind,
                source=source,
            )
        )
    return events


def _parse_attendee_line(raw_line: str) -> Dict[str, str]:
    """Parse an RFC 5545 ``ATTENDEE;...`` unfolded line into ``{cn, email, partstat}``."""
    key_part, val_part = raw_line.split(":", 1)
    email = val_part.strip()
    if email.lower().startswith("mailto:"):
        email = email[7:]
    cn = ""
    partstat = ""
    for param in key_part.split(";")[1:]:
        if "=" not in param:
            continue
        p_k, p_v = param.split("=", 1)
        p_k_u = p_k.strip().upper()
        p_v_clean = p_v.strip().strip('"')
        if p_k_u == "CN":
            cn = p_v_clean
        elif p_k_u == "PARTSTAT":
            partstat = p_v_clean
    return {"cn": cn, "email": email, "partstat": partstat}


def _collect_ics_metadata(ics_text: str) -> Dict[Tuple[str, str], Dict[str, object]]:
    """Extract LOCATION and all repeated ATTENDEE lines per (UID, SUMMARY) from iCal text."""
    unfolded: List[str] = []
    for raw_line in ics_text.splitlines():
        if raw_line.startswith(" ") or raw_line.startswith("\t"):
            if unfolded:
                unfolded[-1] += raw_line[1:]
        else:
            unfolded.append(raw_line)

    meta_by_uid_summary: Dict[Tuple[str, str], Dict[str, object]] = {}
    cur: Optional[Dict[str, object]] = None
    depth = 0
    for line in unfolded:
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            cur = {"uid": "", "summary": "", "location": "", "attendees": []}
            depth = 1
        elif upper.startswith("BEGIN:") and cur is not None:
            depth += 1
        elif upper.startswith("END:") and cur is not None:
            depth -= 1
            if depth <= 0:
                uid_str = str(cur["uid"])
                sum_str = str(cur["summary"])
                meta_by_uid_summary[(uid_str, sum_str)] = cur
                if ("", sum_str) not in meta_by_uid_summary:
                    meta_by_uid_summary[("", sum_str)] = cur
                cur = None
                depth = 0
        elif cur is not None and depth == 1 and ":" in line:
            k, v = line.split(":", 1)
            k_clean = k.upper().split(";")[0]
            if k_clean == "UID":
                cur["uid"] = v.strip()
            elif k_clean == "SUMMARY":
                cur["summary"] = v.replace("\\,", ",").replace("\\;", ";").strip()
            elif k_clean == "LOCATION":
                cur["location"] = v.replace("\\,", ",").replace("\\;", ";").strip()
            elif k_clean == "ATTENDEE":
                att = _parse_attendee_line(line)
                attendees = cur["attendees"]
                assert isinstance(attendees, list)
                attendees.append(att)
    return meta_by_uid_summary


def parse_ics_with_location_and_attendees(
    ics_text: str,
    window_start: datetime,
    window_end: datetime,
    target_tz: zoneinfo.ZoneInfo,
    cal_name: str = "",
) -> List[ScheduleEvent]:
    """Parse iCal feed into ScheduleEvents preserving LOCATION and repeated ATTENDEEs."""
    raw_events = parse_ical_vevents(ics_text, cal_name=cal_name)
    occs = extract_occurrences_in_window(
        raw_events, window_start, window_end, target_tz=target_tz
    )
    meta_map = _collect_ics_metadata(ics_text)

    # Map summary -> list of metadata dicts for lookup
    by_summary: Dict[str, Dict[str, object]] = {}
    for (_, s_key), meta in meta_map.items():
        if s_key and s_key not in by_summary:
            by_summary[s_key] = meta

    results: List[ScheduleEvent] = []
    for occ in occs:
        summary = occ["summary"]
        meta = by_summary.get(summary, {})
        location = str(meta.get("location") or "")
        attendees = list(meta.get("attendees") or [])  # type: ignore[arg-type]
        is_all_day = bool(occ.get("is_all_day"))
        results.append(
            ScheduleEvent(
                summary=summary,
                raw_line=summary,
                start=occ["start"],
                end=occ["end"],
                time_kind="all_day" if is_all_day else "range",
                source=cal_name or "ical",
                location=location,
                attendees=attendees,
                description=str(occ.get("description") or ""),
            )
        )
    return results


def _event_matches_cutoff(ev: ScheduleEvent, cutoff_time: time) -> bool:
    if ev.time_kind == "all_day":
        return False
    ref_end = ev.end or ev.start
    ref_start = ev.start or ev.end
    if ref_start is None:
        return False
    if ref_start.time() >= cutoff_time:
        return True
    if ref_end is not None and ref_end.time() > cutoff_time:
        return True
    return False


def _events_match(a: ScheduleEvent, b: ScheduleEvent) -> bool:
    if a.start and b.start and abs((a.start - b.start).total_seconds()) > 300:
        return False
    na = normalize_checklist_text(a.summary).lower()
    nb = normalize_checklist_text(b.summary).lower()
    return bool(na and nb and (na == nb or na in nb or nb in na))


def merge_sprint_and_calendar_events(
    sprint_events: List[ScheduleEvent],
    calendar_events: List[ScheduleEvent],
    cutoff_time: time = time(14, 0),
) -> List[ScheduleEvent]:
    """Filter to >= cutoff_time and merge sprint OP items with calendar metadata."""
    merged: List[ScheduleEvent] = [
        ev for ev in sprint_events if _event_matches_cutoff(ev, cutoff_time)
    ]
    for cal_ev in calendar_events:
        if not _event_matches_cutoff(cal_ev, cutoff_time):
            continue
        matched = next((sp for sp in merged if _events_match(sp, cal_ev)), None)
        if matched is not None:
            if not matched.location and cal_ev.location:
                matched.location = cal_ev.location
            if not matched.attendees and cal_ev.attendees:
                matched.attendees = list(cal_ev.attendees)
            if not matched.description and cal_ev.description:
                matched.description = cal_ev.description
        else:
            merged.append(cal_ev)

    merged.sort(key=lambda e: (e.sort_dt or datetime.max, e.summary))
    return merged
