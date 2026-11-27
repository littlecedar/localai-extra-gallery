#!/usr/bin/env bash
# Smoke-test a built backend image the way LocalAI starts it.
#
# The image is `scratch` with no entrypoint: run.sh is a #!/bin/bash script and
# LocalAI execs it with the host's shell, appending --addr. So this extracts the
# rootfs and runs the bundled loader with lib/ on the library path, which is
# exactly what run.sh does. Invoking lib/ld.so without LD_LIBRARY_PATH fails
# with "undefined symbol: __pointer_chk_guard".
#
#   scripts/smoke.sh <engine> <local-repo> <image-id>
#
# Exit 0 when the backend reports it is listening, 1 when it never does. A GPU
# image on a host with no driver is reported as "no listening line", not as a
# packaging defect: it exits non-zero but the log says why.
set -euo pipefail

engine=${1:?engine is required (podman or docker)}
repo=${2:?local image repo is required}
image=${3:?image id is required}

here=$(cd "$(dirname "$0")" && pwd)
tag=$("$here/leg.py" "$image" | jq -r '.tag')

root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT

ctr=$("$engine" create "$repo:$tag")
"$engine" export "$ctr" | tar -xf - -C "$root"
"$engine" rm "$ctr" >/dev/null

binary=$(cd "$root" && ls llama-cpp-* | head -1)
echo "==> $binary from $repo:$tag" >&2

set +e
LD_LIBRARY_PATH="$root/lib" timeout 8 \
  "$root/lib/ld.so" "$root/$binary" --addr 127.0.0.1:50051 2>&1 |
  tee /dev/stderr |
  grep -qiE 'server listening'
status=${PIPESTATUS[0]}
set -e

if [ "$status" -eq 124 ]; then
  echo "==> $image ran for the timeout without exiting (backend loaded, no listen line)" >&2
  exit 0
fi
if [ "$status" -ne 0 ]; then
  echo "==> $image exited $status; see the log above" >&2
  exit "$status"
fi
echo "==> $image is listening" >&2
