from __future__ import annotations

from pathlib import Path

import pytest

from vmtool.config import Config, PathsConfig
from vmtool.devtools import synthetic

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(paths=PathsConfig(data_root=tmp_path / "data"))


@pytest.fixture
def sample_file(tmp_path: Path) -> Path:
    return synthetic.write_master(tmp_path / "in" / "sample.xlsx", synthetic.SAMPLE_ROWS)


@pytest.fixture
def syn() -> synthetic.Synthetic:
    return synthetic.build(rows=400, seed=7)


@pytest.fixture
def messy_file(tmp_path: Path, syn: synthetic.Synthetic) -> Path:
    return synthetic.write_master(tmp_path / "in" / "messy.xlsx", syn.rows)
