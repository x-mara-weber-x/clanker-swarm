import re
import subprocess
from pathlib import Path

import pytest

from clankerswarm.bench import image, tasks


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "src" / "clankerswarm").mkdir(parents=True)
    (root / "src" / "clankerswarm" / "__init__.py").write_text("")
    (root / "src" / "clankerswarm" / "cli.py").write_text("print('hi')\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'clankerswarm'\n")
    (root / "README.md").write_text("# clankerswarm\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    return root


class FakeDocker:
    def __init__(self, images: dict[str, str] | None = None) -> None:
        self.images = dict(images or {})
        self.calls: list[tuple] = []

    def image_digest(self, name: str) -> str | None:
        return self.images.get(name)

    def pull(self, name: str) -> None:
        self.calls.append(("pull", name))
        self.images[name] = "sha256:" + "b" * 64

    def build(self, context: Path, tag: str) -> None:
        self.calls.append(
            (
                "build",
                tag,
                sorted(str(p.relative_to(context)) for p in context.rglob("*") if p.is_file()),
            )
        )
        self.images[tag] = "sha256:" + "c" * 64

    def has_image(self, tag: str) -> bool:
        return tag in self.images


def test_layer_tag_stable_and_changes_with_source(source: Path, tmp_path: Path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM x\n")
    digest = "sha256:" + "a" * 64
    tag = image.layer_tag(digest, source, dockerfile)
    assert re.fullmatch(r"clankerswarm-bench:[0-9a-f]{12}", tag)
    assert image.layer_tag(digest, source, dockerfile) == tag
    (source / "src" / "clankerswarm" / "untracked.py").write_text("x = 1\n")
    assert image.layer_tag(digest, source, dockerfile) == tag
    assert image.layer_tag("sha256:" + "d" * 64, source, dockerfile) != tag
    (source / "src" / "clankerswarm" / "cli.py").write_text("print('changed')\n")
    changed = image.layer_tag(digest, source, dockerfile)
    assert changed != tag
    dockerfile.write_text("FROM y\n")
    assert image.layer_tag(digest, source, dockerfile) not in (tag, changed)


def test_ensure_layer_builds_once(source: Path):
    docker = FakeDocker({tasks.SEABORN_IMAGE: "sha256:" + "a" * 64})
    tag = image.ensure_layer(docker, source)
    assert tag == image.layer_tag("sha256:" + "a" * 64, source, image.DOCKERFILE)
    assert [c[0] for c in docker.calls] == ["build"]
    assert docker.calls[0][2] == [
        "Dockerfile",
        "README.md",
        "pyproject.toml",
        "src/clankerswarm/__init__.py",
        "src/clankerswarm/cli.py",
    ]
    assert image.ensure_layer(docker, source) == tag
    assert [c[0] for c in docker.calls] == ["build"]


def test_ensure_layer_pulls_missing_base_after_its_size(source: Path, capsys):
    docker = FakeDocker()
    tag = image.ensure_layer(docker, source)
    assert docker.calls[0] == ("pull", tasks.SEABORN_IMAGE)
    assert "10.4 GB" in capsys.readouterr().err
    assert tag == image.layer_tag("sha256:" + "b" * 64, source, image.DOCKERFILE)


def test_dockerfile_contents():
    text = image.DOCKERFILE.read_text()
    lines = [line.strip() for line in text.splitlines()]
    instructions = [line for line in lines if line and not line.startswith("#")]
    assert instructions[0] == f"FROM {tasks.SEABORN_IMAGE}"
    assert "useradd -m -u 1001" in text and "swarm" in text
    assert re.search(r"su(do)? .*swarm.*https://claude\.ai/install\.sh", text) or re.search(
        r"runuser -u swarm .*https://claude\.ai/install\.sh", text
    )
    assert "/opt/miniconda3/bin/python -m venv" in text
    assert "pip install" in text
    assert "source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed" in text
    assert "/home/swarm/.bashrc" in text
    assert not any(line.startswith("USER") for line in lines)
