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
            "   - [ ] -440p Picked up Alex at home from school bus\n"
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
        self.assertIn("   - [ ] -440p Picked up Alex at home from school bus", output)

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


if __name__ == "__main__":
    unittest.main()
