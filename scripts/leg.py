#!/usr/bin/env python3
"""Print one CI matrix leg from backends.yaml as JSON.

The mise tasks need the tag, the dockerfile, the platform and the build args of
one image. They could re-derive those from the manifest in shell, but then the
task and the workflow would be two implementations of the same mapping. This
reads the same renderer the workflow does, so there is one.

Usage:
  leg.py <image-id>     the leg of that image (one platform per image)
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def legs() -> list[dict]:
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "render-gallery.py"), "--matrix"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)["include"]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    image = argv[1]

    matching = [leg for leg in legs() if leg["image"] == image]
    if not matching:
        known = sorted({leg["image"] for leg in legs()})
        print(f"no image {image!r} in backends.yaml; known: {', '.join(known)}", file=sys.stderr)
        return 1

    json.dump(matching[0], sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
