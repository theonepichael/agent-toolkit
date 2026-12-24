#!/usr/bin/env sh
# Bootstrap only. The installer itself is install.py, next to this file —
# this script exists so the familiar `./install.sh --harness=...` muscle
# memory keeps working, and so a machine with too old a Python fails with a
# clear message instead of a syntax error 900 lines in.
set -eu

# shellcheck disable=SC1007 # CDPATH= clears CDPATH for this one command so cd ignores it.
DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

# Hooks and skills run bare `python3`, not the interpreter chosen below. An
# older python3 crashes the hooks at import, and Copilot treats any exit other
# than 2 as an allow, so the guard rails would be silently off. Refuse here.
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
  echo "install.sh: bare python3 on PATH is missing or older than 3.12; the toolkit's hooks run python3 and would fail open." >&2
  echo "install.sh: make python3 resolve to 3.12+ (e.g. uv python install 3.14 --default, with ~/.local/bin ahead of /usr/bin on PATH), then re-run." >&2
  exit 1
fi

# python3 passed the floor above; still prefer python3.14 when it is on PATH.
if bin="$(command -v python3.14 2>/dev/null)" && "$bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
  exec "$bin" "$DIR/install.py" "$@"
fi
exec python3 "$DIR/install.py" "$@"
