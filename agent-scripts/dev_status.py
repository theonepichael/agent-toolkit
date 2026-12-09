#!/usr/bin/env python3
"""dev_status.py — forwarder to work_tracker.py, removed once every machine is switched.

rename-transition: remove after the clean-break renames

Instructions, generated skills, permission patterns and other checkouts still
name the backlog CLI by this old path, so for the switch-over window it stays
installed as a script that prints one line on stderr and then runs
``work_tracker_impl.main()`` with argv untouched. Output, exit codes and
``--if-rev`` behaviour therefore come entirely from the implementation module.
Argparse derives its usage line from the entry point, so usage and help text
name this path through the forwarder — the one promised difference.

It forwards the CLI only: ``import dev_status`` is not supported, and every
in-repo importer uses the ``work_tracker*`` names.

It carries no ``_IMPL_MODULE`` marker on purpose: ``gen_interfaces.py`` follows
that marker, so the forwarder would be inventoried as a second full CLI rather
than a thin alias.

Requires Python 3.12+.
"""

import os
import sys

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "writer"
TOOLKIT_DATA_VIA = ("work_tracker_impl",)

_WARNING = (
    "dev_status.py is now work_tracker.py; "
    "this forwarder is removed once every machine is switched"
)

_HERE = os.path.realpath(os.path.dirname(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


if __name__ == "__main__":
    print(_WARNING, file=sys.stderr)
    import work_tracker_impl

    work_tracker_impl.main()
