#!/usr/bin/env python3
"""
shuffle_opcodes.py - scramble CPython 3.10's opcode numbering and record ground truth.

Edits a COPY of CPython's Lib/opcode.py in place, giving every opcode a new
number chosen from a seeded RNG, and writes truth.json (new value -> opname).
Building CPython from the edited tree gives an interpreter with that numbering.

Usage (run with your stock reference Python, $REF):
    $REF shuffle_opcodes.py <path/to/Lib/opcode.py> <seed> <p1|p2> <truth.json> [--magic N] [--name NAME]

    p1 = partition-preserving: ops that take no argument (old value < 90) stay in 1..89,
         ops that take an argument (old value >= 90) stay in 90..255.
    p2 = full: every op can land anywhere in 1..255.

What gets rewritten (all in Lib/opcode.py):
    - the 127 declarations: def_op/name_op/jrel_op/jabs_op('NAME', N)
    - the separate constant line: EXTENDED_ARG = 144
    - the 10 lines that hard-code old numbers: hasconst/hascompare/haslocal/hasfree.append(N)
Value 0 is left unused.

Self-checks (the script exits non-zero if any fail):
    - exactly 127 declarations, 127 distinct new values in 1..255
    - p1 keeps the no-arg / arg split
    - executing the rewritten file yields exactly the new opmap
    - every has* list names the same opcodes as stock
"""
import argparse
import json
import random
import re
import runpy
import sys

HAVE_ARGUMENT = 90
EXPECTED_OPS = 127

DECL_RE = re.compile(r"^(def_op|name_op|jrel_op|jabs_op)\('(\w+)', (\d+)\)", re.M)
EXTARG_RE = re.compile(r"^EXTENDED_ARG = (\d+)", re.M)
APPEND_RE = re.compile(r"^(has\w+)\.append\((\d+)\)", re.M)
HAS_LISTS = ["hasconst", "hasname", "hasjrel", "hasjabs", "haslocal", "hascompare", "hasfree"]


def fail(msg):
    sys.exit(f"shuffle_opcodes: FAILED: {msg}")


def load_namespace(path):
    """Execute an opcode.py file and return its globals (opmap, opname, has* lists...)."""
    return runpy.run_path(path)


def names_of(ns, listname):
    return sorted(ns["opname"][v] for v in ns[listname])


def choose_values(old, perm, rng):
    """old: {name: old_value}. Returns {name: new_value}."""
    names = sorted(old)  # sorted -> same seed gives same result regardless of file order
    if perm == "p1":
        lo = [n for n in names if old[n] < HAVE_ARGUMENT]
        hi = [n for n in names if old[n] >= HAVE_ARGUMENT]
        new = dict(zip(lo, rng.sample(range(1, HAVE_ARGUMENT), len(lo))))
        new.update(zip(hi, rng.sample(range(HAVE_ARGUMENT, 256), len(hi))))
    else:
        new = dict(zip(names, rng.sample(range(1, 256), len(names))))
    return new


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("opcode_py", help="path to a COPY of Lib/opcode.py (edited in place)")
    ap.add_argument("seed", type=int)
    ap.add_argument("perm", choices=["p1", "p2"])
    ap.add_argument("truth", help="where to write truth.json")
    ap.add_argument("--magic", type=int, default=None, help="the build's .pyc magic number, recorded in truth.json")
    ap.add_argument("--name", default=None, help="build name for truth.json (default: <perm>-s<seed>)")
    args = ap.parse_args()

    src = open(args.opcode_py).read()

    # stock state, taken from the file before editing
    stock = load_namespace(args.opcode_py)
    if stock["opmap"].get("LOAD_CONST") != 100:
        fail("this file is not stock (LOAD_CONST != 100) - start from a fresh copy of Lib/opcode.py")

    # 1. parse the declarations
    old = {m.group(2): int(m.group(3)) for m in DECL_RE.finditer(src)}
    if len(old) != EXPECTED_OPS:
        fail(f"found {len(old)} declarations, expected {EXPECTED_OPS}")
    old_by_value = {v: n for n, v in old.items()}

    # 2. choose new numbers
    new = choose_values(old, args.perm, random.Random(args.seed))

    # 3. rewrite declarations
    src = DECL_RE.sub(lambda m: f"{m.group(1)}('{m.group(2)}', {new[m.group(2)]})", src)

    # 4. rewrite the EXTENDED_ARG constant
    src, n = EXTARG_RE.subn(f"EXTENDED_ARG = {new['EXTENDED_ARG']}", src)
    if n != 1:
        fail(f"expected 1 'EXTENDED_ARG = N' line, found {n}")

    # 5. rewrite hard-coded has*.append(N) lines: old number -> name -> new number
    def fix_append(m):
        old_val = int(m.group(2))
        if old_val not in old_by_value:
            fail(f"{m.group(0)} refers to unknown opcode {old_val}")
        return f"{m.group(1)}.append({new[old_by_value[old_val]]})"

    src, n = APPEND_RE.subn(fix_append, src)
    if n != 10:
        fail(f"expected 10 hard-coded has*.append(N) lines, rewrote {n}")

    open(args.opcode_py, "w").write(src)

    # 6. self-checks on the rewritten file
    values = sorted(new.values())
    if len(set(values)) != EXPECTED_OPS or values[0] < 1 or values[-1] > 255:
        fail("new values are not 127 distinct numbers in 1..255")
    if args.perm == "p1":
        for name, v in new.items():
            if (old[name] < HAVE_ARGUMENT) != (v < HAVE_ARGUMENT):
                fail(f"p1 split broken for {name}: {old[name]} -> {v}")

    after = load_namespace(args.opcode_py)
    if after["opmap"] != new:
        fail("executing the rewritten file does not give the intended opmap")
    for lst in HAS_LISTS:
        if names_of(after, lst) != names_of(stock, lst):
            fail(f"{lst} names changed: {names_of(stock, lst)} -> {names_of(after, lst)}")
    if after["EXTENDED_ARG"] != new["EXTENDED_ARG"]:
        fail("EXTENDED_ARG constant does not match its opcode")

    # 7. ground truth
    truth = {
        "build": args.name or f"{args.perm}-s{args.seed}",
        "seed": args.seed,
        "perm": args.perm,
        "magic": args.magic,
        "cpython": "3.10.22",
        "map": {str(v): n for n, v in sorted(new.items(), key=lambda kv: kv[1])},
    }
    with open(args.truth, "w") as f:
        json.dump(truth, f, indent=1)

    print(f"ok: {truth['build']} - 127 opcodes shuffled ({args.perm}, seed {args.seed}); "
          f"LOAD_CONST={new['LOAD_CONST']} PRINT_EXPR={new['PRINT_EXPR']} EXTENDED_ARG={new['EXTENDED_ARG']}; "
          f"truth -> {args.truth}")


if __name__ == "__main__":
    main()