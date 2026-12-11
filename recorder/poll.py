"""Poll the Dutch national charger feed (DOT-NL, run by NDW) and record changes.

What it keeps:
  * every fast charger in the Netherlands (50 kW or more, or DC), which covers motorway stops
  * every charger inside Amsterdam
Only changes in the number of free connectors are written, so storage stays small.

Needs one environment variable: DATABASE_URL (Supabase "Session pooler" connection string).
"""
from __future__ import annotations

import os
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import psycopg
import requests

API_URL = os.environ.get(
    "DOTNL_URL",
    "https://dotnl.ndw.nu/api/rest/geojson/dynamic-road-status/charge-point-data/v1/features",
)
FEATURE_CAP = 1000            # API returns at most this many features per request
MAX_REQ_PER_SEC = 5           # API limit is 10/s; stay well under it
WORKERS = 4
NL_BBOX = (3.2, 50.7, 7.3, 53.6)          # min_lon, min_lat, max_lon, max_lat
AMSTERDAM_BBOX = (4.72, 52.27, 5.08, 52.43)
FAST_POWER_W = 50_000


# ---------------------------------------------------------------- fetching
class RateLimiter:
    def __init__(self, per_sec: float):
        self.interval = 1.0 / per_sec
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            delay = self.next_at - now
            self.next_at = max(now, self.next_at) + self.interval
        if delay > 0:
            time.sleep(delay)


class Fetcher:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "charger-availability-recorder/1.0"
        self.limiter = RateLimiter(MAX_REQ_PER_SEC)
        self.requests = 0
        self.failed_tiles = 0
        self.count_lock = threading.Lock()

    def tile(self, bbox):
        """Returns the features in bbox, or None if the tile kept failing."""
        params = {"bbox": ",".join(f"{v:.6f}" for v in bbox)}
        problem = ""
        for attempt in range(6):
            self.limiter.wait()
            with self.count_lock:
                self.requests += 1
            try:
                r = self.session.get(API_URL, params=params, timeout=60)
                if r.status_code == 200:
                    return r.json().get("features") or []
                problem = f"HTTP {r.status_code}: {r.text[:200]!r}"
            except (requests.RequestException, ValueError) as e:
                problem = repr(e)[:200]
            time.sleep(min(30, 2 ** attempt))
        print(f"tile {bbox} failed: {problem}", flush=True)
        with self.count_lock:
            self.failed_tiles += 1
        return None


def split(bbox):
    x0, y0, x1, y1 = bbox
    xm, ym = (x0 + x1) / 2, (y0 + y1) / 2
    return [(x0, y0, xm, ym), (xm, y0, x1, ym), (x0, ym, xm, y1), (xm, ym, x1, y1)]


def initial_tiles():
    """1x1 degree grid over the Netherlands (the API's maximum area)."""
    x0, y0, x1, y1 = NL_BBOX
    tiles, y = [], y0
    while y < y1:
        x = x0
        while x < x1:
            tiles.append((round(x, 6), round(y, 6), round(min(x + 1, x1), 6), round(min(y + 1, y1), 6)))
            x += 1
        y += 1
    return tiles


def scan(fetcher: Fetcher, tiles):
    """Fetch all tiles; any tile that hits the cap is split into 4 and fetched again.
    Returns (features by id, final leaf tiles with counts)."""
    features: dict[str, dict] = {}
    leaves: list[tuple] = []
    pending = list(tiles)
    with ThreadPoolExecutor(WORKERS) as pool:
        while pending:
            results = list(pool.map(fetcher.tile, pending))
            next_round = []
            for bbox, feats in zip(pending, results):
                if feats is None:          # keep the tile for next time, skip it this run
                    leaves.append((bbox, None))
                    continue
                if len(feats) >= FEATURE_CAP and (bbox[2] - bbox[0]) > 0.002:
                    next_round.extend(split(bbox))
                    continue
                leaves.append((bbox, len(feats)))
                for f in feats:
                    if f.get("id"):
                        features[f["id"]] = f
            pending = next_round
    return features, leaves


# ---------------------------------------------------------------- parsing
def in_box(lon, lat, box):
    return box[0] <= lon <= box[2] and box[1] <= lat <= box[3]


def parse_time(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def to_records(features: dict[str, dict]):
    """Keep fast chargers and Amsterdam chargers. Returns (chargers, groups)."""
    chargers, groups = [], []
    for fid, f in features.items():
        try:
            lon, lat = f["geometry"]["coordinates"][:2]
        except (KeyError, TypeError, ValueError):
            continue
        p = f.get("properties") or {}
        avails = p.get("availabilities") or []
        max_power = max((a.get("power_max") or 0 for a in avails), default=0)
        has_dc = any((a.get("power_type") or "").upper() == "DC" for a in avails)
        is_fast = has_dc or max_power >= FAST_POWER_W
        in_ams = in_box(lon, lat, AMSTERDAM_BBOX)
        if not (is_fast or in_ams):
            continue
        chargers.append({
            "id": fid, "cpo_id": p.get("cpo_id"), "operator_name": p.get("operator_name"),
            "owner_name": p.get("owner_name"), "address": p.get("address"),
            "lat": lat, "lon": lon, "country": p.get("country"),
            "max_power_kw": max_power / 1000 if max_power else None,
            "has_dc": has_dc, "in_amsterdam": in_ams, "is_fast": is_fast,
        })
        src_updated = parse_time(p.get("last_updated"))
        seen = set()
        for a in avails:
            key = (fid, a.get("connector_type") or "", a.get("connector_format") or "",
                   a.get("power_type") or "", float(a.get("power_max") or 0))
            if key in seen:      # same connector kind listed twice: add them up
                g = next(g for g in groups if g["key"] == key)
                g["available"] += int(a.get("available") or 0)
                g["total"] += int(a.get("total") or 0)
                continue
            seen.add(key)
            groups.append({"key": key, "available": int(a.get("available") or 0),
                           "total": int(a.get("total") or 0), "source_updated_at": src_updated})
    return chargers, groups


# ---------------------------------------------------------------- storing
def load_tiles(cur):
    cur.execute("select min_lon, min_lat, max_lon, max_lat from scan_tiles")
    return [tuple(r) for r in cur.fetchall()]


def save_tiles(cur, leaves):
    cur.execute("delete from scan_tiles")
    cur.executemany(
        "insert into scan_tiles values (%s,%s,%s,%s,%s) on conflict do nothing",
        [(*b, n) for b, n in leaves],
    )


def store(conn, chargers, groups, now):
    with conn.cursor() as cur:
        # chargers: insert new, refresh details and last_seen
        cur.execute("create temp table tmp_chargers (like chargers including defaults) on commit drop")
        cols = ["id", "cpo_id", "operator_name", "owner_name", "address", "lat", "lon", "country",
                "max_power_kw", "has_dc", "in_amsterdam", "is_fast"]
        with cur.copy(f"copy tmp_chargers ({','.join(cols)}) from stdin") as cp:
            for c in chargers:
                cp.write_row([c[k] for k in cols])
        cur.execute(f"""
            insert into chargers ({','.join(cols)}, first_seen, last_seen)
            select {','.join(cols)}, %(now)s, %(now)s from tmp_chargers
            on conflict (id) do update set
              {', '.join(f'{k} = excluded.{k}' for k in cols[1:])},
              last_seen = excluded.last_seen
        """, {"now": now})

        # connector groups: make sure each exists, get ids
        cur.execute("""create temp table tmp_groups (
            charger_id text, connector_type text, connector_format text, power_type text,
            power_max_w real, available smallint, total smallint, source_updated_at timestamptz
        ) on commit drop""")
        with cur.copy("copy tmp_groups from stdin") as cp:
            for g in groups:
                cp.write_row([*g["key"], g["available"], g["total"], g["source_updated_at"]])
        cur.execute("""
            insert into connector_groups (charger_id, connector_type, connector_format, power_type, power_max_w, total)
            select charger_id, connector_type, connector_format, power_type, power_max_w, total from tmp_groups
            on conflict (charger_id, connector_type, connector_format, power_type, power_max_w)
            do update set total = excluded.total
        """)

        # changes since last time -> events
        cur.execute("""
            with cur_state as (
              select g.id as group_id, t.available, t.total, t.source_updated_at
              from tmp_groups t
              join connector_groups g using (charger_id, connector_type, connector_format, power_type, power_max_w)
            ), changed as (
              select c.* from cur_state c
              left join latest_state s using (group_id)
              where s.group_id is null or s.available <> c.available or s.total <> c.total
            ), ins as (
              insert into availability_events (group_id, observed_at, available, total, source_updated_at)
              select group_id, %(now)s, available, total, source_updated_at from changed
              on conflict do nothing
              returning 1
            ), upd as (
              insert into latest_state (group_id, available, total, observed_at, changed_at, source_updated_at)
              select c.group_id, c.available, c.total, %(now)s,
                     case when s.group_id is null or s.available <> c.available or s.total <> c.total
                          then %(now)s else s.changed_at end,
                     c.source_updated_at
              from cur_state c left join latest_state s using (group_id)
              on conflict (group_id) do update set
                available = excluded.available, total = excluded.total,
                observed_at = excluded.observed_at, changed_at = excluded.changed_at,
                source_updated_at = excluded.source_updated_at
              returning 1
            )
            select (select count(*) from ins), (select count(*) from upd)
        """, {"now": now})
        events, tracked = cur.fetchone()
    return events, tracked


def poll_once():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        sys.exit("DATABASE_URL is not set. Add it as a GitHub secret (see SETUP.md).")
    started = datetime.now(timezone.utc)
    fetcher = Fetcher()
    with psycopg.connect(db_url, autocommit=False, prepare_threshold=None) as conn:
        with conn.cursor() as cur:
            cur.execute("insert into poll_runs (started_at) values (%s) returning id", (started,))
            run_id = cur.fetchone()[0]
            tiles = load_tiles(cur)
        conn.commit()
        try:
            rescan = not tiles or started.hour == 3 and started.minute < 10   # re-plan tiles daily
            features, leaves = scan(fetcher, initial_tiles() if rescan else tiles)
            if len(features) == 0:
                raise RuntimeError("feed returned no chargers at all")
            if fetcher.failed_tiles > max(3, len(leaves) // 10):
                raise RuntimeError(f"{fetcher.failed_tiles} of {len(leaves)} tiles failed")
            chargers, groups = to_records(features)
            events, tracked = store(conn, chargers, groups, started)
            with conn.cursor() as cur:
                if rescan or len(leaves) != len(tiles):
                    save_tiles(cur, leaves)
                cur.execute("""update poll_runs set finished_at = now(), ok = true, requests = %s,
                               features_seen = %s, groups_tracked = %s, events_written = %s, error = %s where id = %s""",
                            (fetcher.requests, len(features), tracked, events,
                             f"{fetcher.failed_tiles} tiles skipped" if fetcher.failed_tiles else None, run_id))
            conn.commit()
            print(f"ok: {fetcher.requests} requests, {fetcher.failed_tiles} failed tiles, {len(features)} locations in NL, "
                  f"{len(chargers)} tracked locations, {tracked} connector groups, {events} changes written")
        except Exception as e:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("update poll_runs set finished_at = now(), ok = false, requests = %s, error = %s where id = %s",
                            (fetcher.requests, repr(e)[:500], run_id))
            conn.commit()
            raise


def main():
    """Without arguments: poll once. With --loop-minutes N: poll every --every minutes for N minutes
    (GitHub's own schedule is unreliable, so the workflow runs one long loop and then restarts itself)."""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop-minutes", type=float, default=0)
    ap.add_argument("--every", type=float, default=10)
    args = ap.parse_args()
    if not args.loop_minutes:
        poll_once()
        return
    end = time.time() + args.loop_minutes * 60
    period = args.every * 60
    failures = 0
    while True:
        try:
            poll_once()
            failures = 0
        except Exception as e:          # one bad poll should not stop the loop
            failures += 1
            print(f"poll failed: {e!r}", flush=True)
            if failures >= 6:
                raise
        nxt = (time.time() // period + 1) * period      # next 10-minute mark on the clock
        if nxt >= end:
            break
        time.sleep(max(0, nxt - time.time()))


if __name__ == "__main__":
    main()
