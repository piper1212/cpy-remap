# cpy-remap: Semantic Recovery of Remapped CPython Bytecode

This project builds CPython 3.10 interpreters with scrambled opcode numbers. It then recovers the numbering **blind**: it runs tiny hand-assembled bytecode "gadgets" and watches what the interpreter does. The answer key (`truth.json`) is only used at the end, to grade the result.

Works on **Linux** (tested on Ubuntu 24.04 arm64 / OrbStack) and **macOS** (Apple Silicon, Homebrew).

---

## 1. Folder layout

Everything lives in one parent folder (called `WORK` here). `build.sh` finds the CPython source and the builds folder automatically, as long as you use these names:

```
WORK/
├── cpy-remap/            ← this repo
│   ├── testbed/
│   │   ├── build.sh             builds stock or scrambled interpreters
│   │   ├── shuffle_opcodes.py   scrambles Lib/opcode.py, writes truth.json
│   │   └── truth/               answer keys (p1-s1.json, ...)
│   └── oracle/
│       └── mini_pipeline.py     blind recovery + grading
├── cpython-3.10.22/      ← CPython source (step 3)
└── builds/               ← created by build.sh (interpreters + logs)
```

Do **not** commit `cpython-3.10.22/` or `builds/`. They sit outside the repo.

`build.sh` also accepts the source folder named `cpython/`, or at `~/cpy-src/cpython-3.10.22`. To use other locations, set any of these before running it:
- `SRC=...` for the CPython source
- `BUILDS=...` for the builds folder
- `REF=...` for the reference Python

---

## 2. Install build dependencies

**Ubuntu / Debian**
```bash
sudo apt update
sudo apt install -y build-essential git pkg-config \
  libssl-dev zlib1g-dev libffi-dev libbz2-dev libreadline-dev \
  libsqlite3-dev liblzma-dev uuid-dev
```

**macOS**
```bash
xcode-select --install          # skip if already installed
brew install openssl@3 xz pkg-config
```
(`build.sh` adds the Homebrew OpenSSL flag on macOS by itself.)

---

## 3. Get the code

```bash
git clone https://github.com/piper1212/cpy-remap.git
git clone --depth 1 --branch v3.10.22 https://github.com/python/cpython.git cpython-3.10.22
```

Check that you got the right CPython version (it must be 3.10, not `main`):
```bash
grep -n "def_op('LOAD_CONST'" cpython-3.10.22/Lib/opcode.py   # → def_op('LOAD_CONST', 100)
grep -n "PY_MINOR_VERSION" cpython-3.10.22/Include/patchlevel.h # → 10
```

---

## 4. Build the reference (stock) interpreter

All scripts are run from inside the repo:
```bash
cd cpy-remap
testbed/build.sh ref
```

Then set `REF` to the reference Python. The commands below use it. Set it again in every new terminal.
```bash
REF="$(cd .. && pwd)/builds/ref/bin/python3.10"
$REF -c "import sys, opcode; print(sys.version.split()[0], opcode.opmap['LOAD_CONST'])"   # → 3.10.22 100
```

---

## 5. Build a scrambled interpreter

```bash
testbed/build.sh <seed> [p1|p2]      # mode defaults to p1
```

| mode | what gets scrambled |
|---|---|
| `p1` | opcode numbers are shuffled, but opcodes with an argument stay ≥ 90 and opcodes without one stay < 90 |
| `p2` | fully random: any opcode can land on any value 1–255 |

Example:
```bash
testbed/build.sh 1          # → ~/WORK/builds/p1-s1/,  answer key testbed/truth/p1-s1.json
```

Each build also gets its own `.pyc` magic number, so a scrambled interpreter won't accidentally run stock `.pyc` files:

| mode | magic |
|---|---|
| p1 | `3900 + seed` |
| p2 | `3950 + seed` |

At the end, `build.sh` prints the exact recovery command to run. Logs go to `~/WORK/builds/logs/`. If a step fails, the script shows the last 30 lines of that step's log.

---

## 6. Recover the opcodes (and grade)

```bash
$REF oracle/mini_pipeline.py <target-python> <magic> [truth.json]
```

Example for seed 1:
```bash
$REF oracle/mini_pipeline.py ~/WORK/builds/p1-s1/bin/python3.10 3901 testbed/truth/p1-s1.json
```

What the stages do:

| stage | finds |
|---|---|
| 0 | which byte values are real opcodes and which are unused (one unused value becomes the **trap**) |
| 1 | opcodes that run fine on an empty stack |
| 2 | `LOAD_CONST` and `PRINT_EXPR` (the output channel) |
| 3 | about 75 more opcodes, by matching fingerprints against stock Python |
| diego stage | `STORE_FAST` and `LOAD_FAST` |

Expected output (exact numbers vary a little by build):
```
[stage 0] 127 live values, 129 unused; trap = ...
[stage 1] ...
[stage 2] LOAD_CONST = 91, PRINT_EXPR = 46
[stage 3] 7x more identified by signature matching; ...
[diego stage] 2 more identified
done: 8x/127 opcodes recovered, ... probes, ...s

GRADE vs p1-s1.json: 8x correct, 0 wrong, 4x not yet recovered
```
**The key result is `0 wrong`.** The pipeline skips an opcode rather than guess.

### Dev mode (fast reruns while writing new stages)

A normal run saves the results of stages 0–3 to `stage3_cache_<magic>.json`. Setting `DEV_MODE=1` loads that file instead of rerunning stages 0–3:
```bash
DEV_MODE=1 $REF oracle/mini_pipeline.py ~/WORK/builds/p1-s1/bin/python3.10 3901 testbed/truth/p1-s1.json
```
Run once without `DEV_MODE` first. If you rebuild a seed, delete `stage3_cache_*.json` and `diego_cache_*.json`, or dev mode will use stale results.

---

## 7. Testing

**Quick check that everything works (one seed):**
```bash
testbed/build.sh 1
$REF oracle/mini_pipeline.py ~/WORK/builds/p1-s1/bin/python3.10 3901 testbed/truth/p1-s1.json
```
It passes if `GRADE` shows `0 wrong` and around 80 correct.

**Check that a scrambled build really is scrambled:**
```bash
~/WORK/builds/p1-s1/bin/python3.10 -c "import opcode; print(opcode.opmap['LOAD_CONST'])"   # not 100
```
(`build.sh` also compares the build against its `truth.json` automatically.)

**Evaluate many seeds:**
```bash
for S in 1 2 3 4 5 6 7 8 9 10; do testbed/build.sh $S; done
for S in 1 2 3 4 5 6 7 8 9 10; do
  $REF oracle/mini_pipeline.py ~/WORK/builds/p1-s$S/bin/python3.10 $((3900+S)) testbed/truth/p1-s$S.json \
    | tee results/p1-s$S.txt
done
```
(Run `mkdir -p results` first. For p2, use `testbed/build.sh $S p2`, build `p2-s$S`, and magic `$((3950+S))`.)
