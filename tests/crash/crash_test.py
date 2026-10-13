"""Crash consistency harness: ``python tests/crash/crash_test.py --runs 200``.

Runs workloads in a child process with MINIDB_FAILPOINT set so it dies at a
chosen point in the commit protocol, then reopens the database and checks that
every committed transaction is present and no uncommitted one is visible.

How one run works
-----------------
1. The parent starts a child (this same file with ``--child``). The child opens
   the database with recovery and runs transactions. Each transaction inserts
   10 rows that all carry the same batch id: keys ``batch*10 .. batch*10+9``,
   values ``b"batch=<b> row=<r>"``. Before a transaction the child prints
   ``STARTED <b>``; after ``commit()`` returns it prints ``COMMITTED <b>``.
   Both lines are flushed, so they survive any kind of crash.
2. The child dies, in one of two ways:
   - failpoint mode: ``MINIDB_FAILPOINT=<name>``. The child removes the variable
     from its environment at start-up and restores it after a random 0-4
     commits, so the crash happens part-way through a run, after some batches
     were already reported committed.
   - sigkill mode: the parent sends SIGKILL after a random delay.
3. The parent reopens the database (this runs recovery) and checks:
   (1) ``check_invariants()`` passes;
   (2) every batch has 0 or 10 rows, never a partial batch, and every row's
       key matches the batch in its value;
   (3) every batch any child ever reported COMMITTED is present (cumulative
       over all runs, so a later recovery cannot lose an earlier commit);
   (4) failpoint mode only: the batch in flight when the child died matches
       the crash table in docs/design.md 6.5 (lost for before_wal_write and
       mid_wal_write, present for the other three), and the child really died
       at the failpoint (exit code 1, nothing on stderr).
4. The same database is used for the next run, so later crashes happen on a
   larger, recovered tree.

Until the catalog exists, the child stores the tree's root page id in the
pager header's ``catalog_root`` field, and uses the batch id as the txn id.

Exit status is 1 if any run had a violation (the harness stops at the first
such run and keeps the database for inspection), else 0.
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from minidb.btree import BTree, BTreeError  # noqa: E402
from minidb.failpoints import FAILPOINT_ENV_VAR, KNOWN_FAILPOINTS  # noqa: E402
from minidb.wal import commit, open_with_recovery  # noqa: E402

ROWS_PER_BATCH = 10
TREE_ORDER = 4  # tiny order: every transaction splits nodes and dirties many pages

FAILPOINT_ORDER = ["before_wal_write", "mid_wal_write", "after_wal_fsync", "mid_db_write", "after_db_fsync"]
assert set(FAILPOINT_ORDER) == KNOWN_FAILPOINTS
SIGKILL_MODE = "sigkill"
MODES = FAILPOINT_ORDER + [SIGKILL_MODE]

# Crash table (design.md 6.5): does the in-flight transaction survive?
IN_FLIGHT_SURVIVES = {
    "before_wal_write": False,
    "mid_wal_write": False,
    "after_wal_fsync": True,
    "mid_db_write": True,
    "after_db_fsync": True,
}

SIGKILL_MIN_DELAY = 0.05  # seconds; child start-up alone takes roughly this long
SIGKILL_MAX_DELAY = 0.60
SIGKILL_MAX_BATCHES = 1_000_000  # effectively "until killed"


# ===========================================================================
# Child
# ===========================================================================


def row_value(batch: int, row: int) -> bytes:
    return f"batch={batch} row={row}".encode()


def open_tree(pager) -> BTree:
    """Open the stored tree, or create it on an empty database."""
    if pager.catalog_root == 0:
        tree = BTree.create(pager, order=TREE_ORDER)
        pager.catalog_root = tree.root_page_id
        return tree
    return BTree(pager, root_page_id=pager.catalog_root, order=TREE_ORDER)


def child_main(db_path: str, first_batch: int, max_batches: int, arm_after: int) -> None:
    """Run transactions until done or killed. See the module docstring."""
    armed_failpoint = os.environ.pop(FAILPOINT_ENV_VAR, None)

    pager, log = open_with_recovery(db_path)
    tree = open_tree(pager)

    for i in range(max_batches):
        if armed_failpoint is not None and i == arm_after:
            os.environ[FAILPOINT_ENV_VAR] = armed_failpoint
        batch = first_batch + i
        print(f"STARTED {batch}", flush=True)
        for row in range(ROWS_PER_BATCH):
            tree.insert(batch * ROWS_PER_BATCH + row, row_value(batch, row))
        pager.catalog_root = tree.root_page_id  # the root moves when it splits
        commit(pager, log, txn_id=batch)
        print(f"COMMITTED {batch}", flush=True)

    log.close()
    pager.close()
    print("DONE", flush=True)


# ===========================================================================
# Parent
# ===========================================================================


@dataclass
class RunResult:
    mode: str
    started: list[int]
    committed: list[int]
    in_flight: int | None
    in_flight_present: bool | None
    returncode: int
    violations: list[str] = field(default_factory=list)


@dataclass
class ModeStats:
    runs: int = 0
    reported_commits: int = 0
    in_flight_lost: int = 0
    in_flight_recovered: int = 0
    no_crash: int = 0
    violations: int = 0


def spawn_child(db_path: Path, out_path: Path, mode: str, first_batch: int, rng: random.Random) -> int:
    """Start the child, let it crash, and return its exit code.

    The child's stdout goes to a file rather than a pipe: if nobody reads a
    pipe while the child runs, it fills up and blocks the child.
    """
    env = {k: v for k, v in os.environ.items() if k != FAILPOINT_ENV_VAR}
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    if mode == SIGKILL_MODE:
        max_batches, arm_after = SIGKILL_MAX_BATCHES, 0
    else:
        env[FAILPOINT_ENV_VAR] = mode
        arm_after = rng.randint(0, 4)
        max_batches = arm_after + 1  # if the failpoint does not fire, the child finishes
    args = [
        sys.executable, str(Path(__file__).resolve()), "--child",
        "--db", str(db_path),
        "--first-batch", str(first_batch),
        "--max-batches", str(max_batches),
        "--arm-after", str(arm_after),
    ]  # fmt: skip

    with open(out_path, "w") as out, open(out_path.with_suffix(".err"), "w") as err:
        proc = subprocess.Popen(args, env=env, cwd=PROJECT_ROOT, stdout=out, stderr=err)
        if mode == SIGKILL_MODE:
            time.sleep(rng.uniform(SIGKILL_MIN_DELAY, SIGKILL_MAX_DELAY))
            proc.send_signal(signal.SIGKILL)
        try:
            return proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return -999


def parse_child_output(out_path: Path) -> tuple[list[int], list[int], bool]:
    started, committed, done = [], [], False
    for line in out_path.read_text().splitlines():
        word, _, rest = line.partition(" ")
        if word == "STARTED":
            started.append(int(rest))
        elif word == "COMMITTED":
            committed.append(int(rest))
        elif word == "DONE":
            done = True
    return started, committed, done


def scan_batches(db_path: Path) -> tuple[Counter, list[str]]:
    """Recover + reopen the database, check invariants, count rows per batch.

    Returns (rows per batch, violations found while reading).

    Any exception while recovering or reading is reported as a violation of
    (1) rather than crashing the harness: a database that cannot be read
    after recovery is exactly the kind of failure this test exists to find.
    """
    problems: list[str] = []
    counts: Counter = Counter()
    try:
        pager, log = open_with_recovery(db_path)  # <- recovery happens here
    except Exception as exc:
        problems.append(f"(1) recovery or reopen failed: {type(exc).__name__}: {exc}")
        return counts, problems
    try:
        if pager.catalog_root == 0:
            return counts, problems  # nothing was ever committed
        tree = BTree(pager, root_page_id=pager.catalog_root, order=TREE_ORDER)
        tree.check_invariants()
        for key, value in tree.range_scan():
            batch = key // ROWS_PER_BATCH
            if value != row_value(batch, key % ROWS_PER_BATCH):
                problems.append(f"(2) key {key} has value {value!r}, expected batch {batch}")
            counts[batch] += 1
    except BTreeError as exc:
        problems.append(f"(1) invariants broken: {exc}")
    except Exception as exc:
        problems.append(f"(1) database unreadable after recovery: {type(exc).__name__}: {exc}")
    finally:
        log.close()
        pager.close()  # read-only: nothing to commit
    return counts, problems


def run_once(
    db_path: Path, work_dir: Path, mode: str, first_batch: int, ever_committed: set[int], rng: random.Random
) -> RunResult:
    out_path = work_dir / "child.out"
    returncode = spawn_child(db_path, out_path, mode, first_batch, rng)
    started, committed, done = parse_child_output(out_path)
    stderr = out_path.with_suffix(".err").read_text()
    ever_committed.update(committed)

    in_flight = started[-1] if started and (not committed or started[-1] != committed[-1]) else None
    result = RunResult(mode, started, committed, in_flight, None, returncode)
    v = result.violations

    # How did the child end?
    if mode == SIGKILL_MODE:
        if returncode not in (-signal.SIGKILL, 0):
            v.append(f"child exited with {returncode}, expected SIGKILL; stderr:\n{stderr}")
    else:
        if done or returncode == 0:
            v.append(f"failpoint {mode} never fired (child finished normally)")
        elif returncode != 1 or stderr.strip():
            v.append(f"child did not die at the failpoint (exit {returncode}); stderr:\n{stderr}")

    counts, problems = scan_batches(db_path)
    v.extend(problems)

    # (2) all or nothing
    for batch, n in sorted(counts.items()):
        if n != ROWS_PER_BATCH:
            v.append(f"(2) batch {batch} has {n} rows, expected 0 or {ROWS_PER_BATCH}")

    # (3) durability of everything ever reported committed
    missing = sorted(b for b in ever_committed if counts[b] != ROWS_PER_BATCH)
    if missing:
        v.append(f"(3) batches reported COMMITTED but missing: {missing[:20]}")

    # (4) crash-table outcome for the in-flight batch
    if in_flight is not None:
        result.in_flight_present = counts[in_flight] == ROWS_PER_BATCH
        if mode in IN_FLIGHT_SURVIVES and result.in_flight_present != IN_FLIGHT_SURVIVES[mode]:
            expected = "present" if IN_FLIGHT_SURVIVES[mode] else "absent"
            v.append(f"(4) in-flight batch {in_flight} should be {expected} after a crash at {mode}")

    return result


def print_summary(stats: dict[str, ModeStats], total_rows: int, elapsed: float) -> None:
    header = f"{'mode':<18}{'runs':>6}{'commits':>9}{'in-flight':>11}{'in-flight':>11}{'no crash':>10}{'violations':>12}"
    sub = f"{'':<18}{'':>6}{'reported':>9}{'lost':>11}{'recovered':>11}{'':>10}{'':>12}"
    print()
    print(header)
    print(sub)
    print("-" * len(header))
    total = ModeStats()
    for mode in MODES:
        s = stats[mode]
        print(
            f"{mode:<18}{s.runs:>6}{s.reported_commits:>9}{s.in_flight_lost:>11}"
            f"{s.in_flight_recovered:>11}{s.no_crash:>10}{s.violations:>12}"
        )
        for name in vars(total):
            setattr(total, name, getattr(total, name) + getattr(s, name))
    print("-" * len(header))
    print(
        f"{'total':<18}{total.runs:>6}{total.reported_commits:>9}{total.in_flight_lost:>11}"
        f"{total.in_flight_recovered:>11}{total.no_crash:>10}{total.violations:>12}"
    )
    print(f"\nrows in database at the end: {total_rows}   elapsed: {elapsed:.1f}s")


def parent_main(runs: int, seed: int | None) -> int:
    seed = seed if seed is not None else random.randrange(2**32)
    rng = random.Random(seed)
    work_dir = Path(tempfile.mkdtemp(prefix="minidb-crash-"))
    db_path = work_dir / "crash.db"
    print(f"crash test: {runs} runs, seed {seed}, order {TREE_ORDER}, db {db_path}")

    stats = {mode: ModeStats() for mode in MODES}
    ever_committed: set[int] = set()
    next_batch = 1
    start = time.monotonic()
    failed: RunResult | None = None

    for i in range(runs):
        mode = MODES[i % len(MODES)]
        result = run_once(db_path, work_dir, mode, next_batch, ever_committed, rng)
        if result.started:
            next_batch = result.started[-1] + 1  # never reuse a batch id, even a lost one

        s = stats[mode]
        s.runs += 1
        s.reported_commits += len(result.committed)
        if result.in_flight is None:
            s.no_crash += 1  # killed between transactions or before the first one
        elif result.in_flight_present:
            s.in_flight_recovered += 1
        else:
            s.in_flight_lost += 1
        if result.violations:
            s.violations += 1
            failed = result
            break
        if (i + 1) % 25 == 0:
            print(f"  {i + 1}/{runs} runs ok, {len(ever_committed)} batches committed so far", flush=True)

    counts, _ = scan_batches(db_path)
    print_summary(stats, sum(counts.values()), time.monotonic() - start)

    if failed is not None:
        print(f"\nVIOLATION in run {sum(s.runs for s in stats.values())} (mode {failed.mode}):")
        for line in failed.violations:
            print(f"  - {line}")
        print(f"database kept for inspection: {db_path}")
        return 1

    print("\nOK: no violations")
    shutil.rmtree(work_dir)
    return 0


# ===========================================================================
# Entry point
# ===========================================================================


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runs", type=int, default=60, help="total runs, split evenly over the 6 modes")
    parser.add_argument("--seed", type=int, default=None, help="seed for failpoint arming and kill delays")
    # Internal: used when this file is started as the child process.
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--db", help=argparse.SUPPRESS)
    parser.add_argument("--first-batch", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--max-batches", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--arm-after", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.child:
        child_main(args.db, args.first_batch, args.max_batches, args.arm_after)
        return 0
    return parent_main(args.runs, args.seed)


def test_crash_harness_smoke() -> None:
    """One run per mode, so `pytest -q` exercises the harness itself (the full run is manual)."""
    assert main(["--runs", str(len(MODES)), "--seed", "0"]) == 0


if __name__ == "__main__":
    sys.exit(main())
