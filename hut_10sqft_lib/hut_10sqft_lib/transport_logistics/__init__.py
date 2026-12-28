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

"""Generic, PII-free daily afternoon transport logistics planning modules."""

from .eta_policy import (
    compute_target_eta_minutes,
    format_event_time,
    format_leg_time,
)
from .gmaps_client import (
    EtaProvider,
    EtaResult,
    GoogleMapsClient,
    HybridEtaProvider,
    MockEtaProvider,
    StaticEtaProvider,
    StaticEtaRule,
    UnresolvedLocationError,
    build_gmaps_directions_url,
)
from .route_planner import (
    ActivityDwellRule,
    ClassifiedStop,
    DriveLeg,
    LogisticsPlan,
    PlanAlternative,
    PlannerConfig,
    ReturnHomeWindow,
    VenueCluster,
    VenueRule,
    plan_daily_logistics,
    render_logistics_markdown,
)
from .sprint_daily_parser import (
    ScheduleEvent,
    merge_sprint_and_calendar_events,
    parse_daily_block_for_date,
    parse_ics_with_location_and_attendees,
)

__all__ = [
    "ActivityDwellRule",
    "ClassifiedStop",
    "DriveLeg",
    "EtaProvider",
    "EtaResult",
    "GoogleMapsClient",
    "HybridEtaProvider",
    "LogisticsPlan",
    "MockEtaProvider",
    "PlanAlternative",
    "PlannerConfig",
    "ReturnHomeWindow",
    "ScheduleEvent",
    "StaticEtaProvider",
    "StaticEtaRule",
    "UnresolvedLocationError",
    "VenueCluster",
    "VenueRule",
    "build_gmaps_directions_url",
    "compute_target_eta_minutes",
    "format_event_time",
    "format_leg_time",
    "merge_sprint_and_calendar_events",
    "parse_daily_block_for_date",
    "parse_ics_with_location_and_attendees",
    "plan_daily_logistics",
    "render_logistics_markdown",
]
