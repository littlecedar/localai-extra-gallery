#!/usr/bin/env python3
"""Print one CI matrix leg from backends.yaml as JSON.

The mise tasks need the tag, the dockerfile, the platform and the build args of
one image. They could re-derive those from the manifest in shell, but then the
task and the workflow would be two implementations of the same mapping. This
reads the same renderer the workflow does, so there is one.

Usage:
  leg.py <image-id>            the native leg for this host, else the first leg
  leg.py <image-id> <arch>     the leg for that arch (amd64 / arm64)
"""

from __future__ import annotations

import json
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def host_arch() -> str:
    machine = platform.machine().lower()
    return "arm64" if machine in ("aarch64", "arm64") else "amd64"


def legs() -> list[dict]:
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "render-gallery.py"), "--matrix"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)["include"]


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    image = argv[1]
    want_arch = argv[2] if len(argv) == 3 else host_arch()

    matching = [leg for leg in legs() if leg["image"] == image]
    if not matching:
        known = sorted({leg["image"] for leg in legs()})
        print(f"no image {image!r} in backends.yaml; known: {', '.join(known)}", file=sys.stderr)
        return 1

    native = [leg for leg in matching if leg["platform-tag"] == want_arch]
    chosen = native[0] if native else matching[0]
    json.dump(chosen, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
