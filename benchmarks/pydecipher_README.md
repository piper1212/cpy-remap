# pydecipher baseline

We compare our pipeline against [pydecipher](https://github.com/mitre/pydecipher), a differential opcode-remapping tool. pydecipher was written for older Python and xdis versions, so it won't install or run on CPython 3.10 without changes. This file lists what we changed, why, and what each benchmark script does.

## 1. Install fixes

pydecipher runs in its own virtual environment so its old dependencies don't clash with the project.

```bash
sudo apt update && sudo apt install python3.12-venv
python3 -m venv pydecipher-venv
source pydecipher-venv/bin/activate

pip install --no-deps pydecipher
pip install pycryptodome
pip install "git+https://github.com/wbond/oscrypto.git"
pip install "signify<0.6"
pip install -r benchmarks/pydecipher-requirements.txt   # the rest, with pinned versions
```

| Problem | Fix | Why |
|---|---|---|
| `venv` missing | install `python3.12-venv` | Ubuntu leaves venv support out of the default Python. |
| `pycrypto` won't build | `--no-deps` + `pycryptodome` | pycrypto is abandoned and doesn't compile on modern Python. pycryptodome is a drop-in replacement. |
| `oscrypto` crashes on import | install it from git | The PyPI release can't parse OpenSSL 3 version strings. The fix exists only on GitHub. |
| `signify` import errors | `signify<0.6` | signify 0.6 changed its API, and pydecipher calls the old one. |

`benchmarks/pydecipher-requirements.txt` is a `pip freeze` of the working venv.

## 2. Code patches (`patch_pydecipher.py`)

Once installed, `pydecipher remap` failed silently on 3.10. `patch_pydecipher.py` edits the installed pydecipher source in place. It is safe to run more than once, because it skips edits that are already applied.

```bash
python benchmarks/patch_pydecipher.py      # run inside the venv
```

| # | Change | Why |
|---|---|---|
| 1 | Remove `, header=True` from an xdis call | Newer xdis dropped that argument, so the call raised an error. |
| 2 | `str(reference_version)` → join the tuple into `"3.10"` | Newer xdis gives the version as a tuple `(3, 10)`. `str()` turned it into `"(3, 10)"`, not `"3.10"`. |
| 3 | `float(version[:3]) >= 3.6` → tuple compare | `"3.10"[:3]` is `"3.1"`, so 3.10 was read as 3.1 and treated as older than 3.6. |
| 4 | `create_pyc_header`: same float → tuple fix for its `3.3` / `3.7` checks | The same 3.10 → 3.1 bug wrote `.pyc` headers in the old layout. 3.7+ headers are 16 bytes. |
| 5 | Shim in `__init__.py` that converts a string version to a tuple before `xdis.disasm.get_opcode` | Newer xdis expects a tuple there, and pydecipher passes a string. |

Bugs 3 and 4 only appear on Python 3.10 or later, the first version with a two-digit minor number.

## 3. Grading (`grade_pydecipher.py`)

pydecipher writes its answer to `remapping.txt`. Each entry is an opcode mapping, marked either observed or `guess`.

- Only **observed** entries (`guess=false`) are scored. Guesses are counted but not credited.
- Each observed entry is checked against the build's ground-truth opmap.
- Output: correct, wrong, missing, guesses, **coverage** = correct / 127, and **precision** = correct / (correct + wrong).

## 4. Benchmark runner (`run_pydecipher_benchmarks.py`)

This script runs pydecipher on every scrambled build at several corpus sizes. That shows how its coverage depends on how many `.pyc` files it has. Our pipeline needs none.

```bash
python benchmarks/run_pydecipher_benchmarks.py \
    --profiles p1,p2 --seeds <seeds> --sizes 100,10,1,0.1,1n --draws 3
```

For each build × size × draw, it:

1. Takes a random subset of the scrambled build's `.pyc` files: 100%, 10%, 1% or 0.1% of them, or `1n` for a single file.
2. Copies the subset to a temporary directory.
3. Runs `pydecipher remap --version 3.10 -s builds/ref/lib/python3.10` on it. `-s` points at the stock standard library, which pydecipher compares the scrambled bytecode against.
4. Grades `remapping.txt` with `grade_pydecipher.py`.
5. Appends a row to `benchmarks/results/pydecipher/pydecipher_summary.csv`.

CSV columns: `method, profile, seed, corpus, draw, n_files, status, correct, wrong, missing, guesses, coverage, precision, seconds`. `status` is `no_opmap` when pydecipher produced no mapping at all.

If a campaign is interrupted, rerunning the same command skips rows already in the CSV.
