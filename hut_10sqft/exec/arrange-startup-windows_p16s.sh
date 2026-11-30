#!/usr/bin/env bash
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

# Fixate startup window positions and sizes on p16s (X11) after autostart apps map.

set -u

if [ -z "${DISPLAY:-}" ]; then
    exit 0
fi

if ! command -v xwininfo >/dev/null 2>&1 || ! command -v xdotool >/dev/null 2>&1; then
    exit 0
fi

ARRANGE_TIMEOUT_SEC="${ARRANGE_TIMEOUT_SEC:-30}"
ARRANGE_POLL_SEC="${ARRANGE_POLL_SEC:-0.5}"

exec python3 - "$ARRANGE_TIMEOUT_SEC" "$ARRANGE_POLL_SEC" <<'PY'
import re
import subprocess
import sys
import time

timeout_sec = float(sys.argv[1])
poll_sec = float(sys.argv[2])

# Target geometries captured on 130s-p16s-4 (3-monitor X11 layout)
TARGETS = {
    "clocks": {"x": 6, "y": 1657, "w": 912, "h": 430},
    "system_monitor": {"x": 16, "y": 2880, "w": 742, "h": 1022},
    "monitor_terminal": {"x": 40, "y": 2008, "w": 996, "h": 1003},
}

PATTERN = re.compile(
    r'^\s*(0x[0-9a-fA-F]+)\s+("(.*)"|\(has no name\)):\s+\(([^\)]*)\)\s+(\d+)x(\d+)\+([-0-9]+)\+([-0-9]+)',
    re.M,
)


def match_target(name: str, classes: str):
    if "org.gnome.clocks" in classes:
        return "clocks"
    if "gnome-system-monitor" in classes:
        return "system_monitor"
    if "gnome-terminal-server" in classes and name == "Monitor Terminal":
        return "monitor_terminal"
    return None


done = set()
deadline = time.monotonic() + timeout_sec

while len(done) < len(TARGETS):
    try:
        out = subprocess.check_output(
            ["xwininfo", "-root", "-children"],
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="ignore")
    except Exception:
        out = ""

    for wid, _raw_name, name, classes, w_s, h_s, _x_s, _y_s in PATTERN.findall(out):
        w, h = int(w_s), int(h_s)
        # Ignore 1x1 / 10x10 hidden helper windows
        if w <= 50 or h <= 50:
            continue
        key = match_target(name, classes)
        if key is None or key in done:
            continue
        geom = TARGETS[key]
        try:
            res_m = subprocess.run(
                ["xdotool", "windowmove", wid, str(geom["x"]), str(geom["y"])],
                timeout=2,
                stderr=subprocess.DEVNULL,
            )
            res_s = subprocess.run(
                ["xdotool", "windowsize", wid, str(geom["w"]), str(geom["h"])],
                timeout=2,
                stderr=subprocess.DEVNULL,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            print(f"Warning: failed to position {key} ({wid}): {exc}", file=sys.stderr)
            continue
        if res_m.returncode == 0 and res_s.returncode == 0:
            done.add(key)

    if len(done) >= len(TARGETS) or time.monotonic() >= deadline:
        break
    time.sleep(poll_sec)
PY
