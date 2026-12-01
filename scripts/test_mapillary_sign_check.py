#!/usr/bin/env python3
"""Offline unit tests for scripts/mapillary_sign_check.py (no network, no Mapillary data, no duckdb)."""

import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mapillary_sign_check as m  # noqa: E402

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
RECENT = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
OLD = int(datetime(2019, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
LAT = 36.75
# An east-west street in two pieces (A then B, digitised west to east) and a north-south cross street C
SEGMENTS = {
    "A": {"coords": [(-119.800, LAT), (-119.790, LAT)], "name": "SHAW AVE", "speed_mph": 35, "one_way": "B"},
    "B": {"coords": [(-119.790, LAT), (-119.780, LAT)], "name": "SHAW AVE", "speed_mph": None, "one_way": None},
    "C": {"coords": [(-119.790, LAT - 0.005), (-119.790, LAT - 0.0005)], "name": "FIRST ST",
          "speed_mph": 25, "one_way": "B"},
}
DLAT = 5 / 110540.0   # 5 m north/south


def sign(sid, value, lon, lat, facing, last_seen=RECENT):
    kind, mph = m.parse_sign(value)
    return {"id": sid, "value": value, "kind": kind, "mph": mph, "lon": lon, "lat": lat,
            "facing": facing, "last_seen": last_seen}


class SignCheckTests(unittest.TestCase):
    def setUp(self):
        self.index = m.GridIndex(SEGMENTS)
        self.graph = m.build_graph(SEGMENTS)

    def snap(self, s):
        s["snap"] = m.snap_sign(s, SEGMENTS, self.index)
        return s["snap"]

    def test_parse_sign(self):
        self.assertEqual(m.parse_sign("regulatory--maximum-speed-limit-45--g3"), ("speed", 45))
        self.assertEqual(m.parse_sign("regulatory--stop--g1"), ("stop", None))
        self.assertEqual(m.parse_sign("regulatory--no-left-turn--g2"), ("no_left", None))
        self.assertEqual(m.parse_sign("object--fire-hydrant"), ("hydrant", None))
        self.assertEqual(m.parse_sign("information--parking--g1"), (None, None))

    def test_facing_picks_direction(self):
        # a sign facing west is read by eastbound traffic: FT on a west-to-east segment
        self.assertEqual(self.snap(sign(1, "regulatory--stop--g1", -119.795, LAT - DLAT, 270))["direction"], "FT")
        self.assertEqual(self.snap(sign(2, "regulatory--stop--g1", -119.795, LAT + DLAT, 90))["direction"], "TF")

    def test_facing_across_the_road_is_rejected(self):
        self.assertEqual(self.snap(sign(3, "regulatory--stop--g1", -119.795, LAT - DLAT, 0))["reason"],
                         "no_segment_matching_facing")

    def test_side_of_road_without_facing(self):
        # right-hand traffic: south of an eastbound line is its right side
        self.assertEqual(self.snap(sign(4, "regulatory--stop--g1", -119.795, LAT - DLAT, None))["direction"], "FT")
        self.assertEqual(self.snap(sign(5, "regulatory--stop--g1", -119.795, LAT + DLAT, None))["direction"], "TF")

    def test_too_far(self):
        self.assertTrue(self.snap(sign(6, "regulatory--stop--g1", -119.795, LAT + 0.001, 270))["reason"]
                        .startswith("no_segment_within"))

    def test_intersection_approach(self):
        snap = self.snap(sign(7, "regulatory--stop--g1", -119.7902, LAT - DLAT, 270))
        self.assertEqual((snap["segment_id"], snap["at_node"]), ("A", "end"))

    def test_speed_propagates_along_same_name(self):
        self.assertEqual(m.propagate_speed("A", "FT", SEGMENTS, self.graph, set()), [("A", "FT"), ("B", "FT")])
        self.assertEqual(m.propagate_speed("A", "FT", SEGMENTS, self.graph, {("B", "FT")}), [("A", "FT")])

    def test_findings(self):
        signs = [sign(10, "regulatory--maximum-speed-limit-45--g3", -119.799, LAT - DLAT, 270),
                 sign(11, "regulatory--no-entry--g1", -119.785, LAT + DLAT, 90),
                 sign(12, "regulatory--stop--g1", -119.7902, LAT - DLAT, 270),
                 sign(13, "regulatory--maximum-speed-limit-25--g3", -119.799, LAT + DLAT, 90, OLD)]
        for s in signs:
            self.snap(s)
        got = {(f["finding"], f["segment_id"]): f for f in m.findings_for(signs, SEGMENTS, self.graph, NOW)}
        self.assertEqual(got[("speed_differs", "A")]["sign_suggests"], 45)
        self.assertIn(("speed_missing", "B"), got)
        # a no-entry sign read by westbound (TF) traffic leaves FT as the open direction
        self.assertEqual(got[("one_way_conflict", "B")]["sign_suggests"], "FT")
        self.assertIn(("control_candidate", "A"), got)
        self.assertEqual(sum(1 for k in got if k[0].startswith("speed")), 2)   # the stale 25 mph sign is ignored

    def test_stale(self):
        self.assertTrue(m.is_stale(OLD, NOW))
        self.assertFalse(m.is_stale(RECENT, NOW))
        self.assertTrue(m.is_stale(None, NOW))


if __name__ == "__main__":
    unittest.main()
