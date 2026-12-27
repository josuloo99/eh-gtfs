#!/usr/bin/env python3
"""Build feeds/sncf_shapes.json from SNCF's Réseau Ferré National line geometry.

    python3 tools/make_sncf_shapes.py

The SNCF GTFS export has no shapes.txt, so its lines and vehicles would otherwise be drawn as straight lines
between stations. This tool reads the SNCF open-data dataset "formes-des-lignes-du-rfn" (LineStrings of the
national rail network, https://data.sncf.com/explore/dataset/formes-des-lignes-du-rfn/), snaps the stops of
the imported data/db/sncf.sqlite to that network, routes each consecutive stop pair along the tracks and
stores one simplified polyline for every stop pattern, keyed like store.pattern_shape_key.

Run it once and commit the result; the app only reads feeds/sncf_shapes.json at import time. Re-run it when
SNCF changes the timetable's stop patterns (the importer attaches the shape matching each trip's stop list).
Only the Python standard library is used.
"""
import collections
import heapq
import json
import math
import os
import sqlite3
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from mugitu import paths  # noqa: E402
from mugitu.gtfs import store  # noqa: E402

LINES_URL = "https://data.sncf.com/api/explore/v2.1/catalog/datasets/formes-des-lignes-du-rfn/exports/geojson"
DB_PATH = os.path.join(store.DB_DIR, "sncf.sqlite")
OUT_PATH = os.path.join(paths.FEEDS_DIR, "sncf_shapes.json")
UA = {"User-Agent": "mugitu/1.0 (personal use; one-off rail shape generation)"}
TOLERANCE_M = 12.0
LINK_M = 300.0       # connect track vertices of different lines closer than this (junctions, parallel tracks)
SNAP_M = 1200.0      # a stop may snap to any track vertex within this radius


def hav(a, b):
    la1, lo1 = a
    la2, lo2 = b
    h = math.sin(math.radians(la2 - la1) / 2) ** 2 + math.cos(math.radians(la1)) * math.cos(math.radians(la2)) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    return 2 * 6371000.0 * math.asin(math.sqrt(h))


def simplify(pts, tol):
    """Douglas-Peucker on (lat, lon) points; tol in metres."""
    if len(pts) < 3:
        return pts
    k = math.cos(math.radians(pts[0][0]))
    xy = [(p[1] * 111320.0 * k, p[0] * 110540.0) for p in pts]
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        ax, ay = xy[i]
        bx, by = xy[j]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        best, at = -1.0, None
        for m in range(i + 1, j):
            px, py = xy[m]
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
            d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > best:
                best, at = d, m
        if best > tol:
            keep[at] = True
            stack += [(i, at), (at, j)]
    return [p for p, kp in zip(pts, keep) if kp]


def build_graph(features):
    coord_to_node, coords, adj, node_feats = {}, [], [], []

    def node(lat, lon, fid):
        key = (round(lat, 5), round(lon, 5))
        i = coord_to_node.get(key)
        if i is None:
            i = len(coords)
            coord_to_node[key] = i
            coords.append(key)
            adj.append([])
            node_feats.append(set())
        node_feats[i].add(fid)
        return i

    def add_edge(a, b, w=None):
        if a == b:
            return
        if w is None:
            w = hav(coords[a], coords[b])
        adj[a].append((b, w))
        adj[b].append((a, w))

    nfeat = 0
    for f in features:
        g = f.get("geometry") or {}
        if g.get("type") != "LineString":
            continue
        ns = [node(p[1], p[0], nfeat) for p in g["coordinates"]]
        nfeat += 1
        for a, b in zip(ns, ns[1:]):
            add_edge(a, b)

    cell = 0.003
    grid = collections.defaultdict(list)
    for i, (lat, lon) in enumerate(coords):
        grid[(math.floor(lat / cell), math.floor(lon / cell))].append(i)

    def nearby(lat, lon, radius_m):
        dlat = radius_m / 110540.0
        dlon = radius_m / (111320.0 * max(math.cos(math.radians(lat)), 0.1))
        i0, i1 = math.floor((lat - dlat) / cell), math.floor((lat + dlat) / cell)
        j0, j1 = math.floor((lon - dlon) / cell), math.floor((lon + dlon) / cell)
        out = []
        for i in range(i0, i1 + 1):
            for j in range(j0, j1 + 1):
                for n in grid.get((i, j), ()):
                    d = hav((lat, lon), coords[n])
                    if d <= radius_m:
                        out.append((d, n))
        out.sort()
        return out

    links = 0
    for u, (lat, lon) in enumerate(coords):
        fu = node_feats[u]
        for d, n in nearby(lat, lon, LINK_M):
            if n == u or (node_feats[n] & fu):
                continue
            if all(b != n for b, _ in adj[u]):
                add_edge(u, n, d)
                links += 1
            break
    return coords, adj, nearby, nfeat, links


def main():
    if not os.path.exists(DB_PATH):
        sys.exit("SNCF has not been imported yet: start the server once, then run this tool")
    print("downloading SNCF RFN line geometry", flush=True)
    req = urllib.request.Request(LINES_URL, headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r:
        features = json.loads(r.read()).get("features") or []
    t0 = time.time()
    coords, adj, nearby, nfeat, links = build_graph(features)
    print("graph: %d lines, %d points, %d junction links (%.1fs)" % (nfeat, len(coords), links, time.time() - t0), flush=True)

    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    stops = {r["stop_id"]: (r["name"] or r["stop_id"], r["lat"], r["lon"])
             for r in db.execute("SELECT stop_id, name, lat, lon FROM stops") if r["lat"] is not None}
    cand = {sid: nearby(lat, lon, SNAP_M)[:8] for sid, (_, lat, lon) in stops.items()}
    given = {sid for sid, c in cand.items() if c}
    if len(given) < len(stops):
        print("warning: %d stops have no railway within %d m" % (len(stops) - len(given), SNAP_M))

    pair_cache = {}

    def route_pair(a, b):
        key = (a, b)
        if key in pair_cache:
            return pair_cache[key]
        if not cand[a] or not cand[b]:
            raise RuntimeError("no track near stop %s or %s" % (stops[a][0], stops[b][0]))
        targets = {n: d for d, n in cand[b]}
        endpoints = set(targets)
        dist, prev, pq = {}, {}, []
        for d, n in cand[a]:
            if d < dist.get(n, 1e30):
                dist[n] = d
                prev[n] = None
                heapq.heappush(pq, (d, n))
        goal = None
        while pq:
            du, u = heapq.heappop(pq)
            if du != dist.get(u):
                continue
            if u in endpoints:
                goal = u
                break
            for v, w in adj[u]:
                nd = du + w
                if nd < dist.get(v, 1e30):
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(pq, (nd, v))
        if goal is None:
            raise RuntimeError("no rail path between %s and %s" % (stops[a][0], stops[b][0]))
        path, u = [], goal
        while u is not None:
            path.append(coords[u])
            u = prev[u]
        path.reverse()
        pair_cache[key] = path
        pair_cache[(b, a)] = list(reversed(path))
        return path

    patterns = {}
    for row in db.execute("SELECT tix FROM trips"):
        sts = tuple(r[0] for r in db.execute("SELECT stop_id FROM stop_times WHERE tix=? ORDER BY seq", (row["tix"],)))
        if len(sts) >= 2:
            patterns.setdefault(store.pattern_shape_key(sts), sts)

    shapes, missing = {}, 0
    for key, sts in patterns.items():
        pts = []
        try:
            for a, b in zip(sts, sts[1:]):
                leg = route_pair(a, b)
                seg = [(stops[a][1], stops[a][2])] + leg + [(stops[b][1], stops[b][2])]
                pts += seg[1:] if pts and pts[-1] == seg[0] else seg
        except RuntimeError as e:
            print("warning: %s" % e)
            missing += 1
            continue
        simple = simplify(pts, TOLERANCE_M)
        shapes[key] = [[round(lat, 5), round(lon, 5)] for lat, lon in simple]

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write('{"source": "%s", "tolerance_m": %s, "generated": "%s", "shapes": {\n'
                % (LINES_URL, TOLERANCE_M, time.strftime("%Y-%m-%d")))
        f.write(",\n".join('"%s": %s' % (k, json.dumps(v, separators=(",", ":"))) for k, v in sorted(shapes.items())))
        f.write("\n}}\n")
    print("wrote %s: %d/%d patterns, %d points (%.1fs)"
          % (OUT_PATH, len(shapes), len(patterns), sum(len(v) for v in shapes.values()), time.time() - t0))


if __name__ == "__main__":
    main()
