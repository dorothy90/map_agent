"""Generate synthetic wafer maps with WM-811K-like spatial fail patterns and append-load them into Oracle.

New rows: LOT_CD='SYN', LOT_ID='SYN'+4 chars, 25 wafers/lot, 4 lots/day over 30 days from 2026-10-18.
Existing rows are never touched; --replace deletes only LOT_CD='SYN'.

Usage:
  python scripts/gen_synthetic_maps.py [--seed 42] [--dry-run] [--replace]
"""
import argparse
import csv
import json
import math
import random
import string
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import oracledb

ROOT = Path(__file__).resolve().parents[1]
LABELS_CSV = ROOT / "data" / "synthetic_maps_labels.csv"
PREVIEW_PNG = ROOT / "data" / "synthetic_maps_preview.png"

LOT_CD = "SYN"
FAB_ID = "M14"
OPER = "PT1H TEST"
START_DAY = datetime(2026, 10, 18)
N_DAYS = 30
LOTS_PER_DAY = 4
WAFERS_PER_LOT = 25
NOVEL_FROM_DAY = 20  # 2026-11-07
NOVEL_PATTERNS = {"donut", "scratch-arc"}

DOMINANT_BIN = {
    "center": "C", "donut": "D", "edge-ring": "E", "edge-loc": "L", "loc": "K",
    "scratch": "S", "scratch-arc": "A", "random": "R", "near-full": "F",
}
LETTERS = string.ascii_uppercase

# Base daily mix (relative weights); edge-ring drifts upward, novel patterns gated by day.
BASE_WEIGHTS = {
    "none": 0.30, "center": 0.10, "edge-loc": 0.09, "loc": 0.10, "scratch": 0.08,
    "random": 0.06, "near-full": 0.03, "edge-ring+scratch": 0.03, "center+scratch": 0.03,
}
NOVEL_WEIGHTS = {"donut": 0.09, "scratch-arc": 0.07}


def load_env(path):
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


# ---------- pattern geometry (returns per-die fail probability for the pattern component) ----------

def polar(xy):
    dx, dy = xy[:, 0] - 30.0, xy[:, 1] - 30.0
    return np.hypot(dx, dy) / 30.0, np.arctan2(dy, dx)


def p_center(xy, rng):
    cx, cy = 30 + rng.normal(0, 2), 30 + rng.normal(0, 2)
    R = rng.uniform(0.18, 0.38) * 30
    d = np.hypot(xy[:, 0] - cx, xy[:, 1] - cy)
    return np.where(d < R, rng.uniform(0.75, 0.95), np.where(d < R * 1.25, 0.35, 0.0))


def p_donut(xy, rng):
    r, _ = polar(xy)
    r0, w = rng.uniform(0.35, 0.5), rng.uniform(0.13, 0.2)
    return np.where((r > r0) & (r < r0 + w), rng.uniform(0.75, 0.95), 0.0)


def p_edge_ring(xy, rng):
    r, _ = polar(xy)
    w = rng.uniform(0.08, 0.15)
    return np.where(r > 1 - w, rng.uniform(0.7, 0.95), 0.0)


def p_edge_loc(xy, rng):
    r, th = polar(xy)
    w, t0, half = rng.uniform(0.12, 0.22), rng.uniform(-math.pi, math.pi), math.radians(rng.uniform(20, 45))
    dth = np.abs((th - t0 + math.pi) % (2 * math.pi) - math.pi)
    return np.where((r > 1 - w) & (dth < half), rng.uniform(0.75, 0.95), 0.0)


def p_loc(xy, rng):
    rr, tt = rng.uniform(0.2, 0.65) * 30, rng.uniform(-math.pi, math.pi)
    cx, cy = 30 + rr * math.cos(tt), 30 + rr * math.sin(tt)
    a, b, rot = rng.uniform(3, 6), rng.uniform(2.5, 5), rng.uniform(0, math.pi)
    dx, dy = xy[:, 0] - cx, xy[:, 1] - cy
    u, v = dx * math.cos(rot) + dy * math.sin(rot), -dx * math.sin(rot) + dy * math.cos(rot)
    return np.where((u / a) ** 2 + (v / b) ** 2 < 1, rng.uniform(0.75, 0.95), 0.0)


def p_scratch(xy, rng):
    """Straight line segment, ~1-2 dies wide."""
    ang = rng.uniform(0, math.pi)
    ux, uy = math.cos(ang), math.sin(ang)
    off = rng.uniform(-12, 12)
    cx, cy = 30 - uy * off, 30 + ux * off
    half_len = rng.uniform(10, 24)
    s0 = rng.uniform(-6, 6)
    dx, dy = xy[:, 0] - cx, xy[:, 1] - cy
    along, perp = dx * ux + dy * uy, np.abs(-dx * uy + dy * ux)
    on = (perp < rng.uniform(0.6, 1.1)) & (np.abs(along - s0) < half_len)
    return np.where(on, rng.uniform(0.8, 0.97), 0.0)


def p_scratch_arc(xy, rng):
    """Distinct curved scratch: a thin 90-150 deg arc of a mid-size circle (radius 12-22 dies)."""
    rr, tt = rng.uniform(0.0, 0.35) * 30, rng.uniform(-math.pi, math.pi)
    cx, cy = 30 + rr * math.cos(tt), 30 + rr * math.sin(tt)
    R = rng.uniform(12, 22)
    t0, half = rng.uniform(-math.pi, math.pi), math.radians(rng.uniform(45, 75))
    d = np.hypot(xy[:, 0] - cx, xy[:, 1] - cy)
    th = np.arctan2(xy[:, 1] - cy, xy[:, 0] - cx)
    dth = np.abs((th - t0 + math.pi) % (2 * math.pi) - math.pi)
    on = (np.abs(d - R) < rng.uniform(0.6, 1.0)) & (dth < half)
    return np.where(on, rng.uniform(0.8, 0.97), 0.0)


def p_random(xy, rng):
    return np.full(len(xy), rng.uniform(0.15, 0.30))


def p_near_full(xy, rng):
    return np.full(len(xy), rng.uniform(0.85, 0.97))


COMPONENTS = {
    "center": p_center, "donut": p_donut, "edge-ring": p_edge_ring, "edge-loc": p_edge_loc,
    "loc": p_loc, "scratch": p_scratch, "scratch-arc": p_scratch_arc, "random": p_random,
    "near-full": p_near_full,
}
ALL_PATTERNS = ["none", *COMPONENTS, "edge-ring+scratch", "center+scratch"]


def make_map(pattern, xy, coords, rng):
    """Return the JSON string for one wafer. v2 = full fail map, v1 = mostly-consistent subset."""
    n = len(xy)
    v1 = np.full(n, "?", dtype="<U1")
    v2 = np.full(n, "?", dtype="<U1")
    rnd = lambda size: rng.choice(list(LETTERS), size=size)

    # background noise: 1-3% random fails, other letters, mostly v2-only
    noise = rng.random(n) < rng.uniform(0.01, 0.03)
    v2[noise] = rnd(noise.sum())
    keep = noise & (rng.random(n) < 0.2)
    v1[keep] = v2[keep]

    if pattern != "none":
        for comp in pattern.split("+"):
            hit = rng.random(n) < COMPONENTS[comp](xy, rng)
            bins = np.full(hit.sum(), DOMINANT_BIN[comp], dtype="<U1")
            other = rng.random(len(bins)) < 0.1  # small bin noise from other letters
            bins[other] = rnd(other.sum())
            v2[hit] = bins
            u = rng.random(len(bins))
            b1 = np.where(u < 0.85, bins, np.where(u < 0.95, rnd(len(bins)), "?"))
            v1[hit] = b1
    return json.dumps({"MAP": [f"{c},{a},{b}" for c, a, b in zip(coords, v1, v2)]})


# ---------- schedule ----------

def daily_weights(day, rng):
    w = {k: v * rng.lognormal(0, 0.35) for k, v in BASE_WEIGHTS.items()}
    w["edge-ring"] = 0.02 + 0.28 * day / (N_DAYS - 1)  # steady drift, no jitter
    if day >= NOVEL_FROM_DAY:
        w.update({k: v * rng.lognormal(0, 0.2) for k, v in NOVEL_WEIGHTS.items()})
    keys = list(w)
    p = np.array([w[k] for k in keys])
    return keys, p / p.sum()


def build_schedule(rng, pyrng):
    used, rows = set(), []
    alnum = string.ascii_uppercase + string.digits
    for day in range(N_DAYS):
        keys, p = daily_weights(day, rng)
        for slot in range(LOTS_PER_DAY):
            while (lot_id := LOT_CD + "".join(pyrng.choices(alnum, k=4))) in used:
                pass
            used.add(lot_id)
            excursion = None
            if rng.random() < 0.4:  # lot-level excursion: 60-80% of wafers share one pattern
                cand = [k for k in keys if k != "none"]
                cp = np.array([p[keys.index(k)] for k in cand])
                excursion = (cand[rng.choice(len(cand), p=cp / cp.sum())], rng.uniform(0.6, 0.8))
            t = START_DAY + timedelta(days=day, hours=slot * 6 + rng.uniform(0, 3.5))
            for wf in range(1, WAFERS_PER_LOT + 1):
                if excursion and rng.random() < excursion[1]:
                    pat = excursion[0]
                else:
                    pat = keys[rng.choice(len(keys), p=p)]
                start = t.replace(microsecond=0)
                end = start + timedelta(minutes=60 + int(rng.integers(-8, 9)), seconds=int(rng.integers(0, 60)))
                rows.append(dict(lot_id=lot_id, wf_id=wf, start_tm=start, end_tm=end,
                                 pattern=pat, is_novel=pat in NOVEL_PATTERNS))
                t += timedelta(minutes=float(rng.uniform(3, 6)))
    return rows


# ---------- outputs ----------

def write_labels(rows):
    LABELS_CSV.parent.mkdir(parents=True, exist_ok=True)
    with LABELS_CSV.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["lot_id", "wf_id", "start_tm", "pattern", "is_novel"])
        for r in rows:
            w.writerow([r["lot_id"], r["wf_id"], r["start_tm"].isoformat(sep=" "), r["pattern"], r["is_novel"]])


def render_preview(rows, xy):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    examples = {}
    for r in rows:
        examples.setdefault(r["pattern"], r)
    pats = [p for p in ALL_PATTERNS if p in examples]
    ncol = 4
    fig, axes = plt.subplots(math.ceil(len(pats) / ncol), ncol, figsize=(4 * ncol, 4.2 * math.ceil(len(pats) / ncol)))
    for ax in axes.flat:
        ax.axis("off")
    for ax, pat in zip(axes.flat, pats):
        r = examples[pat]
        v2 = np.array([e.rsplit(",", 1)[1] for e in json.loads(r["json"])["MAP"]])
        fail = v2 != "?"
        ax.scatter(xy[~fail, 0], xy[~fail, 1], s=5, marker="s", c="#d9d9d9", linewidths=0)
        ax.scatter(xy[fail, 0], xy[fail, 1], s=5, marker="s", c="#c0392b", linewidths=0)
        ax.add_patch(plt.Circle((30, 30), 31, fill=False, color="#555", lw=1))
        ax.set_xlim(-2, 62); ax.set_ylim(-2, 62); ax.set_aspect("equal")
        ax.set_title(f"{pat}{'  (novel)' if r['is_novel'] else ''}\n{r['lot_id']} #{r['wf_id']}  fail={fail.mean():.1%}", fontsize=10)
    fig.tight_layout()
    PREVIEW_PNG.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(PREVIEW_PNG, dpi=110)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--dry-run", action="store_true", help="labels + preview only, no DB writes")
    ap.add_argument("--replace", action="store_true", help="delete existing LOT_CD='SYN' rows first")
    args = ap.parse_args()

    env = load_env(ROOT / ".env")
    table = env.get("ORACLE_TABLE", "DF_BIN_JSON")
    if not table.replace("_", "").replace(".", "").isalnum():
        sys.exit("bad ORACLE_TABLE identifier")
    batch = int(env.get("ORACLE_BATCH_SIZE") or 500)

    conn = oracledb.connect(user=env["ORACLE_USER"], password=env["ORACLE_PASSWORD"], dsn=env["ORACLE_DSN"])
    cur = conn.cursor()

    # exact die coordinate list (order preserved) from an existing non-synthetic row
    cur.execute(f"SELECT map_val_json FROM {table} WHERE lot_cd <> :1 AND ROWNUM = 1", [LOT_CD])
    coords = [e.rsplit(",", 2)[0] for e in json.loads(cur.fetchone()[0].read())["MAP"]]
    xy = np.array([[float(v) for v in c.split(",")] for c in coords])
    print(f"die coords: {len(coords)}")

    rng = np.random.default_rng(args.seed)
    rows = build_schedule(rng, random.Random(args.seed))
    for r in rows:
        r["json"] = make_map(r["pattern"], xy, coords, rng)
    write_labels(rows)
    render_preview(rows, xy)
    print(f"generated {len(rows)} wafers / {len(rows) // WAFERS_PER_LOT} lots; labels -> {LABELS_CSV}; preview -> {PREVIEW_PNG}")

    if args.dry_run:
        print("dry-run: no DB writes")
        return

    cur.execute(f"SELECT COUNT(*) FROM {table} WHERE lot_cd = :1", [LOT_CD])
    existing = cur.fetchone()[0]
    if existing and not args.replace:
        sys.exit(f"{existing} rows with LOT_CD='{LOT_CD}' already exist; rerun with --replace")

    sql = (f"INSERT INTO {table} (LOT_ID, WF_ID, MAP_VAL_JSON, FAB_ID, LOT_CD, START_TM, END_TM, OPER_DET_DESC) "
           "VALUES (:1, :2, :3, :4, :5, :6, :7, :8)")
    data = [(r["lot_id"], r["wf_id"], r["json"], FAB_ID, LOT_CD, r["start_tm"], r["end_tm"], OPER) for r in rows]
    try:
        if existing:
            cur.execute(f"DELETE FROM {table} WHERE lot_cd = :1", [LOT_CD])
            print(f"deleted {cur.rowcount} existing SYN rows")
        for i in range(0, len(data), batch):
            cur.setinputsizes(None, None, oracledb.DB_TYPE_CLOB, None, None,
                              oracledb.DB_TYPE_TIMESTAMP, oracledb.DB_TYPE_TIMESTAMP, None)
            cur.executemany(sql, data[i:i + batch])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print(f"inserted {len(data)} rows (batch={batch})")


if __name__ == "__main__":
    main()
