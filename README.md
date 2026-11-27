# localai-backends

Backend container images for [LocalAI](https://github.com/mudler/LocalAI), built
from a single manifest and published to an OCI registry (ghcr.io by default, or
a Forgejo instance's own registry), plus the backend library that LocalAI reads
to install them.

## Files

| File | Role |
|---|---|
| `backends.yaml` | **Source of truth.** One entry per backend family, one image entry per concrete backend image: platforms, build type, base image, runner, capabilities. |
| `Containerfile` | Builds the llama.cpp gRPC backend the way upstream `backend/Dockerfile.llama-cpp` does, self-contained (clones LocalAI at a pin) and accepting a llama.cpp fork + revision through build args. |
| `scripts/render-gallery.py` | Renders `backends.yaml` into the LocalAI backend library, and with `--matrix` into the CI build matrix. |
| `dist/gallery/backends/index.yaml` | **Generated, never committed.** The backend library a LocalAI host reads. CI renders it and uploads it as the `backend-gallery` artifact. |
| `.github/workflows/build.yml` | Builds every manifest image, publishes it, merges per-platform legs, then uploads the gallery pinned to the pushed digests. |
| `patches/` | Optional patch series applied to the llama.cpp tree; empty by default. |

## Adding an image

Edit `backends.yaml` and commit it. CI renders the gallery from it, builds and
publishes the image on the next push to `main`, and uploads the gallery pinned
to the pushed digests.

```yaml
- id: cpu-llama-cpp
  capabilities: [default, cpu]
  platforms: [linux/amd64, linux/arm64]
  build-type: ""
  runs-on: ubuntu-latest
  base-image: ubuntu:24.04
```

A `capabilities` key on the image lists the meta-backend capability keys that
resolve to it. The family's `capabilities` map is what LocalAI uses to pick the
image for a host (`default`, `nvidia-cuda-12`, `amd`, `intel`, `vulkan`, ...).

## Tasks

Tasks are `mise` file tasks (`mise-tasks/`), so image ids autocomplete from the
manifest as you type. Run `mise tasks ls` to list them.

```sh
mise run render                      # manifest -> dist/gallery/backends/index.yaml
mise run check                       # render + validator image + validate: the CI gate
mise run build-image cpu-llama-cpp   # one image, from its own manifest leg
mise run build                       # every image of the manifest
mise run smoke cpu-llama-cpp         # start it as LocalAI does, assert it listens
mise run matrix                      # the CI matrix the workflow consumes
mise run clean                       # remove the images built locally
```

`ENGINE=docker mise run build-image …` switches the engine (default `podman`).
`--arch arm64` builds the arm64 leg instead of the host's.

## Building an image locally

The `Containerfile` is also usable directly, without `mise`:

```sh
# CPU, upstream llama.cpp pin
docker build -f Containerfile -t localai-backend-llama-cpp .

# GPU flavor
docker build -f Containerfile \
  --build-arg BUILD_TYPE=cublas \
  --build-arg BASE_IMAGE=nvidia/cuda:12.8.0-devel-ubuntu24.04 \
  --build-arg CUDA_DOCKER_ARCH=75;80;86;89;90 \
  -t localai-backend-llama-cpp:cuda12 .

# A llama.cpp fork that keeps upstream's tools/ layout
docker build -f Containerfile \
  --build-arg LLAMA_REPO=https://github.com/TheTom/llama-cpp-turboquant \
  --build-arg LLAMA_VERSION=<sha> \
  -t localai-backend-llama-cpp:fork .
```

The image root is `run.sh` + `llama-cpp-*` + `lib/`, the layout
`pkg/model/process.go` launches. There is no `ENTRYPOINT`: `run.sh` is a
`#!/bin/bash` script and the image is `scratch`, so LocalAI starts it with the
host's shell. To smoke-test by hand, extract the rootfs and run the bundled
loader the way `run.sh` does:

```sh
docker create --name lai localai-backend-llama-cpp
mkdir -p /tmp/lai && docker export lai | tar -xf - -C /tmp/lai && docker rm lai
LD_LIBRARY_PATH=/tmp/lai/lib /tmp/lai/lib/ld.so /tmp/lai/llama-cpp-cpu-all --addr 127.0.0.1:50051
```

## Fork support

Fork support means forks that keep upstream llama.cpp's tree layout:
`backend/cpp/llama-cpp/prepare.sh` copies from `llama.cpp/tools/server/` and
`llama.cpp/tools/grpc-server/`, so a fork that moved those to `examples/`
(`ik_llama.cpp`) does not build from this `Containerfile`. Such a fork needs its
own backend tree, which is what `backends.yaml`'s per-family `dockerfile` field
is for.

## The gallery

The backend library is **generated, never committed**. `backends.yaml` is the
only input; `scripts/render-gallery.py` renders it into
`dist/gallery/backends/index.yaml` in the shape
`core/services/addons/catalog` validates: one entry per image per platform
(`artifact`, `os`, `arch`, `digest` or `mutable`) and one meta entry per family
(`capabilities`, no artifact).

CI produces it in two forms:

| Artifact | Job | Contents |
|---|---|---|
| `backend-gallery-unpinned` | `validate` | A fresh render of the pushed commit, no digests. Available on pull requests too. |
| `backend-gallery` | `publish` | The render pinned to the digests the job just pushed. This is the one a host installs. |

Release images (`channel: latest`) are pinned by digest; development images
(`channel: development`) keep their moving tag and the install pins them. A host
adds the pinned artifact with:

```sh
gh run download --name backend-gallery -D /tmp/gallery
local-ai library add --kind backend --id my-backends \
  --format gallery /tmp/gallery/index.yaml
```

To render it locally, `mise run render` (or `python3 scripts/render-gallery.py`);
the output lands in `dist/` and is ignored by git.

### Which registry

The image registry is one value, resolved in one place
(`scripts/render-gallery.py:registry_ref`) and used by the artifact refs, the
digest read and the CI matrix alike:

| Priority | Source | Example |
|---|---|---|
| 1 | `--registry` | `python3 scripts/render-gallery.py --registry git.example.com/acme/backends` |
| 2 | `IMAGE_REGISTRY` env | `IMAGE_REGISTRY=git.example.com/acme/backends mise run render` |
| 3 | `backends.yaml` → `registry` | `ghcr.io/rmiller/localai-backends` |

In CI, `IMAGE_REGISTRY` is set from the `REGISTRY` repository variable, so no
workflow edit is needed to publish elsewhere. `REGISTRY_USER` and
`REGISTRY_TOKEN` authenticate the `--pin` digest read against a private
registry; a public one needs neither.

The same workflow runs on GitHub and on Forgejo: `github.*` is Forgejo's alias
of its own `forgejo.*` context, so `github.actor`, `github.server_url`,
`github.repository` and `secrets.GITHUB_TOKEN` all resolve there. Forgejo's
registry is the instance host, so set `REGISTRY` to
`git.example.com/<owner>/localai-backends`.

## Validating the gallery

The backend format has **no JSON Schema**. Its specification is the Go code in
LocalAI's `core/services/addons/catalog` and `core/gallery`, so a schema
generated from it would miss every cross-field rule (meta has no artifact,
`mutable` iff no digest, a capability must name an image). `validate/` therefore
compiles those packages and runs their readers over the file:

```sh
python3 scripts/render-gallery.py
docker build -f validate/Containerfile -t localai-backend-validator .
docker run --rm -v "$PWD/dist/gallery:/in:ro" localai-backend-validator
```

It applies, in the order a host does: `catalog.ReadIndex` (the document is a
library index), `catalog.ValidateEntry` (per-entry checks), `gallery.
BackendsFromLibrary` (entries of one id agree), `gallery.VerifyBackendRoundTrip`
(gallery → library → gallery is lossless), and the gallery reader yields the
same backends. CI runs it on every change; exit 0 is the only pass.

The image pins `LOCALAI_REF`, so a new upstream rule only starts failing here
once that pin moves — bump it deliberately:

```sh
docker build -f validate/Containerfile --build-arg LOCALAI_REF=<sha> -t localai-backend-validator .
```
