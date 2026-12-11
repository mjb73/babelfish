"""One command to rebuild every generated artefact.

    applib-rebuild

Runs tools/scan.py (corpus AST scan -> functions.json, INDEX.md, CLUSTERS.md,
assets.json, ASSETS.md), then tools/doclib.py (introspection -> LIBRARY.md, verifying
that every "replaces" claim still exists in the corpus), then tools/guide.py
(-> GUIDE.md, failing if any public function has no plain-English line).  Exit code is
non-zero if any check fails, so a stale claim or an unexplained function cannot pass
silently.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

__all__ = ["main", "ROOT"]

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    if not (ROOT / "tools" / "scan.py").is_file():
        print("applib-rebuild needs the source checkout: "
              f"{ROOT / 'tools' / 'scan.py'} is missing.\n"
              "A wheel install ships the index but not the scanner; run this from "
              "~/personal-files/python-projects/app-lib.", file=sys.stderr)
        return 2
    steps = (("scan", "tools/scan.py"), ("doclib", "tools/doclib.py"),
             ("guide", "tools/guide.py"))
    for step, script in steps:
        print(f"== {step}: {script}")
        result = subprocess.run([sys.executable, str(ROOT / script)], cwd=str(ROOT))
        if result.returncode != 0:
            print(f"{step} failed with exit {result.returncode}", file=sys.stderr)
            return result.returncode
    print("\nrebuilt: index/functions.json, index/assets.json, index/INDEX.md, "
          "index/ASSETS.md, index/CLUSTERS.md, index/LIBRARY.md, GUIDE.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
