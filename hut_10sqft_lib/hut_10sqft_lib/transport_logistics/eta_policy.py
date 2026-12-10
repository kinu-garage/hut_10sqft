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

"""ETA range reduction and time formatting utilities."""

from datetime import datetime
import math


def compute_target_eta_minutes(lower_mins: float, upper_mins: float) -> int:
    """Reduce an [L, U] ETA range into a conservative whole-minute estimate.

    Applies the 75%-of-upper rule:
    - If ``0.75 * upper_mins >= lower_mins``, use ``0.75 * upper_mins``.
    - Otherwise, use ``lower_mins + (upper_mins - lower_mins) / 2.0``.
    Rounds up to whole minutes with ``math.ceil``.
    """
    if lower_mins < 0:
        raise ValueError(f"lower_mins ({lower_mins}) must be >= 0")
    if upper_mins < lower_mins:
        raise ValueError(
            f"upper_mins ({upper_mins}) must be >= lower_mins ({lower_mins})"
        )
    candidate = 0.75 * upper_mins
    if candidate >= lower_mins:
        raw_eta = candidate
    else:
        diff = upper_mins - lower_mins
        raw_eta = lower_mins + (diff / 2.0)
    return math.ceil(raw_eta)


def format_leg_time(dt: datetime) -> str:
    """Format datetime as 4-digit zero-padded 12-hour time slug (e.g. ``0235p``)."""
    hour_12 = dt.hour % 12 or 12
    ampm = "a" if dt.hour < 12 else "p"
    return f"{hour_12:02d}{dt.minute:02d}{ampm}"


def format_event_time(dt: datetime) -> str:
    """Format datetime as compact schedule slug (e.g. ``3p`` or ``530p``)."""
    hour_12 = dt.hour % 12 or 12
    ampm = "a" if dt.hour < 12 else "p"
    if dt.minute == 0:
        return f"{hour_12}{ampm}"
    return f"{hour_12}{dt.minute:02d}{ampm}"
