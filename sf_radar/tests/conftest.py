from __future__ import annotations

from pathlib import Path

import pytest

from sf_radar.storage.db import connect
from sf_radar.storage.repository import Repository

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture_bytes():
    return lambda name: (FIXTURES / name).read_bytes()


@pytest.fixture
def repo() -> Repository:
    return Repository(connect(":memory:"))
