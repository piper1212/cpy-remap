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

# assembles a list of (opcode, arg) pairs into a real Python code object: 2 bytes per instruction, plus the constants and variable-name tables
def make_code(instrs, consts=(None,), varnames=(), names=()):
    raw = bytes(b for op, arg in instrs for b in (op, arg))

    # types.CodeType() takes in bytecode and wraps it alongside metadata the Python VM needs to run it (like consts and varnames) to repackage into executable object
    return types.CodeType(
        0,                          # argcount
        0,                          # posonlyargcount
        0,                          # kwonlyargcount
        len(varnames),              # nlocals
        64,                         # stacksize
        0,                          # flags
        raw,                        # bytecode
        tuple(consts),              # constant table
        tuple(names),                         # names
        tuple(varnames),            # local variable names
        "<probe>",                  # filename
        "<module>",                 # code object name
        0,                          # firstlineno
        bytes([2, 1]) * len(instrs), # linetable
        (),                         # freevars
        ()                          # cellvars
    )

# calls make_code, writes the result as a .pyc file, and executes it on the scrambled Python (on="target") or normal Python (on="ref"). Returns exit code, stdout and stderr, or "TIMEOUT" after 2 s
def run(instrs, consts=(None,), on="target", varnames=(), names=()):    
    # if on="target", makes the .pyc using scrambled Python
    # if on="ref", makes the .pyc using stock Python
    # instrs is the list of (opcode, arg) pairs
    # onsts the constants table
    # on says which interpreter to use
    # varnames gives local variable names
    py, hdr = (TARGET, TARGET_HDR) if on == "target" else (REF, REF_HDR) # picks the interpreter and its matching .pyc header
    path = os.path.join(TMP, f"{time.perf_counter_ns()}_{os.getpid()}.pyc") # unique temporary .pyc file name
    with open(path, "wb") as f:
        f.write(hdr + marshal.dumps(make_code(instrs, consts, varnames, names))) # writes result of make_code as a .pyc file
    NPROBES[0] += 1
    try:
        r = subprocess.run([py, "-I", "-S", path], capture_output=True, timeout=2)  # starts a new Python process
        return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace") # r.returncode: how the process exited. 0 means normal, 1 means Python error, negative means killed by crash signal
                                                                                                  # r.stdout: what PRINT_EXPR printed. comes back as raw bytes, so decode() to turn into text
                                                                                                  # r.stderr: error output (includes traps and the final error message)
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "", ""
    finally:
        os.unlink(path)

# takes in the run() output and creates a comparable tuple out of it (to compare between interpreters. if normal and scrambled Python behave same way, they will have equal tuples)
def signature(res):
    """Reduce a run to something comparable across interpreters."""
    rc, out, err = res # returncode, stdout, stderr
    if rc == "TIMEOUT":
        return ("TIMEOUT",)
    if rc < 0:
        return ("CRASH",)
    norm = lambda s: re.sub(r"0x[0-9a-f]+", "0x?", s.strip()) # strip whitespace and replace mem addresses with 0x? bc they'll change each time
    trap = re.findall(r"XXX lineno: (-?\d+), opcode: \d+", err) # for every trap message in stderr get just the line number (ignores the opcode number bc that will be different on each interpreter. the line number shows where execution ended up)
    last = norm(err.splitlines()[-1]) if err.strip() else "" # keep the final error message. example is SystemError: unknown opcode. which means it reached the trap normally
    return (rc, norm(out), last, tuple(trap))   # rc - (1 means exited with error, which is normal when trap fires)
                                                # norm(out)  - what PRINT_EXPR printed
                                                # last - how the run gadget ended
                                                # tuple(trap) - which line the trap fired on

# POOL from earlier created pool of 8 worker threads. 
# POOL.map(fn, items) hands the items to those 8 worker threads so that 8 things can run at once
def pmap(fn, items):
    return list(POOL.map(fn, items))


# ---------------------------------------------------------------- stage 0: find traps

# stage0() finds which of the 256 possible byte values are real opcodes in scrambled Python and which are unused
# One of the unused values found will be used as a trap that all the later tests will need 
def stage0():
    def probe(v):# test one byte value v (single instruction)
        _, _, err = run([(v, 0)]) # Keep just stderr. 
                                    # for example, when CPython 3.10 hits a byte value that isn't a real opcode, it prints
                                    # XXX lineno: (the line number), opcode: (the opcode number)
                                    # SystemError: unknown opcode
        return v, re.search(rf"XXX lineno: 1, opcode: {v}\b", err) is not None  # returns (v, True) if v is unused
                                                                                # returns (v, False) if v is real opcode
    unused = sorted(v for v, u in pmap(probe, range(256)) if u)
    live = sorted(set(range(256)) - set(unused))
    return unused, live # (set unused opcodes), (set used opcodes)


# ---------------------------------------------------------------- stage 1: fall-through ops

# stage1() finds which opcodes run fine on an empty stack. 
# It runs each opcode alone followed by traps, and checks whether execution reaches the traps
# stage2 will use the list returned to narrow down where LOAD_CONST is.
def stage1(live, T):
    # live: all 127 opcodes 
    # T: trap
    sled = [(T, 0)] * 4 # trap sled
    def probe(v):
        _, _, err = run([(v, 0)] + sled)
        return v, bool(re.search(r"XXX lineno: 2, opcode", err)) # check if execution moved onto the next instruction by checking if it hit the first trap
                                                                 # means v ran but didn't jump and didn't crash
                                                                 # So returns (v, True) for the instructions that fall through on an empty stack. LOAD_CONST is one of these instructions
    return sorted(v for v, ok in pmap(probe, live) if ok) # return candidates for LOAD_CONST (should be 17)


# ---------------------------------------------------------------- stage 2: output module

# finds LOAD_CONST and PRINT_EXPR. These opcodes are needed for later tests
# LOAD_CONST puts a value on the stack and PRINT_EXPR prints it, so we use them together to see what's happening inside interpreter
# Try every pair of opcodes (with the first coming from the first 17 opcodes that fall through on an empty stack). The pair that prints the marker string must be LOAD_CONST and PRINT_EXPR
def stage2(fall, live, T):
    # fall: the 17 opcodes that fall through on an empty stack
    # live: all 127 opcodes 
    # T: trap
    pairs = [(f, c) for f in fall for c in live if c != f]

    def probe(pair):
        first, second = pair
        _, out, _ = run([(first, 0), (second, 0), (T, 0), (T, 0)], consts=("c0_marker",))
        return out.strip() == "'c0_marker'"

    # run every pair and keep the ones that printed the marker
    results = pmap(probe, pairs) # run each pair and returns list of booleans (True if printed c0_marker)
    hits = []
    for pair, keep in zip(pairs, results): # zip() walks through the two lists side by side and gives one iteam from each at a time
        if keep:
            hits.append(pair)
    #hits = [pair for pair, ok in zip(pairs, results) if ok]

    # confirm: the right pair prints whatever constant we give it
    # just double check
    for first, second in hits:
        _, out, _ = run([(first, 0), (second, 0), (T, 0)], consts=(12345,))
        if out.strip() == "12345":
            return first, second
    raise SystemExit(f"stage 2: no LOAD_CONST/PRINT_EXPR pair found (candidates {hits})")


# ---------------------------------------------------------------- stage 3: signature matching
PAD = ["p0", "p1", "p2", "p3"]

# (operands, num to print)
TEMPLATES = {
    # name: (operand constants pushed before the hole, how many results to print)
    "bin_values": ([13, 6], 1),        # distinct numeric result per arithmetic op. [13, 6] is operands, the values to load right before the hole. and 1 is nprint, which is how many times to print afterwards
    "bin_errors": ([1, None], 1),      # TypeError text names the operator: '+' vs '+='
    "unary_str": (["s"], 1),           # 'bad operand type for unary -'
    "unary_int": ([5], 1),
    "stack_dump": (["a", "b", "c", "d"], 4),   # shows how the op rearranged the stack
}

"""
template() example of BINARY_ADD (opcode 23)
template(23 - BINARY_ADD, 100 - LOAD_CONST, 70 - PRINT_EXPR, 0 - Trap, operands - [13, 6] so load 13 and 6 before the hole, 1 - nprint print once)
consts = PAD + operands = ["p0", "p1", "p2", "p3", 13, 6]
instrs = [(100, 0), (100, 1), (100, 2), (100, 3), (100, 4), (100, 5)] LOAD_CONST each constant
                                                                        0, 1, 2, 3, 4, 5 are the indexes. so these are the indexes of the values in const to push 
                                                                        which are "p0", "p1", "p2", "p3", 13, 6.  so LOAD_CONST 0 pushes consts[0] which is p0
        + [(23, 0)] (hole, 0) so BINARY_ADD
        + [(70, 0)] * 1  so PRINT_EXPR once
        + [(0, 0)] * 2 so 2 traps
instrs and consts are returned. running that prints 19
"""

# builds the test program for stage3
def template(hole, LC, PE, T, operands, nprint):
    # hole: opcode number being tested
    # LC: LOAD_CONST opcode number
    # PE: PRINT_EXPR opcode number
    # T: trap opcode number
    # operands, nprint: one entry from TEMPLATES
    consts = PAD + operands 
    instrs = [(LC, i) for i in range(len(consts))] + [(hole, 0)] + [(PE, 0)] * nprint + [(T, 0)] * 2
    return instrs, consts




# Loop over the 5 templates, splitting each into operands and nprint
# execute each. on ref Python if on="ref" and scrambled if on="target"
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


# ---------------------------------------------------------------- diego stage

def diego_stage(live, T, recovered):

    before = len(recovered)

    recovered.update(recover_fast_ops(live, T, recovered))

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
        # get set of unused and live opcodes
        # get first element of unused to be used as trap. This will be used later bc it always gives SystemError: unknown opcode plus XXX lineno: N. This stops the program cleanly and reports where the execution was through the line number.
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
    print(f"[jump stage] {len(recovered) - before} more identified (we want 6)")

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

    # extended arg stage
    before = len(recovered)
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_extended_arg_fingerprint, control_flow_instructions.EXTENDED_ARG_NAMES))
    print(f"[extended arg stage] {len(recovered) - before} more identified")

    # rot_n stage
    before = len(recovered)
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_rot_n_fingerprint, control_flow_instructions.ROT_N_NAMES))
    print(f"[rot_n stage] {len(recovered) - before} more identified")

    # nop and setup annotations stage
    before = len(recovered)
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_nop_and_annotations_fingerprint, control_flow_instructions.NOP_AND_ANNOTATIONS_NAMES))
    print(f"[nop and setup_annotations stage] {len(recovered) - before} more identified (wanting 2)")

    # import_from stage
    before = len(recovered)
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_import_from_fingerprint, control_flow_instructions.IMPORT_FROM_NAMES))
    print(f"[import_from stage] {len(recovered) - before} more identified (wanting 1)")

    # for_iter stage
    before = len(recovered)
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_for_iter_fingerprint, control_flow_instructions.FOR_ITER_NAMES))
    print(f"[for_iter stage] {len(recovered) - before} more identified (wanting 1)")

    # get iter stage
    before = len(recovered)
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, control_flow_instructions.get_get_iter_fingerprint, control_flow_instructions.GET_ITER_NAMES))
    print(f"[get_iter stage] {len(recovered) - before} more identified (wanting 2)")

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