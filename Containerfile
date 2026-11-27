# syntax=docker/dockerfile:1.7
# ============================================================================
# LocalAI llama.cpp gRPC backend image.
#
# Builds the backend the way upstream backend/Dockerfile.llama-cpp does, but
# self-contained: it clones LocalAI at a pin instead of COPYing a checkout, and
# it accepts a llama.cpp fork + revision without editing any file.
#
#   docker build -f Containerfile -t localai-backend-llama-cpp .
#   docker build -f Containerfile \
#     --build-arg LLAMA_REPO=https://github.com/TheTom/llama-cpp-turboquant \
#     --build-arg LLAMA_VERSION=<sha> -t localai-backend-llama-cpp:fork .
#
# Fork support means forks that keep upstream llama.cpp's tree layout:
# backend/cpp/llama-cpp/prepare.sh copies from llama.cpp/tools/server/ and
# llama.cpp/tools/grpc-server/, so a fork that moved those to examples/
# (ik_llama.cpp) does NOT build here. Upstream builds such forks from their own
# backend/cpp/<fork>/ tree (see .docker/ik-llama-cpp-compile.sh); doing the same
# needs a second backend tree, not a build arg.
#
# The final image root is run.sh + llama-cpp-* + lib/, the layout
# pkg/model/process.go launches (cwd = image root, launcher = run.sh).
# ============================================================================

ARG LOCALAI_REPO=https://github.com/mudler/LocalAI
ARG LOCALAI_REF=master
ARG LLAMA_REPO=https://github.com/ggml-org/llama.cpp
ARG LLAMA_VERSION=
# Default is the in-repo sentinel dir (patches/README.md only). A bare empty
# ARG would make `COPY ${PATCHES_DIR} /patches` expand to `COPY . /patches`,
# i.e. the whole build context, which the patch loop would then try to apply.
ARG PATCHES_DIR=patches
ARG BUILD_TYPE=
# GPU flavors: the base image of the compile stage (cublas/hipblas/sycl need a
# CUDA/ROCm/oneAPI base) and the CUDA arch list handed to CMake, as upstream
# .docker/llama-cpp-compile.sh reads CUDA_DOCKER_ARCH.
ARG BASE_IMAGE=ubuntu:24.04
ARG CUDA_DOCKER_ARCH=

# ============================================================================
# Stage: cpu-variants - ggml CPU backend variants (libggml-cpu-*.so), built
# once with plain gcc on the oldest glibc, exactly as upstream
# .docker/llama-cpp-cpu-variants.sh does. Ubuntu 22.04 so a variant loads
# under any builder's bundled libc.
# ============================================================================
FROM ubuntu:22.04 AS cpu-variants

ARG TARGETARCH
ARG LOCALAI_REPO
ARG LOCALAI_REF
ARG LLAMA_REPO
ARG LLAMA_VERSION
ARG PATCHES_DIR

ENV DEBIAN_FRONTEND=noninteractive

# amd64 only: gcc-12 is enough for every x86 variant. (arm64 would need gcc-14
# from ppa:ubuntu-toolchain-r/test for the armv9.2 SME variant, as upstream
# .docker/cpu-variants-toolchain.sh does; the manifest no longer builds arm64.)
RUN apt-get update -qq && apt-get install -y --no-install-recommends \
      ca-certificates curl gpg git cmake make ccache binutils \
      build-essential gcc-12 g++-12 \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/bin/gcc-12 /usr/local/bin/gcc \
 && ln -sf /usr/bin/g++-12 /usr/local/bin/g++

ENV CC=/usr/local/bin/gcc CXX=/usr/local/bin/g++

# Clone LocalAI at the pin. The same fetch form accepts branch, tag, or SHA.
RUN mkdir -p /LocalAI && cd /LocalAI && git init -q \
 && git remote add origin "$LOCALAI_REPO" \
 && git fetch -q --depth 1 origin "$LOCALAI_REF" \
 && git checkout -q FETCH_HEAD

# Point the Makefile's pin at the fork/override. .docker/llama-cpp-cpu-variants.sh
# reads repo and pin by sed-ing the Makefile TEXT (not env), so rewriting these
# two lines here is what makes this stage and the builder agree on the source.
RUN set -eux; \
    MF=/LocalAI/backend/cpp/llama-cpp/Makefile; \
    if [ -n "$LLAMA_REPO" ]; then sed -i "s|^LLAMA_REPO?=.*|LLAMA_REPO?=${LLAMA_REPO}|" "$MF"; fi; \
    if [ -n "$LLAMA_VERSION" ]; then sed -i "s|^LLAMA_VERSION?=.*|LLAMA_VERSION?=${LLAMA_VERSION}|" "$MF"; fi; \
    grep -E '^(LLAMA_REPO|LLAMA_VERSION)\?=' "$MF"

# Optional patch series. PATCHES_DIR defaults to the in-repo sentinel dir so the
# COPY source always exists and stays small.
COPY ${PATCHES_DIR} /patches

RUN --mount=type=cache,target=/root/.ccache,id=llama-ccache-cpu-variants-${TARGETARCH},sharing=locked \
    bash /LocalAI/.docker/llama-cpp-cpu-variants.sh \
      /LocalAI/backend/cpp/llama-cpp/Makefile /out

# ============================================================================
# Stage: builder - protoc + gRPC + llama.cpp compile.
# ============================================================================
FROM ${BASE_IMAGE} AS builder

ARG TARGETARCH
ARG LOCALAI_REPO
ARG LOCALAI_REF
ARG LLAMA_REPO
ARG LLAMA_VERSION
ARG PATCHES_DIR
ARG BUILD_TYPE
ARG CUDA_DOCKER_ARCH

ENV DEBIAN_FRONTEND=noninteractive

# Verbatim .docker/install-base-deps.sh section 1, plus what
# .docker/llama-cpp-compile.sh adds (libjpeg-dev zlib1g-dev) and the tools the
# gRPC/abseil build wants so ordering surprises cannot bite.
RUN apt-get update -qq && apt-get install -y --no-install-recommends \
      build-essential ccache git ca-certificates make pkg-config \
      libcurl4-openssl-dev curl unzip libssl-dev wget cmake \
      libjpeg-dev zlib1g-dev python3 patch binutils \
      libtool autoconf automake \
 && rm -rf /var/lib/apt/lists/*

# protoc v27.1, per install-base-deps.sh section 7. amd64 only.
RUN set -eux; \
    url=https://github.com/protocolbuffers/protobuf/releases/download/v27.1/protoc-27.1-linux-x86_64.zip; \
    curl -L -s "$url" -o /tmp/protoc.zip; \
    unzip -j -d /usr/local/bin /tmp/protoc.zip bin/protoc; \
    rm -f /tmp/protoc.zip; \
    protoc --version

# gRPC v1.65.0 into /opt/grpc, replicating install-base-deps.sh section 9.
# The TESTONLY sed line (216) is load-bearing and pinned to v1.65.0.
RUN set -eux; \
    mkdir -p /build; \
    git clone --recurse-submodules --jobs 4 -b v1.65.0 --depth 1 --shallow-submodules \
      https://github.com/grpc/grpc /build/grpc; \
    mkdir -p /build/grpc/cmake/build; \
    cd /build/grpc/cmake/build; \
    sed -i "216i\\  TESTONLY" ../../third_party/abseil-cpp/absl/container/CMakeLists.txt; \
    cmake -DgRPC_INSTALL=ON -DgRPC_BUILD_TESTS=OFF -DCMAKE_INSTALL_PREFIX:PATH=/opt/grpc ../..; \
    make -j"$(nproc)"; \
    make install; \
    cp -a /opt/grpc/. /usr/local/; \
    cd /; \
    rm -rf /build

# Clone LocalAI at the pin (same form as the variants stage).
RUN mkdir -p /LocalAI && cd /LocalAI && git init -q \
 && git remote add origin "$LOCALAI_REPO" \
 && git fetch -q --depth 1 origin "$LOCALAI_REF" \
 && git checkout -q FETCH_HEAD

# Same Makefile pin rewrite as the variants stage. Both stages must agree or the
# llama-cpp-cpu-all target's LLAMA_VERSION check fails.
RUN set -eux; \
    MF=/LocalAI/backend/cpp/llama-cpp/Makefile; \
    if [ -n "$LLAMA_REPO" ]; then sed -i "s|^LLAMA_REPO?=.*|LLAMA_REPO?=${LLAMA_REPO}|" "$MF"; fi; \
    if [ -n "$LLAMA_VERSION" ]; then sed -i "s|^LLAMA_VERSION?=.*|LLAMA_VERSION?=${LLAMA_VERSION}|" "$MF"; fi; \
    grep -E '^(LLAMA_REPO|LLAMA_VERSION)\?=' "$MF"

# CPU variants from the first stage.
COPY --from=cpu-variants /out/ /LocalAI/backend/cpp/llama-cpp/cpu-variants/

# Optional patch series for the llama.cpp tree; no-op with the default sentinel.
COPY ${PATCHES_DIR} /patches

WORKDIR /LocalAI/backend/cpp/llama-cpp

# ccache threaded through CMAKE_ARGS exactly as .docker/llama-cpp-compile.sh does.
ENV CCACHE_DIR=/root/.ccache
ENV CMAKE_ARGS="-DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache -DCMAKE_CUDA_COMPILER_LAUNCHER=ccache"
# The CUDA arch list does NOT go through CMAKE_ARGS. Makefile:257 expands
# `$(CMAKE_ARGS)` unquoted into /bin/sh, and the value picks up an extra
# escaping level on its way through the recursive `make -C .../llama-cpp-cpu-all-build
# grpc-server` (Makefile:111): the recipe make emits carries `\\;`, which the
# shell reads as a literal `\` plus a command separator, so it tries to run
# `80\`, `86\`, ... and dies with make Error 127. No backslash depth survives
# both parses, and single-quoting breaks Docker's ENV substitution (it stops at
# the quote and leaves a literal `${CUDA_DOCKER_ARCH}`).
# So the list is written to a CMake initial-cache file instead: `-C <file>` has
# no shell metacharacter at all. Upstream .docker/llama-cpp-compile.sh gets away
# with the escaped form because it calls make only once, not through `-C`.
ENV CUDA_ARCH_FILE=/tmp/cuda-arch.cmake

# Fetch llama.cpp at the pin (the Makefile clones it), apply patches, then build.
# Only forks that keep upstream's tools/ layout get here: the Makefile's
# llama.cpp/tools/grpc-server target runs prepare.sh, which copies from
# llama.cpp/tools/server/ under set -e. A fork that moved those (ik_llama.cpp)
# aborts in prepare.sh rather than silently taking a second build path.
#
# CPU_ALL_RPC=ON folds llama-cpp-grpc and llama-cpp-rpc-server into the
# llama-cpp-cpu-all tree: that target already builds the loader plus this
# flavor's GPU backend, and with the flag it also builds the RPC backend and
# ships ggml-rpc-server. Calling the two targets separately compiled the whole
# GPU backend a second time (statically, for every CUDA/HIP arch), roughly
# doubling a GPU build. The test below fails loudly if either binary is missing.
RUN --mount=type=cache,target=/root/.ccache,id=llama-ccache-${TARGETARCH}-${BUILD_TYPE},sharing=locked \
    set -eux; \
    ccache --max-size=5G; ccache -z; \
    LLAMA_REPO=$(sed -n 's/^LLAMA_REPO?=//p' Makefile | head -n 1); \
    LLAMA_VERSION=$(sed -n 's/^LLAMA_VERSION?=//p' Makefile | head -n 1); \
    [ -n "$LLAMA_REPO" ] && [ -n "$LLAMA_VERSION" ] || { echo "no pin in Makefile" >&2; exit 1; }; \
    mkdir -p llama.cpp; \
    cd llama.cpp; \
    git init -q; \
    git remote add origin "$LLAMA_REPO"; \
    attempt=1; \
    until git fetch -q --depth 1 origin "$LLAMA_VERSION"; do \
      [ "$attempt" -lt 3 ] || { echo "git fetch failed after $attempt attempts" >&2; exit 1; }; \
      sleep $((attempt * 3)); attempt=$((attempt + 1)); \
    done; \
    git checkout -q FETCH_HEAD; \
    git submodule update -q --init --recursive --depth 1 --single-branch; \
    cd ..; \
    if [ "$LLAMA_REPO" != "https://github.com/ggml-org/llama.cpp" ]; then \
      rm -rf patches; \
      bash disable-score-task.sh grpc-server.cpp; \
      bash disable-tts-task.sh grpc-server.cpp; \
    fi; \
    for p in /patches/*.patch; do [ -e "$p" ] && git -C llama.cpp apply "$p"; done; \
    if [ -n "${CUDA_DOCKER_ARCH}" ]; then \
      printf 'set(CMAKE_CUDA_ARCHITECTURES "%s" CACHE STRING "" FORCE)\n' \
        "${CUDA_DOCKER_ARCH}" > "${CUDA_ARCH_FILE}"; \
      cat "${CUDA_ARCH_FILE}"; \
      CMAKE_ARGS="${CMAKE_ARGS} -C ${CUDA_ARCH_FILE}"; \
    fi; \
    export CMAKE_ARGS; \
    echo "CMAKE_ARGS(env) = ${CMAKE_ARGS}"; \
    make llama-cpp-cpu-all \
      CPU_VARIANTS_DIR=/LocalAI/backend/cpp/llama-cpp/cpu-variants \
      CPU_ALL_RPC=ON \
      BUILD_TYPE="${BUILD_TYPE}"; \
    test -x llama-cpp-grpc && test -x llama-cpp-rpc-server; \
    ccache -s

# package.sh reads BUILD_TYPE from the environment to decide which GPU libs to bundle.
RUN BUILD_TYPE="${BUILD_TYPE}" make package

# ============================================================================
# Stage: final - the package/ tree is the image root, as upstream does.
# ============================================================================
FROM scratch

# No ENTRYPOINT/CMD: run.sh is a #!/bin/bash script and scratch ships no shell.
# LocalAI launches it with the host's shell (pkg/model/process.go execs run.sh
# from the image root and appends --addr), so declaring an entrypoint here would
# only fail a direct `docker run`.
COPY --from=builder /LocalAI/backend/cpp/llama-cpp/package/. ./
