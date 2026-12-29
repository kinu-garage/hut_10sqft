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

from datetime import date, datetime, time
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zoneinfo

from hut_10sqft_lib.transport_logistics import (
    ActivityDwellRule,
    GoogleMapsClient,
    HybridEtaProvider,
    MockEtaProvider,
    PlannerConfig,
    ScheduleEvent,
    StaticEtaProvider,
    StaticEtaRule,
    UnresolvedLocationError,
    VenueRule,
    build_gmaps_directions_url,
    compute_target_eta_minutes,
    format_event_time,
    format_leg_time,
    merge_sprint_and_calendar_events,
    parse_daily_block_for_date,
    parse_ics_with_location_and_attendees,
    plan_daily_logistics,
    render_logistics_markdown,
)


TZ = zoneinfo.ZoneInfo("America/New_York")


def _build_sample_config() -> PlannerConfig:
    return PlannerConfig(
        home_name="Home",
        home_address="100 Oak St, Townsville, ST 10001",
        dest_name="Home",
        dest_address="100 Oak St, Townsville, ST 10001",
        default_dwell_mins=5,
        min_dwell_mins=5,
        post_dropoff_leave_buffer_mins=5,
        min_home_stay_mins=20,
        venues=[
            VenueRule(
                name="North Academy",
                address="200 Pine Ave, Townsville, ST 10002",
                aliases=("North Academy", "NAcad"),
                dropoff_dwell_mins=5,
                pickup_dwell_mins=10,
            ),
            VenueRule(
                name="Community Center",
                address="300 Cedar Rd, Townsville, ST 10003",
                aliases=("Community Center", "Comm Center"),
                dropoff_dwell_mins=5,
                pickup_dwell_mins=5,
            ),
            VenueRule(
                name="Martial Arts Studio",
                address="400 Main St, Townsville, ST 10004",
                aliases=("Martial Arts Studio", "Karate"),
                dropoff_dwell_mins=10,
                pickup_dwell_mins=10,
            ),
        ],
        activity_dwell_rules=[
            ActivityDwellRule(
                pattern=r"\bswim(?:ming)?\b",
                dropoff_dwell_mins=10,
                pickup_dwell_mins=10,
            ),
            ActivityDwellRule(
                pattern=r"\bkarate\b|martial\s+arts",
                dropoff_dwell_mins=10,
                pickup_dwell_mins=10,
            ),
        ],
        person_aliases={
            "al": ("Alex",),
            "alex": ("Alex",),
            "sm": ("Sam",),
            "sam": ("Sam",),
            "jm": ("Jamie",),
            "jamie": ("Jamie",),
        },
        person_default_pickup_venue={
            "sam": "North Academy",
        },
        no_drive_patterns=(
            r"\bdinner\s+making\b",
            r"\bat\s+home\b",
            r"\bschool\s+bus\b",
        ),
        virtual_patterns=(
            r"meet\.google\.com",
            r"zoom\.us",
            r"\bonline\b",
        ),
    )


class TestTransportLogistics(unittest.TestCase):

    def test_eta_policy_rules_and_formatting(self):
        self.assertEqual(compute_target_eta_minutes(12, 20), 15)
        self.assertEqual(compute_target_eta_minutes(16, 20), 18)
        self.assertEqual(compute_target_eta_minutes(10, 15), 12)  # 0.75*15=11.25 -> 12
        self.assertEqual(compute_target_eta_minutes(16, 19), 18)  # (16+19)/2=17.5 -> 18
        with self.assertRaises(ValueError):
            compute_target_eta_minutes(20, 12)
        with self.assertRaises(ValueError):
            compute_target_eta_minutes(-1, 10)

        self.assertEqual(format_leg_time(datetime(2026, 12, 2, 14, 35, tzinfo=TZ)), "0235p")
        self.assertEqual(format_leg_time(datetime(2026, 12, 2, 17, 0, tzinfo=TZ)), "0500p")
        self.assertEqual(format_leg_time(datetime(2026, 12, 2, 12, 5, tzinfo=TZ)), "1205p")
        self.assertEqual(format_event_time(datetime(2026, 12, 2, 15, 0, tzinfo=TZ)), "3p")
        self.assertEqual(format_event_time(datetime(2026, 12, 2, 17, 30, tzinfo=TZ)), "530p")

    def test_build_gmaps_directions_url_matches_time_anchors(self):
        # 2026-12-02 17:00 local -> pseudo-epoch 1796230800
        dt_5p = datetime(2026, 12, 2, 17, 0, tzinfo=TZ)
        url_arrive = build_gmaps_directions_url(
            "100 Oak St, Townsville, ST 10001",
            "300 Cedar Rd, Townsville, ST 10003",
            dt_5p,
            anchor="arrive_by",
        )
        self.assertIn("!6e1!7e2!8j1796230800!3e0", url_arrive)

        # 2026-12-02 17:25 local -> pseudo-epoch 1796232300
        dt_525p = datetime(2026, 12, 2, 17, 25, tzinfo=TZ)
        url_depart = build_gmaps_directions_url(
            "Community Center",
            "Martial Arts Studio",
            dt_525p,
            anchor="depart_at",
        )
        self.assertIn("!6e0!7e2!8j1796232300!3e0", url_depart)

        url_official = build_gmaps_directions_url(
            "Origin A", "Dest B", dt_5p, anchor="arrive_by", official_only=True
        )
        self.assertTrue(url_official.startswith("https://www.google.com/maps/dir/?api=1"))

    @patch("urllib.request.urlopen")
    def test_google_maps_client_arrive_by_solver_and_caching(self, mock_urlopen):
        call_count = 0

        def fake_urlopen(req, timeout=15.0):
            nonlocal call_count
            call_count += 1
            payload = json.loads(req.data.decode("utf-8"))
            model = payload.get("trafficModel")
            dur = "720s" if model == "OPTIMISTIC" else "1200s"  # 12m, 20m -> 15m
            resp = MagicMock()
            resp.read.return_value = json.dumps({"routes": [{"duration": dur}]}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        mock_urlopen.side_effect = fake_urlopen
        client = GoogleMapsClient(api_key="test-key")
        arrive_dt = datetime(2026, 12, 2, 16, 55, tzinfo=TZ)

        res1 = client.get_drive_eta_arrive_by("HomeAddr", "StudioAddr", arrive_dt)
        self.assertEqual(res1.target_mins, 15)
        self.assertEqual(res1.anchor_type, "arrive_by")
        self.assertIn("!6e1!", res1.maps_url)
        first_calls = call_count
        self.assertGreaterEqual(first_calls, 2)

        # Identical query hits cache -> zero extra HTTP calls
        res2 = client.get_drive_eta_arrive_by("HomeAddr", "StudioAddr", arrive_dt)
        self.assertEqual(res2.target_mins, 15)
        self.assertEqual(call_count, first_calls)

    def test_static_eta_provider_json_loading_and_specificity(self):
        payload = {
            "default_range": [12, 20],
            "segments": [
                {
                    "origin": "Home",
                    "destination": "North Academy",
                    "anchor": "arrive_by",
                    "days": "weekday",
                    "time_start": "16:00",
                    "time_end": "17:25",
                    "minutes": 29,
                },
                {
                    "origin": "North Academy",
                    "destination": "Home",
                    "anchor": "depart_at",
                    "days": "weekday",
                    "time": "16:30",
                    "minutes": 36,
                },
                {
                    "origin": "North Academy",
                    "destination": "Home",
                    "anchor": "depart_at",
                    "days": "weekday",
                    "time": "17:30",
                    "minutes": 34,
                },
                {
                    "origin": "Home",
                    "destination": "Community Center",
                    "bidirectional": True,
                    "anchor": "arrive_by",
                    "days": "weekday",
                    "time": "16:30",
                    "minutes": 18,
                },
                {
                    "origin": "Home",
                    "destination": "Community Center",
                    "bidirectional": True,
                    "anchor": "arrive_by",
                    "days": "weekday",
                    "time": "17:30",
                    "minutes": 19,
                },
            ],
        }
        aliases = {
            "Home": ("Home", "100 Oak St, Townsville, ST 10001"),
            "North Academy": ("North Academy", "200 Pine Ave, Townsville, ST 10002"),
            "Community Center": ("Community Center", "300 Cedar Rd, Townsville, ST 10003"),
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(payload, tf)
            json_path = Path(tf.name)

        try:
            provider = StaticEtaProvider.from_json_file(
                json_path, location_aliases=aliases
            )
            home = "100 Oak St, Townsville, ST 10001"
            nacad = "200 Pine Ave, Townsville, ST 10002"
            cc = "300 Cedar Rd, Townsville, ST 10003"

            # Explicit range 16:00-17:25 weekday -> 29m
            self.assertEqual(
                provider.get_drive_eta_arrive_by(
                    home, nacad, datetime(2026, 12, 9, 16, 30, tzinfo=TZ)
                ).target_mins,
                29,
            )
            # Representative time buckets: 16:30 -> 36m, 17:30 -> 34m
            self.assertEqual(
                provider.get_drive_eta_depart_at(
                    nacad, home, datetime(2026, 12, 9, 16, 15, tzinfo=TZ)
                ).target_mins,
                36,
            )
            self.assertEqual(
                provider.get_drive_eta_depart_at(
                    nacad, home, datetime(2026, 12, 9, 17, 15, tzinfo=TZ)
                ).target_mins,
                34,
            )
            # Bidirectional segment works in both directions
            for orig, dest in [(home, cc), (cc, home)]:
                self.assertEqual(
                    provider.get_drive_eta_arrive_by(
                        orig, dest, datetime(2026, 12, 9, 16, 15, tzinfo=TZ)
                    ).target_mins,
                    18,
                )
                self.assertEqual(
                    provider.get_drive_eta_arrive_by(
                        orig, dest, datetime(2026, 12, 9, 17, 0, tzinfo=TZ)
                    ).target_mins,
                    19,
                )
            # Out-of-window time falls back to nearest rule on configured segment
            self.assertEqual(
                provider.get_drive_eta_arrive_by(
                    home, nacad, datetime(2026, 12, 9, 15, 0, tzinfo=TZ)
                ).target_mins,
                29,
            )
            # Unconfigured segment falls back to default_range [12, 20] -> 15m
            self.assertEqual(
                provider.get_drive_eta_arrive_by(
                    cc, "400 Main St", datetime(2026, 12, 9, 17, 20, tzinfo=TZ)
                ).target_mins,
                15,
            )
        finally:
            json_path.unlink(missing_ok=True)

    def test_static_eta_provider_more_detailed_time_overrides_broader_bucket(self):
        rules = [
            StaticEtaRule(
                origin="Home",
                destination="Community Center",
                lower_mins=18.0,
                upper_mins=18.0,
                anchor="arrive_by",
                rep_time_mins=16 * 60 + 30,
                bidirectional=True,
            ),
            StaticEtaRule(
                origin="Home",
                destination="Community Center",
                lower_mins=16.0,
                upper_mins=16.0,
                anchor="arrive_by",
                rep_time_mins=16 * 60 + 15,
                bidirectional=True,
            ),
            StaticEtaRule(
                origin="Home",
                destination="Community Center",
                lower_mins=22.0,
                upper_mins=22.0,
                anchor="arrive_by",
                time_start_mins=16 * 60 + 40,
                time_end_mins=16 * 60 + 50,
                bidirectional=True,
            ),
        ]
        provider = StaticEtaProvider(rules=rules)
        self.assertEqual(
            provider.get_drive_eta_arrive_by(
                "Home", "Community Center", datetime(2026, 12, 9, 16, 15, tzinfo=TZ)
            ).target_mins,
            16,
        )
        self.assertEqual(
            provider.get_drive_eta_arrive_by(
                "Home", "Community Center", datetime(2026, 12, 9, 16, 30, tzinfo=TZ)
            ).target_mins,
            18,
        )
        self.assertEqual(
            provider.get_drive_eta_arrive_by(
                "Home", "Community Center", datetime(2026, 12, 9, 16, 45, tzinfo=TZ)
            ).target_mins,
            22,
        )

    def test_sprint_daily_parser_and_ics_attendees_merge(self):
        md_body = (
            "## Key milestone\n"
            "- [ ] #100 Science fair\n\n"
            "### Daily\n"
            "- 12/2 Wed\n"
            "   - [ ] 3p Pickup Sam\n"
            "   - [x] 3p-4p Already done item\n"
            "   - [ ] 345p-445p Dinner making <!-- gcal -->\n"
            "   - [ ] -440p Picked up Alex at home from school bus\n"
            "   - [ ] -510p Jamie to be picked up at Community Center\n"
            "   - [ ] 530p-615p Al Karate assessment <!-- gcal -->\n"
            "      - Indented note that should be skipped\n"
            "   - [ ] 605p-650p Sm Karate <!-- gcal -->\n"
            "- 12/3 Thu\n"
            "   - [ ] 5p-6p Al Tutoring\n"
        )
        target_d = date(2026, 12, 2)
        sprint_evs = parse_daily_block_for_date(md_body, target_d, TZ)
        self.assertEqual(len(sprint_evs), 6)
        self.assertEqual(sprint_evs[0].time_kind, "point")
        self.assertEqual(sprint_evs[1].time_kind, "range")
        self.assertEqual(sprint_evs[2].time_kind, "deadline")
        self.assertEqual(sprint_evs[3].time_kind, "deadline")

        ics_text = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\n"
            "UID:karate-al-1\n"
            "SUMMARY:Al Karate assessment\n"
            "LOCATION:400 Main St\\, Townsville\\, ST 10004\n"
            "ATTENDEE;CN=Alex;PARTSTAT=ACCEPTED:mailto:alex@example.com\n"
            "ATTENDEE;CN=Parent;PARTSTAT=ACCEPTED:mailto:parent@example.com\n"
            "DTSTART;TZID=America/New_York:20261202T173000\n"
            "DTEND;TZID=America/New_York:20261202T181500\n"
            "END:VEVENT\n"
            "BEGIN:VEVENT\n"
            "UID:morning-1\n"
            "SUMMARY:Morning dropoff\n"
            "DTSTART;TZID=America/New_York:20261202T071500\n"
            "DTEND;TZID=America/New_York:20261202T074500\n"
            "END:VEVENT\n"
            "END:VCALENDAR\n"
        )
        cal_evs = parse_ics_with_location_and_attendees(
            ics_text,
            datetime(2026, 12, 2, 0, 0, tzinfo=TZ),
            datetime(2026, 12, 2, 23, 59, tzinfo=TZ),
            TZ,
            cal_name="Kids",
        )
        merged = merge_sprint_and_calendar_events(
            sprint_evs, cal_evs, cutoff_time=time(14, 0)
        )
        self.assertFalse(any("Morning dropoff" in e.summary for e in merged))
        karate_ev = next(e for e in merged if "Al Karate assessment" in e.summary)
        self.assertIn("400 Main St", karate_ev.location)
        self.assertEqual(len(karate_ev.attendees), 2)

    def test_multi_trip_logistics_plan_and_markdown_rendering(self):
        md_input = (
            "- 12/2 Wed\n"
            "   - [ ] 3p Pickup Sam\n"
            "   - [ ] 345p-445p Dinner making\n"
            "   - [ ] -430p Picked up Alex at home from school bus\n"
            "   - [ ] -510p Jamie to be picked up at Community Center\n"
            "   - [ ] 530p-615p Al Karate assessment\n"
            "   - [ ] 605p-650p Sm Karate\n"
        )
        target_d = date(2026, 12, 2)
        events = parse_daily_block_for_date(md_input, target_d, TZ)
        config = _build_sample_config()

        eta_provider = MockEtaProvider(
            overrides={
                ("100 Oak St", "200 Pine Ave"): (20.0, 33.0),     # 25m
                ("100 Oak St", "300 Cedar Rd"): (20.0, 33.0),     # 25m
                ("300 Cedar Rd", "400 Main St"): (12.0, 20.0),    # 15m
                ("400 Main St", "100 Oak St"): (16.0, 26.0),      # 20m
            }
        )
        plan = plan_daily_logistics(events, target_d, config, eta_provider)
        output = render_logistics_markdown(plan)

        # Trip 1: Pickup Sam at North Academy & return home
        self.assertIn("[0235p Home --> 0300p North Academy](", output)
        self.assertIn(": Pickup Sam", output)
        self.assertIn("[0310p North Academy --> 0335p Home](", output)
        self.assertIn(": Going back home", output)

        # Home / no-drive events inline without driving legs
        self.assertIn("   - [ ] 345p-445p Dinner making", output)
        self.assertIn("   - [ ] -430p Picked up Alex at home from school bus", output)

        # Trip 2: Pulled-forward pickup chained to clustered activities
        self.assertIn("[0435p Home --> 0500p Community Center](", output)
        self.assertIn("w/Sam, Alex: Move to pickup Jamie", output)
        self.assertIn("   - [ ] -500p Jamie to be picked up at Community Center", output)
        self.assertIn("[0505p Community Center --> 0520p Martial Arts Studio](", output)

        # Clustered activities + wait on site + return-home round-trip window
        self.assertIn("   - [ ] 530p-615p Al Karate assessment, 605p-650p Sm Karate", output)
        self.assertIn("      - Wait on site: 80 mins", output)
        self.assertIn("[0535p Martial Arts Studio --> 0555p Home](", output)
        self.assertIn("[0630p Home --> 0650p Martial Arts Studio](", output)
        self.assertIn("         - Possible dwell amount: 35 mins", output)

        # Final return home
        self.assertIn("[0700p Martial Arts Studio --> 0720p Home](", output)

        # Alternatives table present
        self.assertIn("### Alternatives", output)
        self.assertIn("Return home during Martial Arts Studio wait", output)

    def test_unordered_pickups_permuted_and_ranked(self):
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            venues=[
                VenueRule(name="VenueA", address="AddrA"),
                VenueRule(name="VenueB", address="AddrB"),
            ],
        )
        events = [
            ScheduleEvent(
                summary="Pick up at VenueA",
                raw_line="- [ ] 5p Pick up at VenueA",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Pick up at VenueB",
                raw_line="- [ ] 5p Pick up at VenueB",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
        ]
        eta = MockEtaProvider(
            overrides={
                ("HomeAddr", "AddrB"): (4.0, 6.0),   # 5m
                ("AddrB", "AddrA"): (4.0, 6.0),      # 5m
                ("AddrA", "HomeAddr"): (8.0, 12.0),  # 10m
                ("HomeAddr", "AddrA"): (8.0, 12.0),  # 10m
                ("AddrB", "HomeAddr"): (20.0, 32.0), # 25m
            }
        )
        plan = plan_daily_logistics(events, target_d, config, eta)
        leg_dests = [item.leg.dest_name for item in plan.timeline if item.leg]
        self.assertEqual(leg_dests, ["VenueB", "VenueA", "Home"])
        self.assertTrue(any("VenueA → VenueB" in a.name for a in plan.alternatives))

    def test_unresolved_location_raises_but_virtual_and_dwell_rules_work(self):
        target_d = date(2026, 12, 3)
        config = _build_sample_config()
        eta = MockEtaProvider()

        unknown = ScheduleEvent(
            summary="5p-6p Mystery Dentist Appointment",
            raw_line="- [ ] 5p-6p Mystery Dentist Appointment",
            start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 3, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
        )
        with self.assertRaises(UnresolvedLocationError):
            plan_daily_logistics([unknown], target_d, config, eta)

        virtual = ScheduleEvent(
            summary="430p-5p Sync call",
            raw_line="430p-5p Sync call",
            start=datetime(2026, 12, 3, 16, 30, tzinfo=TZ),
            end=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
            time_kind="range",
            source="Work",
            location="https://meet.google.com/abc-defg-hij",
        )
        swim = ScheduleEvent(
            summary="455p-530p Al swimming practice",
            raw_line="- [ ] 455p-530p Al swimming practice",
            start=datetime(2026, 12, 3, 16, 55, tzinfo=TZ),
            end=datetime(2026, 12, 3, 17, 30, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="300 Cedar Rd, Townsville, ST 10003",
        )
        plan = plan_daily_logistics([virtual, swim], target_d, config, eta)
        self.assertEqual(len(plan.virtual_constraints), 1)
        first_leg = next(item.leg for item in plan.timeline if item.leg)
        # 4:55p - 10m swim dwell = 4:45p arrival
        self.assertEqual(first_leg.arrive_time.hour, 16)
        self.assertEqual(first_leg.arrive_time.minute, 45)

    def test_back_to_back_transition_pulls_early_and_flags_conflict(self):
        target_d = date(2026, 12, 28)
        config = _build_sample_config()
        clinic_addr = "500 Valley Rd, Neighborville, ST 10005"
        events = [
            ScheduleEvent(
                summary="Al dental appointment",
                raw_line="- [ ] 330p-530p Al dental appointment",
                start=datetime(2026, 12, 28, 15, 30, tzinfo=TZ),
                end=datetime(2026, 12, 28, 17, 30, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location=clinic_addr,
            ),
            ScheduleEvent(
                summary="Al Karate",
                raw_line="- [ ] 530p-610p Al Karate",
                start=datetime(2026, 12, 28, 17, 30, tzinfo=TZ),
                end=datetime(2026, 12, 28, 18, 10, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="400 Main St, Townsville, ST 10004",
            ),
            ScheduleEvent(
                summary="Sm Karate",
                raw_line="- [ ] 605p-650p Sm Karate",
                start=datetime(2026, 12, 28, 18, 5, tzinfo=TZ),
                end=datetime(2026, 12, 28, 18, 50, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="400 Main St, Townsville, ST 10004",
            ),
        ]
        eta = MockEtaProvider(
            overrides={
                ("100 Oak St", "500 Valley Rd"): (22.0, 22.0),
                ("500 Valley Rd", "400 Main St"): (32.0, 32.0),
                ("400 Main St", "100 Oak St"): (21.0, 21.0),
            }
        )
        plan = plan_daily_logistics(events, target_d, config, eta)
        output = render_logistics_markdown(plan)

        # Colliding leg is pulled earlier (5:20p - 32m = 4:48p) and flagged with ❓
        self.assertIn(f"   - [ ] ❓ [0448p {clinic_addr} --> 0520p Martial Arts Studio](", output)
        # Ordered after the dental appointment and before the Karate cluster
        idx_dentist = output.index("330p-530p Al dental appointment")
        idx_leg2 = output.index("❓ [0448p")
        idx_karate = output.index("530p-610p Al Karate, 605p-650p Sm Karate")
        self.assertLess(idx_dentist, idx_leg2)
        self.assertLess(idx_leg2, idx_karate)
        # Non-colliding legs are NOT prefixed with ❓
        self.assertNotIn("❓ [0303p", output)
        self.assertNotIn("❓ [0700p", output)
        # Link anchor matches arrive_by 17:20 (!6e1)
        leg2 = next(
            item.leg for item in plan.timeline if item.leg and item.leg.has_conflict
        )
        self.assertEqual(leg2.eta_result.anchor_type, "arrive_by")
        self.assertIn("!6e1!", leg2.eta_result.maps_url)

    def test_hybrid_eta_provider_uses_static_first_and_fallback_on_miss(self):
        static_provider = StaticEtaProvider(
            rules=[
                StaticEtaRule(
                    origin="Home",
                    destination="North Academy",
                    lower_mins=29.0,
                    upper_mins=29.0,
                    anchor="arrive_by",
                    days="weekday",
                    time_start_mins=16 * 60,
                    time_end_mins=17 * 60 + 25,
                )
            ],
            location_aliases={
                "Home": ("Home", "100 Oak St, Townsville, ST 10001"),
                "North Academy": ("North Academy", "200 Pine Ave, Townsville, ST 10002"),
            },
        )
        fallback = MagicMock()
        fallback_eta = MockEtaProvider(
            overrides={("100 Oak St", "500 Valley Rd"): (22.0, 22.0)}
        )
        fallback.get_drive_eta_arrive_by.side_effect = fallback_eta.get_drive_eta_arrive_by
        fallback.get_drive_eta_depart_at.side_effect = fallback_eta.get_drive_eta_depart_at
        fallback.resolve_place_address.return_value = "500 Valley Rd, Neighborville, ST 10005"

        hybrid = HybridEtaProvider(static_provider=static_provider, fallback_provider=fallback)
        home = "100 Oak St, Townsville, ST 10001"
        nacad = "200 Pine Ave, Townsville, ST 10002"
        clinic = "500 Valley Rd, Neighborville, ST 10005"
        dt = datetime(2026, 12, 9, 16, 30, tzinfo=TZ)

        # Static hit -> does not call fallback
        hit = hybrid.get_drive_eta_arrive_by(home, nacad, dt)
        self.assertEqual(hit.target_mins, 29)
        fallback.get_drive_eta_arrive_by.assert_not_called()

        # Same location -> 0m without calling fallback
        same = hybrid.get_drive_eta_depart_at(home, home, dt)
        self.assertEqual(same.target_mins, 0)
        fallback.get_drive_eta_depart_at.assert_not_called()

        # Unconfigured segment -> delegates to fallback
        miss = hybrid.get_drive_eta_arrive_by(home, clinic, dt)
        self.assertEqual(miss.target_mins, 22)
        fallback.get_drive_eta_arrive_by.assert_called_once_with(home, clinic, dt)

        # Place resolution delegates to fallback
        self.assertEqual(
            hybrid.resolve_place_address("Valley Clinic", bias_origin=home),
            "500 Valley Rd, Neighborville, ST 10005",
        )
        fallback.resolve_place_address.assert_called_once_with(
            "Valley Clinic", bias_origin=home
        )

    def test_static_eta_does_not_treat_substring_alias_as_zero_drive(self):
        provider = StaticEtaProvider(
            rules=[
                StaticEtaRule(
                    origin="Home",
                    destination="Gym",
                    lower_mins=15.0,
                    upper_mins=15.0,
                )
            ],
            location_aliases={
                "Home": ("Home", "100 Oak St, Townsville, ST 10001"),
                "Gym": ("Gym", "200 Fitness Way, Townsville, ST 10002"),
            },
            default_range=(12.0, 20.0),
        )
        dt = datetime(2026, 12, 9, 16, 30, tzinfo=TZ)
        # Distinct address containing "Gym" as a word prefix must NOT be 0m
        res = provider.get_drive_eta_depart_at(
            "Gym", "10 Gymnastics Studio Road", dt
        )
        self.assertNotEqual(res.target_mins, 0)
        self.assertEqual(res.target_mins, 15)
        # Exact configured address alias still resolves to 0m same location
        same = provider.get_drive_eta_depart_at(
            "Gym", "200 Fitness Way, Townsville, ST 10002", dt
        )
        self.assertEqual(same.target_mins, 0)

    @patch("urllib.request.urlopen")
    def test_google_maps_client_clamps_future_probe_and_reports_infeasible(
        self, mock_urlopen
    ):
        sent_times = []

        def make_fake(duration_secs: str):
            def fake_urlopen(req, timeout=15.0):
                payload = json.loads(req.data.decode("utf-8"))
                sent_times.append(payload["departureTime"])
                resp = MagicMock()
                resp.read.return_value = json.dumps(
                    {"routes": [{"duration": duration_secs}]}
                ).encode("utf-8")
                resp.__enter__.return_value = resp
                return resp

            return fake_urlopen

        now_dt = datetime(2026, 12, 28, 16, 40, tzinfo=TZ)
        arrive_dt = datetime(2026, 12, 28, 16, 55, tzinfo=TZ)

        # Case 1: 5m drive is feasible at 16:41 -> never sends past 16:35 probe
        mock_urlopen.side_effect = make_fake("300s")
        client = GoogleMapsClient(api_key="test-key", now_fn=lambda: now_dt)
        res_ok = client.get_drive_eta_arrive_by("HomeAddr", "StudioAddr", arrive_dt)
        self.assertTrue(res_ok.verified)
        self.assertEqual(res_ok.target_mins, 5)
        now_utc_str = now_dt.astimezone(zoneinfo.ZoneInfo("UTC")).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self.assertTrue(all(t >= now_utc_str for t in sent_times))

        # Case 2: 25m drive is infeasible at 16:41 -> returns verified=False
        sent_times.clear()
        mock_urlopen.side_effect = make_fake("1500s")
        client_late = GoogleMapsClient(api_key="test-key", now_fn=lambda: now_dt)
        res_late = client_late.get_drive_eta_arrive_by(
            "HomeAddr", "StudioAddr", arrive_dt
        )
        self.assertFalse(res_late.verified)
        self.assertTrue(all(t >= now_utc_str for t in sent_times))

    @patch("urllib.request.urlopen")
    def test_google_maps_client_validates_selected_departure_time(
        self, mock_urlopen
    ):
        def fake_urlopen(req, timeout=15.0):
            payload = json.loads(req.data.decode("utf-8"))
            dep = datetime.strptime(
                payload["departureTime"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=zoneinfo.ZoneInfo("UTC")).astimezone(TZ)
            # Non-monotone traffic: 10m at 4:40, 30m at 4:50, 40m at <= 4:30
            if (dep.hour, dep.minute) == (16, 40):
                secs = "600s"
            elif (dep.hour, dep.minute) == (16, 50):
                secs = "1800s"
            else:
                secs = "2400s"
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"routes": [{"duration": secs}]}
            ).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        mock_urlopen.side_effect = fake_urlopen
        client = GoogleMapsClient(
            api_key="test-key",
            now_fn=lambda: datetime(2026, 12, 28, 12, 0, tzinfo=TZ),
        )
        res = client.get_drive_eta_arrive_by(
            "HomeAddr", "StudioAddr", datetime(2026, 12, 28, 17, 0, tzinfo=TZ)
        )
        self.assertTrue(res.verified)
        # Verified departure is 16:40 (20m before 17:00), NOT unverified 30m
        self.assertEqual(res.target_mins, 20)

    def test_hybrid_eta_provider_honors_official_urls_without_mutating_children(self):
        static_child = StaticEtaProvider(
            rules=[
                StaticEtaRule(
                    origin="Home",
                    destination="North Academy",
                    lower_mins=20.0,
                    upper_mins=20.0,
                )
            ],
            official_urls=False,
        )
        fallback_child = MockEtaProvider(official_urls=False)
        hybrid = HybridEtaProvider(
            static_provider=static_child,
            fallback_provider=fallback_child,
            official_urls=True,
        )
        dt = datetime(2026, 12, 9, 16, 30, tzinfo=TZ)

        hit_arr = hybrid.get_drive_eta_arrive_by("Home", "North Academy", dt)
        hit_dep = hybrid.get_drive_eta_depart_at("Home", "North Academy", dt)
        miss_arr = hybrid.get_drive_eta_arrive_by("Home", "Other Venue", dt)
        miss_dep = hybrid.get_drive_eta_depart_at("Home", "Other Venue", dt)

        for res in (hit_arr, hit_dep, miss_arr, miss_dep):
            self.assertTrue(
                res.maps_url.startswith("https://www.google.com/maps/dir/?api=1"),
                msg=res.maps_url,
            )
        # Shared child providers remain untouched
        self.assertIn(
            "/data=",
            static_child.get_drive_eta_arrive_by("Home", "North Academy", dt).maps_url,
        )
        self.assertIn(
            "/data=",
            fallback_child.get_drive_eta_depart_at("Home", "Other Venue", dt).maps_url,
        )

    def test_optional_return_home_failure_keeps_primary_plan(self):
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            dest_name="Airport",
            dest_address="AirportAddr",
            venues=[VenueRule(name="Studio", address="StudioAddr")],
        )
        events = [
            ScheduleEvent(
                summary="Studio session",
                raw_line="- [ ] 4p-6p Studio session",
                start=datetime(2026, 12, 3, 16, 0, tzinfo=TZ),
                end=datetime(2026, 12, 3, 18, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="StudioAddr",
            )
        ]

        class FlakyReturnHomeEta(MockEtaProvider):
            def get_drive_eta_depart_at(self, origin, destination, depart_dt):
                if origin == "StudioAddr" and destination == "HomeAddr":
                    raise RuntimeError("detour unavailable")
                return super().get_drive_eta_depart_at(origin, destination, depart_dt)

        plan = plan_daily_logistics(events, target_d, config, FlakyReturnHomeEta())
        output = render_logistics_markdown(plan)
        self.assertIn("Return-Home Round-Trip Window: unavailable (detour unavailable)", output)
        self.assertIn("Studio -->", output)
        self.assertIn("Airport", output)

        # Required-leg failure still propagates
        class RequiredLegFailEta(MockEtaProvider):
            def get_drive_eta_arrive_by(self, origin, destination, arrive_dt):
                if origin == "HomeAddr" and destination == "StudioAddr":
                    raise RuntimeError("required route failed")
                return super().get_drive_eta_arrive_by(origin, destination, arrive_dt)

        with self.assertRaises(RuntimeError):
            plan_daily_logistics(events, target_d, config, RequiredLegFailEta())

    def test_home_commitment_infeasible_between_trips_reports_conflict(self):
        target_d = date(2026, 12, 3)
        config = _build_sample_config()
        events = [
            ScheduleEvent(
                summary="Event A",
                raw_line="- [ ] 3p-4p Event A",
                start=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
                end=datetime(2026, 12, 3, 16, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="200 Pine Ave, Townsville, ST 10002",
            ),
            ScheduleEvent(
                summary="Dinner making at home",
                raw_line="- [ ] 410p Dinner making at home",
                start=datetime(2026, 12, 3, 16, 10, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Event B",
                raw_line="- [ ] 420p-5p Event B",
                start=datetime(2026, 12, 3, 16, 20, tzinfo=TZ),
                end=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="300 Cedar Rd, Townsville, ST 10003",
            ),
        ]
        eta = MockEtaProvider(default_range=(15.0, 15.0))
        plan = plan_daily_logistics(events, target_d, config, eta)
        output = render_logistics_markdown(plan)
        self.assertTrue(any("Dinner making at home" in c for c in plan.conflicts))
        self.assertIn("### Conflicts", output)
        # Does not split into Home return + re-departure between Event A and Event B
        leg_dests = [item.leg.dest_name for item in plan.timeline if item.leg]
        self.assertEqual(leg_dests, ["North Academy", "Community Center", "Home"])

    def test_ten_unordered_pickups_bounded_and_caps_alternatives(self):
        target_d = date(2026, 12, 3)
        venues = [
            VenueRule(name=f"V{i}", address=f"Addr{i}") for i in range(10)
        ]
        config = PlannerConfig(
            home_name="Home", home_address="HomeAddr", venues=venues
        )
        events = [
            ScheduleEvent(
                summary=f"Pick up at V{i}",
                raw_line=f"- [ ] 5p Pick up at V{i}",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            )
            for i in range(10)
        ]
        eta = MockEtaProvider(default_range=(5.0, 5.0))
        plan = plan_daily_logistics(events, target_d, config, eta)
        self.assertEqual(len([item for item in plan.timeline if item.leg]), 11)
        order_alts = [a for a in plan.alternatives if a.name.startswith("Pickup order:")]
        self.assertLessEqual(len(order_alts), 5)

    def test_pickup_deadlines_pulled_early_and_feasible_ranked_first(self):
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            venues=[
                VenueRule(name="VenueA", address="AddrA"),
                VenueRule(name="VenueB", address="AddrB"),
            ],
        )
        events = [
            ScheduleEvent(
                summary="Pick up at VenueA",
                raw_line="- [ ] 5p Pick up at VenueA",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Pick up at VenueB",
                raw_line="- [ ] 5p Pick up at VenueB",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
        ]
        eta = MockEtaProvider(default_range=(5.0, 5.0))
        plan = plan_daily_logistics(events, target_d, config, eta)
        pickup_legs = [
            item.leg
            for item in plan.timeline
            if item.leg and item.leg.dest_name != "Home"
        ]
        deadline = datetime(2026, 12, 3, 17, 0, tzinfo=TZ)
        for leg in pickup_legs:
            self.assertLessEqual(leg.arrive_time, deadline)
            self.assertFalse(leg.has_conflict)
        self.assertEqual(plan.conflicts, [])

    def test_passenger_not_yet_home_at_departure_flagged(self):
        target_d = date(2026, 12, 2)
        config = _build_sample_config()
        events = [
            ScheduleEvent(
                summary="Picked up Alex at home from school bus",
                raw_line="- [ ] -440p Picked up Alex at home from school bus",
                start=None,
                end=datetime(2026, 12, 2, 16, 40, tzinfo=TZ),
                time_kind="deadline",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Jamie to be picked up at Community Center",
                raw_line="- [ ] -510p Jamie to be picked up at Community Center",
                start=None,
                end=datetime(2026, 12, 2, 17, 10, tzinfo=TZ),
                time_kind="deadline",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Al Karate assessment",
                raw_line="- [ ] 530p-615p Al Karate assessment",
                start=datetime(2026, 12, 2, 17, 30, tzinfo=TZ),
                end=datetime(2026, 12, 2, 18, 15, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="400 Main St, Townsville, ST 10004",
            ),
        ]
        eta = MockEtaProvider(
            overrides={
                ("100 Oak St", "300 Cedar Rd"): (25.0, 25.0),
                ("300 Cedar Rd", "400 Main St"): (15.0, 15.0),
                ("400 Main St", "100 Oak St"): (20.0, 20.0),
            }
        )
        plan = plan_daily_logistics(events, target_d, config, eta)
        first_leg = next(item.leg for item in plan.timeline if item.leg)
        self.assertNotIn("Alex", first_leg.passengers)
        self.assertTrue(first_leg.has_conflict)
        self.assertTrue(any("Alex" in c for c in plan.conflicts))

    def test_short_back_to_back_activity_never_departs_before_arrival(self):
        target_d = date(2026, 12, 3)
        config = _build_sample_config()
        events = [
            ScheduleEvent(
                summary="Stop 1",
                raw_line="- [ ] 3p-4p Stop 1",
                start=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
                end=datetime(2026, 12, 3, 16, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="200 Pine Ave, Townsville, ST 10002",
            ),
            ScheduleEvent(
                summary="Stop 2",
                raw_line="- [ ] 405p-410p Stop 2",
                start=datetime(2026, 12, 3, 16, 5, tzinfo=TZ),
                end=datetime(2026, 12, 3, 16, 10, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="300 Cedar Rd, Townsville, ST 10003",
            ),
        ]
        eta = MockEtaProvider(default_range=(15.0, 15.0))
        plan = plan_daily_logistics(events, target_d, config, eta)
        legs = [item.leg for item in plan.timeline if item.leg]
        final_leg = legs[-1]
        # Must depart no earlier than unshifted arrival (16:05 + 15m = 16:20) + 5m dwell = 16:25
        self.assertGreaterEqual(
            final_leg.depart_time, datetime(2026, 12, 3, 16, 25, tzinfo=TZ)
        )
        self.assertTrue(any(leg.has_conflict for leg in legs))
        self.assertTrue(any("after activity ends" in c for c in plan.conflicts))

    def test_ics_metadata_scoped_to_uid_and_recurrence_override(self):
        ics_text = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\n"
            "UID:practice-1\n"
            "SUMMARY:Practice\n"
            "LOCATION:Field A\n"
            "ATTENDEE;CN=Alex;PARTSTAT=ACCEPTED:mailto:alex@example.com\n"
            "DTSTART;TZID=America/New_York:20261202T150000\n"
            "DTEND;TZID=America/New_York:20261202T160000\n"
            "END:VEVENT\n"
            "BEGIN:VEVENT\n"
            "UID:practice-2\n"
            "SUMMARY:Practice\n"
            "LOCATION:Field B\n"
            "ATTENDEE;CN=Sam;PARTSTAT=ACCEPTED:mailto:sam@example.com\n"
            "DTSTART;TZID=America/New_York:20261202T170000\n"
            "DTEND;TZID=America/New_York:20261202T180000\n"
            "END:VEVENT\n"
            "BEGIN:VEVENT\n"
            "UID:rec-1\n"
            "SUMMARY:Club\n"
            "LOCATION:Base Room\n"
            "ATTENDEE;CN=Alex;PARTSTAT=ACCEPTED:mailto:alex@example.com\n"
            "DTSTART;TZID=America/New_York:20261201T160000\n"
            "DTEND;TZID=America/New_York:20261201T170000\n"
            "RRULE:FREQ=DAILY;COUNT=2\n"
            "END:VEVENT\n"
            "BEGIN:VEVENT\n"
            "UID:rec-1\n"
            "RECURRENCE-ID;TZID=America/New_York:20261202T160000\n"
            "SUMMARY:Club\n"
            "LOCATION:Override Room\n"
            "ATTENDEE;CN=Jamie;PARTSTAT=ACCEPTED:mailto:jamie@example.com\n"
            "DTSTART;TZID=America/New_York:20261202T160000\n"
            "DTEND;TZID=America/New_York:20261202T170000\n"
            "END:VEVENT\n"
            "END:VCALENDAR\n"
        )
        evs = parse_ics_with_location_and_attendees(
            ics_text,
            datetime(2026, 12, 1, 0, 0, tzinfo=TZ),
            datetime(2026, 12, 2, 23, 59, tzinfo=TZ),
            TZ,
            cal_name="Kids",
        )
        p1 = next(e for e in evs if e.summary == "Practice" and e.start.hour == 15)
        p2 = next(e for e in evs if e.summary == "Practice" and e.start.hour == 17)
        self.assertEqual(p1.location, "Field A")
        self.assertEqual([a["cn"] for a in p1.attendees], ["Alex"])
        self.assertEqual(p2.location, "Field B")
        self.assertEqual([a["cn"] for a in p2.attendees], ["Sam"])

        club_base = next(e for e in evs if e.summary == "Club" and e.start.day == 1)
        club_ovr = next(e for e in evs if e.summary == "Club" and e.start.day == 2)
        self.assertEqual(club_base.location, "Base Room")
        self.assertEqual([a["cn"] for a in club_base.attendees], ["Alex"])
        self.assertEqual(club_ovr.location, "Override Room")
        self.assertEqual([a["cn"] for a in club_ovr.attendees], ["Jamie"])

    def test_merge_deadline_time_compat_distinct_cal_events_and_no_mutation(self):
        # Thread #11: deadline requires time compatibility
        deadline_ev = ScheduleEvent(
            summary="Pickup Sam",
            raw_line="- [ ] -510p Pickup Sam",
            start=None,
            end=datetime(2026, 12, 2, 17, 10, tzinfo=TZ),
            time_kind="deadline",
            source="sprint_op",
        )
        unrelated_cal = ScheduleEvent(
            summary="Pickup Sam",
            raw_line="Pickup Sam",
            start=datetime(2026, 12, 2, 14, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 14, 30, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Wrong Venue",
        )
        matching_cal = ScheduleEvent(
            summary="Pickup Sam",
            raw_line="Pickup Sam",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 17, 10, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Right Venue",
        )
        merged_11 = merge_sprint_and_calendar_events(
            [deadline_ev], [unrelated_cal, matching_cal], cutoff_time=time(14, 0)
        )
        self.assertEqual(len(merged_11), 2)
        dl_res = next(e for e in merged_11 if e.time_kind == "deadline")
        self.assertEqual(dl_res.location, "Right Venue")

        # Thread #12: two identical-time calendar events are both preserved
        cal_a = ScheduleEvent(
            summary="Practice",
            raw_line="Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Field A",
        )
        cal_b = ScheduleEvent(
            summary="Practice",
            raw_line="Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Field B",
        )
        merged_12 = merge_sprint_and_calendar_events(
            [], [cal_a, cal_b], cutoff_time=time(14, 0)
        )
        self.assertEqual(len(merged_12), 2)
        self.assertEqual({e.location for e in merged_12}, {"Field A", "Field B"})

        # Thread #13: reusing sprint_events list does not leak stale metadata
        sprint_list = [
            ScheduleEvent(
                summary="Practice",
                raw_line="- [ ] 5p-6p Practice",
                start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
                end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
                time_kind="range",
                source="sprint_op",
            )
        ]
        m1 = merge_sprint_and_calendar_events(sprint_list, [cal_a])
        m2 = merge_sprint_and_calendar_events(sprint_list, [cal_b])
        self.assertEqual(m1[0].location, "Field A")
        self.assertEqual(m2[0].location, "Field B")
        self.assertEqual(sprint_list[0].location, "")

    @patch("urllib.request.urlopen")
    def test_google_maps_client_discards_expired_feasible_departure(
        self, mock_urlopen
    ):
        clock = iter([
            datetime(2026, 12, 28, 16, 40, tzinfo=TZ),
            datetime(2026, 12, 28, 16, 40, tzinfo=TZ),
            datetime(2026, 12, 28, 16, 42, tzinfo=TZ),
        ])
        last_clock = datetime(2026, 12, 28, 16, 42, tzinfo=TZ)

        def now_fn():
            return next(clock, last_clock)

        def fake_urlopen(req, timeout=15.0):
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"routes": [{"duration": "300s"}]}
            ).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        mock_urlopen.side_effect = fake_urlopen
        client = GoogleMapsClient(api_key="test-key", now_fn=now_fn)
        res = client.get_drive_eta_arrive_by(
            "HomeAddr", "StudioAddr", datetime(2026, 12, 28, 16, 47, tzinfo=TZ)
        )
        self.assertFalse(res.verified)

    @patch("urllib.request.urlopen")
    def test_google_maps_client_verifies_rounded_departure_bucket(
        self, mock_urlopen
    ):
        sent_times = []

        def fake_urlopen(req, timeout=15.0):
            payload = json.loads(req.data.decode("utf-8"))
            sent_times.append(payload["departureTime"])
            dep = datetime.strptime(
                payload["departureTime"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=zoneinfo.ZoneInfo("UTC")).astimezone(TZ)
            # Fast at 16:40:xx (9m -> next probe in 16:45 bucket), slow elsewhere (20m)
            if dep.minute < 40 or dep.minute >= 45:
                secs = "1200s"
            else:
                secs = "540s"
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"routes": [{"duration": secs}]}
            ).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        mock_urlopen.side_effect = fake_urlopen

        # Case 1: best_dep = 16:40:10, gap = 14.5m -> target_mins=15 -> encoded 16:39:40
        # crosses into unverified 16:35 bucket -> must return verified=False
        now_cross = datetime(2026, 12, 28, 16, 39, 10, tzinfo=TZ)
        arrive_cross = datetime(2026, 12, 28, 16, 54, 40, tzinfo=TZ)
        client_cross = GoogleMapsClient(api_key="test-key", now_fn=lambda: now_cross)
        res_cross = client_cross.get_drive_eta_arrive_by(
            "HomeAddr", "StudioAddr", arrive_cross
        )
        self.assertFalse(res_cross.verified)
        self.assertEqual(res_cross.target_mins, 15)
        now_cross_utc = now_cross.astimezone(zoneinfo.ZoneInfo("UTC")).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self.assertTrue(all(t >= now_cross_utc for t in sent_times))

        # Case 2: best_dep = 16:40:40, gap = 14.5m -> target_mins=15 -> encoded 16:40:10
        # stays in verified 16:40 bucket -> returns verified=True
        sent_times.clear()
        now_same = datetime(2026, 12, 28, 16, 39, 40, tzinfo=TZ)
        arrive_same = datetime(2026, 12, 28, 16, 55, 10, tzinfo=TZ)
        client_same = GoogleMapsClient(api_key="test-key", now_fn=lambda: now_same)
        res_same = client_same.get_drive_eta_arrive_by(
            "HomeAddr", "StudioAddr", arrive_same
        )
        self.assertTrue(res_same.verified)
        self.assertEqual(res_same.target_mins, 15)

    def test_second_pickup_trip_constrained_by_previous_trip_return(self):
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            default_dwell_mins=5,
            min_dwell_mins=5,
            min_home_stay_mins=20,
            venues=[
                VenueRule(name="V0", address="Addr0"),
                VenueRule(name="V1", address="Addr1"),
                VenueRule(name="V2", address="Addr2"),
                VenueRule(name="V3", address="Addr3"),
            ],
        )
        events = [
            ScheduleEvent(
                summary="Pick up at V0",
                raw_line="- [ ] 4p Pick up at V0",
                start=datetime(2026, 12, 3, 16, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
        ] + [
            ScheduleEvent(
                summary=f"Pick up at V{i}",
                raw_line=f"- [ ] 5p Pick up at V{i}",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            )
            for i in (1, 2, 3)
        ]
        eta = MockEtaProvider(default_range=(15.0, 15.0))
        plan = plan_daily_logistics(events, target_d, config, eta)
        legs = [item.leg for item in plan.timeline if item.leg]
        trip1_return = next(leg for leg in legs if leg.origin_name == "V0" and leg.dest_name == "Home")
        trip2_start = next(leg for leg in legs if leg.origin_name == "Home" and leg.dest_name != "V0")
        self.assertGreaterEqual(trip2_start.depart_time, trip1_return.arrive_time)
        self.assertTrue(any(leg.has_conflict for leg in legs))
        self.assertTrue(bool(plan.conflicts))

    def test_unverified_leading_pickup_eta_flags_conflict(self):
        from dataclasses import replace

        target_d = date(2026, 12, 3)
        config = _build_sample_config()
        events = [
            ScheduleEvent(
                summary="Jamie to be picked up at Community Center",
                raw_line="- [ ] -500p Jamie to be picked up at Community Center",
                start=None,
                end=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                time_kind="deadline",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Al Karate",
                raw_line="- [ ] 530p-615p Al Karate",
                start=datetime(2026, 12, 3, 17, 30, tzinfo=TZ),
                end=datetime(2026, 12, 3, 18, 15, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="400 Main St, Townsville, ST 10004",
            ),
        ]

        class UnverifiedChainEta(MockEtaProvider):
            def get_drive_eta_arrive_by(self, origin, destination, arrive_dt):
                res = super().get_drive_eta_arrive_by(origin, destination, arrive_dt)
                if "300 Cedar Rd" in origin and "400 Main St" in destination:
                    return replace(res, verified=False)
                return res

        plan = plan_daily_logistics(events, target_d, config, UnverifiedChainEta())
        chain_leg = next(
            item.leg
            for item in plan.timeline
            if item.leg and item.leg.origin_name == "Community Center"
        )
        self.assertTrue(chain_leg.has_conflict)
        self.assertTrue(any("Unverified ETA" in c for c in plan.conflicts))

    def test_merge_requires_exact_title_and_keeps_conflicting_location(self):
        # Thread #19: "Class" must not absorb "Dance Class" at the same time
        sprint_class = ScheduleEvent(
            summary="Class",
            raw_line="- [ ] 5p-6p Class",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="sprint_op",
            location="Room 1",
        )
        cal_dance = ScheduleEvent(
            summary="Dance Class",
            raw_line="Dance Class",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Studio B",
        )
        merged_19 = merge_sprint_and_calendar_events([sprint_class], [cal_dance])
        self.assertEqual(len(merged_19), 2)
        self.assertEqual({e.location for e in merged_19}, {"Room 1", "Studio B"})

        # Thread #20: locationless sprint row + two calendar events with different locations
        sprint_prac = ScheduleEvent(
            summary="Practice",
            raw_line="- [ ] 5p-6p Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="sprint_op",
        )
        cal_a = ScheduleEvent(
            summary="Practice",
            raw_line="Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Field A",
        )
        cal_b = ScheduleEvent(
            summary="Practice",
            raw_line="Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Field B",
        )
        merged_20 = merge_sprint_and_calendar_events([sprint_prac], [cal_a, cal_b])
        self.assertEqual(len(merged_20), 2)
        self.assertEqual({e.location for e in merged_20}, {"Field A", "Field B"})

    def test_explicit_location_requires_exact_venue_match(self):
        from hut_10sqft_lib.transport_logistics.route_planner import classify_event

        config = PlannerConfig(
            home_name="Home",
            home_address="100 Oak St",
            venues=[VenueRule(name="Gym", address="200 Fitness Way")],
        )
        ev = ScheduleEvent(
            summary="Practice",
            raw_line="- [ ] 5p-6p Practice",
            start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 3, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="10 Gymnastics Studio Road",
        )
        stop = classify_event(ev, config, MockEtaProvider())
        self.assertEqual(stop.venue_address, "10 Gymnastics Studio Road")
        self.assertEqual(stop.venue_name, "10 Gymnastics Studio Road")

    def test_split_detour_failure_keeps_continuous_primary_route(self):
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            dest_name="Airport",
            dest_address="AirportAddr",
            venues=[
                VenueRule(name="VenueA", address="AddrA"),
                VenueRule(name="VenueB", address="AddrB"),
            ],
        )
        events = [
            ScheduleEvent(
                summary="Stop A",
                raw_line="- [ ] 3p-4p Stop A",
                start=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
                end=datetime(2026, 12, 3, 16, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="AddrA",
            ),
            ScheduleEvent(
                summary="Stop B",
                raw_line="- [ ] 5p-6p Stop B",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=datetime(2026, 12, 3, 18, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="AddrB",
            ),
        ]

        class FlakyDetourEta(MockEtaProvider):
            def get_drive_eta_depart_at(self, origin, destination, depart_dt):
                if origin == "AddrA" and destination == "HomeAddr":
                    raise RuntimeError("home detour down")
                return super().get_drive_eta_depart_at(origin, destination, depart_dt)

        plan = plan_daily_logistics(events, target_d, config, FlakyDetourEta())
        dests = [item.leg.dest_name for item in plan.timeline if item.leg]
        self.assertEqual(dests, ["VenueA", "VenueB", "Airport"])

    def test_pickup_order_and_trailing_legs_report_onboard_riders(self):
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            venues=[
                VenueRule(name="VenueA", address="AddrA"),
                VenueRule(name="VenueB", address="AddrB"),
            ],
            person_aliases={"alex": ("Alex",), "sam": ("Sam",)},
        )
        events = [
            ScheduleEvent(
                summary="Pick up Alex at VenueB",
                raw_line="- [ ] 5p Pick up Alex at VenueB",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Pick up Sam at VenueA",
                raw_line="- [ ] 5p Pick up Sam at VenueA",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
        ]
        eta = MockEtaProvider(
            overrides={
                ("HomeAddr", "AddrB"): (5.0, 5.0),
                ("AddrB", "AddrA"): (5.0, 5.0),
                ("AddrA", "HomeAddr"): (10.0, 10.0),
                ("HomeAddr", "AddrA"): (10.0, 10.0),
                ("AddrB", "HomeAddr"): (25.0, 25.0),
            }
        )
        plan = plan_daily_logistics(events, target_d, config, eta)
        legs = [item.leg for item in plan.timeline if item.leg]
        self.assertEqual([leg.dest_name for leg in legs], ["VenueB", "VenueA", "Home"])
        self.assertEqual(
            [leg.passengers for leg in legs],
            [(), ("Alex",), ("Alex", "Sam")],
        )

    def test_multi_pickup_home_return_records_riders_for_next_trip(self):
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            min_home_stay_mins=20,
            venues=[
                VenueRule(name="SchoolA", address="AddrA"),
                VenueRule(name="SchoolB", address="AddrB"),
                VenueRule(name="Studio", address="AddrS"),
            ],
            person_aliases={"alex": ("Alex",), "sam": ("Sam",)},
        )
        events = [
            ScheduleEvent(
                summary="Pick up Alex at SchoolA",
                raw_line="- [ ] 3p Pick up Alex at SchoolA",
                start=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Pick up Sam at SchoolB",
                raw_line="- [ ] 310p Pick up Sam at SchoolB",
                start=datetime(2026, 12, 3, 15, 10, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Pick up Sam at SchoolB",
                raw_line="- [ ] -5p Pick up Sam at SchoolB",
                start=None,
                end=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                time_kind="deadline",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Alex Studio class",
                raw_line="- [ ] 530p-615p Alex Studio class",
                start=datetime(2026, 12, 3, 17, 30, tzinfo=TZ),
                end=datetime(2026, 12, 3, 18, 15, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="AddrS",
            ),
        ]
        eta = MockEtaProvider(default_range=(5.0, 5.0))
        plan = plan_daily_logistics(events, target_d, config, eta)
        trip2_start = next(
            item.leg
            for item in plan.timeline
            if item.leg and item.leg.origin_name == "Home" and item.leg.dest_name == "SchoolB"
        )
        self.assertIn("Alex", trip2_start.passengers)

    def test_pickup_order_alternatives_include_full_day_and_fixed_prefix(self):
        # Thread #26: all-pickup trip followed by a later fixed trip
        target_d = date(2026, 12, 3)
        config = PlannerConfig(
            home_name="Home",
            home_address="HomeAddr",
            min_home_stay_mins=20,
            venues=[
                VenueRule(name="VenueA", address="AddrA"),
                VenueRule(name="VenueB", address="AddrB"),
                VenueRule(name="Studio", address="AddrS"),
            ],
        )
        events_26 = [
            ScheduleEvent(
                summary="Pick up at VenueA",
                raw_line="- [ ] 3p Pick up at VenueA",
                start=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Pick up at VenueB",
                raw_line="- [ ] 3p Pick up at VenueB",
                start=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Studio class",
                raw_line="- [ ] 5p-6p Studio class",
                start=datetime(2026, 12, 3, 17, 0, tzinfo=TZ),
                end=datetime(2026, 12, 3, 18, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="AddrS",
            ),
        ]
        eta = MockEtaProvider(default_range=(10.0, 10.0))
        plan_26 = plan_daily_logistics(events_26, target_d, config, eta)
        base_26 = plan_26.alternatives[0]
        alt_26 = next(
            a for a in plan_26.alternatives if a.name.startswith("Pickup order:")
        )
        # Symmetric 10m drives -> alternate order matches full-day recommended total
        self.assertEqual(alt_26.away_from_home_mins, base_26.away_from_home_mins)
        self.assertEqual(alt_26.driving_mins, base_26.driving_mins)

        # Thread #27: fixed activity followed by two trailing pickups
        events_27 = [
            ScheduleEvent(
                summary="Studio class",
                raw_line="- [ ] 3p-4p Studio class",
                start=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
                end=datetime(2026, 12, 3, 16, 0, tzinfo=TZ),
                time_kind="range",
                source="Kids",
                location="AddrS",
            ),
            ScheduleEvent(
                summary="Pick up at VenueA",
                raw_line="- [ ] 430p Pick up at VenueA",
                start=datetime(2026, 12, 3, 16, 30, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
            ScheduleEvent(
                summary="Pick up at VenueB",
                raw_line="- [ ] 430p Pick up at VenueB",
                start=datetime(2026, 12, 3, 16, 30, tzinfo=TZ),
                end=None,
                time_kind="point",
                source="sprint_op",
            ),
        ]
        plan_27 = plan_daily_logistics(events_27, target_d, config, eta)
        base_27 = plan_27.alternatives[0]
        alt_27 = next(
            a for a in plan_27.alternatives if a.name.startswith("Pickup order:")
        )
        # Fixed prefix must be preserved -> equal tail gives equal total away/drive time
        self.assertEqual(alt_27.away_from_home_mins, base_27.away_from_home_mins)
        self.assertEqual(alt_27.driving_mins, base_27.driving_mins)

    def test_attendee_quoted_semicolon_and_one_to_one_sprint_merge(self):
        # Thread #28: semicolon inside quoted CN must not truncate CN
        from hut_10sqft_lib.transport_logistics.sprint_daily_parser import (
            _parse_attendee_line,
        )

        parsed = _parse_attendee_line(
            'ATTENDEE;CN="Family; Sam";PARTSTAT=ACCEPTED:mailto:opaque@example.com'
        )
        self.assertEqual(parsed["cn"], "Family; Sam")
        self.assertEqual(parsed["partstat"], "ACCEPTED")
        self.assertEqual(parsed["email"], "opaque@example.com")

        # Thread #29: one sprint row matches at most one calendar occurrence
        sprint_ev = ScheduleEvent(
            summary="Practice",
            raw_line="- [ ] 5p-6p Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="sprint_op",
        )
        cal_sam = ScheduleEvent(
            summary="Practice",
            raw_line="Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Field A",
            attendees=[{"cn": "Sam", "email": "sam@example.com", "partstat": "ACCEPTED"}],
        )
        cal_alex = ScheduleEvent(
            summary="Practice",
            raw_line="Practice",
            start=datetime(2026, 12, 2, 17, 0, tzinfo=TZ),
            end=datetime(2026, 12, 2, 18, 0, tzinfo=TZ),
            time_kind="range",
            source="Kids",
            location="Field A",
            attendees=[{"cn": "Alex", "email": "alex@example.com", "partstat": "ACCEPTED"}],
        )
        merged = merge_sprint_and_calendar_events([sprint_ev], [cal_sam, cal_alex])
        self.assertEqual(len(merged), 2)
        cns = {a["cn"] for e in merged for a in e.attendees}
        self.assertEqual(cns, {"Sam", "Alex"})


if __name__ == "__main__":
    unittest.main()
