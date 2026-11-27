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
- id: llama-cpp
  capabilities:            # host capability -> image id; declared once
    default: cpu-llama-cpp
    cpu: cpu-llama-cpp
  args:                    # build args shared by every image of this family
    LLAMA_VERSION: <sha>
  images:
    - id: cpu-llama-cpp
      platforms: [linux/amd64]
      build-type: ""
      runs-on: ubuntu-latest
      base-image: ubuntu:24.04
```

Capabilities live on the backend only: the `capabilities` map is what LocalAI
reads to pick an image for a host (`default`, `nvidia-cuda-12`, `amd`, ...), and
an image is addressed by its `id` there. Images do not repeat them.

`args` on the backend are inherited by every image; an image's own `args` is a
per-key override, so a version pin or repository URL is written once and a
variant names only what differs.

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

## Building an image locally

The `Containerfile` is also usable directly, without `mise`:

```sh
# CPU, upstream llama.cpp pin
docker build -f Containerfile -t localai-backend-llama-cpp .

# GPU flavor
docker build -f Containerfile \
  --build-arg BUILD_TYPE=cublas \
  --build-arg BASE_IMAGE=nvidia/cuda:13.1.0-devel-ubuntu24.04 \
  --build-arg CUDA_DOCKER_ARCH='75;80;86;89;90;100;120' \
  -t localai-backend-llama-cpp:cuda13 .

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

## Build caching

`Containerfile` runs every compile through ccache
(`CMAKE_C/CXX/CUDA_COMPILER_LAUNCHER`) with `/root/.ccache` as a BuildKit
cache mount, so a rebuild inside one builder reuses objects.

CI also keeps `cache-from`/`cache-to: type=gha` per image and platform with
`mode=max` (`docker/build-push-action`). That caches whole `RUN` layers, so an
unchanged commit skips stages entirely.

Two limits worth knowing:

- The ccache mount lives in the builder instance, and GitHub Actions starts a
  fresh `docker-container` builder per job, so it does not survive a run. A
  `LLAMA_VERSION` bump therefore recompiles, unless a `RUN` layer above the
  compile step is still byte-identical.
- `type=gha` has a 10 GB budget per repository. `mode=max` exports intermediate
  stages, which is what makes the compile stage cacheable at all, but a large
  CUDA image can approach the cap.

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

`channel` is a top-level key in `backends.yaml` and picks the release track:

| `channel` | Image tag | Gallery version | Pinned by |
|---|---|---|---|
| `latest` | `latest-<id>` | `0.0.0-latest[.<digest[:12]>]` | CI renders with `--pin`, so the artifact carries `digest` |
| `development` | `development-<id>` | `0.0.0-development` | the host, at install: the entry is `mutable: true` (no digest) |

The unpinned artifact (and a local render) leaves `latest` entries mutable too;
only the `publish` job's `--pin` render resolves digests. A host adds the pinned
artifact with:

```sh
gh run download --name backend-gallery -D /tmp/gallery
local-ai library add --kind backend --id my-backends \
  --format gallery /tmp/gallery/index.yaml
```

To render it locally, `mise run render` (or `python3 scripts/render-gallery.py`);
the output lands in `dist/` and is ignored by git.

### Which registry

The image registry is not a manifest field: it belongs to the publishing host,
not to the image. It is one value, resolved in one place
(`scripts/render-gallery.py:registry_ref`) and used by the artifact refs, the
digest read and the CI matrix alike. It must be supplied; there is no default:

| Priority | Source | Example |
|---|---|---|
| 1 | `--registry` | `python3 scripts/render-gallery.py --registry git.example.com/acme/backends` |
| 2 | `IMAGE_REGISTRY` env | `IMAGE_REGISTRY=git.example.com/acme/backends mise run render` |

In CI, `IMAGE_REGISTRY` is derived from the GitHub context
(`ghcr.io/<owner>/<repo>`), or the `REGISTRY` repository variable when set, so
no workflow edit is needed to publish elsewhere. `REGISTRY_USER` and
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
