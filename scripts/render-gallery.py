#!/usr/bin/env python3
"""Render the LocalAI backend library from backends.yaml.

The manifest (backends.yaml) is the source of truth: one entry per backend
family, one image entry per concrete backend image. This script turns it into

  dist/gallery/backends/index.yaml   the backend library a LocalAI host reads,
                                in the library entry shape (catalog.Release as
                                YAML: one entry per image per platform, plus
                                one meta entry per family with capabilities and
                                no artifact). Generated, never committed: CI
                                renders it, validates it, and uploads it as a
                                workflow artifact.

and prints, with --matrix, the GitHub Actions matrix the build workflow
consumes, so the images that are built and the entries that are published come
from the same file.

The library shape is the one LocalAI validates (core/services/addons/catalog):

  * a concrete entry has artifact (oci://...), os, arch, and either digest
    or mutable: true;
  * a meta entry has capabilities and no artifact/digest/os/arch;
  * version is 0.0.0-<channel>[.<digest first 12 hex>];
  * id matches ^[a-z][a-z0-9-]{0,63}$, capability keys ^[a-z][a-z0-9-]{0,63}$.

`channel` is a top-level manifest key and selects the release track:

  * `latest`       a release. CI renders with --pin after the push, so every
                   concrete entry carries `digest` and a version suffix. Without
                   --pin (the unpinned CI artifact, a local render) the entry
                   stays mutable.
  * `development`  a moving track. The tag is repointed by every build, so
                   entries stay `mutable: true` with no digest even under --pin;
                   the host pins the tag when it installs.

Either way the image tag is "<channel>-<id>" and the version prefix is
"0.0.0-<channel>", so both tracks publish to one registry without colliding.

The registry is not a manifest field: it belongs to the publishing host, so it
comes from --registry or IMAGE_REGISTRY and must be supplied. CI derives it
from the GitHub context (ghcr.io/<owner>/<repo>, or the `REGISTRY` repository
variable) and exports IMAGE_REGISTRY. REGISTRY_USER and REGISTRY_TOKEN
authenticate the digest read when the registry is private.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - pyyaml is a build dependency
    sys.exit("render-gallery.py needs PyYAML (pip install pyyaml)")

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "backends.yaml"
LIBRARY = ROOT / "dist" / "gallery" / "backends" / "index.yaml"

ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
CAP_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
CHANNEL_RE = re.compile(r"^[a-z][a-z0-9/_-]{0,127}$")


def die(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    sys.exit(f"render-gallery: {msg}")


def registry_ref(doc: dict) -> str:
    """The registry the images live in: --registry, else IMAGE_REGISTRY.

    The registry is not a manifest field: it belongs to the publishing host, so
    the manifest cannot name it and a missing value is an error rather than a
    silent default. One place decides it, so the artifact refs, the digest read
    and the matrix all name the same registry. A trailing slash is stripped so
    `oci://<reg>:<tag>` never doubles it.
    """
    ref = str(doc.get("_registry_override") or os.environ.get("IMAGE_REGISTRY", "")).rstrip("/")
    if not ref:
        die("no image registry: pass --registry or set IMAGE_REGISTRY (CI derives it from the GitHub context)")
    return ref


def load_manifest(path: Path) -> dict:
    with path.open() as fh:
        doc = yaml.safe_load(fh)
    if not isinstance(doc, dict):
        die(f"{path} is not a mapping")
    for key in ("channel", "backends"):
        if key not in doc:
            die(f"{path} has no {key!r}")
    if not CHANNEL_RE.match(str(doc["channel"])):
        die(f"channel {doc['channel']!r} is not a valid channel name")
    if doc["channel"] not in ("latest", "development"):
        die(f"channel must be 'latest' or 'development', not {doc['channel']!r}")
    return doc


def merge_args(b: dict, img: dict) -> dict:
    """The build args of one image: the backend's `args`, overridden per key.

    Args shared by every image of a family (a version pin, a repository) are
    written once on the backend; an image names only what differs. An override
    replaces the key, so a backend cannot leak one image's value into another.
    """
    return {**(b.get("args") or {}), **(img.get("args") or {})}


def validate_backend(b: dict) -> None:
    name = b.get("id", "")
    if not ID_RE.match(name):
        die(f"backend id {name!r} is not a valid gallery id")
    caps = b.get("capabilities") or {}
    if not caps:
        die(f"backend {name}: a meta backend needs capabilities")
    for key, target in caps.items():
        if not CAP_RE.match(key):
            die(f"backend {name}: capability key {key!r} is not valid")
        if not ID_RE.match(target):
            die(f"backend {name}: capability {key} names {target!r}, not a valid id")
    images = b.get("images") or []
    if not images:
        die(f"backend {name}: no images")
    seen = set()
    for img in images:
        iid = img.get("id", "")
        if not ID_RE.match(iid):
            die(f"backend {name}: image id {iid!r} is not valid")
        if iid in seen:
            die(f"backend {name}: duplicate image id {iid!r}")
        seen.add(iid)
        for plat in img.get("platforms") or []:
            if not re.match(r"^linux/(amd64|arm64)$", plat):
                die(f"backend {name}/{iid}: unsupported platform {plat!r}")
    # Every capability must resolve to an image of this backend.
    for key, target in caps.items():
        if target not in seen:
            die(f"backend {name}: capability {key} names {target!r}, which has no image")


def image_tag(channel: str, img: dict) -> str:
    return img.get("tag") or f"{channel}-{img['id']}"


def split_platform(plat: str) -> tuple[str, str]:
    os_name, arch = plat.split("/", 1)
    return os_name, arch


MANIFEST_ACCEPT = (
    "application/vnd.oci.image.index.v1+json,"
    "application/vnd.docker.distribution.manifest.list.v2+json,"
    "application/vnd.oci.image.manifest.v1+json,"
    "application/vnd.docker.distribution.manifest.v2+json"
)


def registry_token(host: str, repo: str, challenge: str = "") -> tuple[str, str]:
    """Return (auth_scheme, token) for pulling `repo` from `host`.

    Docker Distribution leaves the token endpoint to the registry, and the
    registries this runs against do not agree:

      * ghcr.io / Docker Hub: a GET to https://<host>/token returns JSON
        {"token": ...}; no credentials needed for a public image.
      * Forgejo/Gitea, Harbor, GitLab, Nexus: a 401 carries a
        `WWW-Authenticate: Bearer realm="https://<host>/v2/token",
        service="<host>", scope="repository:...:pull"` challenge that names the
        real realm. GETting that realm yields the token.

    So the challenge is honoured when present, and the ghcr-shaped `/token`
    endpoint is the fallback. Returns ("", "") when no token can be obtained
    (public registry that needs none, or an auth failure); the caller then
    makes the manifest request unauthenticated.
    """
    query = ""
    if challenge.lower().startswith("bearer "):
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = params.get("realm", "")
        if not realm:
            return "", ""
        q = []
        for key in ("service", "scope"):
            if params.get(key):
                q.append(f"{key}={urllib.parse.quote(params[key], safe=':/')}")
        if not params.get("scope"):
            q.append(f"scope=repository:{repo}:pull")
        query = f"{realm}?{'&'.join(q)}"
    if not query:
        query = f"https://{host}/token?scope=repository:{repo}:pull"

    req = urllib.request.Request(query)
    # Optional credentials: a private registry (a Forgejo instance, a private
    # ghcr package) needs them; a public one ignores them. Kept in the
    # environment so no token lands in a workflow file.
    user = os.environ.get("REGISTRY_USER", "")
    password = os.environ.get("REGISTRY_TOKEN", "")
    if user and password:
        basic = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {basic}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.load(resp)
    except (urllib.error.URLError, OSError, ValueError):
        return "", ""
    # Docker Hub returns `token`; older registries return `access_token`.
    token = body.get("token") or body.get("access_token") or ""
    return ("Bearer", token) if token else ("", "")


def registry_digest(ref: str) -> str:
    """Resolve an image reference to its manifest digest, or '' if unknown.

    Uses the Docker Registry v2 API, following whatever auth the registry
    advertises (see registry_token). A digest is only returned for an
    authenticated or public read of an existing manifest; anything else keeps
    the entry mutable and lets the install pin it.
    """
    host, _, rest = ref.partition("/")
    repo, _, tag = rest.rpartition(":")
    if not repo:
        return ""
    url = f"https://{host}/v2/{repo}/manifests/{tag}"
    scheme, token = "", ""
    for attempt in range(2):
        req = urllib.request.Request(url, headers={"Accept": MANIFEST_ACCEPT})
        if token:
            req.add_header("Authorization", f"{scheme} {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                digest = resp.headers.get("Docker-Content-Digest", "")
                return digest if re.match(r"^sha256:[0-9a-f]{64}$", digest) else ""
        except urllib.error.HTTPError as exc:
            # 401 with a challenge: fetch a token once, then retry.
            if attempt == 0 and exc.code == 401:
                scheme, token = registry_token(
                    host, repo, exc.headers.get("WWW-Authenticate", "")
                )
                if token:
                    continue
            return ""
        except (urllib.error.URLError, OSError):
            return ""
    return ""


def entry_common(b: dict, channel: str) -> dict:
    return {
        "alias": b.get("alias", b["id"]),
        "capabilities": dict(sorted((b.get("capabilities") or {}).items())),
        "channel": channel,
        "description": b.get("description", ""),
        "icon": b.get("icon", ""),
        "kind": "backend",
        "license": b.get("license", ""),
        "schemaVersion": 1,
        "tags": list(b.get("tags") or []),
        "urls": list(b.get("urls") or []),
    }


def render(doc: dict, pin: bool) -> list[dict]:
    registry = registry_ref(doc)
    channel = doc["channel"]
    # A development tag moves on every build, so pinning it would name an image
    # the next push replaces. Only a release track is pinned.
    pin = pin and channel == "latest"
    entries: list[dict] = []
    for b in doc["backends"]:
        validate_backend(b)
        common = entry_common(b, channel)
        entries.append(
            {
                **common,
                "id": b["id"],
                "name": b.get("name", b["id"]),
                "version": f"0.0.0-{channel}",
            }
        )
        for img in b["images"]:
            tag = image_tag(channel, img)
            artifact = f"oci://{registry}:{tag}"
            digest = registry_digest(f"{registry}:{tag}") if pin else ""
            mutable = digest == ""
            for plat in img.get("platforms") or []:
                os_name, arch = split_platform(plat)
                entry = {
                    **common,
                    "arch": arch,
                    "artifact": artifact,
                    "id": img["id"],
                    "name": img["id"],
                    "os": os_name,
                    "version": (
                        f"0.0.0-{channel}" if mutable else f"0.0.0-{channel}.{digest[7:19]}"
                    ),
                }
                if mutable:
                    entry["mutable"] = True
                else:
                    entry["digest"] = digest
                entries.append(entry)
    # The library file is a block list sorted the way the generator writes it:
    # meta entries first by id, then concrete entries by id then platform.
    entries.sort(key=lambda e: (e["id"], e.get("os", ""), e.get("arch", "")))
    return entries


def encode(entries: list[dict]) -> str:
    header = (
        "# Backend library generated from backends.yaml by scripts/render-gallery.py.\n"
        "# Do not edit: change backends.yaml and re-render.\n"
        "#\n"
        "# One entry per backend image per platform (artifact, os, arch, digest or\n"
        "# mutable) plus one meta entry per family (capabilities, no artifact).\n"
    )
    # Dump each entry on its own: safe_dump on the whole list emits YAML anchors
    # (&id001) for the repeated capability map and tag list, which the host
    # reads fine but makes the file unreadable and unstable. Sorting keys keeps
    # a re-render byte-identical.
    parts = [
        yaml.safe_dump(
            [e],
            sort_keys=True,
            default_flow_style=False,
            allow_unicode=True,
            width=1000,
        )
        for e in entries
    ]
    return header + "".join(parts)


def build_args(args: dict, img: dict) -> list[str]:
    """The build args of one image as `KEY=value` lines.

    Every arg the Containerfile reads is passed explicitly, so a leg never
    inherits another flavor's value from the workflow. The list is materialised
    here rather than assembled in the workflow: an empty or `format()`
    conditional line in `build-args` is a YAML value GitHub's action rejects.
    `args` is already the backend/image merge (see merge_args).
    """
    out = [
        f"BUILD_TYPE={img.get('build-type', '')}",
        f"BASE_IMAGE={img.get('base-image', 'ubuntu:24.04')}",
        f"CUDA_DOCKER_ARCH={args.get('CUDA_DOCKER_ARCH', '')}",
        f"LLAMA_REPO={args.get('LLAMA_REPO', '')}",
        f"LLAMA_VERSION={args.get('LLAMA_VERSION', '')}",
        f"LOCALAI_REF={args.get('LOCALAI_REF', '')}",
    ]
    for key, value in sorted(args.items()):
        if key not in ("CUDA_DOCKER_ARCH", "LLAMA_REPO", "LLAMA_VERSION", "LOCALAI_REF"):
            out.append(f"{key}={value}")
    return out


def matrix(doc: dict) -> dict:
    """The CI matrix: one leg per image platform.

    Each leg carries `registry` (the resolved image repository) so the workflow
    never rebuilds the ref from a hardcoded host or a github-only context.
    """
    registry = registry_ref(doc)
    legs = []
    for b in doc["backends"]:
        for img in b["images"]:
            args = merge_args(b, img)
            for plat in img.get("platforms") or []:
                _, arch = split_platform(plat)
                legs.append(
                    {
                        "backend": b["id"],
                        "image": img["id"],
                        "platform": plat,
                        "platform-tag": arch,
                        "registry": registry,
                        "build-type": img.get("build-type", ""),
                        "dockerfile": b.get("dockerfile", "Containerfile"),
                        "runs-on": img.get("runs-on", "ubuntu-latest"),
                        "base-image": img.get("base-image", "ubuntu:24.04"),
                        "args": args,
                        "build-args": "\n".join(build_args(args, img)),
                        "tag": image_tag(doc["channel"], img),
                    }
                )
    return {"include": legs}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", type=Path, default=MANIFEST)
    ap.add_argument("--out", type=Path, default=LIBRARY)
    ap.add_argument("--matrix", action="store_true", help="print the CI matrix instead")
    ap.add_argument("--registry-host", action="store_true", help="print the resolved registry host")
    ap.add_argument("--pin", action="store_true", help="read image digests from the registry")
    ap.add_argument(
        "--registry",
        default="",
        help="publish registry (host/owner/repo); overrides IMAGE_REGISTRY",
    )
    args = ap.parse_args()

    doc = load_manifest(args.manifest)
    if args.registry:
        doc["_registry_override"] = args.registry
    if args.registry_host:
        print(registry_ref(doc).split("/", 1)[0])
        return
    if args.matrix:
        json.dump(matrix(doc), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return
    entries = render(doc, args.pin)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(encode(entries))
    print(f"render-gallery: wrote {len(entries)} entries to {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
