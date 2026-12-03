"""The bench's tasks: FeatureBench's `fast` rows of the seaborn image, and the slice to run."""

from __future__ import annotations

import re

from clankerswarm.bench import BenchError

SEABORN_IMAGE = "libercoders/featurebench-specs_seaborn-instance_52738fbb"
DATASET = "LiberCoders/FeatureBench"
REVISION = "v1.1"
SPLIT = "fast"
LITE_IDS = [
    "mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1",
    "mwaskom__seaborn.7001ebe7.test_regression.ce8c62e2.lv1",
    "mwaskom__seaborn.7001ebe7.test_statistics.0f2ae277.lv1",
]
INSTALL_HINT = "uv pip install 'clankerswarm[bench]' (needs Python >= 3.12)"


def load_rows() -> list[dict]:
    """Every row of FeatureBench's `fast` split, `v1.1`."""
    try:
        from datasets import load_dataset
    except ImportError as exc:
        raise BenchError(f"bench needs the datasets library: {INSTALL_HINT}") from exc
    return [dict(row) for row in load_dataset(DATASET, split=SPLIT, revision=REVISION)]


def level(instance_id: str) -> int:
    """The task's level from its id's `.lv<n>` suffix (the dataset rows have no `level`)."""
    match = re.search(r"\.lv(\d+)$", instance_id)
    if not match:
        raise BenchError(f"task id without a .lv<n> suffix: {instance_id}")
    return int(match.group(1))


def select(rows: list[dict], spec: list[str]) -> list[dict]:
    """The seaborn rows `spec` names (`["lite"]`, `["all"]` or ids), each with its `level`."""
    seaborn = {r["instance_id"]: r for r in rows if r.get("image_name") == SEABORN_IMAGE}
    if spec == ["all"]:
        ids = list(seaborn)
    else:
        ids = LITE_IDS if spec == ["lite"] else list(dict.fromkeys(spec))
        missing = [i for i in ids if i not in seaborn]
        if missing:
            raise BenchError(f"not a {SPLIT} task of the seaborn image: {', '.join(missing)}")
    return [{**seaborn[i], "level": level(i)} for i in ids]
