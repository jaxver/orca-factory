#!/usr/bin/env python3
"""Standalone runner for the FactoryIssueLifecycle TLA+ model scenarios.

Checks every scenario in model/expected.json against model/FactoryIssueLifecycle.tla
using TLC (tlc / tlc2) or everystate when installed on PATH. Standard library only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
MODEL_DIR = ROOT / "model"
SPEC = MODEL_DIR / "FactoryIssueLifecycle.tla"
EXPECTED = MODEL_DIR / "expected.json"


def load_scenarios() -> dict[str, dict]:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


def verify_layout(scenarios: dict[str, dict]) -> list[str]:
    problems: list[str] = []
    if not SPEC.is_file():
        problems.append(f"missing spec: {SPEC}")
    for name in sorted(scenarios):
        cfg = MODEL_DIR / f"{name}.cfg"
        if not cfg.is_file():
            problems.append(f"missing cfg for scenario {name}: {cfg}")
    for cfg in sorted(MODEL_DIR.glob("*.cfg")):
        if cfg.stem not in scenarios:
            problems.append(f"unregistered cfg file: {cfg.name}")
    return problems


def run_tlc(tlc_bin: str, scenario: str) -> int:
    cfg = MODEL_DIR / f"{scenario}.cfg"
    proc = subprocess.run(
        [tlc_bin, "-config", str(cfg), str(SPEC)],
        cwd=MODEL_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true", help="List configured scenarios and expected outcomes")
    parser.add_argument("--check-layout", action="store_true", help="Validate expected.json and .cfg files without running a model checker")
    args = parser.parse_args(argv)

    scenarios = load_scenarios()
    problems = verify_layout(scenarios)
    if problems:
        for problem in problems:
            print(f"ERROR: {problem}", file=sys.stderr)
        return 1

    if args.list:
        for name, meta in scenarios.items():
            expect = meta.get("expect", "?")
            violates = f" ({meta['violates']})" if meta.get("violates") else ""
            print(f"{name:20s} expect={expect}{violates}")
        return 0

    if args.check_layout:
        print(f"OK: {len(scenarios)} scenario(s) matched between expected.json and model/*.cfg")
        return 0

    tlc_bin = shutil.which("tlc") or shutil.which("tlc2")
    if not tlc_bin:
        print(
            "No TLA+ checker (tlc/tlc2) found on PATH. "
            f"Layout verified for {len(scenarios)} scenarios; install TLC to execute model checking.",
            file=sys.stderr,
        )
        return 2

    failed = 0
    for name, meta in scenarios.items():
        expect = meta["expect"]
        rc = run_tlc(tlc_bin, name)
        actual = "pass" if rc == 0 else "fail"
        status = "OK" if actual == expect else "MISMATCH"
        if status != "OK":
            failed += 1
        print(f"[{status}] {name}: expected={expect}, actual={actual} (rc={rc})")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
