"""Benchmarks: ``python benchmarks/run.py``.

Measures indexed lookup vs full scan, range scans, and commit cost with and
without fsync, with SQLite as a baseline. Writes CSV and PNG files to
benchmarks/out/. matplotlib and sqlite3 are allowed here only.

Experiments (docs/design.md 9.2)
--------------------------------
1. Point lookup by primary key (B+ Tree descent) vs by a non-key column
   (full scan + filter), for N = 1k, 10k, 100k rows (1M with --include-1m).
2. Range scan returning a fixed 100 rows, at each N (descend once, then
   follow the leaf chain).
3. Insert throughput when committing every row vs committing in batches of
   10, 100 and 1000 rows, into an empty table.
4. Commit latency with fsync vs without (batch size 1). MiniDB "without
   fsync" replaces os.fsync with a no-op for the duration of the measurement
   (a benchmark-only patch; the engine has no such switch). SQLite uses
   PRAGMA synchronous=FULL vs OFF.
5. SQLite baseline for all of the above: same schema, same rows, same
   queries. ``id INTEGER PRIMARY KEY`` makes the id the key of SQLite's table
   B-tree (the rowid), so the primary key is indexed exactly like MiniDB's.
   ``name`` has no index in either engine. SQLite runs in WAL mode.

Method
------
- Schema: users(id INT PRIMARY KEY, name TEXT, age INT); rows are
  (k, "user%08d" % k, k*7 % 90). Tables are loaded in random key order.
- Fixed seed (SEED) for row order, lookup keys and range starts.
- Each measurement runs ``--repeats`` times (default 5); we report the median,
  plus min and max in the CSV. A "measurement" is one batch of operations
  (e.g. 1000 lookups); per-operation numbers are the batch time divided by
  the batch size.
- Timing: time.perf_counter around the batch only (setup excluded). The
  garbage collector is disabled during timed sections, as timeit does.
- Warm cache: lookups and scans run after the table is loaded in the same
  process, so MiniDB's page cache (never evicted) and SQLite's page cache
  hold the data. This measures CPU cost of the access path, not disk reads.
- Insert experiments create a fresh database file for every repeat.

Outputs: benchmarks/out/results.csv (one row per measurement), one PNG per
experiment, and benchmarks/out/environment.txt (machine and versions).
"""

from __future__ import annotations

import argparse
import csv
import gc
import os
import platform
import random
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Callable, Iterator, Protocol
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from minidb.catalog import Column  # noqa: E402
from minidb.txn import Database  # noqa: E402

SEED = 20261013
OUT_DIR = Path(__file__).resolve().parent / "out"

DEFAULT_SIZES = [1_000, 10_000, 100_000]
MILLION = 1_000_000
PK_LOOKUPS = 1_000  # point lookups by primary key per measurement
RANGE_ROWS = 100  # rows returned by each range scan (experiment 2)
RANGE_QUERIES = 300  # range scans per measurement
INSERT_ROWS = 2_000  # rows inserted per measurement (experiments 3 and 4)
BATCH_SIZES = [1, 10, 100, 1_000]
LOAD_CHUNK = 50_000  # rows per transaction while loading (bounds MiniDB's dirty set)

TABLE = "users"
MINIDB = "MiniDB"
SQLITE = "SQLite"


def make_row(key: int) -> tuple[int, str, int]:
    return (key, f"user{key:08d}", key * 7 % 90)


def scan_lookups_for(n: int) -> int:
    """Full-scan lookups per measurement: fewer for big tables, each one reads every row."""
    return max(5, min(100, 2_000_000 // n))


# ===========================================================================
# Engines: the same operations on MiniDB and SQLite
# ===========================================================================


class Engine(Protocol):
    name: str

    def load(self, rows: list[tuple[int, str, int]]) -> None: ...
    def get(self, key: int) -> tuple | None: ...
    def find_by_name(self, name: str) -> list[tuple]: ...
    def range(self, low: int, high: int) -> list[tuple]: ...
    def insert_rows(self, rows: list[tuple[int, str, int]], batch_size: int) -> None: ...
    def close(self) -> None: ...


@contextmanager
def fsync_disabled() -> Iterator[None]:
    """Make os.fsync a no-op (MiniDB's wal.py and pager.py both call os.fsync)."""
    with mock.patch("os.fsync", lambda fd: None):
        yield


class MiniDBEngine:
    name = MINIDB

    def __init__(self, path: Path, durable: bool = True) -> None:
        self.durable = durable
        self.db = Database(path)
        if TABLE not in self.db.table_names():
            self.db.create_table(
                TABLE,
                [Column("id", "INT", primary_key=True), Column("name", "TEXT"), Column("age", "INT")],
            )

    def load(self, rows: list[tuple[int, str, int]]) -> None:
        self.insert_rows(rows, LOAD_CHUNK)

    def get(self, key: int) -> tuple | None:
        return self.db.get(TABLE, key)

    def find_by_name(self, name: str) -> list[tuple]:
        # No index on name: read every row and filter, as the executor's full-scan plan does.
        return [row for row in self.db.scan(TABLE) if row[1] == name]

    def range(self, low: int, high: int) -> list[tuple]:
        return self.db.scan(TABLE, low, high)

    def insert_rows(self, rows: list[tuple[int, str, int]], batch_size: int) -> None:
        with (fsync_disabled() if not self.durable else _no_op()):
            if batch_size == 1:
                for row in rows:
                    self.db.insert(TABLE, row)  # auto-commit: one transaction per row
                return
            for start in range(0, len(rows), batch_size):
                self.db.begin()
                for row in rows[start : start + batch_size]:
                    self.db.insert(TABLE, row)
                self.db.commit()

    def close(self) -> None:
        self.db.close()


@contextmanager
def _no_op() -> Iterator[None]:
    yield


class SQLiteEngine:
    name = SQLITE

    def __init__(self, path: Path, durable: bool = True) -> None:
        # isolation_level=None: autocommit unless we issue BEGIN ourselves,
        # so batch size 1 really is one transaction per INSERT.
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(f"PRAGMA synchronous={'FULL' if durable else 'OFF'}")
        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS {TABLE} (id INTEGER PRIMARY KEY, name TEXT NOT NULL, age INTEGER NOT NULL)"
        )

    def load(self, rows: list[tuple[int, str, int]]) -> None:
        self.insert_rows(rows, LOAD_CHUNK)

    def get(self, key: int) -> tuple | None:
        return self.conn.execute(f"SELECT id, name, age FROM {TABLE} WHERE id = ?", (key,)).fetchone()

    def find_by_name(self, name: str) -> list[tuple]:
        return self.conn.execute(f"SELECT id, name, age FROM {TABLE} WHERE name = ?", (name,)).fetchall()

    def range(self, low: int, high: int) -> list[tuple]:
        return self.conn.execute(
            f"SELECT id, name, age FROM {TABLE} WHERE id BETWEEN ? AND ? ORDER BY id", (low, high)
        ).fetchall()

    def insert_rows(self, rows: list[tuple[int, str, int]], batch_size: int) -> None:
        sql = f"INSERT INTO {TABLE} VALUES (?, ?, ?)"
        # One execute() per row, not executemany(), to match MiniDB's one call per row.
        if batch_size == 1:
            for row in rows:
                self.conn.execute(sql, row)
            return
        for start in range(0, len(rows), batch_size):
            self.conn.execute("BEGIN")
            for row in rows[start : start + batch_size]:
                self.conn.execute(sql, row)
            self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()


ENGINE_CLASSES = {MINIDB: MiniDBEngine, SQLITE: SQLiteEngine}


# ===========================================================================
# Measurement
# ===========================================================================


@dataclass
class Result:
    experiment: str
    engine: str
    variant: str
    n: int
    batch_size: int
    metric: str
    unit: str
    median: float
    min: float
    max: float
    repeats: int
    ops_per_repeat: int


def timed(run: Callable[[], object]) -> float:
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        start = time.perf_counter()
        run()
        return time.perf_counter() - start
    finally:
        if gc_was_enabled:
            gc.enable()


def summarize(seconds: list[float], scale: float) -> tuple[float, float, float]:
    """(median, min, max) of the repeat times, each multiplied by ``scale``."""
    values = [s * scale for s in seconds]
    return statistics.median(values), min(values), max(values)


class Runner:
    def __init__(self, sizes: list[int], repeats: int, work_dir: Path) -> None:
        self.sizes = sizes
        self.repeats = repeats
        self.work_dir = work_dir
        self.results: list[Result] = []

    def add(self, experiment, engine, variant, n, batch_size, metric, unit, seconds, scale, ops) -> Result:
        med, lo, hi = summarize(seconds, scale)
        result = Result(experiment, engine, variant, n, batch_size, metric, unit, med, lo, hi, len(seconds), ops)
        self.results.append(result)
        return result

    def fresh_path(self, engine_name: str) -> Path:
        path = Path(tempfile.mkdtemp(dir=self.work_dir)) / ("bench.db" if engine_name == MINIDB else "bench.sqlite")
        return path

    # -- experiments 1, 2 and 5 (lookups and range scans) ---------------------

    def run_read_experiments(self) -> None:
        for n in self.sizes:
            rng = random.Random(SEED + n)
            keys = list(range(n))
            rng.shuffle(keys)
            rows = [make_row(k) for k in keys]
            pk_keys = [rng.randrange(n) for _ in range(PK_LOOKUPS)]
            scan_names = [make_row(rng.randrange(n))[1] for _ in range(scan_lookups_for(n))]
            range_starts = [rng.randrange(n - RANGE_ROWS + 1) for _ in range(RANGE_QUERIES)]

            for engine_name, engine_class in ENGINE_CLASSES.items():
                load_start = time.perf_counter()
                engine = engine_class(self.fresh_path(engine_name))
                engine.load(rows)
                load_seconds = time.perf_counter() - load_start
                self.check_loaded(engine, n, pk_keys[0], scan_names[0], range_starts[0])
                print(f"  {engine_name:<6} N={n:>9,}: loaded in {load_seconds:.1f}s", flush=True)

                times = [timed(lambda: [engine.get(k) for k in pk_keys]) for _ in range(self.repeats)]
                self.add("1_point_lookup", engine_name, "primary key (index)", n, 0,
                         "time per lookup", "us", times, 1e6 / PK_LOOKUPS, PK_LOOKUPS)  # fmt: skip

                times = [timed(lambda: [engine.find_by_name(s) for s in scan_names]) for _ in range(self.repeats)]
                self.add("1_point_lookup", engine_name, "non-key column (full scan)", n, 0,
                         "time per lookup", "us", times, 1e6 / len(scan_names), len(scan_names))  # fmt: skip

                times = [
                    timed(lambda: [engine.range(s, s + RANGE_ROWS - 1) for s in range_starts])
                    for _ in range(self.repeats)
                ]
                self.add("2_range_scan", engine_name, f"{RANGE_ROWS} rows", n, 0,
                         "time per range scan", "us", times, 1e6 / RANGE_QUERIES, RANGE_QUERIES)  # fmt: skip
                engine.close()

    @staticmethod
    def check_loaded(engine: Engine, n: int, key: int, name: str, start: int) -> None:
        """Never benchmark a wrong answer: spot-check results before timing."""
        assert engine.get(key) == make_row(key), f"{engine.name}: wrong row for key {key}"
        assert len(engine.find_by_name(name)) == 1, f"{engine.name}: name lookup failed"
        got = engine.range(start, start + RANGE_ROWS - 1)
        assert [r[0] for r in got] == list(range(start, start + RANGE_ROWS)), f"{engine.name}: wrong range"
        assert len(engine.range(0, n)) == n, f"{engine.name}: table does not hold {n} rows"

    # -- experiments 3, 4 and 5 (inserts and commits) -------------------------

    def run_write_experiments(self) -> None:
        keys = list(range(INSERT_ROWS))
        random.Random(SEED).shuffle(keys)
        rows = [make_row(k) for k in keys]

        for engine_name, engine_class in ENGINE_CLASSES.items():
            for durable in (True, False):
                variant = "fsync on" if durable else "fsync off"
                for batch_size in BATCH_SIZES:
                    times = []
                    for _ in range(self.repeats):
                        engine = engine_class(self.fresh_path(engine_name), durable=durable)
                        times.append(timed(lambda: engine.insert_rows(rows, batch_size)))
                        assert len(engine.range(0, INSERT_ROWS)) == INSERT_ROWS
                        engine.close()
                    commits = INSERT_ROWS // batch_size
                    self.add("3_insert_throughput", engine_name, variant, 0, batch_size,
                             "rows per second", "rows/s", [INSERT_ROWS / t for t in times], 1.0, INSERT_ROWS)  # fmt: skip
                    if batch_size == 1:
                        self.add("4_commit_latency", engine_name, variant, 0, 1,
                                 "time per commit", "ms", times, 1e3 / commits, commits)  # fmt: skip
                    print(f"  {engine_name:<6} {variant:<9} batch {batch_size:>5}: done", flush=True)


# ===========================================================================
# Output: CSV, charts, summary
# ===========================================================================


def write_csv(results: list[Result], path: Path) -> None:
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([fld.name for fld in fields(Result)])
        for r in results:
            writer.writerow([
                r.experiment, r.engine, r.variant, r.n, r.batch_size, r.metric, r.unit,
                f"{r.median:.6g}", f"{r.min:.6g}", f"{r.max:.6g}", r.repeats, r.ops_per_repeat,
            ])  # fmt: skip


def write_environment(path: Path, args: argparse.Namespace) -> str:
    text = "\n".join(
        [
            f"date: {time.strftime('%Y-%m-%d %H:%M')}",
            f"machine: {platform.platform()} ({platform.machine()})",
            f"processor: {platform.processor() or 'unknown'}",
            f"python: {platform.python_version()} ({platform.python_implementation()})",
            f"sqlite: {sqlite3.sqlite_version}",
            f"sizes: {args.sizes}  repeats: {args.repeats}  seed: {SEED}",
            f"pk lookups/measurement: {PK_LOOKUPS}  range scans/measurement: {RANGE_QUERIES} x {RANGE_ROWS} rows",
            f"insert rows/measurement: {INSERT_ROWS}  batch sizes: {BATCH_SIZES}",
            "note: on macOS, os.fsync does not force the drive's write cache (F_FULLFSYNC does);"
            " SQLite's default (PRAGMA fullfsync=OFF) matches this.",
        ]
    )
    path.write_text(text + "\n")
    return text


# -- charts --------------------------------------------------------------------
# Palette: validated categorical slots 1-2 (blue, orange) from the dataviz
# reference palette, light chart surface. Color = engine; marker shape = the
# second dimension, so identity never rests on color alone.

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#898781"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"
ENGINE_COLOR = {MINIDB: "#2a78d6", SQLITE: "#eb6834"}


def style_axes(ax, title: str, subtitle: str, xlabel: str, ylabel: str) -> None:
    ax.set_facecolor(SURFACE)
    ax.set_title(title, loc="left", fontsize=13, color=INK, pad=24, fontweight="bold")
    ax.text(0, 1.02, subtitle, transform=ax.transAxes, fontsize=9.5, color=INK_SECONDARY, va="bottom")
    ax.set_xlabel(xlabel, color=INK_SECONDARY, fontsize=10)
    ax.set_ylabel(ylabel, color=INK_SECONDARY, fontsize=10)
    ax.grid(True, which="major", color=GRID, linewidth=1, linestyle="-")
    ax.grid(False, which="minor")
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
    ax.tick_params(colors=INK_MUTED, labelcolor=INK_SECONDARY, labelsize=9, which="both")


def plot_series(ax, xs, ys, engine: str, marker: str, label: str) -> None:
    ax.plot(
        xs, ys, color=ENGINE_COLOR[engine], linewidth=2, marker=marker, markersize=8,
        markeredgecolor=SURFACE, markeredgewidth=2, solid_capstyle="round", solid_joinstyle="round", label=label,
    )  # fmt: skip


def label_line_ends(ax, series: list[tuple[float, float, str]]) -> None:
    """Direct-label line ends, but only if they are well apart on the (log) y-axis.

    When two ends are close, nudging labels apart would detach them from
    their lines, so the legend alone carries identity instead.
    """
    ends = sorted(y for _, y, _ in series)
    if any(b / a < 1.6 for a, b in zip(ends, ends[1:])):
        return
    for x, y, text in series:
        ax.annotate(text, (x, y), xytext=(8, 0), textcoords="offset points", va="center",
                    fontsize=9, color=INK_SECONDARY)  # fmt: skip


def human_count(n: float) -> str:
    return f"{n / 1e6:g}M" if n >= 1e6 else f"{n / 1e3:g}k" if n >= 1e3 else f"{n:g}"


def plain_number(v: float) -> str:
    """Tick and table text: 0.01, 5.7, 120, 3.4k, 1.3M (never 1e-02 or 10^1)."""
    if v >= 1e3:
        return human_count(float(f"{v:.3g}"))
    return f"{v:.3g}"


def format_log_axis(axis) -> None:
    """Plain numbers on major ticks (powers of ten), no labels on minor ticks."""
    from matplotlib.ticker import FuncFormatter, NullFormatter

    axis.set_major_formatter(FuncFormatter(lambda v, _: plain_number(v)))
    axis.set_minor_formatter(NullFormatter())


def widen_y_to_decades(ax) -> None:
    """Make a log y-axis span whole powers of ten, so it always has labeled ticks."""
    import math

    low, high = ax.get_ylim()
    ax.set_ylim(10 ** math.floor(math.log10(low)), 10 ** math.ceil(math.log10(high)))


def legend(ax) -> None:
    leg = ax.legend(frameon=False, fontsize=9, labelcolor=INK_SECONDARY, loc="best")
    leg.set_zorder(5)


def make_charts(results: list[Result], out_dir: Path) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.family"] = "sans-serif"
    paths = []

    def select(experiment, engine, variant=None):
        rows = [r for r in results if r.experiment == experiment and r.engine == engine]
        return [r for r in rows if variant is None or r.variant == variant]

    def new_figure():
        fig, ax = plt.subplots(figsize=(8, 5), dpi=150)
        fig.patch.set_facecolor(SURFACE)
        return fig, ax

    def save(fig, name):
        path = out_dir / name
        fig.tight_layout(rect=(0, 0.04, 1, 1))
        fig.savefig(path, facecolor=SURFACE)
        plt.close(fig)
        paths.append(path)

    # 1: point lookup
    fig, ax = new_figure()
    ends = []
    for engine in (MINIDB, SQLITE):
        for variant, marker, short in (("primary key (index)", "o", "PK index"), ("non-key column (full scan)", "s", "full scan")):
            rows = sorted(select("1_point_lookup", engine, variant), key=lambda r: r.n)
            plot_series(ax, [r.n for r in rows], [r.median for r in rows], engine, marker, f"{engine}, {short}")
            ends.append((rows[-1].n, rows[-1].median, f"{engine} {short}"))
    ax.set_xscale("log")
    ax.set_yscale("log")
    style_axes(ax, "Point lookup: index vs full scan",
               "Median time per lookup, log-log. Full scan grows with N; the index barely moves.",
               "Rows in table (N, log scale)", "Time per lookup (µs, log scale)")  # fmt: skip
    format_log_axis(ax.xaxis)
    format_log_axis(ax.yaxis)
    ax.set_xlim(right=max(r.n for r in results if r.n) * 4)
    label_line_ends(ax, ends)
    legend(ax)
    save(fig, "exp1_point_lookup.png")

    # 2: range scan
    fig, ax = new_figure()
    for engine in (MINIDB, SQLITE):
        rows = sorted(select("2_range_scan", engine), key=lambda r: r.n)
        plot_series(ax, [r.n for r in rows], [r.median for r in rows], engine, "o", engine)
    ax.set_xscale("log")
    ax.set_yscale("log")
    style_axes(ax, f"Range scan returning {RANGE_ROWS} rows",
               "Median time per range scan, log-log. Cost depends on rows returned, not on table size.",
               "Rows in table (N, log scale)", f"Time per {RANGE_ROWS}-row range scan (µs, log scale)")  # fmt: skip
    format_log_axis(ax.xaxis)
    format_log_axis(ax.yaxis)
    widen_y_to_decades(ax)
    legend(ax)
    save(fig, "exp2_range_scan.png")

    # 3: insert throughput
    fig, ax = new_figure()
    for engine in (MINIDB, SQLITE):
        for variant, marker in (("fsync on", "o"), ("fsync off", "s")):
            rows = sorted(select("3_insert_throughput", engine, variant), key=lambda r: r.batch_size)
            plot_series(ax, [r.batch_size for r in rows], [r.median for r in rows], engine, marker, f"{engine}, {variant}")
    ax.set_xscale("log")
    ax.set_yscale("log")
    style_axes(ax, "Insert throughput vs commit batch size",
               f"Median rows/s inserting {INSERT_ROWS:,} rows into an empty table, log-log. Batch 1 = commit every row.",
               "Rows per commit (log scale)", "Insert throughput (rows/s, log scale)")  # fmt: skip
    format_log_axis(ax.xaxis)
    format_log_axis(ax.yaxis)
    ax.set_xticks(BATCH_SIZES)
    legend(ax)
    save(fig, "exp3_insert_throughput.png")

    # 4: commit latency (dot plot, one row per configuration)
    fig, ax = plt.subplots(figsize=(8, 3.6), dpi=150)
    fig.patch.set_facecolor(SURFACE)
    configs = [(e, v) for e in (MINIDB, SQLITE) for v in ("fsync on", "fsync off")]
    for i, (engine, variant) in enumerate(configs):
        (r,) = select("4_commit_latency", engine, variant)
        marker = "o" if variant == "fsync on" else "s"
        ax.plot([r.median], [i], linestyle="none", marker=marker, markersize=10, color=ENGINE_COLOR[engine],
                markeredgecolor=SURFACE, markeredgewidth=2)  # fmt: skip
        ax.annotate(f"{plain_number(r.median)} ms", (r.median, i), xytext=(10, 0), textcoords="offset points",
                    va="center", fontsize=9, color=INK_SECONDARY)  # fmt: skip
    ax.set_yticks(range(len(configs)), [f"{e}, {v}" for e, v in configs])
    ax.invert_yaxis()
    ax.set_xscale("log")
    style_axes(ax, "Cost of one commit, with and without fsync",
               "Median time per single-row auto-commit transaction (log scale).",
               "Time per commit (ms, log scale)", "")  # fmt: skip
    if sys.platform == "darwin":
        fig.text(0.01, 0.01, "Note: on macOS os.fsync does not flush the drive's write cache (F_FULLFSYNC would), "
                 "so these fsync costs are lower bounds.", fontsize=8, color=INK_MUTED)  # fmt: skip
    format_log_axis(ax.xaxis)
    ax.grid(False, axis="y")
    lo = min(r.median for r in results if r.experiment == "4_commit_latency")
    hi = max(r.median for r in results if r.experiment == "4_commit_latency")
    ax.set_xlim(lo / 3, hi * 5)
    save(fig, "exp4_commit_latency.png")

    return paths


# -- summary -------------------------------------------------------------------


def print_summary(results: list[Result], largest_n: int) -> None:
    def value(experiment, engine, variant, n=0, batch=None):
        for r in results:
            if (r.experiment, r.engine, r.variant, r.n) == (experiment, engine, variant, n) and (
                batch is None or r.batch_size == batch
            ):
                return r.median
        raise KeyError((experiment, engine, variant, n, batch))

    rows = []  # (label, unit, minidb, sqlite, higher_is_better)
    for label, exp, variant, n, batch, unit in [
        (f"PK lookup, N={human_count(largest_n)}", "1_point_lookup", "primary key (index)", largest_n, None, "µs"),
        (f"Full-scan lookup, N={human_count(largest_n)}", "1_point_lookup", "non-key column (full scan)", largest_n, None, "µs"),
        (f"{RANGE_ROWS}-row range scan, N={human_count(largest_n)}", "2_range_scan", f"{RANGE_ROWS} rows", largest_n, None, "µs"),
        ("Insert, commit per row (fsync on)", "3_insert_throughput", "fsync on", 0, 1, "rows/s"),
        ("Insert, 1000 rows/commit (fsync on)", "3_insert_throughput", "fsync on", 0, 1000, "rows/s"),
        ("Commit latency, fsync on", "4_commit_latency", "fsync on", 0, 1, "ms"),
        ("Commit latency, fsync off", "4_commit_latency", "fsync off", 0, 1, "ms"),
    ]:  # fmt: skip
        m, s = value(exp, MINIDB, variant, n, batch), value(exp, SQLITE, variant, n, batch)
        rows.append((label, unit, m, s, unit == "rows/s"))

    print()
    print(f"{'measurement':<38}{'unit':>7}{'MiniDB':>10}{'SQLite':>10}{'SQLite faster by':>18}")
    print("-" * 83)
    for label, unit, m, s, higher_is_better in rows:
        speedup = s / m if higher_is_better else m / s
        print(f"{label:<38}{unit:>7}{plain_number(m):>10}{plain_number(s):>10}{speedup:>17.1f}x")

    pk = value("1_point_lookup", MINIDB, "primary key (index)", largest_n)
    scan = value("1_point_lookup", MINIDB, "non-key column (full scan)", largest_n)
    batched = value("3_insert_throughput", MINIDB, "fsync on", 0, 1000)
    per_row = value("3_insert_throughput", MINIDB, "fsync on", 0, 1)
    on = value("4_commit_latency", MINIDB, "fsync on", 0, 1)
    off = value("4_commit_latency", MINIDB, "fsync off", 0, 1)
    print()
    print(f"MiniDB at N={human_count(largest_n)}: the index is {scan / pk:,.0f}x faster than a full scan.")
    print(f"MiniDB: batching 1000 rows per commit inserts {batched / per_row:,.0f}x more rows/s than committing each row.")
    print(f"MiniDB: fsync makes a single-row commit {on / off:,.1f}x slower.")


# ===========================================================================
# Entry point
# ===========================================================================


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MiniDB benchmarks (design.md 9.2)")
    parser.add_argument("--include-1m", action="store_true", help="also run N = 1,000,000 (about 1 min and ~1 GB RAM: MiniDB caches every page)")
    parser.add_argument("--repeats", type=int, default=5, help="repeats per measurement (median reported)")
    parser.add_argument("--sizes", type=int, nargs="+", help="override table sizes, e.g. --sizes 1000 5000")
    parser.add_argument("--out", type=Path, default=OUT_DIR, help="output directory")
    args = parser.parse_args(argv)
    args.sizes = sorted(set(args.sizes or DEFAULT_SIZES + ([MILLION] if args.include_1m else [])))
    if min(args.sizes) < RANGE_ROWS:
        parser.error(f"sizes must be at least {RANGE_ROWS}")

    args.out.mkdir(parents=True, exist_ok=True)
    print(write_environment(args.out / "environment.txt", args))
    work_dir = Path(tempfile.mkdtemp(prefix="minidb-bench-"))
    start = time.perf_counter()
    try:
        runner = Runner(args.sizes, args.repeats, work_dir)
        print("\nExperiments 1, 2, 5: lookups and range scans")
        runner.run_read_experiments()
        print("\nExperiments 3, 4, 5: inserts and commits")
        runner.run_write_experiments()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    csv_path = args.out / "results.csv"
    write_csv(runner.results, csv_path)
    charts = make_charts(runner.results, args.out)
    print(f"\nwrote {csv_path.relative_to(PROJECT_ROOT) if csv_path.is_relative_to(PROJECT_ROOT) else csv_path}")
    for chart in charts:
        print(f"wrote {chart.relative_to(PROJECT_ROOT) if chart.is_relative_to(PROJECT_ROOT) else chart}")
    print_summary(runner.results, max(args.sizes))
    print(f"\ntotal time: {time.perf_counter() - start:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
