#!/usr/bin/env python3
"""
run_pydecipher_benchmarks.py - baseline: run pydecipher's differential `remap` on the same scrambled builds
as run_benchmarks.py, at shrinking corpus sizes, and grade each result against truth.json.

What it measures: how many opcodes the differential method recovers when the attacker gives us
100% / 10% / 1% / ... of the scrambled interpreter's compiled stdlib (.pyc files).
The reference side (normal Python's stdlib) is always complete: the analyst has their own clean Python.

Run it with the venv python that has pydecipher installed (and patched with patch_pydecipher.py):
    source ~/venv/bin/activate
    python benchmarks/run_pydecipher_benchmarks.py --profiles p1 p2 --seeds 1:10 --sizes 100,10,1,0.1,1n --draws 3

--sizes: comma list. a plain number = percent of the build's .pyc files; a number + "n" = that many files
         (e.g. 1n = one random file). 100 always runs once (no randomness).
--draws: random samples per size (except 100). each draw uses a fixed seed, so reruns pick the same files.

Output: benchmarks/results/pydecipher/<profile>-s<seed>-<size>-d<draw>.json per run,
        benchmarks/results/pydecipher/pydecipher_summary.csv for everything.
Builds must already exist (make them with testbed/build.sh or run_benchmarks.py).
Interrupted runs resume: finished runs are skipped.
"""
import argparse
import csv
import json
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]                    # the repo (cpy-remap/)
BUILDS = ROOT.parent / "builds"                                # builds/ next to the repo, same as run_benchmarks.py
REF_LIB = BUILDS / "ref" / "lib" / "python3.10"                # normal Python's compiled stdlib = reference side
RESULTS = ROOT / "benchmarks" / "results" / "pydecipher"
REMAP = Path(sys.executable).parent / "remap"                  # the remap command installed in this venv

FIELDS = [
    "method", "profile", "seed", "corpus", "draw", "n_files", "status",
    "correct", "wrong", "missing", "guesses",
    "coverage", "precision", "seconds",
]


def parse_size(s):
    """'10' -> ('pct', 10.0);  '1n' -> ('count', 1)"""
    s = s.strip()
    return ("count", int(s[:-1])) if s.endswith("n") else ("pct", float(s))


def pick_files(all_files, size, rng):
    """choose which scrambled .pyc files the 'attacker' gave us for this run"""
    kind, value = size
    if kind == "pct":
        if value >= 100:
            return list(all_files)
        k = max(1, round(len(all_files) * value / 100))
    else:
        k = min(value, len(all_files))
    return rng.sample(all_files, k)


def grade(remapping_file, truth):
    """count only entries pydecipher observed (guess=false); its gap-filling guesses don't count"""
    entries = json.loads(remapping_file.read_text())["remapped_opcodes"]
    observed = {e["remapped_value"]: e["opname"] for e in entries if not e["guess"]}
    guesses = sum(1 for e in entries if e["guess"])
    correct = sum(1 for v, n in observed.items() if truth.get(v) == n)
    wrong = len(observed) - correct
    return correct, wrong, guesses


def run_one(profile, seed, size_str, draw, truth):
    name = f"{profile}-s{seed}-{size_str}-d{draw}"
    result_file = RESULTS / f"{name}.json"
    if result_file.exists():                                   # resume: skip finished runs
        prev = json.loads(result_file.read_text())
        if prev.get("status") in ("ok", "no_opmap"):
            print(f"[SKIP] {name}", flush=True)
            return prev

    scrambled_lib = BUILDS / f"{profile}-s{seed}" / "lib" / "python3.10"
    all_files = sorted(p.relative_to(scrambled_lib) for p in scrambled_lib.rglob("*.pyc"))
    rng = random.Random(f"{profile}-{seed}-{size_str}-{draw}")   # fixed seed -> same files every rerun
    chosen = pick_files(all_files, parse_size(size_str), rng)

    result = {"method": "pydecipher", "profile": profile, "seed": seed, "corpus": size_str,
              "draw": draw, "n_files": len(chosen), "status": "failed"}
    total = len(truth)

    with tempfile.TemporaryDirectory(prefix="pydecipher_") as tmp:
        tmp = Path(tmp)
        if len(chosen) == len(all_files):
            corpus_dir = scrambled_lib                         # 100%: use the build folder directly
        else:
            corpus_dir = tmp / "corpus"                        # subset: copy chosen files, keeping their paths
            for rel in chosen:
                dest = corpus_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(scrambled_lib / rel, dest)
        out_dir = tmp / "out"
        out_dir.mkdir()

        print(f"[RUN] {name} ({len(chosen)} files)", flush=True)
        start = time.perf_counter()
        try:
            subprocess.run(
                [str(REMAP), "--version", "3.10", "-s", str(REF_LIB), "-o", str(out_dir), str(corpus_dir)],
                capture_output=True, timeout=3600,
            )
            result["seconds"] = round(time.perf_counter() - start, 3)
            remapping = next(out_dir.rglob("remapping.txt"), None)
            if remapping is None:
                # pydecipher found nothing usable in this corpus: it recovered 0
                result.update(status="no_opmap", correct=0, wrong=0, missing=total, guesses=0)
            else:
                correct, wrong, guesses = grade(remapping, truth)
                result.update(status="ok", correct=correct, wrong=wrong,
                              missing=total - correct, guesses=guesses)
                shutil.copy2(remapping, RESULTS / f"{name}-remapping.json")   # keep the raw output
        except subprocess.TimeoutExpired:
            result["seconds"] = round(time.perf_counter() - start, 3)
            result["status"] = "timeout"

    if "correct" in result:
        result["coverage"] = round(100 * result["correct"] / total, 4)
        claimed = result["correct"] + result["wrong"]
        result["precision"] = round(100 * result["correct"] / claimed, 4) if claimed else ""
        print(f"[DONE] {name}: {result['correct']} correct, {result['wrong']} wrong, "
              f"{result['seconds']}s", flush=True)
    else:
        print(f"[FAIL] {name}: {result['status']}", flush=True)

    result_file.write_text(json.dumps(result, indent=2))
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profiles", nargs="+", choices=["p1", "p2"], default=["p1"])
    ap.add_argument("--seeds", default="1:5")
    ap.add_argument("--sizes", default="100,10,1,0.1,1n")
    ap.add_argument("--draws", type=int, default=3)
    args = ap.parse_args()

    first, last = map(int, args.seeds.split(":"))
    sizes = [s.strip() for s in args.sizes.split(",")]
    if not REMAP.exists():
        raise SystemExit(f"remap not found at {REMAP}. Run this with the venv python that has pydecipher.")
    if not REF_LIB.exists():
        raise SystemExit(f"reference stdlib missing: {REF_LIB}")
    RESULTS.mkdir(parents=True, exist_ok=True)

    rows = []
    for profile in args.profiles:
        for seed in range(first, last + 1):
            truth_path = ROOT / "testbed" / "truth" / f"{profile}-s{seed}.json"
            if not truth_path.exists() or not (BUILDS / f"{profile}-s{seed}").exists():
                print(f"[MISSING BUILD] {profile}-s{seed}: build it first", flush=True)
                continue
            truth = {int(k): v for k, v in json.loads(truth_path.read_text())["map"].items()}
            for size in sizes:
                n_draws = 1 if parse_size(size) == ("pct", 100.0) else args.draws
                for draw in range(1, n_draws + 1):
                    rows.append(run_one(profile, seed, size, draw, truth))
                    with (RESULTS / "pydecipher_summary.csv").open("w", newline="") as f:
                        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
                        w.writeheader()
                        w.writerows(rows)

    print(f"\n=== DONE: {len(rows)} runs -> {RESULTS / 'pydecipher_summary.csv'}")


if __name__ == "__main__":
    main()