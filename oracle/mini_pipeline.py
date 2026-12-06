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
import textwrap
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

# ---------------------------------------------------------------- attribute and method probes

OBJECT_SETUP = """
class ProbeObject:

    def __init__(self):
        self.x = 42
        self.y = 99

    def __repr__(self):
        return "probe_object"

    def add(self, a, b):
        return a + b

    def get_x(self):
        return self.x

obj = ProbeObject()

other = ProbeObject()
other.x = 777
other.y = 888
"""

OBJECT_NAMES = (
    "obj",       # 0
    "x",         # 1
    "y",         # 2
    "missing",   # 3
    "add",       # 4
    "get_x",     # 5
    "other",     # 6
    "__name__",  # 7
    "__self__"   # 8
)

# ---------------------------------------------------------------- function probes

FUNCTION_SETUP = """
def combine(a, b, c):
    return a * 100 + b * 10 + c

def subtract(a, b):
    return a - b

def defaults(a, b=10):
    return a + b

def keyword_only(*, x):
    return x
"""

FUNCTION_NAMES = (
    "combine",       # 0
    "subtract",      # 1
    "defaults",      # 2
    "keyword_only"   # 3
)

GEN_START_REPORT = {}
GET_YIELD_FROM_ITER_REPORT = {}
SETUP_ASYNC_WITH_REPORT = {}
END_ASYNC_FOR_REPORT = {}
POP_TOP_REPORT = {}

_SETUP_ASYNC_WITH_PROBE = r'''
import json
import sys
import types

if sys.version_info[:2] != (3, 10):
    raise RuntimeError('SETUP_ASYNC_WITH probe requires Python 3.10')
opmap = json.loads(sys.argv[1])
candidate = json.loads(sys.argv[2])
namespace = {}
exec(compile("""
async def body(cm, fail, error):
    async with cm as value:
        cm.events.append(('body', value))
        if fail:
            raise error
    return 'finished'
""", '<setup-async-with-probe>', 'exec', dont_inherit=True, optimize=0), namespace)
original = namespace['body'].__code__
raw = original.co_code
pattern = [opmap[n] for n in
           ('BEFORE_ASYNC_WITH', 'GET_AWAITABLE', 'LOAD_CONST', 'YIELD_FROM')]
slots = []
for offset in range(0, len(raw) - 10, 2):
    if [raw[offset + i * 2] for i in range(4)] == pattern:
        const_index = raw[offset + 5]
        if (raw[offset + 1] == raw[offset + 3] == raw[offset + 7] == 0
                and const_index < len(original.co_consts)
                and original.co_consts[const_index] is None
                and raw[offset + 10] == opmap['STORE_FAST']):
            slots.append(offset + 8)
if len(slots) != 1:
    raise RuntimeError('could not locate a unique async-with setup slot')
slot = slots[0]
compiler_opcode = raw[slot]
if candidate is not None:
    patched = bytearray(raw)
    patched[slot] = candidate
    code = original.replace(co_code=bytes(patched))
else:
    code = original
body = types.FunctionType(code, namespace)

class Tick:
    def __init__(self, token):
        self.token = token
    def __await__(self):
        yield self.token
        return None

class Manager:
    def __init__(self, suppress, enter_error, exit_error, error):
        self.suppress = suppress
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.error = error
        self.events = []
    async def __aenter__(self):
        self.events.append(('enter',))
        await Tick('enter_pause')
        if self.enter_error:
            raise self.error
        return 'entered_value'
    async def __aexit__(self, typ, value, tb):
        self.events.append(('exit', typ.__name__ if typ else None,
                            value is self.error, tb is not None))
        await Tick('exit_pause')
        if self.exit_error:
            raise self.exit_error
        return self.suppress

def exercise(fail=False, suppress=False, enter_error=False, exit_error=False):
    error = ValueError('body/entry marker')
    exit_exc = LookupError('exit marker') if exit_error else None
    cm = Manager(suppress, enter_error, exit_exc, error)
    coro = body(cm, fail, error)
    pauses = []
    result = None
    caught = None
    try:
        for _ in range(10):
            try:
                pauses.append(coro.send(None))
            except StopIteration as exc:
                result = exc.value
                break
        else:
            raise RuntimeError('coroutine failed to terminate')
    except BaseException as exc:
        caught = exc
    finally:
        coro.close()

    if enter_error:
        return (cm.events == [('enter',)] and pauses == ['enter_pause']
                and caught is error)
    expected = [('enter',), ('body', 'entered_value'),
                ('exit', 'ValueError' if fail else None, fail, fail)]
    if exit_error:
        completion = caught is exit_exc and (not fail or caught.__context__ is error)
    elif fail and not suppress:
        completion = caught is error
    else:
        completion = caught is None and result == 'finished'
    return (cm.events == expected and pauses == ['enter_pause', 'exit_pause']
            and completion)

checks = {
    'normal': exercise(),
    'normal_truthy_exit': exercise(suppress=True),
    'exception_propagated': exercise(fail=True),
    'exception_suppressed': exercise(fail=True, suppress=True),
    'entry_exception': exercise(enter_error=True),
    'exit_exception': exercise(exit_error=True),
    'exit_replaces_body_exception': exercise(fail=True, exit_error=True),
}
print(json.dumps({'compiler_opcode': compiler_opcode, 'slot': slot,
                  'checks': checks}))
'''

_END_ASYNC_FOR_PROBE = r'''
import json
import sys
import types

if sys.version_info[:2] != (3, 10):
    raise RuntimeError('END_ASYNC_FOR probe requires Python 3.10')
opmap = json.loads(sys.argv[1])
candidate = json.loads(sys.argv[2])
namespace = {'sys': sys}
exec(compile("""
async def consume(source, events, marker, body_error):
    seen = []
    try:
        raise marker
    except LookupError:
        async for value in source:
            seen.append(value)
            if body_error is not None:
                raise body_error
        else:
            events.append('else')
        restored = sys.exc_info()[1] is marker
    clean = sys.exc_info() == (None, None, None)
    try:
        raise ValueError('after-loop')
    except ValueError:
        clean = clean and sys.exc_info()[1].args == ('after-loop',)
    return seen, restored, clean, sys.exc_info() == (None, None, None)
""", '<end-async-for-probe>', 'exec', dont_inherit=True, optimize=0), namespace)
original = namespace['consume'].__code__
raw = original.co_code
slots = []
# A Python 3.10 async-for loop guards GET_ANEXT/LOAD_CONST/YIELD_FROM
# with SETUP_FINALLY. Its relative handler target is END_ASYNC_FOR.
# Locate the guard structurally; SETUP_FINALLY need not be recovered.
for offset in range(2, len(raw) - 4, 2):
    if (raw[offset] == opmap['GET_ANEXT']
            and raw[offset + 2] == opmap['LOAD_CONST']
            and raw[offset + 4] == opmap['YIELD_FROM']
            and raw[offset + 1] == raw[offset + 5] == 0):
        const_index = raw[offset + 3]
        slot = offset + 2 * raw[offset - 1]
        if (const_index < len(original.co_consts)
                and original.co_consts[const_index] is None
                and 2 <= slot < len(raw) - 1
                and raw[slot + 1] == 0
                and raw[slot - 2] == opmap['JUMP_ABSOLUTE']
                and raw[slot - 1] * 2 == offset - 2):
            slots.append(slot)
if len(slots) != 1 or sum(raw[i] == opmap['GET_AITER']
                          for i in range(0, len(raw), 2)) != 1:
    raise RuntimeError('could not locate a unique async-for cleanup slot')
slot = slots[0]
compiler_opcode = raw[slot]
patched = bytearray(raw)
if candidate is not None:
    patched[slot] = candidate
consume = types.FunctionType(original.replace(co_code=bytes(patched)), namespace)

class Pause:
    def __await__(self):
        yield 'anext_pause'
        return None

class StopSubclass(StopAsyncIteration):
    pass

class AsyncIterator:
    def __init__(self, values, terminal):
        self.values = iter(values)
        self.terminal = terminal
        self.calls = 0
    def __aiter__(self):
        return self
    async def __anext__(self):
        self.calls += 1
        await Pause()
        try:
            value = next(self.values)
        except StopIteration:
            raise self.terminal
        return value

def exercise(values, terminal, body_error=None):
    source = AsyncIterator(values, terminal)
    events = []
    coro = consume(source, events, LookupError('outer marker'), body_error)
    caught = result = None
    pauses = []
    try:
        for _ in range(20):
            try:
                pauses.append(coro.send(None))
            except StopIteration as exc:
                result = exc.value
                break
        else:
            raise RuntimeError('probe failed to terminate')
    except BaseException as exc:
        caught = exc
    finally:
        coro.close()
    normal = isinstance(terminal, StopAsyncIteration) and body_error is None
    if body_error is not None:
        valid = caught is body_error and events == [] and source.calls == 1
    elif normal:
        valid = (caught is None and events == ['else']
                 and result == (list(values), True, True, True)
                 and source.calls == len(values) + 1)
    elif isinstance(terminal, StopIteration):
        valid = (isinstance(caught, RuntimeError)
                 and caught.__cause__ is terminal and events == [])
    else:
        valid = caught is terminal and events == []
    return (valid and pauses == ['anext_pause'] * source.calls
            and sys.exc_info() == (None, None, None))

checks = {
    'empty_exhaustion': exercise([], StopAsyncIteration()),
    'multiple_values': exercise([10, 20, 30], StopAsyncIteration()),
    'stop_async_iteration_value': exercise([42], StopAsyncIteration('done')),
    'stop_async_iteration_subclass': exercise([7], StopSubclass()),
    'value_error_propagated': exercise([1], ValueError('iteration marker')),
    'base_exception_propagated': exercise([], BaseException('base marker')),
    'stop_iteration_not_swallowed': exercise([], StopIteration('wrong stop')),
    'body_exception_propagated': exercise([1, 2], StopAsyncIteration(),
                                          ValueError('body marker')),
    'body_stop_async_iteration_propagated': exercise([1], StopAsyncIteration(),
                                                     StopAsyncIteration('body stop')),
}
print(json.dumps({'compiler_opcode': compiler_opcode, 'slot': slot,
                  'checks': checks}))
'''
# ---------------------------------------------------------------- assembler + runner
def make_code(
    instrs,
    consts=(None,),
    varnames=(),
    names=(),
    flags=0,
    freevars=(),
    cellvars=()
):
    raw = bytes(b for op, arg in instrs for b in (op, arg))

    # types.CodeType() takes in bytecode and wraps it alongside metadata the Python VM needs to run it (like consts and varnames) to repackage into executable object
    return types.CodeType(
        0,                          # argcount
        0,                          # posonlyargcount
        0,                          # kwonlyargcount
        len(varnames),              # nlocals
        64,                         # stacksize
        flags,                      # flags
        raw,                        # bytecode
        tuple(consts),              # constants
        tuple(names),               # names
        tuple(varnames),            # local variable names
        "<probe>",                  # filename
        "<module>",                 # code object name
        0,                          # firstlineno
        bytes([2, 1]) * len(instrs), # linetable
        tuple(freevars),             # free variables
        tuple(cellvars)              # cell variables
    )

def run(
    instrs,
    consts=(None,),
    on="target",
    varnames=(),
    names=(),
    namespaces=None,
    setup=None,
    capture_return=False
):
    py, hdr = (TARGET, TARGET_HDR) if on == "target" else (REF, REF_HDR)

    path = os.path.join(
        TMP,
        f"{time.perf_counter_ns()}_{os.getpid()}.pyc"
    )

    with open(path, "wb") as f:
        f.write(
            hdr + marshal.dumps(
                make_code(instrs, consts, varnames, names)
            )
        )

    NPROBES[0] += 1

    try:

        if namespaces is None and setup is None and not capture_return:

            cmd = [py, "-I", "-S", path]

        else:

            wrapper = """
import sys
import json
import marshal

with open(sys.argv[1], "rb") as f:
    f.read(16)
    code = marshal.load(f)

global_ns, local_ns = json.loads(sys.argv[2])

setup = sys.argv[3]

if setup:
    exec(setup, global_ns, global_ns)

if sys.argv[4] == "1":
    result = eval(code, global_ns, local_ns)
    print(repr(result))
else:
    exec(code, global_ns, local_ns)
"""

            cmd = [
                py, "-I", "-S",
                "-c", wrapper,
                path,
                json.dumps(
                    namespaces if namespaces is not None else ({}, {})
                ),
                setup or "",
                "1" if capture_return else "0"
            ]

        r = subprocess.run(
            cmd,
            capture_output=True,
            timeout=2
        )

        return (
            r.returncode,
            r.stdout.decode(errors="replace"),
            r.stderr.decode(errors="replace")
          # r.returncode: how the process exited. 0 means normal, 1 means Python error, negative means killed by crash signal
          # r.stdout: what PRINT_EXPR printed. comes back as raw bytes, so decode() to turn into text
          # r.stderr: error output (includes traps and the final error message)
        )

    except subprocess.TimeoutExpired:
        return "TIMEOUT", "", ""

    finally:
        os.unlink(path)

def run_closure(
    instrs,
    consts=(None,),
    values=(42, 99),
    freevars=("x", "y"),
    class_locals=None
):

    flags = 0x03 if class_locals is None else 0

    code = make_code(
        instrs,
        consts=consts,
        flags=flags,
        freevars=freevars
    )

    path = os.path.join(
        TMP,
        f"closure_{time.perf_counter_ns()}_{os.getpid()}.pyc"
    )

    with open(path, "wb") as f:
        f.write(TARGET_HDR + marshal.dumps(code))

    wrapper = """
import sys
import json
import marshal
import types

with open(sys.argv[1], "rb") as f:
    f.read(16)
    code = marshal.load(f)

values = json.loads(sys.argv[2])
class_locals = json.loads(sys.argv[3])

cells = tuple(
    types.CellType(value)
    for value in values
)

func = types.FunctionType(
    code,
    {"__name__": "__probe__"},
    closure=cells
)

def inspect_cell(cell):
    try:
        return cell.cell_contents
    except ValueError:
        return "<EMPTY>"

if class_locals is None:

    result = func()

    if isinstance(result, types.CellType):
        result = ("cell", inspect_cell(result))

    print(repr(result))

    print(repr(tuple(
        inspect_cell(cell)
        for cell in cells
    )))

else:

    class ProbeMeta(type):

        @classmethod
        def __prepare__(mcls, name, bases):
            return dict(class_locals)

    __build_class__(
        func,
        "ProbeClass",
        metaclass=ProbeMeta
    )
"""

    NPROBES[0] += 1

    try:

        result = subprocess.run(
            [
                TARGET,
                "-I",
                "-S",
                "-c",
                wrapper,
                path,
                json.dumps(values),
                json.dumps(class_locals)
            ],
            capture_output=True,
            timeout=2
        )

        return (
            result.returncode,
            result.stdout.decode(errors="replace"),
            result.stderr.decode(errors="replace")
        )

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

def test_yield_value():
    wrapper = """
def generator():
    received = yield 42
    yield received
    return 123

g = generator()

print("YIELDED:", repr(next(g)))
print("YIELDED:", repr(g.send(99)))

try:
    next(g)
except StopIteration as exc:
    print("RETURNED:", repr(exc.value))
"""

    result = subprocess.run(
        [TARGET, "-I", "-S", "-c", wrapper],
        capture_output=True,
        timeout=2
    )

    stdout = result.stdout.decode(errors="replace")
    stderr = result.stderr.decode(errors="replace")

    expected = (
        "YIELDED: 42\n"
        "YIELDED: 99\n"
        "RETURNED: 123"
    )

    passed = (
        result.returncode == 0
        and stdout.strip() == expected
        and not stderr.strip()
    )

    print(f"[DEBUG] YIELD_VALUE semantics passed: {passed}")

    return passed

def confirm_return_value(LC, RV, T):

    code = make_code(
        [
            (LC, 0),
            (RV, 0),
            (T, 0)
        ],
        consts=(42,),
        flags=0x20
    )

    path = os.path.join(
        TMP,
        f"generator_{time.perf_counter_ns()}_{os.getpid()}.pyc"
    )

    with open(path, "wb") as f:
        f.write(TARGET_HDR + marshal.dumps(code))

    wrapper = """
import sys
import marshal
import types

with open(sys.argv[1], "rb") as f:
    f.read(16)
    code = marshal.load(f)

func = types.FunctionType(code, {})
generator = func()

try:
    value = next(generator)
    print("YIELDED:", repr(value))

except StopIteration as exc:
    print("RETURNED:", repr(exc.value))
"""

    NPROBES[0] += 1

    try:

        result = subprocess.run(
            [TARGET, "-I", "-S", "-c", wrapper, path],
            capture_output=True,
            timeout=2
        )

        stdout = result.stdout.decode(errors="replace")
        stderr = result.stderr.decode(errors="replace")

        print(
            f"[DEBUG] Generator test for {RV}: "
            f"rc={result.returncode}, "
            f"stdout={stdout.strip()!r}, "
            f"stderr={stderr.strip()!r}"
        )

        return (
            result.returncode == 0
            and stdout.strip() == "RETURNED: 42"
            and not stderr.strip()
        )

    except subprocess.TimeoutExpired:
        return False

    finally:
        os.unlink(path)

def run_generator(instrs, consts, actions):
    """Execute a hand-assembled Python 3.10 generator in the target process."""
    code = make_code(instrs, consts=consts, flags=0x23)
    fd, path = tempfile.mkstemp(prefix="yield_", suffix=".pyc", dir=TMP)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(TARGET_HDR + marshal.dumps(code))

        wrapper = """
        import json
        import marshal
        import sys
        import types

        with open(sys.argv[1], "rb") as f:
            f.read(16)
            code = marshal.load(f)

        g = types.FunctionType(code, {})()
        events = []
        for action, value in json.loads(sys.argv[2]):
            try:
                result = next(g) if action == "next" else g.send(value)
            except StopIteration as exc:
                events.append(["returned", exc.value])
            else:
                events.append(["yielded", result])

        g.close()
        print(json.dumps(events))
        """
        NPROBES[0] += 1
        try:
            result = subprocess.run(
                [TARGET, "-I", "-S", "-c", textwrap.dedent(wrapper), path,
                 json.dumps(actions)],
                capture_output=True,
                timeout=2
            )
        except subprocess.TimeoutExpired:
            return None

        if result.returncode != 0 or result.stderr.strip():
            # print(
            #     f"[DEBUG] Generator execution failed\n"
            #     f"  return code: {result.returncode}\n"
            #     f"  stdout: {result.stdout!r}\n"
            #     f"  stderr: {result.stderr!r}"
            # )
            return None
        
        try:
            return json.loads(result.stdout)
        except (ValueError, UnicodeDecodeError):
            return None
    finally:
        os.unlink(path)

def recover_gen_start_from_compiler(live, T, recovered):
    """Read Python 3.10 compiler prologues without consulting opcode tables/truth."""
    report = GEN_START_REPORT
    script = r'''
import json
import sys
import types

source = """
def probe_generator():
    yield 42

async def probe_coroutine():
    return 42

async def probe_async_generator():
    yield 42
"""
module = compile(source, "<gen-start-compiler-probe>", "exec",
                 dont_inherit=True, optimize=0)
rows = []
for code in module.co_consts:
    if isinstance(code, types.CodeType):
        rows.append({"name": code.co_name,
                     "first": list(code.co_code[:2]),
                     "flags": code.co_flags})
print(json.dumps({"version": list(sys.version_info[:3]), "rows": rows}))
'''
    NPROBES[0] += 1
    try:
        result = subprocess.run([TARGET, "-I", "-S", "-c", script],
                                capture_output=True, timeout=2)
        if result.returncode != 0 or result.stderr.strip():
            raise ValueError("target compiler subprocess failed")
        evidence = json.loads(result.stdout)
        if evidence["version"][:2] != [3, 10]:
            raise ValueError("compiler evidence requires Python 3.10")
        expected = {"probe_generator": (0, 0x20),
                    "probe_coroutine": (1, 0x80),
                    "probe_async_generator": (2, 0x200)}
        rows = evidence["rows"]
        if len(rows) != 3 or {row["name"] for row in rows} != set(expected):
            raise ValueError("unexpected compiler probe functions")
        opcodes = set()
        for row in rows:
            arg, flag = expected[row["name"]]
            first = row["first"]
            if (len(first) != 2 or first[1] != arg
                    or row["flags"] & 0x2a0 != flag):
                raise ValueError("unexpected function prologue or code flags")
            opcodes.add(first[0])
        if len(opcodes) != 1:
            raise ValueError("compiler prologues disagree on GEN_START opcode")
        candidate = opcodes.pop()
        report["compiler_evidence"] = evidence
        if candidate not in live or candidate == T:
            raise ValueError("compiler opcode is absent from live candidates")
        if candidate in recovered and recovered[candidate] != "GEN_START":
            raise ValueError("compiler evidence conflicts with recovered mapping: "
                             + repr(recovered[candidate]))

        # Independently confirm the one-item stack consumption on the target.
        opmap = {name: value for value, name in recovered.items()}
        if not all(name in opmap for name in ("LOAD_CONST", "RETURN_VALUE")):
            raise ValueError("missing LOAD_CONST/RETURN_VALUE prerequisites")
        LC, RV = opmap["LOAD_CONST"], opmap["RETURN_VALUE"]
        for arg in (0, 1, 2):
            rc, out, err = run(
                [(LC, 0), (LC, 1), (candidate, arg), (RV, 0), (T, 0)],
                consts=("gen_start_sentinel", None), capture_return=True)
            if rc != 0 or out.strip() != "'gen_start_sentinel'" or err.strip():
                raise ValueError("compiler candidate failed stack-effect validation")
    except (subprocess.TimeoutExpired, ValueError, UnicodeDecodeError,
            KeyError, TypeError, IndexError) as exc:
        report["compiler_error"] = str(exc)
        print(f"[DEBUG] GEN_START compiler evidence rejected: {exc}")
        return {}

    report.update(status="verified_by_compiler", opcode=candidate,
                  evidence_source="target compiler prologues + execution",
                  ambiguity=None)
    print(f"[DEBUG] GEN_START compiler-verified candidate: {candidate}")
    return {candidate: "GEN_START"}

def probe_get_yield_from_iter(candidate, T, opmap):
    """Exercise candidate bytecode in an isolated target process (Python 3.10)."""
    instrs = [(opmap['LOAD_GLOBAL'], 0), (candidate, 0),
              (opmap['RETURN_VALUE'], 0), (T, 0)]
    # CO_ITERABLE_COROUTINE permits a native coroutine as the operand.
    # Omit CO_GENERATOR so these small test functions execute directly.
    codes = tuple(make_code(instrs, names=('subject',), flags=flags)
                  for flags in (0x03, 0x103))
    fd, path = tempfile.mkstemp(prefix='yield_from_iter_', suffix='.pyc', dir=TMP)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(TARGET_HDR + marshal.dumps(codes))
        wrapper = r'''
import json
import marshal
import sys
import types

with open(sys.argv[1], 'rb') as f:
    f.read(16)
    normal, compatible = marshal.load(f)

def apply(subject, allow_coroutine=False):
    code = compatible if allow_coroutine else normal
    return types.FunctionType(code, {'subject': subject})()

checks = {}
for label, subject, expected in (
        ('list', [1, 2], [1, 2]),
        ('tuple', (3, 4), [3, 4]),
        ('string', 'ab', ['a', 'b'])):
    result = apply(subject)
    checks[label] = result is not subject and iter(result) is result and list(result) == expected

it = iter([10, 20])
result = apply(it)
checks['iterator_identity'] = result is it and next(it) == 10

class CountingIterator:
    def __init__(self):
        self.calls = 0
    def __iter__(self):
        self.calls += 1
        return self
    def __next__(self):
        raise StopIteration

it = CountingIterator()
result = apply(it)
checks['iterator_protocol'] = result is it and it.calls == 1

class Iterable:
    def __init__(self):
        self.calls = 0
    def __iter__(self):
        self.calls += 1
        return iter([7, 8])

obj = Iterable()
result = apply(obj)
checks['custom_iterable'] = obj.calls == 1 and iter(result) is result and list(result) == [7, 8]

def generator():
    yield 42

g = generator()
try:
    result = apply(g)
    checks['generator_identity'] = result is g and next(g) == 42
finally:
    g.close()

try:
    apply(123)
except TypeError as exc:
    checks['non_iterable'] = str(exc) == "'int' object is not iterable"
else:
    checks['non_iterable'] = False

async def coroutine():
    return 42

c = coroutine()
try:
    try:
        apply(c)
    except TypeError as exc:
        checks['coroutine_rejected'] = str(exc) == (
            "cannot 'yield from' a coroutine object in a non-coroutine generator")
    else:
        checks['coroutine_rejected'] = False
    checks['coroutine_accepted_identity'] = apply(c, True) is c
finally:
    c.close()

class AwaitableOnly:
    def __await__(self):
        return iter(())

try:
    apply(AwaitableOnly(), True)
except TypeError:
    checks['awaitable_not_iterable'] = True
else:
    checks['awaitable_not_iterable'] = False

print(json.dumps(checks))
'''
        NPROBES[0] += 1
        try:
            result = subprocess.run([TARGET, '-I', '-S', '-c', wrapper, path],
                                    capture_output=True, timeout=2)
        except subprocess.TimeoutExpired:
            return {'passed': False, 'reason': 'timeout'}
        if result.returncode != 0 or result.stderr.strip():
            return {'passed': False, 'returncode': result.returncode,
                    'stderr': result.stderr.decode(errors='replace')[-2000:]}
        try:
            checks = json.loads(result.stdout)
        except (ValueError, UnicodeDecodeError):
            return {'passed': False, 'reason': 'invalid probe output'}
        expected = {'list', 'tuple', 'string', 'iterator_identity',
                    'iterator_protocol', 'custom_iterable', 'generator_identity',
                    'non_iterable', 'coroutine_rejected',
                    'coroutine_accepted_identity', 'awaitable_not_iterable'}
        passed = (isinstance(checks, dict) and set(checks) == expected
                  and all(value is True for value in checks.values()))
        return {'passed': passed, 'checks': checks}
    finally:
        os.unlink(path)

def probe_setup_async_with(candidate, opmap):
    NPROBES[0] += 1
    try:
        result = subprocess.run(
            [TARGET, '-I', '-S', '-c', _SETUP_ASYNC_WITH_PROBE,
             json.dumps(opmap), json.dumps(candidate)],
            capture_output=True, timeout=2)
    except subprocess.TimeoutExpired:
        return {'passed': False, 'reason': 'timeout'}
    if result.returncode != 0 or result.stderr.strip():
        return {'passed': False, 'returncode': result.returncode,
                'stderr': result.stderr.decode(errors='replace')[-2000:]}
    try:
        evidence = json.loads(result.stdout)
        checks = evidence['checks']
        expected = {'normal', 'normal_truthy_exit', 'exception_propagated',
                    'exception_suppressed', 'entry_exception', 'exit_exception',
                    'exit_replaces_body_exception'}
        passed = (isinstance(checks, dict) and set(checks) == expected
                  and all(value is True for value in checks.values()))
        return {'passed': passed, 'evidence': evidence}
    except (ValueError, UnicodeDecodeError, KeyError, TypeError):
        return {'passed': False, 'reason': 'invalid probe output'}

def probe_end_async_for(candidate, opmap):
    NPROBES[0] += 1
    try:
        result = subprocess.run(
            [TARGET, '-I', '-S', '-c', _END_ASYNC_FOR_PROBE,
             json.dumps(opmap), json.dumps(candidate)],
            capture_output=True, timeout=2)
    except subprocess.TimeoutExpired:
        return {'passed': False, 'reason': 'timeout'}
    if result.returncode != 0 or result.stderr.strip():
        return {'passed': False, 'returncode': result.returncode,
                'stderr': result.stderr.decode(errors='replace')[-2000:]}
    try:
        evidence = json.loads(result.stdout)
        checks = evidence['checks']
        expected = {'empty_exhaustion', 'multiple_values',
                    'stop_async_iteration_value', 'stop_async_iteration_subclass',
                    'value_error_propagated', 'base_exception_propagated',
                    'stop_iteration_not_swallowed', 'body_exception_propagated',
                    'body_stop_async_iteration_propagated'}
        passed = (isinstance(checks, dict) and set(checks) == expected
                  and all(v is True for v in checks.values()))
        return {'passed': passed, 'evidence': evidence}
    except (ValueError, UnicodeDecodeError, KeyError, TypeError):
        return {'passed': False, 'reason': 'invalid probe output'}
    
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

def recover_namespace_loads(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    PE = opmap["PRINT_EXPR"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    names = ("a", "b")

    confirmed = {
        "LOAD_NAME": [],
        "LOAD_GLOBAL": []
    }

    for guess in unknown:

        tests = [
            # Test 1: Look up a
            (
                0,
                {"a": 100},
                {"a": 200},
                "200",
                "100"
            ),

            # Test 2: Look up b
            (
                1,
                {"a": 100, "b": 300},
                {"a": 200, "b": 400},
                "400",
                "300"
            ),

            # Test 3: Global fallback
            (
                0,
                {"a": 500},
                {},
                "500",
                "500"
            )
        ]

        possible = {
            "LOAD_NAME",
            "LOAD_GLOBAL"
        }

        for arg, global_ns, local_ns, expected_name, expected_global in tests:

            instrs = [
                (guess, arg),
                (PE, 0),
                (T, 0)
            ]

            rc, stdout, stderr = run(
                instrs,
                names=names,
                namespaces=(global_ns, local_ns)
            )

            if not (
                rc == 1
                and re.search(
                    rf"XXX lineno: {len(instrs)}, opcode: {T}\b",
                    stderr
                )
            ):
                possible.clear()
                break

            if stdout.strip() != expected_name:
                possible.discard("LOAD_NAME")

            if stdout.strip() != expected_global:
                possible.discard("LOAD_GLOBAL")

            if not possible:
                break

        if not possible:
            continue

        # Test 4: Missing name raises NameError
        rc, stdout, stderr = run(
            [
                (guess, 0),
                (PE, 0),
                (T, 0)
            ],
            names=names,
            namespaces=({}, {})
        )

        if not (
            rc == 1
            and not stdout.strip()
            and stderr.strip().endswith(
                "NameError: name 'a' is not defined"
            )
        ):
            continue

        for name in possible:
            confirmed[name].append(guess)

    return {
        values[0]: name
        for name, values in confirmed.items()
        if len(values) == 1 and name not in opmap
    }

def recover_namespace_stores(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    required = (
        "LOAD_CONST",
        "PRINT_EXPR",
        "LOAD_NAME",
        "LOAD_GLOBAL"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    PE = opmap["PRINT_EXPR"]
    LN = opmap["LOAD_NAME"]
    LG = opmap["LOAD_GLOBAL"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    names = ("a", "b")

    confirmed = {
        "STORE_NAME": [],
        "STORE_GLOBAL": []
    }

    for guess in unknown:

        tests = [
            # Test 1: Overwrite a
            (
                0,
                42,
                {"a": 100},
                {"a": 200},
                "42\n100",
                "200\n42"
            ),

            # Test 2: Overwrite b
            (
                1,
                99,
                {"a": 100, "b": 300},
                {"a": 200, "b": 400},
                "99\n300",
                "400\n99"
            ),

            # Test 3: Different value type
            (
                0,
                "hello",
                {"a": 100},
                {"a": 200},
                "'hello'\n100",
                "200\n'hello'"
            )
        ]

        possible = {
            "STORE_NAME",
            "STORE_GLOBAL"
        }

        for arg, value, global_ns, local_ns, expected_name, expected_global in tests:

            instrs = [
                (LC, 0),
                (guess, arg),

                (LN, arg),
                (PE, 0),

                (LG, arg),
                (PE, 0),

                (T, 0)
            ]

            rc, stdout, stderr = run(
                instrs,
                consts=(value,),
                names=names,
                namespaces=(global_ns, local_ns)
            )

            if not (
                rc == 1
                and re.search(
                    rf"XXX lineno: {len(instrs)}, opcode: {T}\b",
                    stderr
                )
            ):
                possible.clear()
                break

            if stdout.strip() != expected_name:
                possible.discard("STORE_NAME")

            if stdout.strip() != expected_global:
                possible.discard("STORE_GLOBAL")

            if not possible:
                break

        for name in possible:
            confirmed[name].append(guess)

    return {
        values[0]: name
        for name, values in confirmed.items()
        if len(values) == 1 and name not in opmap
    }

def recover_delete_global(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    required = (
        "PRINT_EXPR",
        "LOAD_NAME",
        "LOAD_GLOBAL"
    )

    if not all(name in opmap for name in required):
        return {}

    if "DELETE_GLOBAL" in opmap:
        return {}

    PE = opmap["PRINT_EXPR"]
    LN = opmap["LOAD_NAME"]
    LG = opmap["LOAD_GLOBAL"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    names = ("a", "b")

    confirmed = []

    for DG in unknown:

        tests = [
            # Test 1: Delete global a
            (
                [
                    (DG, 0),
                    (LN, 0),
                    (PE, 0),
                    (LG, 0),
                    (PE, 0),
                    (T, 0)
                ],
                {"a": 100},
                {"a": 200},
                "200",
                "NameError: name 'a' is not defined",
                False
            ),

            # Test 2: Delete global b
            (
                [
                    (DG, 1),
                    (LN, 1),
                    (PE, 0),
                    (LG, 1),
                    (PE, 0),
                    (T, 0)
                ],
                {"a": 100, "b": 300},
                {"a": 200, "b": 400},
                "400",
                "NameError: name 'b' is not defined",
                False
            ),

            # Test 3: Deleting a does not affect b
            (
                [
                    (DG, 0),
                    (LG, 1),
                    (PE, 0),
                    (T, 0)
                ],
                {"a": 100, "b": 300},
                {"a": 200},
                "300",
                "SystemError: unknown opcode",
                True
            ),

            # Test 4: Delete a nonexistent global,
            # even though a local binding exists
            (
                [
                    (DG, 0),
                    (T, 0)
                ],
                {},
                {"a": 200},
                "",
                "NameError: name 'a' is not defined",
                False
            )
        ]

        passed = True

        for instrs, global_ns, local_ns, expected_out, expected_err, expect_trap in tests:

            rc, stdout, stderr = run(
                instrs,
                names=names,
                namespaces=(global_ns, local_ns)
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
            confirmed.append(DG)

    if len(confirmed) == 1:
        return {
            confirmed[0]: "DELETE_GLOBAL"
        }

    return {}

def recover_object_opcode(
    live,
    T,
    recovered,
    opname,
    build_tests
):

    if opname in recovered.values():
        return {}

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for guess in unknown:

        passed = True

        for instrs, consts, expected_out, expected_err in build_tests(guess):

            rc, stdout, stderr = run(
                instrs,
                consts=consts,
                names=OBJECT_NAMES,
                setup=OBJECT_SETUP
            )

            reached_trap = bool(
                re.search(
                    rf"XXX lineno: {len(instrs)}, opcode: {T}\b",
                    stderr
                )
            )

            if expected_err is None:

                # Successful probe ending at the trap
                valid = (
                    rc == 1
                    and stdout.strip() == expected_out
                    and reached_trap
                )

            else:

                # Probe expected to raise an exception
                valid = (
                    rc == 1
                    and stdout.strip() == expected_out
                    and stderr.strip().endswith(expected_err)
                    and not reached_trap
                )

            if not valid:

                # if opname == "LOAD_ATTR":
                #     print(
                #         f"[DEBUG] {opname} candidate {guess}\n"
                #         f"  expected stdout: {expected_out!r}\n"
                #         f"  actual stdout:   {stdout!r}\n"
                #         f"  expected error:  {expected_err!r}\n"
                #         f"  actual stderr:   {stderr!r}\n"
                #         f"  return code:     {rc}\n"
                #         f"  reached trap:    {reached_trap}\n"
                #     )

                passed = False
                break


        if passed:
            confirmed.append(guess)

    print(f"[DEBUG] {opname} confirmed candidates: {confirmed}")

    if len(confirmed) == 1:
        return {
            confirmed[0]: opname
        }

    return {}

def recover_load_attr(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    required = (
        "LOAD_CONST",
        "LOAD_GLOBAL",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    LG = opmap["LOAD_GLOBAL"]
    PE = opmap["PRINT_EXPR"]

    def build_tests(LA):

        return [
            # Test 1: obj.x
            (
                [
                    (LG, 0),
                    (LA, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "42",
                None
            ),

            # Test 2: obj.y
            (
                [
                    (LG, 0),
                    (LA, 2),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "99",
                None
            ),

            # Test 3: other.x
            (
                [
                    (LG, 6),
                    (LA, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "777",
                None
            ),

            # Test 4: Missing attribute
            (
                [
                    (LG, 0),
                    (LA, 3),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "",
                "AttributeError: 'ProbeObject' object has no attribute 'missing'"
            ),

            # Test 5: Retrieve a bound method's name
            (
                [
                    (LG, 0),
                    (LA, 4),
                    (LA, 7),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "'add'",
                None
            ),

            # Test 6: Retrieve the bound receiver
            (
                [
                    (LG, 0),
                    (LA, 4),
                    (LA, 8),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "probe_object",
                None
            ),

            # Test 7: Verify stack consumption
            (
                [
                    (LC, 0),
                    (LG, 0),
                    (LA, 4),
                    (LA, 7),
                    (PE, 0),
                    (PE, 0),
                    (T, 0)
                ],
                (12345,),
                "'add'\n12345",
                None
            )
        ]

    return recover_object_opcode(
        live,
        T,
        recovered,
        "LOAD_ATTR",
        build_tests
    )

def recover_store_attr(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    required = (
        "LOAD_CONST",
        "LOAD_GLOBAL",
        "LOAD_ATTR",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    LG = opmap["LOAD_GLOBAL"]
    LA = opmap["LOAD_ATTR"]
    PE = opmap["PRINT_EXPR"]

    def build_tests(SA):

        return [
            # Test 1: obj.x = 123
            (
                [
                    (LC, 0),
                    (LG, 0),
                    (SA, 1),

                    (LG, 0),
                    (LA, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (123,),
                "123",
                None
            ),

            # Test 2: obj.y = "hello"
            (
                [
                    (LC, 0),
                    (LG, 0),
                    (SA, 2),

                    (LG, 0),
                    (LA, 2),
                    (PE, 0),
                    (T, 0)
                ],
                ("hello",),
                "'hello'",
                None
            ),

            # Test 3: Modifying x does not affect y
            (
                [
                    (LC, 0),
                    (LG, 0),
                    (SA, 1),

                    (LG, 0),
                    (LA, 2),
                    (PE, 0),
                    (T, 0)
                ],
                (123,),
                "99",
                None
            ),

            # Test 4: Create a new attribute
            (
                [
                    (LC, 0),
                    (LG, 0),
                    (SA, 3),

                    (LG, 0),
                    (LA, 3),
                    (PE, 0),
                    (T, 0)
                ],
                (456,),
                "456",
                None
            ),

            # Test 5: Modifying obj does not affect other
            (
                [
                    (LC, 0),
                    (LG, 0),
                    (SA, 1),

                    (LG, 6),
                    (LA, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (123,),
                "777",
                None
            )
        ]

    return recover_object_opcode(
        live,
        T,
        recovered,
        "STORE_ATTR",
        build_tests
    )

def recover_delete_attr(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    required = (
        "LOAD_GLOBAL",
        "LOAD_ATTR",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LG = opmap["LOAD_GLOBAL"]
    LA = opmap["LOAD_ATTR"]
    PE = opmap["PRINT_EXPR"]

    def build_tests(DA):

        return [
            # Test 1: Delete obj.x, then load it
            (
                [
                    (LG, 0),
                    (DA, 1),

                    (LG, 0),
                    (LA, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "",
                "AttributeError: 'ProbeObject' object has no attribute 'x'"
            ),

            # Test 2: Delete obj.y, then load it
            (
                [
                    (LG, 0),
                    (DA, 2),

                    (LG, 0),
                    (LA, 2),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "",
                "AttributeError: 'ProbeObject' object has no attribute 'y'"
            ),

            # Test 3: Deleting x does not affect y
            (
                [
                    (LG, 0),
                    (DA, 1),

                    (LG, 0),
                    (LA, 2),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "99",
                None
            ),

            # Test 4: Delete a nonexistent attribute
            (
                [
                    (LG, 0),
                    (DA, 3),
                    (T, 0)
                ],
                (),
                "",
                "AttributeError: missing"
            ),

            # Test 5: Deleting obj.x does not affect other.x
            (
                [
                    (LG, 0),
                    (DA, 1),

                    (LG, 6),
                    (LA, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "777",
                None
            )
        ]

    return recover_object_opcode(
        live,
        T,
        recovered,
        "DELETE_ATTR",
        build_tests
    )


def recover_load_method(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    required = (
        "LOAD_GLOBAL",
        "LOAD_ATTR",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LG = opmap["LOAD_GLOBAL"]
    LA = opmap["LOAD_ATTR"]
    PE = opmap["PRINT_EXPR"]

    def build_tests(LM):

        return [
            # Test 1: Load obj.add
            (
                [
                    (LG, 0),
                    (LM, 4),

                    (LA, 1),   # Receiver's x
                    (PE, 0),

                    (LA, 7),   # Function's __name__
                    (PE, 0),

                    (T, 0)
                ],
                (),
                "42\n'add'",
                None
            ),

            # Test 2: Load obj.get_x
            (
                [
                    (LG, 0),
                    (LM, 5),

                    (LA, 2),
                    (PE, 0),

                    (LA, 7),
                    (PE, 0),

                    (T, 0)
                ],
                (),
                "99\n'get_x'",
                None
            ),

            # Test 3: Load other.add
            (
                [
                    (LG, 6),
                    (LM, 4),

                    (LA, 1),
                    (PE, 0),

                    (LA, 7),
                    (PE, 0),

                    (T, 0)
                ],
                (),
                "777\n'add'",
                None
            ),

            # Test 4: Load nonexistent method
            (
                [
                    (LG, 0),
                    (LM, 3),
                    (T, 0)
                ],
                (),
                "",
                "AttributeError: 'ProbeObject' object has no attribute 'missing'"
            )
        ]

    return recover_object_opcode(
        live,
        T,
        recovered,
        "LOAD_METHOD",
        build_tests
    )

def recover_call_method(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    required = (
        "LOAD_CONST",
        "LOAD_GLOBAL",
        "LOAD_METHOD",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    LG = opmap["LOAD_GLOBAL"]
    LM = opmap["LOAD_METHOD"]
    PE = opmap["PRINT_EXPR"]

    def build_tests(CM):

        return [
            # Test 1: obj.add(10, 20)
            (
                [
                    (LG, 0),
                    (LM, 4),

                    (LC, 0),
                    (LC, 1),

                    (CM, 2),
                    (PE, 0),
                    (T, 0)
                ],
                (10, 20),
                "30",
                None
            ),

            # Test 2: obj.add("a", "b")
            (
                [
                    (LG, 0),
                    (LM, 4),

                    (LC, 0),
                    (LC, 1),

                    (CM, 2),
                    (PE, 0),
                    (T, 0)
                ],
                ("a", "b"),
                "'ab'",
                None
            ),

            # Test 3: obj.get_x()
            (
                [
                    (LG, 0),
                    (LM, 5),

                    (CM, 0),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "42",
                None
            ),

            # Test 4: other.get_x()
            (
                [
                    (LG, 6),
                    (LM, 5),

                    (CM, 0),
                    (PE, 0),
                    (T, 0)
                ],
                (),
                "777",
                None
            ),

            # Test 5: Incorrect argument count
            (
                [
                    (LG, 0),
                    (LM, 4),

                    (LC, 0),

                    (CM, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (10,),
                "",
                "TypeError: ProbeObject.add() missing 1 required positional argument: 'b'"
            )
        ]

    return recover_object_opcode(
        live,
        T,
        recovered,
        "CALL_METHOD",
        build_tests
    )

def recover_return_value(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "RETURN_VALUE" in opmap:
        return {}

    required = (
        "LOAD_CONST",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    PE = opmap["PRINT_EXPR"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for RV in unknown:

        tests = [
            # Test 1: Return an integer
            (
                [(LC, 0), (RV, 0), (T, 0)],
                (42,),
                "42"
            ),

            # Test 2: Return a string
            (
                [(LC, 0), (RV, 0), (T, 0)],
                ("hello",),
                "'hello'"
            ),

            # Test 3: Return None
            (
                [(LC, 0), (RV, 0), (T, 0)],
                (None,),
                "None"
            ),

            # Test 4: Return a tuple
            (
                [(LC, 0), (RV, 0), (T, 0)],
                ((10, 20, 30),),
                "(10, 20, 30)"
            ),

            # Test 5: Instructions after return
            # must not execute
            (
                [
                    (LC, 0),
                    (RV, 0),

                    (LC, 1),
                    (PE, 0),

                    (T, 0)
                ],
                (123, 456),
                "123"
            ),

            # Test 6: Perform an observable operation
            # before returning
            (
                [
                    (LC, 0),
                    (PE, 0),

                    (LC, 1),
                    (RV, 0),

                    (T, 0)
                ],
                (42, 99),
                "42\n99"
            )
        ]

        passed = True

        for test_number, (
            instrs,
            consts,
            expected
        ) in enumerate(tests, start=1):

            rc, stdout, stderr = run(
                instrs,
                consts=consts,
                capture_return=True
            )

            valid = (
                rc == 0
                and stdout.strip() == expected
                and not stderr.strip()
            )

            if not valid:

                # print(
                #     f"[DEBUG] RETURN_VALUE candidate {RV} "
                #     f"failed test {test_number}\n"
                #     f"  expected stdout: {expected!r}\n"
                #     f"  actual stdout:   {stdout!r}\n"
                #     f"  actual stderr:   {stderr!r}\n"
                #     f"  return code:     {rc}"
                # )

                passed = False
                break

        if passed:

            if confirm_return_value(LC, RV, T):
                confirmed.append(RV)
    print(
        f"[DEBUG] RETURN_VALUE confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "RETURN_VALUE"
        }

    return {}

def recover_call_function_kw(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "CALL_FUNCTION_KW" in opmap:
        return {}

    required = (
        "LOAD_CONST",
        "LOAD_GLOBAL",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    LG = opmap["LOAD_GLOBAL"]
    PE = opmap["PRINT_EXPR"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for CK in unknown:

        tests = [
            # Test 1: combine(1, c=3, b=2)
            (
                [
                    (LG, 0),

                    (LC, 0),
                    (LC, 1),
                    (LC, 2),
                    (LC, 3),

                    (CK, 3),
                    (PE, 0),
                    (T, 0)
                ],
                (1, 3, 2, ("c", "b")),
                "123",
                None
            ),

            # Test 2: subtract(b=3, a=10)
            (
                [
                    (LG, 1),

                    (LC, 0),
                    (LC, 1),
                    (LC, 2),

                    (CK, 2),
                    (PE, 0),
                    (T, 0)
                ],
                (3, 10, ("b", "a")),
                "7",
                None
            ),

            # Test 3: defaults(a=5)
            (
                [
                    (LG, 2),

                    (LC, 0),
                    (LC, 1),

                    (CK, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (5, ("a",)),
                "15",
                None
            ),

            # Test 4: keyword_only(x=99)
            (
                [
                    (LG, 3),

                    (LC, 0),
                    (LC, 1),

                    (CK, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (99, ("x",)),
                "99",
                None
            ),

            # Test 5: Invalid keyword argument
            (
                [
                    (LG, 1),

                    (LC, 0),
                    (LC, 1),

                    (CK, 1),
                    (PE, 0),
                    (T, 0)
                ],
                (10, ("z",)),
                "",
                "TypeError: subtract() got an unexpected keyword argument 'z'"
            )
        ]

        passed = True

        for instrs, consts, expected_out, expected_err in tests:

            rc, stdout, stderr = run(
                instrs,
                consts=consts,
                names=FUNCTION_NAMES,
                setup=FUNCTION_SETUP
            )

            reached_trap = bool(
                re.search(
                    rf"XXX lineno: {len(instrs)}, opcode: {T}\b",
                    stderr
                )
            )

            if expected_err is None:

                valid = (
                    rc == 1
                    and stdout.strip() == expected_out
                    and reached_trap
                )

            else:

                valid = (
                    rc == 1
                    and stdout.strip() == expected_out
                    and stderr.strip().endswith(expected_err)
                    and not reached_trap
                )

            if not valid:
                passed = False
                break

        if passed:
            confirmed.append(CK)

    print(
        f"[DEBUG] CALL_FUNCTION_KW confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "CALL_FUNCTION_KW"
        }

    return {}


def recover_make_function(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "MAKE_FUNCTION" in opmap:
        return {}

    required = (
        "LOAD_CONST",
        "RETURN_VALUE",
        "CALL_FUNCTION",
        "PRINT_EXPR",
        "LOAD_ATTR"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    RV = opmap["RETURN_VALUE"]
    CF = opmap["CALL_FUNCTION"]
    PE = opmap["PRINT_EXPR"]
    LA = opmap["LOAD_ATTR"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    # Inner function returning 42
    inner_42 = make_code(
        [
            (LC, 0),
            (RV, 0)
        ],
        consts=(42,)
    )

    # Inner function returning a string
    inner_hello = make_code(
        [
            (LC, 0),
            (RV, 0)
        ],
        consts=("hello",)
    )

    # Inner function returning a tuple
    inner_tuple = make_code(
        [
            (LC, 0),
            (RV, 0)
        ],
        consts=((10, 20, 30),)
    )

    confirmed = []

    for MF in unknown:

        tests = [
            # Test 1: Create and call a function
            # returning an integer
            (
                [
                    (LC, 0),
                    (LC, 1),

                    (MF, 0),
                    (CF, 0),

                    (PE, 0),
                    (T, 0)
                ],
                (inner_42, "generated"),
                (),
                "42"
            ),

            # Test 2: Create and call a function
            # returning a string
            (
                [
                    (LC, 0),
                    (LC, 1),

                    (MF, 0),
                    (CF, 0),

                    (PE, 0),
                    (T, 0)
                ],
                (inner_hello, "generated"),
                (),
                "'hello'"
            ),

            # Test 3: Create and call a function
            # returning a tuple
            (
                [
                    (LC, 0),
                    (LC, 1),

                    (MF, 0),
                    (CF, 0),

                    (PE, 0),
                    (T, 0)
                ],
                (inner_tuple, "generated"),
                (),
                "(10, 20, 30)"
            ),

            # Test 4: Verify the generated
            # function's qualified name
            (
                [
                    (LC, 0),
                    (LC, 1),

                    (MF, 0),

                    (LA, 0),
                    (PE, 0),
                    (T, 0)
                ],
                (inner_42, "custom_function"),
                ("__qualname__",),
                "'custom_function'"
            )
        ]

        passed = True

        for instrs, consts, names, expected in tests:

            rc, stdout, stderr = run(
                instrs,
                consts=consts,
                names=names
            )

            reached_trap = bool(
                re.search(
                    rf"XXX lineno: {len(instrs)}, opcode: {T}\b",
                    stderr
                )
            )

            valid = (
                rc == 1
                and stdout.strip() == expected
                and reached_trap
            )

            if not valid:
                passed = False
                break

        if passed:
            confirmed.append(MF)

    print(
        f"[DEBUG] MAKE_FUNCTION confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "MAKE_FUNCTION"
        }

    return {}

def recover_load_deref(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "LOAD_DEREF" in opmap:
        return {}

    required = (
        "LOAD_CONST",
        "RETURN_VALUE",
        "PRINT_EXPR"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    RV = opmap["RETURN_VALUE"]
    PE = opmap["PRINT_EXPR"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for LD in unknown:

        tests = [
            # Test 1: Read cell x
            (
                [(LD, 0), (RV, 0)],
                (42, 99),
                "42\n(42, 99)"
            ),

            # Test 2: Read cell y
            (
                [(LD, 1), (RV, 0)],
                (42, 99),
                "99\n(42, 99)"
            ),

            # Test 3: Different cell contents
            (
                [(LD, 0), (RV, 0)],
                ("hello", "world"),
                "'hello'\n('hello', 'world')"
            ),

            # Test 4: Cell containing None
            (
                [(LD, 0), (RV, 0)],
                (None, 99),
                "None\n(None, 99)"
            )
        ]

        passed = True

        for instrs, values, expected in tests:

            rc, stdout, stderr = run_closure(
                instrs,
                values=values
            )

            if not (
                rc == 0
                and stdout.strip() == expected
                and not stderr.strip()
            ):
                passed = False
                break

        if not passed:
            continue

        # Distinguish LOAD_DEREF from LOAD_CLASSDEREF.
        #
        # Cell x contains 42.
        # Class namespace x contains 200.
        #
        # LOAD_DEREF must ignore the class namespace.

        rc, stdout, stderr = run_closure(
            [
                (LD, 0),
                (PE, 0),
                (LC, 0),
                (RV, 0)
            ],
            consts=(None,),
            values=(42, 99),
            class_locals={"x": 200}
        )

        if (
            rc == 0
            and stdout.strip() == "42"
            and not stderr.strip()
        ):
            confirmed.append(LD)

    print(
        f"[DEBUG] LOAD_DEREF confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "LOAD_DEREF"
        }

    return {}

def recover_load_closure(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "LOAD_CLOSURE" in opmap:
        return {}

    if "RETURN_VALUE" not in opmap:
        return {}

    RV = opmap["RETURN_VALUE"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for LCL in unknown:

        tests = [
            # Test 1: Return cell x itself
            (
                [(LCL, 0), (RV, 0)],
                (42, 99),
                "('cell', 42)\n(42, 99)"
            ),

            # Test 2: Return cell y itself
            (
                [(LCL, 1), (RV, 0)],
                (42, 99),
                "('cell', 99)\n(42, 99)"
            ),

            # Test 3: Different contents
            (
                [(LCL, 0), (RV, 0)],
                ("hello", "world"),
                "('cell', 'hello')\n('hello', 'world')"
            ),

            # Test 4: Cell containing None
            (
                [(LCL, 0), (RV, 0)],
                (None, 99),
                "('cell', None)\n(None, 99)"
            )
        ]

        passed = True

        for instrs, values, expected in tests:

            rc, stdout, stderr = run_closure(
                instrs,
                values=values
            )

            if not (
                rc == 0
                and stdout.strip() == expected
                and not stderr.strip()
            ):
                passed = False
                break

        if passed:
            confirmed.append(LCL)

    print(
        f"[DEBUG] LOAD_CLOSURE confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "LOAD_CLOSURE"
        }

    return {}

def recover_store_deref(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "STORE_DEREF" in opmap:
        return {}

    required = (
        "LOAD_CONST",
        "LOAD_DEREF",
        "RETURN_VALUE"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    LD = opmap["LOAD_DEREF"]
    RV = opmap["RETURN_VALUE"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for SD in unknown:

        tests = [
            # Test 1: Overwrite cell x
            (
                [
                    (LC, 0),
                    (SD, 0),
                    (LD, 0),
                    (RV, 0)
                ],
                (123,),
                "123\n(123, 99)"
            ),

            # Test 2: Overwrite cell y
            (
                [
                    (LC, 0),
                    (SD, 1),
                    (LD, 1),
                    (RV, 0)
                ],
                (456,),
                "456\n(42, 456)"
            ),

            # Test 3: Store a string
            (
                [
                    (LC, 0),
                    (SD, 0),
                    (LD, 0),
                    (RV, 0)
                ],
                ("hello",),
                "'hello'\n('hello', 99)"
            ),

            # Test 4: Repeated overwriting
            (
                [
                    (LC, 0),
                    (SD, 0),

                    (LC, 1),
                    (SD, 0),

                    (LD, 0),
                    (RV, 0)
                ],
                (123, 456),
                "456\n(456, 99)"
            ),

            # Test 5: Store None
            (
                [
                    (LC, 0),
                    (SD, 0),
                    (LD, 0),
                    (RV, 0)
                ],
                (None,),
                "None\n(None, 99)"
            )
        ]

        passed = True

        for instrs, consts, expected in tests:

            rc, stdout, stderr = run_closure(
                instrs,
                consts=consts,
                values=(42, 99)
            )

            if not (
                rc == 0
                and stdout.strip() == expected
                and not stderr.strip()
            ):
                passed = False
                break

        if passed:
            confirmed.append(SD)

    print(
        f"[DEBUG] STORE_DEREF confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "STORE_DEREF"
        }

    return {}


def recover_delete_deref(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "DELETE_DEREF" in opmap:
        return {}

    required = (
        "LOAD_CONST",
        "LOAD_DEREF",
        "STORE_DEREF",
        "RETURN_VALUE"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    LD = opmap["LOAD_DEREF"]
    SD = opmap["STORE_DEREF"]
    RV = opmap["RETURN_VALUE"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for DD in unknown:

        tests = [
            # Test 1: Delete x
            (
                [
                    (DD, 0),
                    (LD, 1),
                    (RV, 0)
                ],
                (),
                "99\n('<EMPTY>', 99)",
                None
            ),

            # Test 2: Delete y
            (
                [
                    (DD, 1),
                    (LD, 0),
                    (RV, 0)
                ],
                (),
                "42\n(42, '<EMPTY>')",
                None
            ),

            # Test 3: Read deleted x
            (
                [
                    (DD, 0),
                    (LD, 0),
                    (RV, 0)
                ],
                (),
                "",
                "NameError: free variable 'x'"
            ),

            # Test 4: Read deleted y
            (
                [
                    (DD, 1),
                    (LD, 1),
                    (RV, 0)
                ],
                (),
                "",
                "NameError: free variable 'y'"
            ),

            # Test 5: Delete and restore x
            (
                [
                    (DD, 0),

                    (LC, 0),
                    (SD, 0),

                    (LD, 0),
                    (RV, 0)
                ],
                (123,),
                "123\n(123, 99)",
                None
            ),

            # Test 6: Delete an already empty cell
            (
                [
                    (DD, 0),
                    (DD, 0),

                    (LC, 0),
                    (RV, 0)
                ],
                (None,),
                "",
                "NameError: free variable 'x'"
            )
        ]

        passed = True

        for instrs, consts, expected_out, expected_err in tests:

            rc, stdout, stderr = run_closure(
                instrs,
                consts=consts,
                values=(42, 99)
            )

            if expected_err is None:

                valid = (
                    rc == 0
                    and stdout.strip() == expected_out
                    and not stderr.strip()
                )

            else:

                last_error = (
                    stderr.strip().splitlines()[-1]
                    if stderr.strip()
                    else ""
                )

                valid = (
                    rc == 1
                    and stdout.strip() == expected_out
                    and last_error.startswith(expected_err)
                )

            if not valid:
                passed = False
                break

        if passed:
            confirmed.append(DD)

    print(
        f"[DEBUG] DELETE_DEREF confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "DELETE_DEREF"
        }

    return {}

def recover_load_classderef(live, T, recovered):

    opmap = {name: v for v, name in recovered.items()}

    if "LOAD_CLASSDEREF" in opmap:
        return {}

    required = (
        "LOAD_CONST",
        "PRINT_EXPR",
        "RETURN_VALUE"
    )

    if not all(name in opmap for name in required):
        return {}

    LC = opmap["LOAD_CONST"]
    PE = opmap["PRINT_EXPR"]
    RV = opmap["RETURN_VALUE"]

    unknown = [
        v for v in live
        if v not in recovered
    ]

    confirmed = []

    for LCD in unknown:

        tests = [
            # Test 1: Local x shadows cell x
            (
                0,
                (42, 99),
                {"x": 200},
                "200"
            ),

            # Test 2: Local y shadows cell y
            (
                1,
                (42, 99),
                {"y": 400},
                "400"
            ),

            # Test 3: No local x, fall back to cell
            (
                0,
                (42, 99),
                {},
                "42"
            ),

            # Test 4: No local y, fall back to cell
            (
                1,
                (42, 99),
                {},
                "99"
            ),

            # Test 5: Unrelated local variable
            (
                0,
                (42, 99),
                {"y": 500},
                "42"
            ),

            # Test 6: Different local value type
            (
                0,
                (42, 99),
                {"x": "hello"},
                "'hello'"
            ),

            # Test 7: Falsey local value still shadows cell
            (
                0,
                (42, 99),
                {"x": 0},
                "0"
            )
        ]

        passed = True

        for arg, values, class_locals, expected in tests:

            instrs = [
                (LCD, arg),
                (PE, 0),

                (LC, 0),
                (RV, 0)
            ]

            rc, stdout, stderr = run_closure(
                instrs,
                consts=(None,),
                values=values,
                class_locals=class_locals
            )

            if not (
                rc == 0
                and stdout.strip() == expected
                and not stderr.strip()
            ):
                passed = False
                break

        if passed:
            confirmed.append(LCD)

    print(
        f"[DEBUG] LOAD_CLASSDEREF confirmed candidates: {confirmed}"
    )

    if len(confirmed) == 1:
        return {
            confirmed[0]: "LOAD_CLASSDEREF"
        }

    return {}

def recover_yield_value(live, T, recovered):
    opmap = {name: v for v, name in recovered.items()}
    if "YIELD_VALUE" in opmap:
        return {}
    if not all(name in opmap for name in ("LOAD_CONST", "RETURN_VALUE")):
        print("[DEBUG] YIELD_VALUE missing prerequisites")
        return {}

    LC = opmap["LOAD_CONST"]
    RV = opmap["RETURN_VALUE"]
    confirmed = []

    for YV in live:
        if YV in recovered:
            continue

        # On resume, YIELD_VALUE's expression result is pushed onto the
        # stack: None for next(), or the argument supplied to send().
        # RETURN_VALUE consumes that result, so STORE_FAST is unnecessary.
        simple = [(LC, 0), (YV, 0), (RV, 0), (T, 0)]
        tests = [
            (simple, (42,),
             [("next", None), ("next", None)],
             [["yielded", 42], ["returned", None]]),
            (simple, ("hello",),
             [("next", None), ("send", 99)],
             [["yielded", "hello"], ["returned", 99]]),
            (simple, (None,),
             [("next", None), ("send", "received")],
             [["yielded", None], ["returned", "received"]]),
            # Yield the sent value a second time, then return a distinct
            # constant. The final next() also checks permanent exhaustion.
            ([(LC, 0), (YV, 0), (YV, 0), (LC, 1), (RV, 0), (T, 0)],
             (42, 123),
             [("next", None), ("send", 99), ("next", None), ("next", None)],
             [["yielded", 42], ["yielded", 99],
              ["returned", 123], ["returned", None]])
        ]

        if all(run_generator(instrs, consts, actions) == expected
               for instrs, consts, actions, expected in tests):
            confirmed.append(YV)

    print(f"[DEBUG] YIELD_VALUE confirmed candidates: {confirmed}")
    if len(confirmed) == 1:
        return {confirmed[0]: "YIELD_VALUE"}
    return {}

def recover_gen_start(live, T, recovered):
    """Compiler-assisted GEN_START recovery for the target Python 3.10."""
    GEN_START_REPORT.clear()
    GEN_START_REPORT["status"] = "compiler_probe_started"
    print("[DEBUG] GEN_START compiler recovery v2 started", flush=True)
    existing = [v for v, name in recovered.items() if name == "GEN_START"]
    if existing:
        GEN_START_REPORT.update(status="already_recovered", opcode=existing[0])
        return {}
    result = recover_gen_start_from_compiler(live, T, recovered)
    if not result:
        GEN_START_REPORT["status"] = "compiler_probe_failed"
        print("[DEBUG] GEN_START compiler recovery failed; see rejection above",
              flush=True)
    return result

def recover_get_yield_from_iter(live, T, recovered):
    opname = 'GET_YIELD_FROM_ITER'
    report = GET_YIELD_FROM_ITER_REPORT
    report.clear()
    if opname in recovered.values():
        report['status'] = 'already_recovered'
        return {}
    opmap = {name: value for value, name in recovered.items()}
    required = ('LOAD_GLOBAL', 'RETURN_VALUE')
    missing = [name for name in required if name not in opmap]
    if missing:
        report.update(status='missing_prerequisites', missing=missing)
        print(f'[DEBUG] {opname} missing prerequisites: {missing}')
        return {}

    outcomes = {}
    for candidate in live:
        if candidate not in recovered and candidate != T:
            outcomes[candidate] = probe_get_yield_from_iter(candidate, T, opmap)
    confirmed = [v for v, outcome in outcomes.items() if outcome['passed']]
    report.update(outcomes=outcomes, confirmed=confirmed,
                  status='verified' if len(confirmed) == 1 else 'unresolved')
    print(f'[DEBUG] {opname} confirmed candidates: {confirmed}')
    if len(confirmed) == 1:
        return {confirmed[0]: opname}
    return {}

def recover_setup_async_with(live, T, recovered):
    """Compiler-template-assisted recovery; no truth file or opcode-name tables."""
    opname = 'SETUP_ASYNC_WITH'
    report = SETUP_ASYNC_WITH_REPORT
    report.clear()
    if opname in recovered.values():
        report['status'] = 'already_recovered'
        return {}
    opmap = {name: value for value, name in recovered.items()}
    required = ('BEFORE_ASYNC_WITH', 'GET_AWAITABLE', 'LOAD_CONST',
                'YIELD_FROM', 'STORE_FAST')
    missing = [name for name in required if name not in opmap]
    if missing:
        report.update(status='missing_prerequisites', missing=missing)
        print(f'[DEBUG] {opname} missing prerequisites: {missing}')
        return {}

    baseline = probe_setup_async_with(None, opmap)
    report['baseline'] = baseline
    if not baseline['passed']:
        report['status'] = 'baseline_failed'
        print(f'[DEBUG] {opname} template validation failed: {baseline}')
        return {}

    outcomes = {}
    compiler_opcode = baseline['evidence']['compiler_opcode']
    for candidate in live:
        if candidate not in recovered and candidate != T:
            outcomes[candidate] = probe_setup_async_with(candidate, opmap)
    confirmed = [v for v, outcome in outcomes.items()
                 if outcome['passed']
                 and outcome['evidence']['compiler_opcode'] == compiler_opcode]
    report.update(outcomes=outcomes, confirmed=confirmed,
                  compiler_opcode=compiler_opcode,
                  evidence_source='target compiler template + opcode substitution')
    # Behavioral tests may also accept SETUP_FINALLY: both handlers push
    # a finally block, but save different stack depths. The target compiler
    # identifies which opcode is SETUP_ASYNC_WITH; require that opcode to
    # pass the semantic tests, rather than requiring behavioral uniqueness.
    report['behavioral_matches'] = confirmed
    if compiler_opcode in confirmed:
        report.update(status='verified', opcode=compiler_opcode,
                      other_behavioral_matches=[v for v in confirmed
                                                if v != compiler_opcode])
        print(f'[DEBUG] {opname} compiler-verified candidate: {compiler_opcode}; '
              f'behavioral matches: {confirmed}')
        return {compiler_opcode: opname}
    report['status'] = 'unresolved'
    print(f'[DEBUG] {opname} unresolved candidates: {confirmed}; '
          f'compiler slot opcode: {compiler_opcode}')
    return {}

def recover_end_async_for(live, T, recovered):
    """Recover with target compiler structure and semantic substitution tests."""
    opname = 'END_ASYNC_FOR'
    report = END_ASYNC_FOR_REPORT
    report.clear()
    if opname in recovered.values():
        report['status'] = 'already_recovered'
        return {}
    opmap = {name: value for value, name in recovered.items()}
    required = ('GET_AITER', 'GET_ANEXT', 'LOAD_CONST', 'YIELD_FROM',
                'JUMP_ABSOLUTE')
    missing = [name for name in required if name not in opmap]
    if missing:
        report.update(status='missing_prerequisites', missing=missing)
        print(f'[DEBUG] {opname} missing prerequisites: {missing}')
        return {}
    baseline = probe_end_async_for(None, opmap)
    report['baseline'] = baseline
    if not baseline['passed']:
        report['status'] = 'baseline_failed'
        print(f'[DEBUG] {opname} template validation failed: {baseline}')
        return {}
    compiler_opcode = baseline['evidence']['compiler_opcode']
    outcomes = {candidate: probe_end_async_for(candidate, opmap)
                for candidate in live if candidate not in recovered and candidate != T}
    matches = [v for v, outcome in outcomes.items() if outcome['passed']
               and outcome['evidence']['compiler_opcode'] == compiler_opcode]
    report.update(outcomes=outcomes, behavioral_matches=matches,
                  compiler_opcode=compiler_opcode,
                  evidence_source='target compiler template + opcode substitution')
    if compiler_opcode in matches:
        report.update(status='verified', opcode=compiler_opcode)
        print(f'[DEBUG] {opname} compiler-verified candidate: {compiler_opcode}; '
              f'behavioral matches: {matches}')
        return {compiler_opcode: opname}
    report['status'] = 'unresolved'
    print(f'[DEBUG] {opname} unresolved candidates: {matches}; '
          f'compiler slot opcode: {compiler_opcode}')
    return {}

def recover_pop_top(live, T, recovered):
    """Recover POP_TOP by observing preserved stack values and repeated pops."""
    opname = 'POP_TOP'
    report = POP_TOP_REPORT
    report.clear()
    if opname in recovered.values():
        report['status'] = 'already_recovered'
        return {}

    opmap = {name: value for value, name in recovered.items()}
    # GEN_START must already be independently identified: in an NDEBUG
    # build it is indistinguishable from POP_TOP by these stack probes.
    required = ('LOAD_CONST', 'PRINT_EXPR', 'RETURN_VALUE', 'GEN_START')
    missing = [name for name in required if name not in opmap]
    if missing:
        report.update(status='missing_prerequisites', missing=missing)
        print(f'[DEBUG] {opname} missing prerequisites: {missing}')
        return {}
    LC = opmap['LOAD_CONST']
    PE = opmap['PRINT_EXPR']
    RV = opmap['RETURN_VALUE']
    report['excluded_gen_start'] = opmap['GEN_START']

    # Stack bottom -> top. Remaining values are printed top -> bottom.
    tests = [
        ('one_pop', ('bottom', 42), 1),
        ('preserve_order', ('first', 'second', 'discard'), 1),
        ('pop_none', ('keep', None), 1),
        ('pop_bytes', ('keep', b'bytes'), 1),
        ('pop_tuple', ('keep', (1, 'two')), 1),
        ('pop_list', ('keep', [1, 2]), 1),
        ('pop_dict', ('keep', {'x': 42}), 1),
        ('pop_bool', ('keep', False), 1),
        ('pop_float', ('keep', 3.25), 1),
        ('pop_complex', ('keep', 2 + 3j), 1),
        ('two_pops', ('bottom', 'middle', 17, None), 2),
        ('three_pops', ('bottom', 1, 'two', (3,)), 3),
        ('empty_stack_then_reload', (42,), 1),
    ]

    def probe(candidate, operands, count):
        remaining = operands[:-count]
        instrs = ([(LC, i) for i in range(len(operands))]
                  + [(candidate, 0)] * count
                  + [(PE, 0)] * len(remaining)
                  + [(LC, len(operands)), (RV, 0), (T, 0)])
        rc, out, err = run(instrs, consts=tuple(operands) + (None,))
        expected = ''.join(repr(value) + '\n' for value in reversed(remaining))
        valid = rc == 0 and out == expected and not err.strip()
        return valid, {'returncode': rc, 'stdout': out,
                       'stderr': err[-2000:], 'expected_stdout': expected}

    outcomes = {}
    for candidate in live:
        if candidate in recovered or candidate == T:
            continue
        passed = []
        for label, operands, count in tests:
            valid, evidence = probe(candidate, operands, count)
            if not valid:
                outcomes[candidate] = {'passed': False, 'passed_tests': passed,
                                       'failed_test': label, 'evidence': evidence}
                break
            passed.append(label)
        else:
            outcomes[candidate] = {'passed': True, 'passed_tests': passed}

    confirmed = [value for value, outcome in outcomes.items() if outcome['passed']]
    report.update(outcomes=outcomes, confirmed=confirmed,
                  status='verified' if len(confirmed) == 1 else 'unresolved')
    print(f'[DEBUG] {opname} confirmed candidates: {confirmed}')
    if len(confirmed) == 1:
        return {confirmed[0]: opname}
    return {}
# ---------------------------------------------------------------- diego stage

def diego_stage(live, T, recovered):

    before = len(recovered)

    # Fast local variables
    recovered.update(recover_fast_ops(live, T, recovered))
    recovered.update(recover_delete_fast(live, T, recovered))

    # Namespace variables
    recovered.update(recover_namespace_loads(live, T, recovered))
    recovered.update(recover_namespace_stores(live, T, recovered))
    recovered.update(recover_delete_global(live, T, recovered))

    # Object attributes
    recovered.update(recover_load_attr(live, T, recovered))
    recovered.update(recover_store_attr(live, T, recovered))
    recovered.update(recover_delete_attr(live, T, recovered))

    # Method invocation
    recovered.update(recover_load_method(live, T, recovered))
    recovered.update(recover_call_method(live, T, recovered))

    # Function creation and execution
    recovered.update(recover_return_value(live, T, recovered))
    recovered.update(recover_call_function_kw(live, T, recovered))
    recovered.update(recover_make_function(live, T, recovered))

    # Closure variables
    recovered.update(recover_load_deref(live, T, recovered))
    recovered.update(recover_load_closure(live, T, recovered))
    recovered.update(recover_store_deref(live, T, recovered))
    recovered.update(recover_delete_deref(live, T, recovered))
    recovered.update(recover_load_classderef(live, T, recovered))

    # Generator instructions
    recovered.update(recover_yield_value(live, T, recovered))
    recovered.update(recover_gen_start(live, T, recovered))
    recovered.update(recover_get_yield_from_iter(live, T, recovered))
    recovered.update(recover_setup_async_with(live, T, recovered))
    recovered.update(recover_get_yield_from_iter(live, T, recovered))
    recovered.update(recover_end_async_for(live, T, recovered))
    recovered.update(recover_pop_top(live, T, recovered))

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

    # finger hurt here

        # setup_finally stage
    before = len(recovered)
    recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap,
        control_flow_instructions.get_setup_finally_fingerprint, control_flow_instructions.SETUP_FINALLY_NAMES))
    print(f"[setup_finally stage] {len(recovered) - before} more identified (wanting 1)")

    diego_stage(live, T, recovered)


    # last stages: need diego's results (GEN_START) and SETUP_FINALLY
    for label, fp, names in [
        ("pop_block",  control_flow_instructions.get_pop_block_fingerprint,  control_flow_instructions.POP_BLOCK_NAMES),
        ("pop_except", control_flow_instructions.get_pop_except_fingerprint, control_flow_instructions.POP_EXCEPT_NAMES),
        ("reraise",    control_flow_instructions.get_reraise_fingerprint,    control_flow_instructions.RERAISE_NAMES),
        ("pop_top",    control_flow_instructions.get_pop_top_fingerprint,    control_flow_instructions.POP_TOP_NAMES),
    ]:
        before = len(recovered)
        recovered.update(control_flow_instructions.run_stage(recovered, live, T, run, signature, pmap, fp, names))
        print(f"[{label} stage] {len(recovered) - before} more identified (wanting 1)")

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