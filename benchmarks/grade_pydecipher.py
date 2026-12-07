#!/usr/bin/env python3
"""grade_pydecipher.py <remapping.txt> <truth.json>
Grade a pydecipher remap output against our answer key.
Counts only non-guess entries as recovered (guess=True means pydecipher filled a gap, not observed)."""
import json, sys
r = json.load(open(sys.argv[1]))
truth = {int(k): v for k, v in json.load(open(sys.argv[2]))["map"].items()}   # scrambled number -> name
total = len(truth)
claimed = {e["remapped_value"]: e["opname"] for e in r["remapped_opcodes"] if not e["guess"]}
guessed = {e["remapped_value"]: e["opname"] for e in r["remapped_opcodes"] if e["guess"]}
right = [v for v, n in claimed.items() if truth.get(v) == n]
wrong = {v: (n, truth.get(v)) for v, n in claimed.items() if truth.get(v) != n}
g_right = sum(truth.get(v) == n for v, n in guessed.items())
print(f"observed: {len(right)} correct, {len(wrong)} wrong, {total - len(right)} not correctly recovered (of {total})")
print(f"guesses:  {g_right}/{len(guessed)} correct")
if wrong:
    print("  wrong (claimed, actual):", dict(sorted(wrong.items())))