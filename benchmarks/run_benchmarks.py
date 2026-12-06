
#!/usr/bin/env python3

import argparse
import csv
import json
import os
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILDS = ROOT.parent / "builds"
RESULTS = ROOT / "benchmarks" / "results"

REF = BUILDS / "ref" / "bin" / "python3.10"
PIPELINE = ROOT / "oracle" / "mini_pipeline.py"
BUILD_SCRIPT = ROOT / "testbed" / "build.sh"

RESULTS.mkdir(parents=True, exist_ok=True)

ENV = os.environ.copy()
ENV.pop("DEV_MODE", None)
ENV["REF"] = str(REF)

FIELDS = [
    "profile", "seed", "trial", "status",
    "correct", "wrong", "missing",
    "coverage", "precision", "probes",
    "pipeline_seconds", "wall_seconds",
    "peak_rss_bytes"
]


def build_target(profile, seed):
    name = f"{profile}-s{seed}"
    target = BUILDS / name / "bin" / "python3.10"
    truth = ROOT / "testbed" / "truth" / f"{name}.json"

    if not target.exists() or not truth.exists():
        print(f"[BUILD] {name}", flush=True)

        log = RESULTS / f"{name}-build.log"

        with log.open("w") as f:
            subprocess.run(
                ["bash", str(BUILD_SCRIPT),
                 str(seed), profile],
                cwd=ROOT,
                env=ENV,
                stdout=f,
                stderr=subprocess.STDOUT,
                check=True
            )
    else:
        print(f"[REUSE] {name}", flush=True)

    if not target.exists() or not truth.exists():
        raise RuntimeError(f"Incomplete build: {name}")

    return target, truth


def get_magic(target):
    output = subprocess.check_output(
        [
            str(target), "-I", "-S", "-c",
            "import importlib.util; "
            "print(int.from_bytes("
            "importlib.util.MAGIC_NUMBER[:2], 'little'))"
        ],
        text=True,
        timeout=30
    )

    return int(output.strip())


def parse_log(text):
    done = re.search(
        r"done:\s+(\d+)/(\d+) opcodes recovered,\s+"
        r"(\d+) probes,\s+([\d.]+)s",
        text
    )

    grade = re.search(
        r"GRADE.*?:\s+(\d+) correct,\s+"
        r"(\d+) wrong,\s+(\d+) not yet recovered",
        text
    )

    rss = re.search(
        r"(\d+)\s+maximum resident set size",
        text
    )

    if not done or not grade:
        raise ValueError("Incomplete benchmark output")

    recovered, total, probes, seconds = done.groups()
    correct, wrong, missing = map(int, grade.groups())

    if correct + wrong + missing != int(total):
        raise ValueError("Inconsistent grading totals")

    return {
        "correct": correct,
        "wrong": wrong,
        "missing": missing,
        "coverage": round(100 * correct / int(total), 4),
        "precision": round(
            100 * correct / (correct + wrong), 4
        ) if correct + wrong else "",
        "probes": int(probes),
        "pipeline_seconds": float(seconds),
        "peak_rss_bytes": int(rss.group(1)) if rss else ""
    }


def run_trial(profile, seed, trial, target, truth, magic):
    name = f"{profile}-s{seed}-run{trial}"
    log = RESULTS / f"{name}.log"
    result_file = RESULTS / f"{name}.json"

    # Resume interrupted benchmark campaigns.
    if result_file.exists():
        previous = json.loads(result_file.read_text())

        if previous.get("status") == "ok":
            print(f"[SKIP] {name}", flush=True)
            return previous

    print(f"[RUN] {name}", flush=True)

    result = {
        "profile": profile,
        "seed": seed,
        "trial": trial,
        "status": "failed"
    }

    command = [
        "/usr/bin/time", "-l",
        str(REF), "-u", str(PIPELINE),
        str(target), str(magic), str(truth)
    ]

    start = time.perf_counter()

    try:
        with log.open("w") as f:
            process = subprocess.run(
                command,
                cwd=ROOT,
                env=ENV,
                stdout=f,
                stderr=subprocess.STDOUT,
                timeout=1800
            )

        result["wall_seconds"] = round(
            time.perf_counter() - start, 3
        )

        if process.returncode != 0:
            raise RuntimeError(
                f"Exit code {process.returncode}"
            )

        result.update(parse_log(log.read_text()))
        result["status"] = "ok"

        print(
            f"[DONE] {name}: "
            f"{result['correct']} correct, "
            f"{result['wrong']} wrong, "
            f"{result['wall_seconds']}s",
            flush=True
        )

    except Exception as exc:
        result["wall_seconds"] = round(
            time.perf_counter() - start, 3
        )
        print(f"[FAIL] {name}: {exc}", flush=True)

    result_file.write_text(
        json.dumps(result, indent=2)
    )

    return result


def write_csv(rows):
    path = RESULTS / "summary.csv"

    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--profiles", nargs="+",
        choices=["p1", "p2"], default=["p1"]
    )

    parser.add_argument("--seeds", default="1:5")
    parser.add_argument("--trials", type=int, default=3)

    args = parser.parse_args()

    first, last = map(int, args.seeds.split(":"))

    if first > last or args.trials < 1:
        parser.error("Invalid seed range or trial count")

    if not REF.exists():
        raise SystemExit(
            f"Reference interpreter missing: {REF}"
        )

    rows = []

    for profile in args.profiles:
        for seed in range(first, last + 1):

            try:
                target, truth = build_target(profile, seed)
                magic = get_magic(target)

            except Exception as exc:
                print(
                    f"[BUILD FAIL] {profile}-s{seed}: {exc}",
                    flush=True
                )

                for trial in range(1, args.trials + 1):
                    rows.append({
                        "profile": profile,
                        "seed": seed,
                        "trial": trial,
                        "status": "build_failed"
                    })

                write_csv(rows)
                continue

            for trial in range(1, args.trials + 1):
                result = run_trial(
                    profile, seed, trial,
                    target, truth, magic
                )

                rows.append(result)
                write_csv(rows)

    successful = sum(r["status"] == "ok" for r in rows)

    print("\n=== BENCHMARK COMPLETE ===")
    print(f"Successful trials: {successful}/{len(rows)}")
    print(f"Results: {RESULTS / 'summary.csv'}")


if __name__ == "__main__":
    main()
