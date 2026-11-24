#!/bin/bash
# build.sh - build CPython 3.10.22 interpreters for this project. Works on Linux (OrbStack) and macOS.
#
#   testbed/build.sh ref          build the normal (stock) Python 3.10.22 = the reference. Do this once, first.
#   testbed/build.sh 1            build scrambled puzzle p1-s1  (seed 1)
#   testbed/build.sh 3 p2         build scrambled puzzle p2-s3  (seed 3, fully random shuffle)
#
# It finds the folders itself. Supported layouts:
#   OrbStack:  ~/cpy-remap   ~/cpy-src/cpython-3.10.22   ~/builds
#   Mac:       <folder>/cpy-remap   <folder>/cpython      <folder>/builds
# Override any of them by exporting SRC, BUILDS or REF before running.
set -euo pipefail

TARGET="${1:?usage: testbed/build.sh ref | <seed> [p1|p2]}"
PERM="${2:-p1}"

TESTBED="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$TESTBED/.." && pwd)"
PARENT="$(cd "$REPO/.." && pwd)"

# ---- find the CPython 3.10.22 source
if [[ -z "${SRC:-}" ]]; then
  for c in "$PARENT/cpython" "$PARENT/cpython-3.10.22" "$PARENT/cpy-src/cpython-3.10.22" "$HOME/cpy-src/cpython-3.10.22"; do
    if [[ -f "$c/Lib/opcode.py" ]]; then SRC="$c"; break; fi
  done
fi
[[ -n "${SRC:-}" && -f "$SRC/Lib/opcode.py" ]] || {
  echo "Can't find CPython 3.10.22 source. Get it with:"
  echo "  git clone --depth 1 --branch v3.10.22 https://github.com/python/cpython.git $PARENT/cpython"
  exit 1; }
grep -q "def_op('LOAD_CONST', 100)" "$SRC/Lib/opcode.py" && grep -q "PY_MINOR_VERSION *10" "$SRC/Include/patchlevel.h" || {
  echo "$SRC is not unmodified CPython 3.10 (wrong version, or it was edited)."
  echo "Re-clone: git clone --depth 1 --branch v3.10.22 https://github.com/python/cpython.git"
  exit 1; }

BUILDS="${BUILDS:-$PARENT/builds}"
REF="${REF:-$BUILDS/ref/bin/python3.10}"
JOBS="$(getconf _NPROCESSORS_ONLN)"
LOGS="$BUILDS/logs"
CONFIGURE_EXTRA=()
if [[ "$(uname)" == Darwin ]]; then
  command -v brew >/dev/null || { echo "macOS needs Homebrew + 'brew install openssl@3 xz'"; exit 1; }
  CONFIGURE_EXTRA+=(--with-openssl="$(brew --prefix openssl@3)")
fi

if [[ "$TARGET" == ref ]]; then
  NAME=ref
else
  [[ "$TARGET" =~ ^[0-9]+$ ]] || { echo "first argument must be 'ref' or a seed number"; exit 1; }
  [[ "$PERM" == p1 || "$PERM" == p2 ]] || { echo "second argument must be p1 or p2"; exit 1; }
  NAME="$PERM-s$TARGET"
  if [[ "$PERM" == p1 ]]; then MAGIC=$((3900 + TARGET)); else MAGIC=$((3950 + TARGET)); fi
  TRUTH="$TESTBED/truth/$NAME.json"
  [[ -x "$REF" ]] || { echo "No reference Python at $REF. Run first:  $0 ref"; exit 1; }
  [[ "$("$REF" -c 'import sys; print(sys.version.split()[0])')" == 3.10.22 ]] || { echo "$REF is not Python 3.10.22"; exit 1; }
fi
WORK="$BUILDS/work-$NAME"
PREFIX="$BUILDS/$NAME"
mkdir -p "$LOGS" "$TESTBED/truth"

STEP=""; START=$(date +%s)
on_error() { echo; echo "FAILED during: $STEP"; echo "--- last 30 lines of $LOGS/$NAME-$STEP.log ---"; tail -30 "$LOGS/$NAME-$STEP.log" 2>/dev/null || true; }
trap on_error ERR
step() { STEP="$1"; printf "%-18s" "$1..."; }
ok() { echo "ok  ($(( $(date +%s) - START ))s)"; }

echo "source: $SRC"
echo "builds: $BUILDS"
if [[ "$NAME" == ref ]]; then echo "Building the stock reference Python"; else echo "Building $NAME  (seed $TARGET, $PERM, magic $MAGIC)"; fi

step copy
rm -rf "$WORK" "$PREFIX"
cp -R "$SRC" "$WORK"
rm -rf "$WORK/.git"
ok

if [[ "$NAME" != ref ]]; then
  step scramble
  "$REF" "$TESTBED/shuffle_opcodes.py" "$WORK/Lib/opcode.py" "$TARGET" "$PERM" "$TRUTH" --magic "$MAGIC" --name "$NAME" > "$LOGS/$NAME-scramble.log" 2>&1
  sed -i.bak "s/^MAGIC_NUMBER = (3439)/MAGIC_NUMBER = ($MAGIC)/" "$WORK/Lib/importlib/_bootstrap_external.py"
  rm -f "$WORK/Lib/importlib/_bootstrap_external.py.bak"
  grep -q "^MAGIC_NUMBER = ($MAGIC)" "$WORK/Lib/importlib/_bootstrap_external.py"
  ok
fi

cd "$WORK"
step configure
./configure --prefix="$PREFIX" --without-ensurepip ${CONFIGURE_EXTRA[@]+"${CONFIGURE_EXTRA[@]}"} > "$LOGS/$NAME-configure.log" 2>&1
ok

if [[ "$NAME" != ref ]]; then
  step regen-opcode        # must finish alone, before anything compiles
  make PYTHON_FOR_REGEN="$REF" regen-opcode regen-opcode-targets > "$LOGS/$NAME-regen-opcode.log" 2>&1
  ok
  step regen-importlib
  make -j"$JOBS" PYTHON_FOR_REGEN="$REF" regen-importlib regen-frozen > "$LOGS/$NAME-regen-importlib.log" 2>&1
  ok
fi

step make
make -j"$JOBS" > "$LOGS/$NAME-make.log" 2>&1
ok
step install
make altinstall > "$LOGS/$NAME-install.log" 2>&1
ok

cd "$REPO"
rm -rf "$WORK"

step check
PY="$PREFIX/bin/python3.10"
"$PY" -c 'import json, opcode; print(json.dumps(opcode.opmap))' > "$LOGS/$NAME-check.log" 2>&1
if [[ "$NAME" == ref ]]; then
  "$PY" -c "import sys, opcode; assert sys.version.split()[0] == '3.10.22' and opcode.opmap['LOAD_CONST'] == 100" >> "$LOGS/$NAME-check.log" 2>&1
else
  "$REF" - "$LOGS/$NAME-check.log" "$TRUTH" >> "$LOGS/$NAME-check.log" 2>&1 <<'EOF'
import json, sys
opmap = json.loads(open(sys.argv[1]).readline())
truth = {int(k): v for k, v in json.load(open(sys.argv[2]))["map"].items()}
assert {v: k for k, v in opmap.items()} == truth, "built interpreter does not match its truth file"
EOF
fi
ok
trap - ERR

LC=$("$PY" -c "import opcode; print(opcode.opmap['LOAD_CONST'])")
echo
if [[ "$NAME" == ref ]]; then
  echo "Done: reference Python -> $PY   (LOAD_CONST = $LC, stock)"
  echo "Next: $0 1"
else
  echo "Done: $NAME -> $PY   (LOAD_CONST = $LC instead of 100)"
  echo "Answer key: $TRUTH"
  echo "Recover it:"
  echo "  $REF $REPO/oracle/mini_pipeline.py $PY $MAGIC $TRUTH"
fi
