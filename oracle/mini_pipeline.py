#!/usr/bin/env python3
"""
mini_pipeline.py - minimal end-to-end demo: recover a scrambled interpreter's opcode
numbering BLIND, by running tiny hand-assembled bytecode "gadgets" and watching what
comes out. The answer key is only opened at the very end, to grade the result.

Run with your stock reference Python:
    $REF mini_pipeline.py <target-python> <target-magic> [truth.json]
e.g.
    $REF mini_pipeline.py ~/builds/p1-s1/bin/python3.10 3901 ~/cpy-remap/testbed/truth/p1-s1.json

Stages (each uses only what earlier stages found):
    0. every byte value alone      -> unused values crash with "unknown opcode" -> pick one as a TRAP
    1. every live value + traps    -> which values just "fall through" on an empty stack
    2. pairs (fall-through, any)   -> the pair that prints our constant = LOAD_CONST + PRINT_EXPR
    3. templates with a HOLE       -> run each template on the target (hole = unknown value) and on
                                      stock Python (hole = each known opcode); matching outputs
                                      = identification ("reference-signature matching")
"""
import importlib.util
import json
import marshal
import opcode as stock
import os
import re
import subprocess
import sys
import tempfile
import time
import types
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import control_flow_instructions # for jump stage

TARGET, TARGET_MAGIC = sys.argv[1], int(sys.argv[2])
TRUTH = sys.argv[3] if len(sys.argv) > 3 else None
REF = sys.executable  # this stock Python is also the reference interpreter
TARGET_HDR = TARGET_MAGIC.to_bytes(2, "little") + b"\r\n" + bytes(12)
REF_HDR = importlib.util.MAGIC_NUMBER + bytes(12)
TMP = tempfile.mkdtemp(prefix="probes_")
POOL = ThreadPoolExecutor(8)
NPROBES = [0]
DEV_MODE = os.getenv("DEV_MODE") == "1"
CACHE_FILE = f"stage3_cache_{TARGET_MAGIC}.json"
CANDIDATE_CACHE = f"diego_cache_{TARGET_MAGIC}.json"

# ---------------------------------------------------------------- assembler + runner
def make_code(instrs, consts=(None,), varnames=()):
    raw = bytes(b for op, arg in instrs for b in (op, arg))

    return types.CodeType(
        0,                          # argcount
        0,                          # posonlyargcount
        0,                          # kwonlyargcount
        len(varnames),              # nlocals
        64,                         # stacksize
        0,                          # flags
        raw,                        # bytecode
        tuple(consts),              # constant table
        (),                         # names
        tuple(varnames),            # local variable names
        "<probe>",                  # filename
        "<module>",                 # code object name
        0,                          # firstlineno
        bytes([2, 1]) * len(instrs), # linetable
        (),                         # freevars
        ()                          # cellvars
    )


def run(instrs, consts=(None,), on="target", varnames=()):    
    py, hdr = (TARGET, TARGET_HDR) if on == "target" else (REF, REF_HDR)
    path = os.path.join(TMP, f"{time.perf_counter_ns()}_{os.getpid()}.pyc")
    with open(path, "wb") as f:
        f.write(hdr + marshal.dumps(make_code(instrs, consts, varnames)))
    NPROBES[0] += 1
    try:
        r = subprocess.run([py, "-I", "-S", path], capture_output=True, timeout=2)
        return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "", ""
    finally:
        os.unlink(path)


def signature(res):
    """Reduce a run to something comparable across interpreters."""
    rc, out, err = res
    if rc == "TIMEOUT":
        return ("TIMEOUT",)
    if rc < 0:
        return ("CRASH",)
    norm = lambda s: re.sub(r"0x[0-9a-f]+", "0x?", s.strip())
    trap = re.findall(r"XXX lineno: (-?\d+), opcode: \d+", err)
    last = norm(err.splitlines()[-1]) if err.strip() else ""
    return (rc, norm(out), last, tuple(trap))


def pmap(fn, items):
    return list(POOL.map(fn, items))


# ---------------------------------------------------------------- stage 0: find traps
def stage0():
    def probe(v):
        _, _, err = run([(v, 0)])
        return v, re.search(rf"XXX lineno: 1, opcode: {v}\b", err) is not None
    unused = sorted(v for v, u in pmap(probe, range(256)) if u)
    live = sorted(set(range(256)) - set(unused))
    return unused, live


# ---------------------------------------------------------------- stage 1: fall-through ops
def stage1(live, T):
    sled = [(T, 0)] * 4

    def probe(v):
        _, _, err = run([(v, 0)] + sled)
        return v, bool(re.search(r"XXX lineno: 2, opcode", err))
    return sorted(v for v, ok in pmap(probe, live) if ok)


# ---------------------------------------------------------------- stage 2: output module
def stage2(fall, live, T):
    pairs = [(f, c) for f in fall for c in live if c != f]

    def probe(p):
        f, c = p
        _, out, _ = run([(f, 0), (c, 0), (T, 0), (T, 0)], consts=("c0_marker",))
        return p, out.strip()
    hits = [p for p, out in pmap(probe, pairs) if out == "'c0_marker'"]
    # confirm: the right pair prints whatever constant we give it
    for f, c in hits:
        _, out, _ = run([(f, 0), (c, 0), (T, 0)], consts=(12345,))
        if out.strip() == "12345":
            return f, c
    raise SystemExit(f"stage 2: no LOAD_CONST/PRINT_EXPR pair found (candidates {hits})")


# ---------------------------------------------------------------- stage 3: signature matching
PAD = ["p0", "p1", "p2", "p3"]
TEMPLATES = {
    # name: (operand constants pushed before the hole, how many results to print)
    "bin_values": ([13, 6], 1),        # distinct numeric result per arithmetic op
    "bin_errors": ([1, None], 1),      # TypeError text names the operator: '+' vs '+='
    "unary_str": (["s"], 1),           # 'bad operand type for unary -'
    "unary_int": ([5], 1),
    "stack_dump": (["a", "b", "c", "d"], 4),   # shows how the op rearranged the stack
}


def template(hole, LC, PE, T, operands, nprint):
    consts = PAD + operands
    instrs = [(LC, i) for i in range(len(consts))] + [(hole, 0)] + [(PE, 0)] * nprint + [(T, 0)] * 2
    return instrs, consts


def sig_vector(hole, LC, PE, T, on):
    signatures = []

    for operands, nprint in TEMPLATES.values():

        # 1. Construct instructions
        instrs, consts = template(
            hole, LC, PE, T, operands, nprint
        )

        # 2. Execute instructions
        result = run(instrs, consts, on=on)

        # 3. Analyze output
        sig = signature(result)

        # 4. Save the result
        signatures.append(sig)

    return tuple(signatures)


def stage3(live, LC, PE, T):
    # reference: stock numbering, every opcode in the hole
    sLC, sPE = stock.opmap["LOAD_CONST"], stock.opmap["PRINT_EXPR"]
    sT = next(v for v in range(256) if stock.opname[v].startswith("<"))
    names = [n for n in stock.opmap if n not in ("LOAD_CONST", "PRINT_EXPR")]
    ref_sigs = dict(zip(names, pmap(lambda n: sig_vector(stock.opmap[n], sLC, sPE, sT, "ref"), names)))
    by_sig = defaultdict(list)
    for n, s in ref_sigs.items():
        by_sig[s].append(n)
    # target: every unknown live value in the hole
    unknown = [v for v in live if v not in (LC, PE)]
    tgt_sigs = dict(zip(unknown, pmap(lambda v: sig_vector(v, LC, PE, T, "target"), unknown)))
    found, ambiguous = {}, {}
    for v, s in tgt_sigs.items():
        cands = by_sig.get(s, [])
        if len(cands) == 1:
            found[v] = cands[0]
        elif cands:
            ambiguous[v] = cands
    # only keep identifications whose signature is unique on both sides (bijection)
    counts = defaultdict(int)
    for n in found.values():
        counts[n] += 1
    found = {v: n for v, n in found.items() if counts[n] == 1}
    return found, ambiguous

def recover_fast_ops(live, T, recovered):

    opmap = {
        name: v for v, name in recovered.items()
    }

    unknown = [
        v for v in live
        if v not in recovered
    ]

    LC = opmap["LOAD_CONST"]
    PE = opmap["PRINT_EXPR"]

    consts = (42, 99)
    varnames = ("x", "y")

    # --------------------------------------------------
    # Candidate discovery
    # --------------------------------------------------

    if DEV_MODE and os.path.exists(CANDIDATE_CACHE):

        with open(CANDIDATE_CACHE, "r") as f:
            candidates = [tuple(pair) for pair in json.load(f)]

    else:

        candidates = []

        for SF in unknown:
            for LF in unknown:

                if SF == LF:
                    continue

                instrs = [
                    (LC, 0),
                    (SF, 0),
                    (LC, 1),
                    (LF, 0),
                    (PE, 0),
                    (PE, 0),
                    (T, 0)
                ]

                rc, stdout, stderr = run(
                    instrs,
                    consts=consts,
                    varnames=varnames,
                    on="target"
                )

                if stdout.strip() == "42\n99":
                    candidates.append((SF, LF))

        with open(CANDIDATE_CACHE, "w") as f:
            json.dump(candidates, f, indent=4)

    # --------------------------------------------------
    # Candidate confirmation
    # --------------------------------------------------

    confirmed = []

    for SF, LF in candidates:

        tests = [
            # Test 1: Different constants
            (
                [
                    (LC, 0),
                    (SF, 0),
                    (LC, 1),
                    (LF, 0),
                    (PE, 0),
                    (PE, 0),
                    (T, 0)
                ],
                ("hello", "world"),
                "'hello'\n'world'"
            ),

            # Test 2: Different local indices
            (
                [
                    (LC, 0),
                    (SF, 0),
                    (LC, 1),
                    (SF, 1),
                    (LF, 0),
                    (PE, 0),
                    (LF, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (42, 99),
                "42\n99"
            ),

            # Test 3: Overwriting local variables
            (
                [
                    (LC, 0),
                    (SF, 0),
                    (LC, 1),
                    (SF, 0),
                    (LF, 0),
                    (PE, 0),
                    (T, 0)
                ],
                (42, 99),
                "99"
            ),

            # Test 4: Repeated loading
            (
                [
                    (LC, 0),
                    (SF, 0),
                    (LF, 0),
                    (PE, 0),
                    (LF, 0),
                    (PE, 0),
                    (T, 0)
                ],
                (42,),
                "42\n42"
            )
        ]

        passed = True

        for instrs, test_consts, expected in tests:

            rc, stdout, stderr = run(
                instrs,
                consts=test_consts,
                varnames=varnames,
                on="target"
            )

            if not (
                stdout.strip() == expected
                and rc == 1
                and re.search(
                    rf"XXX lineno: {len(instrs)}, opcode: {T}\b",
                    stderr
                )
            ):
                passed = False
                break

        if passed:
            confirmed.append((SF, LF))

    # --------------------------------------------------
    # Return uniquely identified opcodes
    # --------------------------------------------------

    if len(confirmed) == 1:

        SF, LF = confirmed[0]

        return {
            SF: "STORE_FAST",
            LF: "LOAD_FAST"
        }

    return {}

def recover_delete_fast(live, T, recovered):

    opmap = {
        name: v for v, name in recovered.items()
    }

    # Ensure required opcodes have been recovered
    required = ("LOAD_CONST", "PRINT_EXPR", "STORE_FAST", "LOAD_FAST")

    if not all(name in opmap for name in required):
        return {}

    if "DELETE_FAST" in opmap:
        return {}

    unknown = [
        v for v in live
        if v not in recovered
    ]

    LC = opmap["LOAD_CONST"]
    PE = opmap["PRINT_EXPR"]
    SF = opmap["STORE_FAST"]
    LF = opmap["LOAD_FAST"]

    consts = (42, 99)
    varnames = ("x", "y")

    confirmed = []

    for DF in unknown:

        tests = [
            # Test 1: Delete initialized x
            (
                [
                    (LC, 0),
                    (SF, 0),
                    (DF, 0),
                    (LF, 0),
                    (PE, 0),
                    (T, 0)
                ],
                "",
                "UnboundLocalError: local variable 'x' referenced before assignment",
                False
            ),

            # Test 2: Delete initialized y
            (
                [
                    (LC, 1),
                    (SF, 1),
                    (DF, 1),
                    (LF, 1),
                    (PE, 0),
                    (T, 0)
                ],
                "",
                "UnboundLocalError: local variable 'y' referenced before assignment",
                False
            ),

            # Test 3: Deleting x does not affect y
            (
                [
                    (LC, 0),
                    (SF, 0),
                    (LC, 1),
                    (SF, 1),
                    (DF, 0),
                    (LF, 1),
                    (PE, 0),
                    (T, 0)
                ],
                "99",
                "SystemError: unknown opcode",
                True
            ),

            # Test 4: Delete an unbound variable
            (
                [
                    (DF, 0),
                    (T, 0)
                ],
                "",
                "UnboundLocalError: local variable 'x' referenced before assignment",
                False
            ),

            # Test 5: Delete and reassign x
            (
                [
                    (LC, 0),
                    (SF, 0),
                    (DF, 0),
                    (LC, 1),
                    (SF, 0),
                    (LF, 0),
                    (PE, 0),
                    (T, 0)
                ],
                "99",
                "SystemError: unknown opcode",
                True
            )
        ]

        passed = True

        for instrs, expected_out, expected_err, expect_trap in tests:

            rc, stdout, stderr = run(
                instrs,
                consts=consts,
                varnames=varnames,
                on="target"
            )

            reached_trap = bool(
                re.search(
                    rf"XXX lineno: {len(instrs)}, opcode: {T}\b",
                    stderr
                )
            )

            if not (
                rc == 1
                and stdout.strip() == expected_out
                and stderr.strip().endswith(expected_err)
                and reached_trap == expect_trap
            ):
                passed = False
                break

        if passed:
            confirmed.append(DF)

    if len(confirmed) == 1:
        return {
            confirmed[0]: "DELETE_FAST"
        }

    return {}

# ---------------------------------------------------------------- diego stage

def diego_stage(live, T, recovered):

    before = len(recovered)

    recovered.update(recover_fast_ops(live, T, recovered))
    recovered.update(recover_delete_fast(live, T, recovered))

    print(f"[diego stage] {len(recovered) - before} more identified")

# ---------------------------------------------------------------- main
def main():
    t0 = time.perf_counter()

    if DEV_MODE:
        with open(CACHE_FILE, "r") as f:
            cache = json.load(f)

        live = cache["live"]
        T = cache["T"]
        recovered = {int(v): n for v, n in cache["recovered"].items()}

        print(f"[DEV MODE] Loaded {CACHE_FILE}")

    else:
        unused, live = stage0()
        T = unused[0]
        print(f"[stage 0] {len(live)} live values, {len(unused)} unused; trap = {T}")

        fall = stage1(live, T)
        print(f"[stage 1] {len(fall)} values fall through on an empty stack: {fall}")

        LC, PE = stage2(fall, live, T)
        recovered = {LC: "LOAD_CONST", PE: "PRINT_EXPR"}
        print(f"[stage 2] LOAD_CONST = {LC}, PRINT_EXPR = {PE}")

        found, ambiguous = stage3(live, LC, PE, T)
        recovered.update(found)
        print(f"[stage 3] {len(found)} more identified by signature matching; {len(ambiguous)} values in tie groups")
        #debugging:
        for v, cands in ambiguous.items():
            print(f"  tie: {v} could be {cands}")

        # Cache intermediate results for development
        with open(CACHE_FILE, "w") as f:
            json.dump({
                "live": live,
                "T": T,
                "recovered": recovered
            }, f, indent=4)

    # jump stage  
    before = len(recovered)
    #recovered.update(control_flow_instructions.run_control_flow_stage(recovered, live, T, run, signature, pmap))
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_jump_fingerprint, control_flow_instructions.JUMP_NAMES))
    print(f"[jump stage] {len(recovered) - before} more identified")

    # match stage
    before = len(recovered)
    #recovered.update(control_flow_instructions.run_match_stage(recovered, live, T, run, signature, pmap))
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_match_fingerprint, control_flow_instructions.MATCH_NAMES))
    print(f"[match stage] {len(recovered) - before} more identified")

    # dict stage
    before = len(recovered)
    #recovered.update(control_flow_instructions.run_dict_stage(recovered, live, T, run, signature, pmap))
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_dict_fingerprint, control_flow_instructions.DICT_NAMES))
    print(f"[dict stage] {len(recovered) - before} more identified")

    diego_stage(live, T, recovered)

    print(f"done: {len(recovered)}/{len(live)} opcodes recovered, {NPROBES[0]} probes, {time.perf_counter()-t0:.1f}s")

    if TRUTH:
        truth = {int(k): v for k, v in json.load(open(TRUTH))["map"].items()}
        right = [v for v, n in recovered.items() if truth.get(v) == n]
        wrong = {v: (n, truth.get(v)) for v, n in recovered.items() if truth.get(v) != n}
        print(f"\nGRADE vs {os.path.basename(TRUTH)}: {len(right)} correct, {len(wrong)} wrong, "
              f"{len(live) - len(recovered)} not yet recovered")
        if wrong:
            print("  wrong (guessed, actual):", wrong)
        print("  recovered:", ", ".join(sorted(recovered.values())))


if __name__ == "__main__":
    main()