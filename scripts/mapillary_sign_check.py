#!/usr/bin/env python3
"""
mapillary_sign_check.py
Internal Fresno County check of road attributes against Mapillary's detected signs.
Plan and licence rules: docs/research/mapillary-fresno-sign-check.md

PRIVATE OUTPUT ONLY. Mapillary's detections carry no open licence, so this script:
  - writes only under data/private/ (git-ignored), never to data/output, R2, PMTiles or the hub apps
  - refuses to run in CI (GITHUB_ACTIONS), and is not called by run_pilot.py
  - produces a review list for staff, never edits SpeedLimit / OneWay and never feeds CAD routing

Usage (on a machine that can reach graph.mapillary.com, after scripts/fetch_pilot_data.py):
    export MAPILLARY_TOKEN='MLY|...'     # a client token registered for this check
    python scripts/mapillary_sign_check.py --county Fresno

Outputs in data/private/mapillary_sign_check/:
    findings.csv, findings.geojson   one row per finding, with a Mapillary viewer link
    signs.csv                        every fetched sign with where it snapped (or why it didn't)
    tiles/                           raw API responses, so a re-run doesn't re-fetch
"""

import argparse
import csv
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRIVATE_DIR = os.path.join(BASE_DIR, "data", "private", "mapillary_sign_check")
CENTERLINES = os.path.join(BASE_DIR, "data", "cache", "oa_centerlines.parquet")
CITY_LIMITS = os.path.join(BASE_DIR, "data", "cache", "county_city_limits.parquet")

GRAPH_URL = "https://graph.mapillary.com/map_features"
FIELDS = "id,object_value,geometry,aligned_direction,first_seen_at,last_seen_at"
OBJECT_VALUES = [
    "regulatory--stop--g1", "regulatory--yield--g1", "regulatory--no-entry--g1",
    "regulatory--one-way-left--g1", "regulatory--one-way-right--g1", "regulatory--one-way-straight--g1",
    "regulatory--no-left-turn--g1", "regulatory--no-right-turn--g1", "regulatory--no-u-turn--g1",
    "regulatory--no-left-turn--g2", "regulatory--no-right-turn--g2", "regulatory--no-u-turn--g2",
    "complementary--all-way--g1",
    "object--fire-hydrant", "object--traffic-light--general-upright", "object--traffic-light--general-horizontal",
] + [f"regulatory--maximum-speed-limit-{v}--g{g}" for v in range(5, 80, 5) for g in (1, 2, 3)]
API_CAP = 2000       # map_features returns at most this many per bbox: split the tile when hit
Z = 14

SNAP_M = 20.0        # candidate segments within this distance
BEARING_TOL = 30.0   # sign's travel bearing vs segment bearing
NODE_M = 30.0        # a sign this close to a segment end governs that intersection approach
STALE_YEARS = 5
PROPAGATE_M = 2000.0 # carry a posted speed at most this far along same-named segments


# --------------------------------------------------------------------------- signs

def parse_sign(value):
    """Mapillary object_value -> (kind, mph or None). Unknown values -> (None, None)."""
    v = value or ""
    m = re.match(r"regulatory--maximum-speed-limit-(\d+)--", v)
    if m:
        return "speed", int(m.group(1))
    for key, kind in (("regulatory--stop--", "stop"), ("regulatory--yield--", "yield"),
                      ("regulatory--no-entry--", "no_entry"), ("regulatory--one-way-", "one_way"),
                      ("regulatory--no-left-turn", "no_left"), ("regulatory--no-right-turn", "no_right"),
                      ("regulatory--no-u-turn", "no_u"), ("complementary--all-way", "all_way"),
                      ("object--fire-hydrant", "hydrant"), ("object--traffic-light", "signal")):
        if v.startswith(key):
            return kind, None
    return None, None


def is_stale(last_seen_ms, now=None, years=STALE_YEARS):
    if not last_seen_ms:
        return True
    now = now or datetime.now(timezone.utc)
    seen = datetime.fromtimestamp(last_seen_ms / 1000, timezone.utc)
    return (now - seen).days > 365.25 * years


# --------------------------------------------------------------------------- geometry

def to_xy(lon, lat, lon0, lat0):
    """Local metres around (lon0, lat0); good to well under 1 m at snapping distances."""
    return ((lon - lon0) * 111320.0 * math.cos(math.radians(lat0)), (lat - lat0) * 110540.0)


def bearing(x1, y1, x2, y2):
    """Compass bearing in degrees (0 = north, 90 = east) from point 1 to point 2."""
    return math.degrees(math.atan2(x2 - x1, y2 - y1)) % 360


def angle_diff(a, b):
    return abs((a - b + 180) % 360 - 180)


def nearest_on_line(px, py, coords):
    """(distance, bearing of the piece, index of the piece, fraction along the line, side) for point vs
    a projected linestring. side is +1 when the point is right of the digitised direction."""
    best = None
    total = sum(math.dist(coords[i], coords[i + 1]) for i in range(len(coords) - 1)) or 1.0
    run = 0.0
    for i in range(len(coords) - 1):
        (x1, y1), (x2, y2) = coords[i], coords[i + 1]
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L2))
        qx, qy = x1 + t * dx, y1 + t * dy
        d = math.hypot(px - qx, py - qy)
        if best is None or d < best[0]:
            cross = dx * (py - y1) - dy * (px - x1)   # > 0 means left of the direction
            best = (d, bearing(x1, y1, x2, y2), i, (run + t * math.sqrt(L2)) / total, -1 if cross > 0 else 1)
        run += math.sqrt(L2)
    return best


def snap_sign(sign, segments, index):
    """Pick the segment and direction a sign governs.
    sign: dict lon, lat, facing (degrees or None). segments: id -> dict coords (lon/lat list).
    Returns dict(segment_id, direction FT|TF, distance_m, at_node start|end|None, method) or dict(reason=...)."""
    lon0, lat0 = sign["lon"], sign["lat"]
    travel = None if sign.get("facing") is None else (sign["facing"] + 180) % 360
    cands, near_any = [], False
    for sid in index.near(lon0, lat0):
        seg = segments[sid]
        xy = [to_xy(lon, lat, lon0, lat0) for lon, lat in seg["coords"]]
        d, seg_brg, _, frac, side = nearest_on_line(0.0, 0.0, xy)
        if d > SNAP_M:
            continue
        near_any = True
        if travel is not None:
            if angle_diff(seg_brg, travel) <= BEARING_TOL:
                direction, method = "FT", "facing"
            elif angle_diff((seg_brg + 180) % 360, travel) <= BEARING_TOL:
                direction, method = "TF", "facing"
            else:
                continue
        else:   # right-hand traffic: a sign on the right of the digitised direction governs FT
            direction, method = ("FT" if side > 0 else "TF"), "side_of_road"
        length = sum(math.dist(xy[i], xy[i + 1]) for i in range(len(xy) - 1))
        dist_start, dist_end = frac * length, (1 - frac) * length
        # the approach a sign controls is the end the governed traffic drives towards
        ahead = dist_end if direction == "FT" else dist_start
        at_node = ("end" if direction == "FT" else "start") if ahead <= NODE_M else None
        cands.append((d, sid, direction, at_node, method))
    if not cands:
        return {"reason": "no_segment_matching_facing" if near_any else "no_segment_within_%dm" % SNAP_M}
    cands.sort()
    if len(cands) > 1 and abs(cands[0][0] - cands[1][0]) < 1.0 and cands[0][1] != cands[1][1]:
        return {"reason": "ambiguous_tie"}
    d, sid, direction, at_node, method = cands[0]
    return {"segment_id": sid, "direction": direction, "distance_m": round(d, 1), "at_node": at_node, "method": method}


class GridIndex:
    """Segments by 0.005 degree cells (~450 m): enough for 20 m snapping without a spatial library."""
    CELL = 0.005

    def __init__(self, segments):
        self.cells = defaultdict(set)
        for sid, seg in segments.items():
            lons = [c[0] for c in seg["coords"]]
            lats = [c[1] for c in seg["coords"]]
            for cx in range(int(min(lons) // self.CELL), int(max(lons) // self.CELL) + 1):
                for cy in range(int(min(lats) // self.CELL), int(max(lats) // self.CELL) + 1):
                    self.cells[(cx, cy)].add(sid)

    def near(self, lon, lat):
        cx, cy = int(lon // self.CELL), int(lat // self.CELL)
        out = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                out |= self.cells.get((cx + dx, cy + dy), set())
        return out


# --------------------------------------------------------------------------- inference

def node_key(lon, lat):
    return (round(lon, 6), round(lat, 6))


def build_graph(segments):
    """node -> list of (segment_id, which end) for walking along routes."""
    g = defaultdict(list)
    for sid, seg in segments.items():
        g[node_key(*seg["coords"][0])].append((sid, "start"))
        g[node_key(*seg["coords"][-1])].append((sid, "end"))
    return g


def seg_length_m(seg):
    c = seg["coords"]
    lon0, lat0 = c[0]
    xy = [to_xy(lon, lat, lon0, lat0) for lon, lat in c]
    return sum(math.dist(xy[i], xy[i + 1]) for i in range(len(xy) - 1))


def propagate_speed(start_sid, direction, segments, graph, posted, limit_m=PROPAGATE_M):
    """Segments (id, direction) a posted speed covers: the snapped one, then onward while exactly one
    continuing segment has the same name, until another posted speed sign or limit_m.
    posted: set of (segment_id, direction) carrying their own speed sign."""
    out = [(start_sid, direction)]
    sid, d, walked, seen = start_sid, direction, seg_length_m(segments[start_sid]), {start_sid}
    while walked < limit_m:
        seg = segments[sid]
        exit_pt = seg["coords"][-1] if d == "FT" else seg["coords"][0]
        nxt = [(s, end) for s, end in graph[node_key(*exit_pt)]
               if s not in seen and segments[s].get("name") and segments[s].get("name") == seg.get("name")]
        if len(nxt) != 1:
            break
        s, end = nxt[0]
        nd = "FT" if end == "start" else "TF"
        if (s, nd) in posted:
            break
        out.append((s, nd))
        seen.add(s)
        walked += seg_length_m(segments[s])
        sid, d = s, nd
    return out


def findings_for(signs, segments, graph, now=None):
    """signs: list of dicts (id, kind, mph, lon, lat, last_seen, snap). Returns finding dicts."""
    out = []
    live = [s for s in signs if "segment_id" in s["snap"] and not is_stale(s["last_seen"], now)]
    posted = {(s["snap"]["segment_id"], s["snap"]["direction"]) for s in live if s["kind"] == "speed"}
    speed_claims = defaultdict(list)   # (segment, direction) -> [(mph, sign)]
    for s in live:
        if s["kind"] == "speed":
            for sid, d in propagate_speed(s["snap"]["segment_id"], s["snap"]["direction"], segments, graph, posted):
                speed_claims[(sid, d)].append((s["mph"], s))
    for (sid, d), claims in speed_claims.items():
        seg = segments[sid]
        values = Counter(m for m, _ in claims)
        mph, _ = values.most_common(1)[0]
        sign = max((c for c in claims if c[0] == mph), key=lambda c: c[1]["last_seen"])[1]
        if len(values) > 1:
            out.append(_f("speed_signs_disagree", sign, sid, d, seg.get("speed_mph"), "/".join(map(str, sorted(values)))))
        elif seg.get("speed_mph") is None:
            out.append(_f("speed_missing", sign, sid, d, None, mph))
        elif seg["speed_mph"] != mph:
            out.append(_f("speed_differs", sign, sid, d, seg["speed_mph"], mph))
    for s in live:
        sid, d = s["snap"]["segment_id"], s["snap"]["direction"]
        seg = segments[sid]
        layer = seg.get("one_way") or "B"
        if s["kind"] == "no_entry":
            # a no-entry sign faces the traffic it bars, so the open direction is the other one
            allowed = "TF" if d == "FT" else "FT"
            if layer != allowed:
                out.append(_f("one_way_conflict", s, sid, d, layer, allowed))
        elif s["kind"] == "one_way" and layer == "B":
            out.append(_f("one_way_missing", s, sid, d, layer, "one-way (check direction)"))
        elif s["kind"] in ("stop", "yield", "all_way") and s["snap"]["at_node"]:
            out.append(_f("control_candidate", s, sid, d, None, s["kind"]))
        elif s["kind"] in ("no_left", "no_right", "no_u") and s["snap"]["at_node"]:
            out.append(_f("turn_restriction_candidate", s, sid, d, None, s["kind"]))
    return out


def _f(kind, sign, sid, direction, layer_value, sign_value):
    return {"finding": kind, "segment_id": sid, "direction": direction,
            "layer_value": "" if layer_value is None else layer_value, "sign_suggests": sign_value,
            "sign_id": sign["id"], "object_value": sign.get("value", ""), "lon": sign["lon"], "lat": sign["lat"],
            "last_seen": _iso(sign["last_seen"]),
            "viewer": f"https://www.mapillary.com/app/?lat={sign['lat']}&lng={sign['lon']}&z=19&mapFeatureKey={sign['id']}"}


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat() if ms else ""


# --------------------------------------------------------------------------- I/O (needs duckdb + network)

def tile_bbox(x, y, z):
    n = 2 ** z
    lon1, lon2 = x / n * 360 - 180, (x + 1) / n * 360 - 180
    lat = lambda t: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * t / n))))
    return lon1, lat(y + 1), lon2, lat(y)


def tiles_for(segments, z=Z):
    n, out = 2 ** z, set()
    for seg in segments.values():
        for lon, lat in seg["coords"]:
            x = int((lon + 180) / 360 * n)
            y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
            out.add((x, y, z))
    return sorted(out)


def fetch_tile(x, y, z, token, tile_dir):
    """Map features in one tile; splits into four children while the API cap is hit."""
    path = os.path.join(tile_dir, f"{z}_{x}_{y}.json")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    w, s, e, n = tile_bbox(x, y, z)
    q = urllib.parse.urlencode({"access_token": token, "fields": FIELDS, "bbox": f"{w},{s},{e},{n}",
                                "object_values": ",".join(OBJECT_VALUES), "limit": API_CAP})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(f"{GRAPH_URL}?{q}", timeout=60) as r:
                data = json.load(r).get("data", [])
            break
        except Exception as ex:  # noqa: BLE001 - retried, then raised
            if attempt == 3:
                raise RuntimeError(f"Mapillary tile {z}/{x}/{y}: {ex}")
            time.sleep(2 ** attempt)
    if len(data) >= API_CAP and z < 18:
        data = [f for cx in (2 * x, 2 * x + 1) for cy in (2 * y, 2 * y + 1)
                for f in fetch_tile(cx, cy, z + 1, token, tile_dir)]
    with open(path, "w") as f:
        json.dump(data, f)
    return data


def load_segments(county):
    import duckdb
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial")
    rows = con.execute(f"""
        SELECT lower(county_name) || '-' || substr(md5(ST_AsHEXWKB(geom)), 1, 12) AS sid, upper(trim(name)),
               round(TRY_CAST(speed AS DOUBLE) / 1.609344)::INTEGER,
               CASE oneway WHEN 'yes' THEN 'FT' WHEN 'reverse' THEN 'TF' WHEN 'no' THEN 'B' END,
               ST_AsGeoJSON(geom)
        FROM read_parquet('{CENTERLINES}')
        WHERE county_name = ? AND ST_GeometryType(geom) IN ('LINESTRING', 'MULTILINESTRING')""", [county]).fetchall()
    segs = {}
    for sid, name, mph, oneway, gj in rows:
        g = json.loads(gj)
        parts = [g["coordinates"]] if g["type"] == "LineString" else g["coordinates"]
        for i, coords in enumerate(parts):
            if len(coords) >= 2:
                segs[sid if len(parts) == 1 else f"{sid}.{i}"] = {
                    "coords": [tuple(c[:2]) for c in coords], "name": name, "speed_mph": mph, "one_way": oneway}
    return segs


def write_outputs(signs, findings):
    os.makedirs(PRIVATE_DIR, exist_ok=True)
    with open(os.path.join(PRIVATE_DIR, "signs.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["sign_id", "object_value", "kind", "mph", "lon", "lat", "facing", "last_seen",
                    "segment_id", "direction", "distance_m", "at_node", "method", "unsnapped_reason"])
        for s in signs:
            sn = s["snap"]
            w.writerow([s["id"], s["value"], s["kind"], s["mph"] or "", s["lon"], s["lat"],
                        "" if s["facing"] is None else s["facing"], _iso(s["last_seen"]),
                        sn.get("segment_id", ""), sn.get("direction", ""), sn.get("distance_m", ""),
                        sn.get("at_node") or "", sn.get("method", ""), sn.get("reason", "")])
    cols = ["finding", "segment_id", "direction", "layer_value", "sign_suggests", "sign_id", "object_value",
            "lon", "lat", "last_seen", "viewer"]
    with open(os.path.join(PRIVATE_DIR, "findings.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(findings)
    with open(os.path.join(PRIVATE_DIR, "findings.geojson"), "w") as f:
        json.dump({"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
             "properties": {k: v for k, v in r.items() if k not in ("lon", "lat")}} for r in findings]}, f)


def findings_by_city(findings):
    """Counts per city, from the county's city-limits layer; '(unincorporated)' outside them."""
    try:
        import duckdb
        con = duckdb.connect()
        con.execute("INSTALL spatial; LOAD spatial")
        path = os.path.join(PRIVATE_DIR, "findings.csv")
        cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{CITY_LIMITS}')").fetchall()]
        name = next((c for c in cols if c.lower() in ("city_name", "cityname", "name", "city")), None)
        if not name:
            return {}
        return dict(con.execute(f"""
            SELECT coalesce(c."{name}", '(unincorporated)'), count(*)
            FROM read_csv_auto('{path}') f
            LEFT JOIN read_parquet('{CITY_LIMITS}') c ON ST_Contains(c.geom, ST_Point(f.lon, f.lat))
            GROUP BY 1 ORDER BY 2 DESC""").fetchall())
    except Exception as ex:  # noqa: BLE001 - the city breakdown is a convenience
        print(f"  (no city breakdown: {ex})")
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--county", default="Fresno", help="county_name in oa_centerlines.parquet")
    ap.add_argument("--max-tiles", type=int, default=0, help="stop after this many tiles (a quick trial)")
    args = ap.parse_args()

    if os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI"):
        sys.exit("mapillary_sign_check.py is private analysis and does not run in CI.")
    token = os.environ.get("MAPILLARY_TOKEN")
    if not token:
        sys.exit("Set MAPILLARY_TOKEN to a client token registered for this check.")
    if not os.path.exists(CENTERLINES):
        sys.exit(f"{CENTERLINES} missing: run scripts/fetch_pilot_data.py first.")

    segments = load_segments(args.county)
    print(f"[sign check] {len(segments):,} road segments in {args.county}")
    tiles = tiles_for(segments)
    if args.max_tiles:
        tiles = tiles[:args.max_tiles]
    tile_dir = os.path.join(PRIVATE_DIR, "tiles")
    os.makedirs(tile_dir, exist_ok=True)
    print(f"[sign check] fetching map features for {len(tiles):,} z{Z} tiles")
    with ThreadPoolExecutor(max_workers=4) as pool:
        feats = [f for batch in pool.map(lambda t: fetch_tile(*t, token, tile_dir), tiles) for f in batch]

    index, graph = GridIndex(segments), build_graph(segments)
    signs, seen = [], set()
    for f in feats:
        if f["id"] in seen:
            continue
        seen.add(f["id"])
        kind, mph = parse_sign(f.get("object_value"))
        if not kind:
            continue
        lon, lat = f["geometry"]["coordinates"][:2]
        sign = {"id": f["id"], "value": f["object_value"], "kind": kind, "mph": mph, "lon": lon, "lat": lat,
                "facing": f.get("aligned_direction"), "last_seen": f.get("last_seen_at")}
        sign["snap"] = ({"reason": "point_feature"} if kind in ("hydrant", "signal")
                        else snap_sign(sign, segments, index))
        signs.append(sign)

    findings = findings_for(signs, segments, graph)
    write_outputs(signs, findings)
    snapped = sum("segment_id" in s["snap"] for s in signs)
    print(f"[sign check] {len(signs):,} signs and features, {snapped:,} snapped to a segment")
    print("  unsnapped by reason:", dict(Counter(s["snap"]["reason"] for s in signs if "reason" in s["snap"])))
    print("  stale (last seen over %d years ago): %d" % (STALE_YEARS, sum(is_stale(s["last_seen"]) for s in signs)))
    print("  findings by type:", dict(Counter(f["finding"] for f in findings)))
    by_city = findings_by_city(findings)
    if by_city:
        print("  findings by city:", by_city)
    print(f"[sign check] review list: {os.path.join(PRIVATE_DIR, 'findings.csv')} (private: do not publish)")


if __name__ == "__main__":
    main()
