#!/usr/bin/env python3
"""Aggregate offline self-test for the agent-review-loop scripts.

Suites live in tests/test_*.py; each exposes run_checks(check, root) where ``root`` is a
fresh temp directory and ``check(name, cond)`` records one passing assertion.
Never touches real agent CLIs, real session DBs, or any model backend.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from tests import test_agy, test_claude, test_codex, test_core, test_mcode, test_workbuddy, test_zcode  # noqa: E402

SUITES = [
    ("core", test_core.run_checks),
    ("zcode", test_zcode.run_checks),
    ("codex", test_codex.run_checks),
    ("claude", test_claude.run_checks),
    ("agy", test_agy.run_checks),
    ("mcode", test_mcode.run_checks),
    ("workbuddy", test_workbuddy.run_checks),
]


def main(argv: list[str] | None = None) -> int:
    only = None
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--only" and len(args) > 1:
        only = args[1]
    checks: list[str] = []

    def check(name, cond):
        if not cond:
            raise AssertionError(f"check failed: {name}")
        checks.append(name)

    for suite_name, fn in SUITES:
        if only and only != suite_name:
            continue
        with tempfile.TemporaryDirectory(prefix=f"arl-selftest-{suite_name}-") as root:
            fn(check, root)

    print(json.dumps({"ok": True, "checks": len(checks), "names": checks}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
