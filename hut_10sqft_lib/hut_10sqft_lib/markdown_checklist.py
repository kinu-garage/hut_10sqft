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

"""Utilities for parsing and updating structured Markdown checklist documents.

Primary intended use case:
    Automating recurring planning documents (e.g., weekly or sprint tracking GitHub
    issue bodies) that combine:
      1. Milestone / focused task checklists referencing GitHub issues
         (carried over across periods or synced with GitHub Projects).
      2. Notable multi-day events / spans for the period.
      3. Daily schedules grouped under ``- M/D <Day>`` date bullets with nested
         ``- [ ]`` / ``- [x]`` checklist items (e.g., populated from iCalendar feeds
         via ``calendar_util`` while preserving manual edits and completed items).

Example target Markdown format (anonymized)::

    ## Key milestone/focused areas
    - [ ] #2495 2026 Annual project planning
      Additional indented notes for this item
    - [x] org-name/repo-name#1479 Account configuration

    ## Notable period
    - 11/16 Mon – 11/17 Tue Fall Camp

    ## Daily
    - 11/16 Mon
       - [x] 9a-10a Sprint planning
       - [ ] 545p-615p Wiley swimming
    - 11/17 Tue
    - 11/21 Sat
       - [ ] 7a-8a @40z: Portland half
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


def extract_section_bounds(
    lines: List[str], section_header_regex: str
) -> Tuple[Optional[int], Optional[int]]:
    """Return (start_line_idx, end_line_idx) of a markdown section matching header regex.

    The section bounds extend until the next markdown header (H1-H6) or HTML comment.
    """
    sec_idx = None
    for idx, line in enumerate(lines):
        if re.match(r"^\s*#{1,6}\s+", line) and re.search(
            section_header_regex, line, re.IGNORECASE
        ):
            sec_idx = idx
            break
    if sec_idx is None:
        return None, None

    end_idx = len(lines)
    for idx in range(sec_idx + 1, len(lines)):
        if re.match(r"^\s*#{1,6}\s+\S", lines[idx]) or re.match(r"^\s*<!--", lines[idx]):
            end_idx = idx
            break
    return sec_idx, end_idx


def extract_checklist_items(
    body: str, section_header_regex: str, unchecked_only: bool = False
) -> List[str]:
    """Extract `- [ ]` or `- [x]` items from the specified section."""
    if not body:
        return []
    lines = body.splitlines()
    sec_idx, end_idx = extract_section_bounds(lines, section_header_regex)
    if sec_idx is None:
        return []

    pattern = (
        r"^\s*[-*+]\s+\[\s\]\s+\S+"
        if unchecked_only
        else r"^\s*[-*+]\s+\[[ xX]\]\s+\S+"
    )
    items = []
    for line in lines[sec_idx + 1 : end_idx]:
        if re.match(pattern, line):
            items.append(line.rstrip())
    return items


def filter_missing_items(
    target_body: str,
    candidate_lines: List[str],
    section_header_regex: Optional[str] = None,
) -> List[str]:
    """Filter candidate lines that are not already present in the target body/section."""
    if not candidate_lines:
        return []
    lines = (target_body or "").splitlines()
    if section_header_regex:
        sec_idx, end_idx = extract_section_bounds(lines, section_header_regex)
        if sec_idx is not None:
            existing_lines = {
                line.strip() for line in lines[sec_idx + 1 : end_idx] if line.strip()
            }
        else:
            existing_lines = {line.strip() for line in lines if line.strip()}
    else:
        existing_lines = {line.strip() for line in lines if line.strip()}

    missing = []
    seen = set()
    for line in candidate_lines:
        norm = line.strip()
        if norm and norm not in existing_lines and norm not in seen:
            missing.append(line)
            seen.add(norm)
    return missing


def update_section_body(
    original_body: str,
    new_bullet_lines: List[str],
    section_header_regex: str,
    default_header: Optional[str] = None,
) -> str:
    """Insert or append bullet lines under the specified section header.

    Cleans empty placeholder bullets (`- [ ] `), preserves multi-line continuations
    under existing bullets, and prepends a new section using `default_header` if no
    matching header exists in `original_body`.

    Args:
        original_body: Existing markdown document text. Example:

            ## Key milestone/focused areas
            - [ ] #101 Existing task
              Indented details for #101
            - [ ] 

            ## Daily
            - 11/16 Mon
        new_bullet_lines: List of markdown bullet lines to append into the section. Example:

            ["- [ ] #102 Newly added task"]
        section_header_regex: Regex pattern matching the target markdown header.
        default_header: Header line (e.g. `## Key milestone/focused areas`) to create
            if no section matching `section_header_regex` is found.

    Returns:
        Updated markdown document string. Example:

            ## Key milestone/focused areas
            - [ ] #101 Existing task
              Indented details for #101
            - [ ] #102 Newly added task

            ## Daily
            - 11/16 Mon
    """
    if not new_bullet_lines:
        return original_body or ""
    if not original_body or not original_body.strip():
        header = default_header or "## Items"
        return f"{header}\n\n" + "\n".join(new_bullet_lines) + "\n"

    lines = original_body.splitlines()
    sec_idx, end_idx = extract_section_bounds(lines, section_header_regex)

    if sec_idx is not None:
        # Clean empty placeholder bullet '- [ ] '
        cleaned_section = []
        for line in lines[sec_idx + 1 : end_idx]:
            if re.match(r"^\s*[-*+]\s+\[\s\]\s*$", line):
                continue
            cleaned_section.append(line)
        lines = lines[: sec_idx + 1] + cleaned_section + lines[end_idx:]
        sec_idx, end_idx = extract_section_bounds(lines, section_header_regex)

        last_bullet_idx = None
        for idx in range(sec_idx + 1, end_idx):
            if re.match(r"^\s*[-*+]\s+", lines[idx]):
                last_bullet_idx = idx

        if last_bullet_idx is not None:
            bullet_match = re.match(r"^(\s*)[-*+]\s+", lines[last_bullet_idx])
            bullet_indent = len(bullet_match.group(1)) if bullet_match else 0
            insert_at = last_bullet_idx + 1
            while insert_at < end_idx:
                curr_line = lines[insert_at]
                if re.match(r"^\s*[-*+]\s+", curr_line):
                    break
                if re.match(r"^\s*#{1,6}\s+", curr_line):
                    break
                fence_match = re.match(r"^(\s*)(`{3,}|~{3,})", curr_line)
                if fence_match:
                    fence_indent = len(fence_match.group(1))
                    if fence_indent > bullet_indent:
                        # Contained code fence within list item: skip past closing fence
                        fence_char = fence_match.group(2)[0]
                        fence_len = len(fence_match.group(2))
                        close_regex = rf"^\s*{fence_char}{{{fence_len},}}\s*$"
                        scan_idx = insert_at + 1
                        while scan_idx < end_idx:
                            if re.match(close_regex, lines[scan_idx]):
                                insert_at = scan_idx + 1
                                break
                            scan_idx += 1
                        else:
                            insert_at = scan_idx
                        continue
                    else:
                        # External code fence: stop before opening fence
                        break
                if not curr_line.strip():
                    next_idx = insert_at + 1
                    while next_idx < end_idx and not lines[next_idx].strip():
                        next_idx += 1
                    if next_idx < end_idx:
                        next_line = lines[next_idx]
                        if (
                            next_line.startswith(" ") or next_line.startswith("\t")
                        ) and not re.match(r"^\s*[-*+]\s+", next_line):
                            insert_at = next_idx
                            continue
                    break
                insert_at += 1
        else:
            insert_at = sec_idx + 1
        updated_lines = lines[:insert_at] + list(new_bullet_lines) + lines[insert_at:]
        res = "\n".join(updated_lines)
        if original_body.endswith("\n") and not res.endswith("\n"):
            res += "\n"
        return res

    header = default_header or "## Items"
    return (
        f"{header}\n\n"
        + "\n".join(new_bullet_lines)
        + "\n\n"
        + original_body.lstrip("\r\n")
    )


def normalize_checklist_text(
    line: str, managed_tag: Optional[str] = None
) -> str:
    """Normalize a markdown bullet/checklist line while ignoring user edits.

    Strips bullet/checkbox prefixes, ``managed_tag``, HTML strikethrough
    (``<s>``, ``<del>``), markdown strikethrough (``~~...~~``), markdown links
    (keeping link label), bold/underscore markers, and ``:00``/``00`` minutes
    in 12h time slugs (e.g. ``600p`` -> ``6p``).
    """
    text = line.strip()
    if managed_tag:
        text = text.replace(managed_tag, "").strip()
    text = re.sub(r"^\s*[-*+]\s+(?:\[[ xX]\]\s+)?", "", text)
    text = re.sub(r"</?(?:s|del)\b[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"~~(.*?)~~", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(\*\*|__)(.*?)\1", r"\2", text)
    text = re.sub(r"\b(1[0-2]|[1-9]):?00([ap])\b", r"\1\2", text, flags=re.IGNORECASE)
    return " ".join(text.split())


def _tag_line(line: str, managed_tag: Optional[str]) -> str:
    """Append ``managed_tag`` to ``line`` if provided and not already present."""
    if not managed_tag or managed_tag in line:
        return line
    return f"{line} {managed_tag}"


def _parse_daily_blocks(
    daily_lines: List[str],
) -> List[Tuple[str, str, List[str]]]:
    """Group rendered daily lines into [(date_key, header_line, item_lines), ...].

    Uses regex to detect top-level date bullet headers.
    Non-matching non-empty lines following a date header are collected as its ``item_lines``.
    Args:
        daily_lines (List[str]): The list of markdown lines representing the daily schedule.
           Example input ``daily_lines``::
               [
                   "- 11/16 Mon",
                   "   - [ ] 545p-615p Wiley swimming",
                   "- 11/17 Tue",
                   "- 11/21 Sat",
                   "   - [ ] 7a-8a @40z: Portland half",
                   "   - [ ] 9a-1230p: 2ndary school",
               ]

    Returns:
        List[Tuple[str, str, List[str]]]: A list of tuples containing the date key, header line, and item lines for each date.
            Example:

                Returns::
                    [
                        ("11/16", "- 11/16 Mon", ["   - [ ] 545p-615p Wiley swimming"]),
                        ("11/17", "- 11/17 Tue", []),
                        ("11/21", "- 11/21 Sat", ["   - [ ] 7a-8a @40z: Portland half", "   - [ ] 9a-1230p: 2ndary school"]),
                    ]    
    """
    blocks: List[Tuple[str, str, List[str]]] = []
    date_re = re.compile(r"^\s*[-*+]\s+(\d{1,2}/\d{1,2})\b")
    for line in daily_lines:
        m = date_re.match(line)
        if m:
            blocks.append((m.group(1), line, []))
        elif blocks and line.strip():
            blocks[-1][2].append(line)
    return blocks


def _canonical_date_key(date_str: str) -> str:
    """Normalize ``M/D`` date key (e.g. ``12/05`` -> ``12/5``)."""
    month_num, day_num = _parse_date_key(date_str)
    return f"{month_num}/{day_num}"


def _parse_date_key(date_str: str) -> Tuple[int, int]:
    """Parse an ``M/D`` string into an integer ``(month, day)`` tuple."""
    month_str, day_str = date_str.split("/", 1)
    return int(month_str), int(day_str)


def _sort_daily_blocks(
    blocks: List[Tuple[Tuple[int, int], str, List[str]]],
) -> List[Tuple[Tuple[int, int], str, List[str]]]:
    """Sort daily blocks in ascending chronological order, handling Dec->Jan wrap."""
    if not blocks:
        return blocks
    months = {dk[0] for dk, _, _ in blocks}
    wraps_year = (
        any(m >= 11 for m in months)
        and any(m <= 2 for m in months)
        and all(m >= 11 or m <= 2 for m in months)
    )
    return sorted(
        blocks,
        key=lambda b: (1 if wraps_year and b[0][0] <= 2 else 0, b[0][0], b[0][1]),
    )


def _has_indented_continuation(
    section_lines: List[str],
    blank_idx: int,
    bullet_re: re.Pattern,
    min_indent: int,
) -> bool:
    """Return True if a blank line bridges a parent bullet to an indented continuation."""
    for scan_idx in range(blank_idx + 1, len(section_lines)):
        next_line = section_lines[scan_idx]
        if not next_line.strip():
            continue
        m_next = bullet_re.match(next_line)
        if m_next and len(m_next.group(1)) <= min_indent:
            return False
        next_indent = len(next_line) - len(next_line.lstrip(" \t"))
        return next_indent > min_indent
    return False


def _group_section_items(section_lines: List[str]) -> List[Tuple[str, List[str]]]:
    """Group top-level bullets with their nested sub-bullets or continuation lines."""
    bullet_re = re.compile(r"^(\s*)[-*+]\s+")
    indents = [
        len(m.group(1))
        for line in section_lines
        for m in [bullet_re.match(line)]
        if m is not None
    ]
    min_indent = min(indents) if indents else 0

    groups: List[Tuple[str, List[str]]] = []
    in_item = False
    for idx, line in enumerate(section_lines):
        m = bullet_re.match(line)
        if m and len(m.group(1)) <= min_indent:
            groups.append((line, []))
            in_item = True
        elif not line.strip():
            if in_item and _has_indented_continuation(
                section_lines, idx, bullet_re, min_indent
            ):
                groups[-1][1].append(line)
            else:
                groups.append((line, []))
                in_item = False
        elif in_item:
            groups[-1][1].append(line)
        else:
            groups.append((line, []))
    return groups


def _should_keep_managed_group(
    item_line: str,
    child_lines: List[str],
    active_norms: Set[str],
    managed_tag: Optional[str],
    prev_synced_norms: Optional[Set[str]] = None,
) -> bool:
    """Return True if a grouped item should stay in the markdown section."""
    if not managed_tag or managed_tag not in item_line:
        return True
    norm = normalize_checklist_text(item_line, managed_tag=managed_tag)
    if norm in active_norms:
        return True
    if re.match(r"^\s*[-*+]\s+\[[xX]\]\s+", item_line):
        return True
    if any(c.strip() for c in child_lines):
        return True
    if prev_synced_norms is not None and norm not in prev_synced_norms:
        return True
    return False


def _prune_managed_section_lines(
    section_lines: List[str],
    active_norms: Set[str],
    managed_tag: Optional[str],
    prev_synced_norms: Optional[Set[str]] = None,
) -> List[str]:
    """Prune stale unchecked unedited managed lines without nested notes."""
    if not managed_tag:
        return list(section_lines)
    kept: List[str] = []
    for item_line, child_lines in _group_section_items(section_lines):
        if _should_keep_managed_group(
            item_line, child_lines, active_norms, managed_tag, prev_synced_norms
        ):
            kept.append(item_line)
            kept.extend(child_lines)
    return kept


def _filter_new_items(
    candidate_lines: List[str],
    existing_norms: Set[str],
    prev_synced_norms: Set[str],
    managed_tag: Optional[str],
) -> List[str]:
    """Select candidate lines not already present and not previously synced & deleted."""
    to_add: List[str] = []
    seen = set(existing_norms)
    for item in candidate_lines:
        norm = normalize_checklist_text(item, managed_tag=managed_tag)
        if norm and norm not in seen and norm not in prev_synced_norms:
            to_add.append(_tag_line(item, managed_tag))
            seen.add(norm)
    return to_add


def _extract_existing_daily_blocks(
    section_lines: List[str],
) -> Tuple[List[str], List[Tuple[Tuple[int, int], str, List[str]]], Dict[Tuple[int, int], int]]:
    """Split a Daily section into preamble lines and deduplicated date blocks."""
    date_re = re.compile(r"^\s*[-*+]\s+(\d{1,2}/\d{1,2})\b")
    date_starts: List[Tuple[Tuple[int, int], int]] = []
    for idx, line in enumerate(section_lines):
        m = date_re.match(line)
        if m:
            date_starts.append((_parse_date_key(m.group(1)), idx))

    preamble = section_lines[: date_starts[0][1]] if date_starts else list(section_lines)
    preamble = [l for l in preamble if not re.match(r"^\s*[-*+]\s+\[\s\]\s*$", l)]

    blocks: List[Tuple[Tuple[int, int], str, List[str]]] = []
    block_idx_by_key: Dict[Tuple[int, int], int] = {}
    for i, (dk, start_i) in enumerate(date_starts):
        end_i = date_starts[i + 1][1] if i + 1 < len(date_starts) else len(section_lines)
        header_line = section_lines[start_i]
        block_body = section_lines[start_i + 1 : end_i]
        if dk not in block_idx_by_key:
            block_idx_by_key[dk] = len(blocks)
            blocks.append((dk, header_line, block_body))
        else:
            existing_dk, existing_header, existing_body = blocks[block_idx_by_key[dk]]
            blocks[block_idx_by_key[dk]] = (
                existing_dk,
                existing_header,
                existing_body + block_body,
            )
    return preamble, blocks, block_idx_by_key


def _merge_single_daily_block(
    block_body: List[str],
    cal_items: List[str],
    prev_for_date: Optional[Set[str]],
    managed_tag: Optional[str],
) -> List[str]:
    """Prune stale managed items and append new items to a single date block."""
    cal_norms = {
        normalize_checklist_text(item, managed_tag=managed_tag)
        for item in cal_items
    } - {""}
    kept_body = _prune_managed_section_lines(
        block_body, cal_norms, managed_tag, prev_synced_norms=prev_for_date
    )
    existing_norms = {
        normalize_checklist_text(l, managed_tag=managed_tag)
        for l in kept_body
        if l.strip()
    } - {""}
    to_add = _filter_new_items(
        cal_items, existing_norms, prev_for_date or set(), managed_tag
    )
    if to_add:
        ins_i = len(kept_body)
        while ins_i > 0 and not kept_body[ins_i - 1].strip():
            ins_i -= 1
        kept_body = kept_body[:ins_i] + to_add + kept_body[ins_i:]
    return kept_body


def _group_incoming_daily_blocks(
    daily_lines: List[str],
) -> List[Tuple[Tuple[int, int], str, List[str]]]:
    """Group incoming daily lines by canonical ``(month, day)`` key preserving order."""
    grouped: List[Tuple[Tuple[int, int], str, List[str]]] = []
    idx_by_key: Dict[Tuple[int, int], int] = {}
    for dk_str, header_line, cal_items in _parse_daily_blocks(daily_lines):
        dk = _parse_date_key(dk_str)
        if dk not in idx_by_key:
            idx_by_key[dk] = len(grouped)
            grouped.append((dk, header_line, list(cal_items)))
        else:
            existing_dk, existing_header, existing_items = grouped[idx_by_key[dk]]
            grouped[idx_by_key[dk]] = (
                existing_dk,
                existing_header,
                existing_items + list(cal_items),
            )
    return grouped


def merge_daily_section(
    original_body: str,
    daily_lines: List[str],
    section_header_regex: str = r"Daily",
    default_header: str = "## Daily",
    managed_tag: Optional[str] = None,
    previously_synced: Optional[Dict[str, Set[str]]] = None,
) -> str:
    """Merge date-grouped daily schedule lines into a markdown section without duplicates.

    Preserves existing checked (`- [x]`) items, formatted/edited items, child
    notes, and manual entries under each date, inserts only missing items under
    matching `- M/D` headers (matching both zero-padded and unpadded dates such
    as `12/05` and `12/5`), and keeps all date blocks ordered in ascending
    chronological order (including year-boundary wrap-around such as Dec -> Jan).

    When `managed_tag` (e.g. `<!-- gcal -->`) is provided:
    - Newly added items are suffixed with `managed_tag`.
    - Existing unchecked lines containing `managed_tag` without child notes
      that are no longer present in `daily_lines` for that date are pruned,
      while untagged (manual), checked, and note-bearing lines are preserved.

    When `previously_synced` (mapping canonical ``M/D`` keys to sets of
    normalized item texts) is provided, items in `previously_synced` that are
    missing from the current section (i.e. manually deleted by the user) are
    not re-added.
    """
    if not daily_lines:
        return original_body or ""

    grouped_incoming = _group_incoming_daily_blocks(daily_lines)
    prev_map = {
        _canonical_date_key(k): set(v)
        for k, v in (previously_synced or {}).items()
    }

    lines = (original_body or "").splitlines()
    sec_idx, end_idx = (
        extract_section_bounds(lines, section_header_regex)
        if original_body and original_body.strip()
        else (None, None)
    )

    if sec_idx is None:
        incoming_blocks: List[Tuple[Tuple[int, int], str, List[str]]] = []
        for dk, header_line, cal_items in grouped_incoming:
            dk_key = f"{dk[0]}/{dk[1]}"
            prev_for_date = prev_map.get(dk_key, set())
            to_add = _filter_new_items(cal_items, set(), prev_for_date, managed_tag)
            if to_add or dk_key not in prev_map:
                incoming_blocks.append((dk, header_line, to_add))
        if not incoming_blocks:
            return original_body or ""
        tagged_all: List[str] = []
        for _, header_line, tagged_items in _sort_daily_blocks(incoming_blocks):
            tagged_all.append(header_line)
            tagged_all.extend(tagged_items)
        return update_section_body(
            original_body,
            tagged_all,
            section_header_regex,
            default_header=default_header,
        )

    section_lines = lines[sec_idx + 1 : end_idx]
    trailing_blanks: List[str] = []
    while section_lines and not section_lines[-1].strip():
        trailing_blanks.append(section_lines.pop())
    trailing_blanks.reverse()

    preamble, blocks, block_idx_by_key = _extract_existing_daily_blocks(section_lines)

    for dk, header_line, cal_items in grouped_incoming:
        dk_key = f"{dk[0]}/{dk[1]}"
        prev_for_date: Optional[Set[str]] = (
            prev_map.get(dk_key, set()) if previously_synced is not None else None
        )
        if dk not in block_idx_by_key:
            to_add = _filter_new_items(
                cal_items, set(), prev_for_date or set(), managed_tag
            )
            if to_add or dk_key not in prev_map:
                block_idx_by_key[dk] = len(blocks)
                blocks.append((dk, header_line, to_add))
        else:
            b_idx = block_idx_by_key[dk]
            _, existing_header, block_body = blocks[b_idx]
            merged_block = _merge_single_daily_block(
                block_body, cal_items, prev_for_date, managed_tag
            )
            blocks[b_idx] = (dk, existing_header, merged_block)

    new_section_lines: List[str] = list(preamble)
    for _, header_line, block_body in _sort_daily_blocks(blocks):
        new_section_lines.append(header_line)
        new_section_lines.extend(block_body)
    new_section_lines.extend(trailing_blanks)

    merged_body = "\n".join(lines[: sec_idx + 1] + new_section_lines + lines[end_idx:])
    if original_body.endswith("\n") and not merged_body.endswith("\n"):
        merged_body += "\n"
    return merged_body


def merge_section_unique_lines(
    original_body: str,
    candidate_lines: List[str],
    section_header_regex: str,
    default_header: Optional[str] = None,
    managed_tag: Optional[str] = None,
    previously_synced: Optional[Set[str]] = None,
) -> str:
    """Append candidate bullet lines to a section, skipping lines already present.

    When ``managed_tag`` is provided, newly appended lines are suffixed with
    ``managed_tag`` and existing unchecked ``managed_tag`` lines without nested
    notes that are no longer in ``candidate_lines`` are pruned. Items present
    in ``previously_synced`` are not re-added after manual deletion.
    """
    if not candidate_lines and not managed_tag:
        return original_body or ""
    prev_opt: Optional[Set[str]] = (
        set(previously_synced) if previously_synced is not None else None
    )
    prev_set = prev_opt or set()
    lines = (original_body or "").splitlines()
    sec_idx, end_idx = extract_section_bounds(lines, section_header_regex)
    if sec_idx is None:
        missing = _filter_new_items(candidate_lines, set(), prev_set, managed_tag)
        if not missing:
            return original_body or ""
        return update_section_body(
            original_body,
            missing,
            section_header_regex,
            default_header=default_header,
        )

    section_lines = lines[sec_idx + 1 : end_idx]
    cand_norms = {
        normalize_checklist_text(l, managed_tag=managed_tag)
        for l in candidate_lines
    } - {""}
    pruned_section = _prune_managed_section_lines(
        section_lines, cand_norms, managed_tag, prev_synced_norms=prev_opt
    )

    working_body = original_body
    if pruned_section != section_lines:
        working_body = "\n".join(
            lines[: sec_idx + 1] + pruned_section + lines[end_idx:]
        )
        if original_body.endswith("\n") and not working_body.endswith("\n"):
            working_body += "\n"

    existing_norms = {
        normalize_checklist_text(l, managed_tag=managed_tag)
        for l in pruned_section
        if l.strip()
    } - {""}
    missing = _filter_new_items(candidate_lines, existing_norms, prev_set, managed_tag)
    if not missing:
        return working_body
    return update_section_body(
        working_body,
        missing,
        section_header_regex,
        default_header=default_header,
    )


def _snapshot_regex(snapshot_tag: str) -> re.Pattern:
    """Compile regex matching ``<!-- <snapshot_tag>: ... -->`` comments."""
    return re.compile(
        rf"<!--\s*{re.escape(snapshot_tag)}:\s*(.*?)\s*-->",
        re.DOTALL,
    )


def _parse_synced_snapshot(
    body: str, snapshot_tag: str = "gcal-synced"
) -> Tuple[Dict[str, Any], bool]:
    """Parse ``<!-- <snapshot_tag>: ... -->`` and report whether a valid snapshot was found."""
    empty: Dict[str, Any] = {"daily": {}, "notable": []}
    if not body:
        return empty, False
    m = _snapshot_regex(snapshot_tag).search(body)
    if not m:
        return empty, False
    try:
        raw = json.loads(m.group(1))
    except (ValueError, TypeError) as exc:
        logger.warning(
            "Ignoring malformed '%s' snapshot comment: %s", snapshot_tag, exc
        )
        return empty, False
    if not isinstance(raw, dict):
        logger.warning(
            "Ignoring non-object '%s' snapshot comment (got %s)",
            snapshot_tag,
            type(raw).__name__,
        )
        return empty, False

    daily: Dict[str, List[str]] = {}
    raw_daily = raw.get("daily")
    if isinstance(raw_daily, dict):
        for k, vals in raw_daily.items():
            if not isinstance(k, str) or not isinstance(vals, list):
                continue
            try:
                ck = _canonical_date_key(k)
            except ValueError:
                continue
            cleaned = [v for v in vals if isinstance(v, str) and v]
            if cleaned:
                daily[ck] = sorted(set(daily.get(ck, []) + cleaned))

    raw_notable = raw.get("notable")
    notable = (
        sorted({v for v in raw_notable if isinstance(v, str) and v})
        if isinstance(raw_notable, list)
        else []
    )
    return {"daily": daily, "notable": notable}, True


def extract_synced_snapshot(
    body: str, snapshot_tag: str = "gcal-synced"
) -> Dict[str, Any]:
    """Extract previously synced schedule snapshot from a hidden HTML comment."""
    snapshot, _ = _parse_synced_snapshot(body, snapshot_tag=snapshot_tag)
    return snapshot


def update_synced_snapshot(
    body: str,
    snapshot: Dict[str, Any],
    snapshot_tag: str = "gcal-synced",
) -> str:
    """Persist hidden ``<!-- <snapshot_tag>: ... -->`` JSON snapshot in ``body``."""
    payload = {
        "daily": {
            _canonical_date_key(k): sorted(set(v))
            for k, v in sorted((snapshot.get("daily") or {}).items())
            if v
        },
        "notable": sorted(set(snapshot.get("notable") or [])),
    }
    # Escape '--' so HTML comment parsing cannot terminate prematurely
    payload_str = json.dumps(
        payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False
    ).replace("--", r"\u002d\u002d")
    tag = f"<!-- {snapshot_tag}: {payload_str} -->"

    if not body or not body.strip():
        return f"{tag}\n"
    pat = _snapshot_regex(snapshot_tag)
    if pat.search(body):
        updated = pat.sub(lambda _m: tag, body, count=1)
        if body.endswith("\n") and not updated.endswith("\n"):
            updated += "\n"
        return updated
    return body.rstrip() + f"\n\n{tag}\n"


def sync_schedule_sections(
    current_body: str,
    daily_lines: List[str],
    notable_lines: List[str],
    managed_tag: Optional[str] = "<!-- gcal -->",
    snapshot_tag: str = "gcal-synced",
    daily_section_regex: str = r"Daily",
    daily_default_header: str = "## Daily",
    notable_section_regex: str = r"Notable period",
    notable_default_header: str = "## Notable period",
) -> str:
    """Merge Daily and Notable period sections while respecting manual deletions and edits."""
    prev_snapshot, has_valid_snapshot = _parse_synced_snapshot(
        current_body, snapshot_tag=snapshot_tag
    )
    prev_daily = {
        _canonical_date_key(k): set(v)
        for k, v in prev_snapshot["daily"].items()
    }
    prev_notable = set(prev_snapshot["notable"])

    updated_body = merge_daily_section(
        current_body or "",
        daily_lines,
        section_header_regex=daily_section_regex,
        default_header=daily_default_header,
        managed_tag=managed_tag,
        previously_synced=prev_daily if has_valid_snapshot else None,
    )
    updated_body = merge_section_unique_lines(
        updated_body,
        notable_lines,
        notable_section_regex,
        default_header=notable_default_header,
        managed_tag=managed_tag,
        previously_synced=prev_notable if has_valid_snapshot else None,
    )

    next_daily_snapshot = {k: list(v) for k, v in prev_snapshot["daily"].items()}
    for dk, _, cal_items in _group_incoming_daily_blocks(daily_lines):
        dk_key = f"{dk[0]}/{dk[1]}"
        cal_norms = {
            normalize_checklist_text(item, managed_tag=managed_tag)
            for item in cal_items
        } - {""}
        if cal_norms:
            next_daily_snapshot[dk_key] = sorted(cal_norms)
        else:
            next_daily_snapshot.pop(dk_key, None)

    cand_notable_norms = {
        normalize_checklist_text(line, managed_tag=managed_tag)
        for line in notable_lines
    } - {""}
    next_snapshot = {
        "daily": next_daily_snapshot,
        "notable": sorted(cand_notable_norms),
    }
    return update_synced_snapshot(updated_body, next_snapshot, snapshot_tag=snapshot_tag)


def extract_issue_keys_from_bullet(
    line: str, default_repo: Optional[str] = None
) -> List[str]:
    """Extract repository issue references (e.g. repo#123) from a bullet line."""
    if not re.match(r"^\s*[-*+]\s+", line):
        return []
    if re.match(r"^\s*[-*+]\s+\[\s\]\s*$", line):
        return []

    keys = []
    seen = set()
    for repo, num in re.findall(
        r"https?://github\.com/[\w.-]+/([\w.-]+)/issues/(\d+)", line
    ):
        k = f"{repo}#{num}"
        if k not in seen:
            keys.append(k)
            seen.add(k)

    line_no_urls = re.sub(r"https?://\S+", "", line)
    for repo, num in re.findall(
        r"(?<![/\w.-])(?:[\w.-]+/)?([\w.-]+)#(\d+)\b", line_no_urls
    ):
        k = f"{repo}#{num}"
        if k not in seen:
            keys.append(k)
            seen.add(k)
    if default_repo:
        for num in re.findall(r"(?<![/\w.-])#(\d+)\b", line_no_urls):
            k = f"{default_repo}#{num}"
            if k not in seen:
                keys.append(k)
                seen.add(k)
    return keys
