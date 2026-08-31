"""Random (optionally weighted) GIF selection from a directory."""

from __future__ import annotations

import logging
import random
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("ellie_bot")

# Matches a trailing "_<percent>" in the filename stem, e.g. "punch_80.gif" -> 80.
_WEIGHT_SUFFIX = re.compile(r"_(\d{1,3})$")


@dataclass(frozen=True)
class _WeightedGif:
    path: Path
    weight: float


class GifPool:
    """Pick a GIF file from a directory (case-insensitive).

    A filename ending in ``_<percent>`` (e.g. ``punch_80.gif``) is given that
    exact percent chance of being picked. Files without that suffix share
    whatever percentage is left over, evenly. With no weighted filenames at
    all, every file has an equal chance (plain random).
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    @property
    def directory(self) -> Path:
        return self._directory

    def list_gifs(self) -> list[Path]:
        """Return sorted paths to ``.gif`` files in the pool directory."""
        if not self._directory.is_dir():
            return []
        return sorted(
            path
            for path in self._directory.iterdir()
            if path.is_file() and path.suffix.lower() == ".gif"
        )

    def _weighted_gifs(self) -> list[_WeightedGif]:
        weighted: list[tuple[Path, int]] = []
        unweighted: list[Path] = []

        for path in self.list_gifs():
            match = _WEIGHT_SUFFIX.search(path.stem)
            if match and 0 <= int(match.group(1)) <= 100:
                weighted.append((path, int(match.group(1))))
            else:
                unweighted.append(path)

        weighted_total = sum(percent for _, percent in weighted)
        if weighted_total > 100:
            logger.warning(
                "Mention GIF weights sum to %s%% (> 100%%); percentages won't "
                "match filenames exactly",
                weighted_total,
            )

        result = [_WeightedGif(path, float(percent)) for path, percent in weighted]

        if unweighted:
            remaining = max(0.0, 100.0 - weighted_total)
            if remaining == 0.0:
                logger.warning(
                    "Mention GIF weights leave no chance for unweighted file(s): %s",
                    ", ".join(path.name for path in unweighted),
                )
            share = remaining / len(unweighted)
            result.extend(_WeightedGif(path, share) for path in unweighted)

        return result

    def pick_random(self) -> Path | None:
        """Return a (weighted) random GIF path, or ``None`` if the pool is empty."""
        weighted = self._weighted_gifs()
        if not weighted:
            return None
        if not any(item.weight > 0 for item in weighted):
            # Every candidate has a 0% share (e.g. weights sum to 100 with no
            # room left for unweighted files) — fall back to plain random
            # rather than raising or always returning nothing.
            return random.choice([item.path for item in weighted])
        return random.choices(
            [item.path for item in weighted],
            weights=[item.weight for item in weighted],
        )[0]
