"""Tests for GIF pool selection."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from modules.mention_gif.gif_pool import GifPool


def test_empty_directory_returns_none(tmp_path: Path) -> None:
    pool = GifPool(tmp_path)
    assert pool.pick_random() is None


def test_missing_directory_returns_none(tmp_path: Path) -> None:
    pool = GifPool(tmp_path / "missing")
    assert pool.pick_random() is None


def test_pick_random_from_gifs(tmp_path: Path) -> None:
    (tmp_path / "a.gif").write_bytes(b"gif1")
    (tmp_path / "b.GIF").write_bytes(b"gif2")
    pool = GifPool(tmp_path)
    picked = pool.pick_random()
    assert picked is not None
    assert picked.suffix.lower() == ".gif"
    assert picked in pool.list_gifs()


def test_weighted_filename_gets_exact_share(tmp_path: Path) -> None:
    (tmp_path / "punch_80.gif").write_bytes(b"gif1")
    (tmp_path / "rap.gif").write_bytes(b"gif2")
    pool = GifPool(tmp_path)

    with patch("random.choices") as choices:
        choices.return_value = [tmp_path / "punch_80.gif"]
        pool.pick_random()

    (paths,), kwargs = choices.call_args
    weights = kwargs["weights"]
    assert dict(zip((p.name for p in paths), weights)) == {
        "punch_80.gif": 80.0,
        "rap.gif": 20.0,
    }


def test_unweighted_files_split_remaining_share_evenly(tmp_path: Path) -> None:
    (tmp_path / "punch_50.gif").write_bytes(b"gif1")
    (tmp_path / "rap.gif").write_bytes(b"gif2")
    (tmp_path / "wave.gif").write_bytes(b"gif3")
    pool = GifPool(tmp_path)

    with patch("random.choices") as choices:
        choices.return_value = [tmp_path / "punch_50.gif"]
        pool.pick_random()

    (paths,), kwargs = choices.call_args
    weights = dict(zip((p.name for p in paths), kwargs["weights"]))
    assert weights == {"punch_50.gif": 50.0, "rap.gif": 25.0, "wave.gif": 25.0}


def test_no_weighted_filenames_is_plain_random(tmp_path: Path) -> None:
    (tmp_path / "a.gif").write_bytes(b"gif1")
    (tmp_path / "b.gif").write_bytes(b"gif2")
    pool = GifPool(tmp_path)

    with patch("random.choices") as choices:
        choices.return_value = [tmp_path / "a.gif"]
        pool.pick_random()

    (_, ), kwargs = choices.call_args
    assert kwargs["weights"] == [50.0, 50.0]


def test_weights_over_100_logs_warning_and_still_picks(tmp_path: Path) -> None:
    (tmp_path / "a_70.gif").write_bytes(b"gif1")
    (tmp_path / "b_60.gif").write_bytes(b"gif2")
    pool = GifPool(tmp_path)

    picked = pool.pick_random()
    assert picked in pool.list_gifs()
