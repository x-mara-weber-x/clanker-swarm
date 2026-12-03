import pytest

from clankerswarm.bench import BenchError, tasks

OTHER_IMAGE = "libercoders/featurebench-specs_other-instance_00000000"
EXTRA = "mwaskom__seaborn.7001ebe7.test_axisgrid.aaaaaaaa.lv1"


def _rows() -> list[dict]:
    seaborn = [*tasks.LITE_IDS, EXTRA]
    rows = [{"instance_id": i, "image_name": tasks.SEABORN_IMAGE} for i in seaborn]
    rows.insert(
        1, {"instance_id": "other__repo.1234.test_x.bbbbbbbb.lv2", "image_name": OTHER_IMAGE}
    )
    return rows


def test_lite_ids_are_the_default_slice():
    assert tasks.SEABORN_IMAGE == "libercoders/featurebench-specs_seaborn-instance_52738fbb"
    assert tasks.LITE_IDS == [
        "mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1",
        "mwaskom__seaborn.7001ebe7.test_regression.ce8c62e2.lv1",
        "mwaskom__seaborn.7001ebe7.test_statistics.0f2ae277.lv1",
    ]


def test_select_lite_all_ids():
    rows = _rows()
    assert [r["instance_id"] for r in tasks.select(rows, ["lite"])] == tasks.LITE_IDS
    assert [r["instance_id"] for r in tasks.select(rows, ["all"])] == [*tasks.LITE_IDS, EXTRA]
    picked = tasks.select(rows, [EXTRA, tasks.LITE_IDS[0]])
    assert [r["instance_id"] for r in picked] == [EXTRA, tasks.LITE_IDS[0]]
    assert "level" not in rows[0]


def test_select_refuses_foreign_id():
    with pytest.raises(BenchError, match="other__repo"):
        tasks.select(_rows(), ["other__repo.1234.test_x.bbbbbbbb.lv2"])
    with pytest.raises(BenchError, match="nope"):
        tasks.select(_rows(), ["nope"])


def test_level_from_suffix():
    rows = [
        {
            "instance_id": "mwaskom__seaborn.7001ebe7.test_x.cccccccc.lv2",
            "image_name": tasks.SEABORN_IMAGE,
        }
    ]
    assert tasks.select(rows, ["all"])[0]["level"] == 2
    assert all(r["level"] == 1 for r in tasks.select(_rows(), ["lite"]))
