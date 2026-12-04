#!/usr/bin/env python3
"""Control per-session trust for the supported OpenCode permission plugin."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from urllib.parse import quote

import cli_common

TOOLKIT_DATA = "none"
STATE_RELATIVE = Path(".local/state/agent-toolkit/trust-sessions")


def state_path(session_id: str) -> Path:
    return Path.home() / STATE_RELATIVE / f"{quote(session_id, safe='')}.json"


def read_state(session_id: str) -> dict[str, object]:
    try:
        value = json.loads(state_path(session_id).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"trusted": False}
    if not isinstance(value, dict) or not isinstance(value.get("trusted"), bool):
        return {"trusted": False}
    return {"trusted": value["trusted"]}


def write_state(session_id: str, trusted: bool) -> None:
    destination = state_path(session_id)
    payload = {"trusted": trusted, "updatedAt": time.time_ns()}
    cli_common.atomic_write_text(destination, json.dumps(payload) + "\n", mode=0o600)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("on", "off", "status"))
    parser.add_argument("--session-id", required=True)
    args = parser.parse_args()
    if args.operation == "status":
        print("trusted" if read_state(args.session_id)["trusted"] else "untrusted")
        return 0
    write_state(args.session_id, args.operation == "on")
    print("trusted" if args.operation == "on" else "untrusted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
