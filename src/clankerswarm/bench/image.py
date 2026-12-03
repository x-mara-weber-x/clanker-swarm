"""The bench's layer image `clankerswarm-bench:<hash>` over FeatureBench's seaborn image.

The tag hashes the seaborn image's digest, every tracked file under `src/` and `pyproject.toml`,
and the Dockerfile: the layer is rebuilt only when one of them changes. Nothing is ever pulled but
the seaborn image, once, when it is missing.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Protocol

from clankerswarm.bench import BenchError
from clankerswarm.bench.tasks import SEABORN_IMAGE

DOCKERFILE = Path(__file__).with_name("Dockerfile")
REPO = "clankerswarm-bench"
SEABORN_SIZE = "10.4 GB compressed, 28.5 GB on disk"


class DockerLike(Protocol):
    def image_digest(self, name: str) -> str | None: ...
    def pull(self, name: str) -> None: ...
    def build(self, context: Path, tag: str) -> None: ...
    def has_image(self, tag: str) -> bool: ...


class DockerCli:
    """`DockerLike` through the `docker` command."""

    def image_digest(self, name: str) -> str | None:
        out = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", name],
            capture_output=True,
            text=True,
        )
        if out.returncode != 0:
            return None
        return out.stdout.strip() or None

    def pull(self, name: str) -> None:
        if subprocess.run(["docker", "pull", name]).returncode != 0:
            raise BenchError(f"docker pull {name} failed")

    def build(self, context: Path, tag: str) -> None:
        if subprocess.run(["docker", "build", "-t", tag, str(context)]).returncode != 0:
            raise BenchError(f"docker build of {tag} failed")

    def has_image(self, tag: str) -> bool:
        return self.image_digest(tag) is not None


def _source_files(source_dir: Path) -> list[str]:
    """The tracked files under `src/` and `pyproject.toml`, relative, sorted."""
    out = subprocess.run(
        ["git", "-C", str(source_dir), "ls-files", "-z", "--", "src", "pyproject.toml"],
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise BenchError(f"not a git checkout of clankerswarm: {source_dir}")
    return sorted(p for p in out.stdout.split("\0") if p and (source_dir / p).is_file())


def layer_tag(base_digest: str, source_dir: Path, dockerfile: Path) -> str:
    digest = hashlib.sha256()
    digest.update(base_digest.encode() + b"\0")
    for rel in _source_files(source_dir):
        digest.update(rel.encode() + b"\0")
        digest.update(hashlib.sha256((source_dir / rel).read_bytes()).digest())
    digest.update(b"Dockerfile\0" + hashlib.sha256(dockerfile.read_bytes()).digest())
    return f"{REPO}:{digest.hexdigest()[:12]}"


def _context(source_dir: Path, tag: str) -> Path:
    """The build context under `.cache/bench/`: the Dockerfile and the source, no sdist."""
    context = source_dir / ".cache" / "bench" / f"context-{tag.split(':', 1)[1]}"
    shutil.rmtree(context, ignore_errors=True)
    files = _source_files(source_dir)
    if (source_dir / "README.md").is_file():
        files.append("README.md")
    for rel in files:
        (context / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_dir / rel, context / rel)
    shutil.copyfile(DOCKERFILE, context / "Dockerfile")
    return context


def ensure_layer(docker: DockerLike, source_dir: Path) -> str:
    """The layer's tag, built only when missing; the seaborn image pulled only when missing."""
    base = docker.image_digest(SEABORN_IMAGE)
    if base is None:
        print(f"pulling {SEABORN_IMAGE} ({SEABORN_SIZE}), once", file=sys.stderr)
        docker.pull(SEABORN_IMAGE)
        base = docker.image_digest(SEABORN_IMAGE)
        if base is None:
            raise BenchError(f"{SEABORN_IMAGE} is still missing after the pull")
    tag = layer_tag(base, source_dir, DOCKERFILE)
    if not docker.has_image(tag):
        context = _context(source_dir, tag)
        try:
            docker.build(context, tag)
        finally:
            shutil.rmtree(context, ignore_errors=True)
    return tag
