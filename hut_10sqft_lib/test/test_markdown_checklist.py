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

import re
import unittest

from hut_10sqft_lib.markdown_checklist import (
    extract_checklist_items,
    extract_issue_keys_from_bullet,
    extract_section_bounds,
    extract_synced_snapshot,
    filter_missing_items,
    merge_daily_section,
    merge_section_unique_lines,
    normalize_checklist_text,
    sync_schedule_sections,
    update_section_body,
    update_synced_snapshot,
)


class TestMarkdownChecklist(unittest.TestCase):

    def test_extract_section_bounds(self):
        body = (
            "# Title\n\n"
            "## Key milestone/focused areas\n"
            "- [ ] #101 Task A\n"
            "- [x] #102 Task B\n\n"
            "## Daily\n"
            "- 11/16 Mo\n"
        )
        lines = body.splitlines()
        s, e = extract_section_bounds(lines, r"^\s*##\s*Key milestone")
        self.assertEqual(s, 2)
        self.assertEqual(e, 6)

    def test_extract_section_bounds_requires_header(self):
        body = (
            "- [ ] Review Section before header\n\n"
            "## Section\n"
            "- [ ] Real Item\n"
        )
        lines = body.splitlines()
        s, e = extract_section_bounds(lines, r"Section")
        self.assertEqual(s, 2)
        items = extract_checklist_items(body, r"Section")
        self.assertEqual(len(items), 1)
        self.assertIn("Real Item", items[0])

    def test_extract_checklist_items(self):
        body = (
            "## Key milestone/focused areas\n"
            "- [ ] #101 Task A\n"
            "- [x] #102 Task B\n"
            "- normal text\n"
        )
        unchecked = extract_checklist_items(body, r"Key milestone", unchecked_only=True)
        self.assertEqual(unchecked, ["- [ ] #101 Task A"])

        all_items = extract_checklist_items(body, r"Key milestone", unchecked_only=False)
        self.assertEqual(len(all_items), 2)

    def test_filter_missing_items(self):
        target = "## Section\n- [ ] #101 Existing\n"
        candidates = ["- [ ] #101 Existing", "- [ ] #102 New Task"]
        missing = filter_missing_items(target, candidates)
        self.assertEqual(missing, ["- [ ] #102 New Task"])

    def test_update_section_body(self):
        original = "## Section\n- [ ] #101 Existing\n\n## Next\nOther"
        updated = update_section_body(
            original, ["- [ ] #102 Added"], r"Section"
        )
        self.assertIn("- [ ] #101 Existing\n- [ ] #102 Added", updated)
        self.assertIn("## Next\nOther", updated)

    def test_update_section_body_with_multiline_continuation(self):
        body = (
            "## Tasks\n"
            "- [ ] Existing task\n"
            "  Details for existing task\n"
            "  More notes\n"
            "\n"
            "## Other Section\n"
        )
        updated = update_section_body(
            body,
            ["- [ ] New added task"],
            r"Tasks",
        )
        lines = updated.splitlines()
        existing_idx = lines.index("- [ ] Existing task")
        details_idx = lines.index("  Details for existing task")
        notes_idx = lines.index("  More notes")
        new_task_idx = lines.index("- [ ] New added task")

        self.assertLess(existing_idx, details_idx)
        self.assertLess(details_idx, notes_idx)
        self.assertLess(notes_idx, new_task_idx)

    def test_update_section_body_with_blank_separated_indented_continuation(self):
        body = (
            "## Tasks\n"
            "- [ ] Existing\n"
            "\n"
            "  Existing details\n"
        )
        updated = update_section_body(
            body,
            ["- [ ] New"],
            r"Tasks",
        )
        lines = updated.splitlines()
        existing_idx = lines.index("- [ ] Existing")
        details_idx = lines.index("  Existing details")
        new_idx = lines.index("- [ ] New")

        self.assertLess(existing_idx, details_idx)
        self.assertLess(details_idx, new_idx)

    def test_update_section_body_with_unindented_lazy_continuation(self):
        body = (
            "## Tasks\n"
            "- [ ] Existing\n"
            "continued description\n"
        )
        updated = update_section_body(
            body,
            ["- [ ] New"],
            r"Tasks",
        )
        lines = updated.splitlines()
        existing_idx = lines.index("- [ ] Existing")
        desc_idx = lines.index("continued description")
        new_idx = lines.index("- [ ] New")

        self.assertLess(existing_idx, desc_idx)
        self.assertLess(desc_idx, new_idx)

    def test_update_section_body_stops_before_external_fenced_code_block(self):
        body = (
            "## Tasks\n"
            "- [ ] Existing\n"
            "```\n"
            "example\n"
            "\n"
            "more\n"
            "```\n"
        )
        updated = update_section_body(
            body,
            ["- [ ] New"],
            r"Tasks",
        )
        lines = updated.splitlines()
        existing_idx = lines.index("- [ ] Existing")
        new_idx = lines.index("- [ ] New")
        fence_idx = lines.index("```")

        self.assertLess(existing_idx, new_idx)
        self.assertLess(new_idx, fence_idx)

    def test_update_section_body_preserves_contained_fenced_code_block(self):
        body = (
            "## Tasks\n"
            "- [ ] Existing task with code\n"
            "  ```bash\n"
            "  echo 'hello'\n"
            "  ```\n"
        )
        updated = update_section_body(
            body,
            ["- [ ] New"],
            r"Tasks",
        )
        lines = updated.splitlines()
        existing_idx = lines.index("- [ ] Existing task with code")
        code_idx = lines.index("  echo 'hello'")
        closing_fence_idx = lines.index("  ```")
        new_idx = lines.index("- [ ] New")

        self.assertLess(existing_idx, code_idx)
        self.assertLess(code_idx, closing_fence_idx)
        self.assertLess(closing_fence_idx, new_idx)

    def test_extract_issue_keys(self):
        line = "- [ ] #2495 2026 Annual project planning"
        keys = extract_issue_keys_from_bullet(line, default_repo="40z-life")
        self.assertEqual(keys, ["40z-life#2495"])

        line2 = "- [ ] kinu-garage/hut_10sqft#1479 Adding account"
        keys2 = extract_issue_keys_from_bullet(line2, default_repo="40z-life")
        self.assertEqual(keys2, ["hut_10sqft#1479"])

    def test_extract_multiple_issue_keys_from_bullet(self):
        line = "- [ ] repo#1 and repo#2"
        keys = extract_issue_keys_from_bullet(line, default_repo="fallback")
        self.assertEqual(keys, ["repo#1", "repo#2"])

        line2 = "- [ ] #10 and #20"
        keys2 = extract_issue_keys_from_bullet(line2, default_repo="fallback")
        self.assertEqual(keys2, ["fallback#10", "fallback#20"])

    def test_merge_daily_section_idempotent_and_preserves_checked(self):
        original_body = (
            "## Key milestone\n\n"
            "### Daily\n"
            "- 11/23 Mon\n"
            "   - [x] 430p-6p Hs basketball\n"
            "   - [ ] Manual note\n"
        )
        daily_lines = [
            "- 11/23 Mon",
            "   - [ ] 430p-6p Hs basketball",
            "   - [ ] 605p-650p Hs TKD",
            "- 11/24 Tue",
            "   - [ ] 5p-6p As Mathnasium",
        ]

        updated = merge_daily_section(original_body, daily_lines)

        self.assertEqual(updated.count("430p-6p Hs basketball"), 1)
        self.assertIn("   - [x] 430p-6p Hs basketball", updated)
        self.assertIn("   - [ ] Manual note", updated)
        self.assertIn("   - [ ] 605p-650p Hs TKD", updated)
        self.assertEqual(updated.count("- 11/23 Mon"), 1)
        self.assertIn("- 11/24 Tue\n   - [ ] 5p-6p As Mathnasium", updated)

        # Second run is a complete no-op
        self.assertEqual(merge_daily_section(updated, daily_lines), updated)

    def test_merge_section_unique_lines(self):
        original_body = (
            "### Notable period\n"
            "- 11/25 We – 11/27 Fr Thanksgiving week\n"
        )
        candidates = [
            "- 11/25 We – 11/27 Fr Thanksgiving week",
            "- 11/28 Sa – 11/29 Su Weekend trip",
        ]
        updated = merge_section_unique_lines(
            original_body,
            candidates,
            r"Notable period",
            default_header="## Notable period",
        )
        self.assertEqual(updated.count("11/25 We – 11/27 Fr Thanksgiving week"), 1)
        self.assertIn("- 11/28 Sa – 11/29 Su Weekend trip", updated)
        self.assertEqual(
            merge_section_unique_lines(
                updated, candidates, r"Notable period", default_header="## Notable period"
            ),
            updated,
        )

    def test_merge_with_managed_tag_prunes_deleted_and_preserves_manual(self):
        tag = "<!-- gcal -->"
        original_body = (
            "### Notable period\n"
            f"- 11/25 We – 11/27 Fr Old Trip {tag}\n"
            "- Manual milestone\n\n"
            "### Daily\n"
            "- 11/23 Mon\n"
            f"   - [x] 430p-6p Hs basketball {tag}\n"
            f"   - [ ] 5p-6p Cancelled event {tag}\n"
            "   - [ ] Manual task\n"
        )
        daily_lines = [
            "- 11/23 Mon",
            "   - [ ] 430p-6p Hs basketball",
            "   - [ ] 605p-650p Hs TKD",
        ]
        notable_lines = [
            "- 11/28 Sa – 11/29 Su New Trip",
        ]

        updated = merge_daily_section(original_body, daily_lines, managed_tag=tag)
        updated = merge_section_unique_lines(
            updated,
            notable_lines,
            r"Notable period",
            default_header="## Notable period",
            managed_tag=tag,
        )

        # Checked tagged item preserved, deleted tagged item pruned, manual kept
        self.assertIn(f"   - [x] 430p-6p Hs basketball {tag}", updated)
        self.assertNotIn("Cancelled event", updated)
        self.assertIn("   - [ ] Manual task", updated)
        self.assertIn(f"   - [ ] 605p-650p Hs TKD {tag}", updated)

        # Notable period: old tagged pruned, manual kept, new tagged added
        self.assertNotIn("Old Trip", updated)
        self.assertIn("- Manual milestone", updated)
        self.assertIn(f"- 11/28 Sa – 11/29 Su New Trip {tag}", updated)

        # Idempotent on second run
        second = merge_daily_section(updated, daily_lines, managed_tag=tag)
        second = merge_section_unique_lines(
            second,
            notable_lines,
            r"Notable period",
            default_header="## Notable period",
            managed_tag=tag,
        )
        self.assertEqual(second, updated)

    def test_merge_daily_section_orders_dates_ascending_and_normalizes_padding(self):
        tag = "<!-- gcal -->"
        original_body = (
            "### Daily\n"
            "- 12/05 Sa\n"
            "   - [ ] Manual fundraiser\n"
            "- 12/12 Sa\n"
            "   - [ ] JLSP\n"
            "- 12/13 Su\n"
            "   - [ ] Tournament\n\n"
            "### Next Section\n"
            "- Keep me\n"
        )
        daily_lines = [
            "- 11/30 Mon",
            "   - [ ] SSE: No School",
            "- 12/1 Tue",
            "   - [ ] SSE: End of Trimester 1",
            "- 12/5 Sa",
            "   - [ ] Calendar event on 12/5",
        ]

        updated = merge_daily_section(original_body, daily_lines, managed_tag=tag)
        expected = (
            "### Daily\n"
            "- 11/30 Mon\n"
            f"   - [ ] SSE: No School {tag}\n"
            "- 12/1 Tue\n"
            f"   - [ ] SSE: End of Trimester 1 {tag}\n"
            "- 12/05 Sa\n"
            "   - [ ] Manual fundraiser\n"
            f"   - [ ] Calendar event on 12/5 {tag}\n"
            "- 12/12 Sa\n"
            "   - [ ] JLSP\n"
            "- 12/13 Su\n"
            "   - [ ] Tournament\n\n"
            "### Next Section\n"
            "- Keep me\n"
        )
        self.assertEqual(updated, expected)
        self.assertEqual(merge_daily_section(updated, daily_lines, managed_tag=tag), updated)

    def test_merge_daily_section_reorders_existing_out_of_order_and_wraps_year(self):
        tag = "<!-- gcal -->"
        original_body = (
            "### Daily\n"
            "- 1/3 Sat\n"
            "   - [ ] New Year weekend\n"
            "- 12/29 Mon\n"
            f"   - [ ] Year-end errand {tag}\n"
            "- 1/1 Thu\n"
            "   - [ ] New Year's Day\n"
        )
        daily_lines = [
            "- 12/29 Mon",
            "   - [ ] Year-end errand",
            "- 12/31 Wed",
            "   - [ ] NYE",
        ]

        updated = merge_daily_section(original_body, daily_lines, managed_tag=tag)
        expected = (
            "### Daily\n"
            "- 12/29 Mon\n"
            f"   - [ ] Year-end errand {tag}\n"
            "- 12/31 Wed\n"
            f"   - [ ] NYE {tag}\n"
            "- 1/1 Thu\n"
            "   - [ ] New Year's Day\n"
            "- 1/3 Sat\n"
            "   - [ ] New Year weekend\n"
        )
        self.assertEqual(updated, expected)

    def test_merge_daily_section_same_year_span_longer_than_six_months(self):
        tag = "<!-- gcal -->"
        original_body = (
            "### Daily\n"
            "- 10/1 Thu\n"
            "   - [ ] Fall event\n"
            "- 3/1 Sun\n"
            "   - [ ] Spring event\n"
        )
        daily_lines = [
            "- 6/15 Mon",
            "   - [ ] Summer event",
        ]

        updated = merge_daily_section(original_body, daily_lines, managed_tag=tag)
        expected = (
            "### Daily\n"
            "- 3/1 Sun\n"
            "   - [ ] Spring event\n"
            "- 6/15 Mon\n"
            f"   - [ ] Summer event {tag}\n"
            "- 10/1 Thu\n"
            "   - [ ] Fall event\n"
        )
        self.assertEqual(updated, expected)

    def test_normalize_checklist_text_handles_edits_and_time_slugs(self):
        tag = "<!-- gcal -->"
        self.assertEqual(
            normalize_checklist_text(
                f"   - [x] <s>455p-530p Swim practice</s> {tag}", managed_tag=tag
            ),
            "455p-530p Swim practice",
        )
        self.assertEqual(
            normalize_checklist_text(
                f"   - [ ] <del>~~600p-730p **School**: [Movie Night](https://example.com)~~</del> {tag}",
                managed_tag=tag,
            ),
            "6p-730p School: Movie Night",
        )
        self.assertEqual(
            normalize_checklist_text("   - [ ] 6p-730p School: Movie Night"),
            "6p-730p School: Movie Night",
        )
        self.assertEqual(
            normalize_checklist_text("   - [ ] 6:00p-7:30p Dinner"),
            "6p-7:30p Dinner",
        )
        self.assertEqual(
            normalize_checklist_text("   - [ ] 12:00a Midnight"),
            "12a Midnight",
        )
        self.assertNotEqual(
            normalize_checklist_text("   - [ ] 6:30p Dinner"),
            normalize_checklist_text("   - [ ] 6:00p Dinner"),
        )

    def test_sync_schedule_sections_snapshot_prevents_resurrecting_deleted_items(self):
        snap_re = re.compile(r"<!--\s*gcal-synced:.*?-->\n?", re.DOTALL)
        base_body = (
            "## Key milestone/focused areas\n"
            "- [ ] #101 Project\n\n"
            "### Daily\n"
            "- 11/30 Mon\n"
            "   - [ ] 605p-650p Martial Arts <!-- gcal -->\n"
        )
        daily_run1 = [
            "- 11/30 Mon",
            "   - [ ] 345p-430p Dinner prep",
            "   - [ ] 6p-605p Pickup",
            "   - [ ] 605p-650p Martial Arts",
        ]

        after_run1 = sync_schedule_sections(base_body, daily_run1, [])
        self.assertIn("345p-430p Dinner prep <!-- gcal -->", after_run1)
        self.assertIn("6p-605p Pickup <!-- gcal -->", after_run1)
        self.assertIn("<!-- gcal-synced:", after_run1)

        # Second run is an exact no-op
        self.assertEqual(sync_schedule_sections(after_run1, daily_run1, []), after_run1)

        # User manually deletes Dinner prep and Pickup from OP
        after_manual_delete = "\n".join(
            line
            for line in after_run1.splitlines()
            if line.startswith("<!-- gcal-synced:")
            or ("Dinner prep" not in line and "Pickup" not in line)
        ) + "\n"

        # 3rd run adds brand-new event without resurrecting deleted ones
        daily_run3 = daily_run1 + ["   - [ ] 7p-730p New event"]
        after_run3 = sync_schedule_sections(after_manual_delete, daily_run3, [])
        visible_run3 = snap_re.sub("", after_run3)
        self.assertNotIn("Dinner prep", visible_run3)
        self.assertNotIn("Pickup", visible_run3)
        self.assertIn("7p-730p New event <!-- gcal -->", visible_run3)

        # Event removed from calendar (unchecked, no child notes) is pruned
        after_run4 = sync_schedule_sections(after_run3, daily_run1, [])
        visible_run4 = snap_re.sub("", after_run4)
        self.assertNotIn("7p-730p New event", visible_run4)

    def test_sync_schedule_sections_preserves_other_week_snapshot_and_double_dash(self):
        week1_daily = [
            "- 11/30 Mon",
            "   - [ ] 3p-4p Sync -- Planning",
        ]
        body1 = sync_schedule_sections("### Daily\n", week1_daily, [])
        snap_match = re.search(r"<!--\s*gcal-synced:\s*(.*?)\s*-->", body1)
        self.assertIsNotNone(snap_match)
        self.assertNotIn("--", snap_match.group(1))
        snap1 = extract_synced_snapshot(body1)
        self.assertEqual(snap1["daily"]["11/30"], ["3p-4p Sync -- Planning"])

        body1_deleted = body1.replace("   - [ ] 3p-4p Sync -- Planning <!-- gcal -->\n", "")
        week2_daily = [
            "- 12/7 Mon",
            "   - [ ] 3p-4p Week 2 meeting",
        ]
        body2 = sync_schedule_sections(body1_deleted, week2_daily, [])
        snap2 = extract_synced_snapshot(body2)
        self.assertIn("11/30", snap2["daily"])
        self.assertIn("12/7", snap2["daily"])

        body3 = sync_schedule_sections(body2, week1_daily, [])
        visible3 = re.sub(r"<!--\s*gcal-synced:.*?-->", "", body3)
        self.assertNotIn("3p-4p Sync -- Planning", visible3)

    def test_sync_schedule_sections_preserves_edits_child_notes_and_notable(self):
        snap_re = re.compile(r"<!--\s*gcal-synced:.*?-->\n?", re.DOTALL)
        original_op = (
            "### Notable period\n"
            "- 12/4 Fri – 12/6 Sun Family Trip <!-- gcal -->\n\n"
            "### Daily\n"
            "- 12/2 Wed\n"
            "   - [ ] 600p-730p School: Movie Night <!-- gcal -->\n"
            "      - Conflict note under Movie Night.\n"
            "   - [ ] 605p-650p Martial Arts <!-- gcal -->\n"
            "- 12/4 Fri\n"
            "   - [x] <s>455p-530p Swim practice</s> <!-- gcal -->\n"
            "      - Skip if leaving early.\n"
            "- 12/6 Sun\n"
            "   - [ ] 2p-330p [Ballet Show](https://example.com/1182) <!-- gcal -->\n"
        )
        daily_lines = [
            "- 12/2 Wed",
            "   - [ ] 6p-730p School: Movie Night",
            "   - [ ] 605p-650p Martial Arts",
            "- 12/4 Fri",
            "   - [ ] 455p-530p Swim practice",
        ]
        notable_lines = ["- 12/4 Fri – 12/6 Sun Family Trip"]

        updated = sync_schedule_sections(original_op, daily_lines, notable_lines)
        visible = snap_re.sub("", updated)
        self.assertEqual(visible.count("School: Movie Night"), 1)
        self.assertIn(
            "   - [ ] 600p-730p School: Movie Night <!-- gcal -->\n"
            "      - Conflict note under Movie Night.",
            visible,
        )
        self.assertEqual(visible.count("Swim practice"), 1)
        self.assertIn(
            "   - [x] <s>455p-530p Swim practice</s> <!-- gcal -->\n"
            "      - Skip if leaving early.",
            visible,
        )
        self.assertIn(
            "   - [ ] 2p-330p [Ballet Show](https://example.com/1182) <!-- gcal -->",
            visible,
        )

        # Checked or note-bearing gcal items stay even when removed from calendar
        updated_removed = sync_schedule_sections(
            updated, ["- 12/2 Wed", "- 12/4 Fri"], notable_lines
        )
        visible_removed = snap_re.sub("", updated_removed)
        self.assertIn("Conflict note under Movie Night.", visible_removed)
        self.assertIn("<s>455p-530p Swim practice</s>", visible_removed)
        self.assertNotIn("605p-650p Martial Arts", visible_removed)

        # Manually deleting Notable period item keeps it deleted
        after_delete_notable = "\n".join(
            l
            for l in updated.splitlines()
            if l.startswith("<!-- gcal-synced:") or "Family Trip" not in l
        ) + "\n"
        after_notable_resync = sync_schedule_sections(
            after_delete_notable, daily_lines, notable_lines
        )
        self.assertNotIn("Family Trip", snap_re.sub("", after_notable_resync))

    def test_update_synced_snapshot_replaces_existing_and_handles_empty(self):
        empty_res = update_synced_snapshot("", {"daily": {}, "notable": []})
        self.assertIn("<!-- gcal-synced:", empty_res)
        replaced = update_synced_snapshot(
            empty_res,
            {"daily": {"12/01": ["3p Test"]}, "notable": ["Trip"]},
        )
        self.assertEqual(replaced.count("<!-- gcal-synced:"), 1)
        parsed = extract_synced_snapshot(replaced)
        self.assertEqual(parsed, {"daily": {"12/1": ["3p Test"]}, "notable": ["Trip"]})

    def test_adjacent_and_blank_separated_notes_preserve_stale_parent(self):
        tag = "<!-- gcal -->"
        daily_body = (
            "### Daily\n"
            "- 12/2 Wed\n"
            f"   - [ ] 3p-4p Adjacent Note Event {tag}\n"
            "      - Adjacent child note\n"
            f"   - [ ] 5p-6p Blank Separated Event {tag}\n"
            "\n"
            "      Blank-separated indented note\n"
            f"   - [ ] 7p-8p Stale No Note {tag}\n"
            "\n"
            "   - [ ] Manual item\n"
        )
        merged_daily = merge_daily_section(
            daily_body, ["- 12/2 Wed"], managed_tag=tag
        )
        self.assertIn(f"   - [ ] 3p-4p Adjacent Note Event {tag}\n      - Adjacent child note", merged_daily)
        self.assertIn(
            f"   - [ ] 5p-6p Blank Separated Event {tag}\n\n      Blank-separated indented note",
            merged_daily,
        )
        self.assertNotIn("7p-8p Stale No Note", merged_daily)
        self.assertIn("   - [ ] Manual item", merged_daily)

        notable_body = (
            "### Notable period\n"
            f"- 12/4 Fri – 12/6 Sun Trip A {tag}\n"
            "  Adjacent notable note\n"
            f"- 12/8 Tue – 12/9 Wed Trip B {tag}\n"
            "\n"
            "  Blank-separated notable note\n"
            f"- 12/10 Thu – 12/11 Fri Stale Trip {tag}\n"
            "- Manual milestone\n"
        )
        merged_notable = merge_section_unique_lines(
            notable_body, [], r"Notable period", default_header="## Notable period", managed_tag=tag
        )
        self.assertIn(f"- 12/4 Fri – 12/6 Sun Trip A {tag}\n  Adjacent notable note", merged_notable)
        self.assertIn(f"- 12/8 Tue – 12/9 Wed Trip B {tag}\n\n  Blank-separated notable note", merged_notable)
        self.assertNotIn("Stale Trip", merged_notable)
        self.assertIn("- Manual milestone", merged_notable)

    def test_sync_schedule_sections_preserves_wording_edits_and_prunes_unedited_stale(self):
        snap_re = re.compile(r"<!--\s*gcal-synced:.*?-->\n?", re.DOTALL)
        initial_op = "### Notable period\n\n### Daily\n- 11/30 Mon\n"
        daily_run1 = [
            "- 11/30 Mon",
            "   - [ ] 5p-6p Swim",
            "   - [ ] 605p-650p Martial Arts",
        ]
        notable_run1 = ["- 12/4 Fri – 12/6 Sun Family Trip"]

        # 1. Initial sync writes snapshot
        after_run1 = sync_schedule_sections(initial_op, daily_run1, notable_run1)
        self.assertIn("605p-650p Martial Arts <!-- gcal -->", after_run1)
        self.assertIn("5p-6p Swim <!-- gcal -->", after_run1)
        self.assertIn("Family Trip <!-- gcal -->", after_run1)

        # 2. User renames wording locally while retaining <!-- gcal -->
        edited = after_run1.replace(
            "605p-650p Martial Arts <!-- gcal -->",
            "605p-650p Karate <!-- gcal -->",
        ).replace(
            "Family Trip <!-- gcal -->",
            "Weekend in Philly <!-- gcal -->",
        )

        # 3. Re-sync with same calendar preserves edited wording and does not re-add original
        after_run2 = sync_schedule_sections(edited, daily_run1, notable_run1)
        visible_run2 = snap_re.sub("", after_run2)
        self.assertIn("605p-650p Karate <!-- gcal -->", visible_run2)
        self.assertNotIn("605p-650p Martial Arts", visible_run2)
        self.assertIn("5p-6p Swim <!-- gcal -->", visible_run2)
        self.assertIn("Weekend in Philly <!-- gcal -->", visible_run2)
        self.assertNotIn("Family Trip", visible_run2)

        # 4. Unedited Swim is removed from calendar -> Swim is pruned, Karate stays
        daily_run3 = [
            "- 11/30 Mon",
            "   - [ ] 605p-650p Martial Arts",
        ]
        after_run3 = sync_schedule_sections(after_run2, daily_run3, notable_run1)
        visible_run3 = snap_re.sub("", after_run3)
        self.assertNotIn("5p-6p Swim", visible_run3)
        self.assertIn("605p-650p Karate <!-- gcal -->", visible_run3)
        self.assertIn("Weekend in Philly <!-- gcal -->", visible_run3)

        # 5. All events removed from 11/30 and Notable period -> edited wording STILL stays
        after_run4 = sync_schedule_sections(after_run3, ["- 11/30 Mon"], [])
        visible_run4 = snap_re.sub("", after_run4)
        self.assertIn("605p-650p Karate <!-- gcal -->", visible_run4)
        self.assertIn("Weekend in Philly <!-- gcal -->", visible_run4)

        # 6. Subsequent sync continues to preserve edited wording
        after_run5 = sync_schedule_sections(after_run4, ["- 11/30 Mon"], [])
        self.assertEqual(after_run5, after_run4)

    def test_merge_daily_section_and_sync_combines_repeated_month_day_across_years(self):
        tag = "<!-- gcal -->"
        daily_lines = [
            "- 12/5 Fri",
            "   - [ ] 3p-4p Event 2025",
            "- 12/5 Sat",
            "   - [ ] 9a-10a Event 2026",
        ]

        # Creating Daily section from scratch combines both under one 12/5 header
        created = merge_daily_section("", daily_lines, managed_tag=tag)
        self.assertEqual(created.count("- 12/5"), 1)
        self.assertIn(f"   - [ ] 3p-4p Event 2025 {tag}", created)
        self.assertIn(f"   - [ ] 9a-10a Event 2026 {tag}", created)

        # Merging into existing Daily section keeps both and is idempotent
        existing = "### Daily\n- 12/5 Fri\n"
        merged = merge_daily_section(existing, daily_lines, managed_tag=tag)
        self.assertEqual(merged.count("- 12/5"), 1)
        self.assertIn(f"   - [ ] 3p-4p Event 2025 {tag}", merged)
        self.assertIn(f"   - [ ] 9a-10a Event 2026 {tag}", merged)
        self.assertEqual(merge_daily_section(merged, daily_lines, managed_tag=tag), merged)

        # sync_schedule_sections keeps both in OP and in snapshot across repeated syncs
        snap_re = re.compile(r"<!--\s*gcal-synced:.*?-->\n?", re.DOTALL)
        synced1 = sync_schedule_sections(existing, daily_lines, [])
        synced2 = sync_schedule_sections(synced1, daily_lines, [])
        self.assertEqual(synced2, synced1)
        visible = snap_re.sub("", synced2)
        self.assertIn(f"   - [ ] 3p-4p Event 2025 {tag}", visible)
        self.assertIn(f"   - [ ] 9a-10a Event 2026 {tag}", visible)
        snap = extract_synced_snapshot(synced2)
        self.assertEqual(
            snap["daily"]["12/5"],
            ["3p-4p Event 2025", "9a-10a Event 2026"],
        )

    def test_sync_schedule_sections_malformed_snapshot_prunes_stale_and_recovers(self):
        snap_re = re.compile(r"<!--\s*gcal-synced:.*?-->\n?", re.DOTALL)
        tag = "<!-- gcal -->"
        daily_in = [
            "- 11/30 Mon",
            "   - [ ] 605p-650p Active event",
        ]
        notable_in = ["- 12/4 Fri – 12/6 Sun Active trip"]

        # 1. Malformed JSON comment triggers no-snapshot recovery -> stale items pruned
        malformed_body = (
            "### Notable period\n"
            f"- 11/25 Wed – 11/27 Fri Stale trip {tag}\n"
            f"- 12/4 Fri – 12/6 Sun Active trip {tag}\n\n"
            "### Daily\n"
            "- 11/30 Mon\n"
            f"   - [ ] 4p-5p Stale event {tag}\n"
            f"   - [ ] 605p-650p Active event {tag}\n\n"
            "<!-- gcal-synced: {not valid json -->\n"
        )
        with self.assertLogs("hut_10sqft_lib.markdown_checklist", level="WARNING"):
            recovered = sync_schedule_sections(malformed_body, daily_in, notable_in)
        visible = snap_re.sub("", recovered)
        self.assertNotIn("Stale event", visible)
        self.assertNotIn("Stale trip", visible)
        self.assertIn(f"605p-650p Active event {tag}", visible)
        self.assertIn(f"12/4 Fri – 12/6 Sun Active trip {tag}", visible)
        self.assertEqual(
            extract_synced_snapshot(recovered),
            {
                "daily": {"11/30": ["605p-650p Active event"]},
                "notable": ["12/4 Fri – 12/6 Sun Active trip"],
            },
        )

        # 2. Non-dict JSON comment (e.g. []) also falls back to no-snapshot recovery
        nondict_body = malformed_body.replace("{not valid json", "[]")
        with self.assertLogs("hut_10sqft_lib.markdown_checklist", level="WARNING"):
            recovered_nondict = sync_schedule_sections(nondict_body, daily_in, notable_in)
        visible_nondict = snap_re.sub("", recovered_nondict)
        self.assertNotIn("Stale event", visible_nondict)
        self.assertNotIn("Stale trip", visible_nondict)

        # 3. Contrast with valid empty snapshot: edited item not in snapshot stays preserved
        valid_empty_body = (
            "### Notable period\n"
            f"- 12/4 Fri – 12/6 Sun Edited trip {tag}\n\n"
            "### Daily\n"
            "- 11/30 Mon\n"
            f"   - [ ] 605p-650p Edited event {tag}\n\n"
            '<!-- gcal-synced: {"daily":{},"notable":[]} -->\n'
        )
        preserved = sync_schedule_sections(valid_empty_body, daily_in, notable_in)
        visible_preserved = snap_re.sub("", preserved)
        self.assertIn(f"605p-650p Edited event {tag}", visible_preserved)
        self.assertIn(f"12/4 Fri – 12/6 Sun Edited trip {tag}", visible_preserved)


if __name__ == "__main__":
    unittest.main()
