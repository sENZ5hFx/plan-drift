#!/usr/bin/env python3
"""Compatibility shim: the adoption tools now live in plan_drift.py.

v2 spliced init/revise/report/badge/import-cursor into the single
checker module so the shipped artifact stays one inspectable file.
This module re-exports them for tests and older imports.
"""

from plan_drift import *  # noqa: F401,F403
from plan_drift import (  # noqa: F401
    SUBCOMMANDS,
    ToolsError,
    badge,
    import_cursor,
    init,
    report,
    revise,
    tools_main,
    _tools_parse_yaml_subset as parse_yaml_subset,
)

main = tools_main

if __name__ == "__main__":
    raise SystemExit(tools_main())
