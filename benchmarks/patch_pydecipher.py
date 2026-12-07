#!/usr/bin/env python3
"""
patch_pydecipher.py - make pydecipher 1.0.0 work on Python 3.10 bytecode with current xdis (6.1.x).
Run it with the venv's python AFTER installing pydecipher:  python benchmarks/patch_pydecipher.py

pydecipher 1.0.0 was written for older xdis/Python. Without these fixes, `remap -s` silently skips
every file and prints "Remap couldn't produce the new opmap". The fixes (all compatibility, no logic changes):
  1. remap.py:    disassemble_file(..., header=True)  -> newer xdis has no `header` argument (TypeError, swallowed)
  2. remap.py:    version = str(reference_version)    -> xdis now returns a version TUPLE, so this became "(3, 10)"
  3. bytecode.py: float(version[:3]) >= 3.6           -> "3.10"[:3] = "3.1" -> 3.1 < 3.6 -> parsed 3.10 bytecode
                                                         as pre-3.6 variable-length bytecode (misaligned diffs)
  4. bytecode.py: create_pyc_header used float("3.1") -> wrote a 12-byte header instead of 3.7+'s 16 bytes
                                                         (every fixed .pyc became unreadable)
  5. __init__.py: xdis.disasm.get_opcode now wants a version tuple; pydecipher passes "3.10" -> shim converts it
Safe to run more than once.
"""
import os
import pydecipher

P = os.path.dirname(pydecipher.__file__)


def edit(rel, old, new):
    path = os.path.join(P, rel)
    s = open(path).read()
    if old in s:
        open(path, "w").write(s.replace(old, new))
        print(f"  patched: {rel}: {old.strip()[:50]}")
    elif new and new in s or not new:
        print(f"  already patched: {rel}: {old.strip()[:50]}")
    else:
        raise SystemExit(f"  pattern not found in {rel}: {old[:60]}  (different pydecipher version?)")


edit("remap.py", ", header=True", "")
edit("remap.py", "version = str(reference_version)",
     'version = ".".join(str(x) for x in reference_version[:2]) if isinstance(reference_version, tuple) else str(reference_version)')
edit("bytecode.py", "if version and float(version[:3]) >= 3.6:",
     'if version and tuple(int(x) for x in version.split(".")[:2]) >= (3, 6):')
edit("bytecode.py", "version: float = float(magicint2version[magic_int][:3])",
     'version = tuple(int(x) for x in re.findall(r"\\d+", magicint2version[magic_int])[:2])')
edit("bytecode.py", "    if version >= 3.3:\n        header_bytes += struct.pack(\"<Hcc\"",
     "    if version >= (3, 3):\n        header_bytes += struct.pack(\"<Hcc\"")
edit("bytecode.py", "        if version >= 3.7:  # pep552", "        if version >= (3, 7):  # pep552")
edit("bytecode.py", "    if version >= 3.3:\n        # In Python 3.3+", "    if version >= (3, 3):\n        # In Python 3.3+")

SHIM = '''# --- cpy-remap compatibility shim: newer xdis.get_opcode wants a version TUPLE, pydecipher passes a string
import re as _re
import xdis.disasm as _xd
_orig_get_opcode = _xd.get_opcode
def _get_opcode(version, is_pypy=False, *args, **kwargs):
    if isinstance(version, str):
        version = tuple(int(x) for x in _re.findall(r"\\d+", version)[:2])
    return _orig_get_opcode(version, is_pypy, *args, **kwargs)
_xd.get_opcode = _get_opcode
# --- end shim
'''
init = os.path.join(P, "__init__.py")
s = open(init).read()
if "cpy-remap compatibility shim" in s:
    print("  already patched: __init__.py shim")
else:
    open(init, "w").write(SHIM + s)
    print("  patched: __init__.py shim")
print("done")