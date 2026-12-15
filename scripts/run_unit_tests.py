#!/usr/bin/env python3
"""Run all lightweight unit test modules (no Postgres, no external APIs)."""

from __future__ import annotations

import subprocess
import sys

MODULES = (
    "scripts.test_slot_preferences",
    "scripts.test_proposer_unit",
    "scripts.test_tools_unit",
    "scripts.test_prompt_unit",
    "scripts.test_moderation_unit",
    "scripts.test_summarizer_unit",
    "scripts.test_realtime_unit",
)


def main() -> int:
    failed: list[str] = []
    for module in MODULES:
        print(f"\n--- {module} ---")
        result = subprocess.run([sys.executable, "-m", module], check=False)
        if result.returncode != 0:
            failed.append(module)
    if failed:
        print("\nFAILED modules:")
        for name in failed:
            print(f"  - {name}")
        return 1
    print(f"\nAll {len(MODULES)} unit test modules passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
