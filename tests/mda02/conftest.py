from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.mda02.support import Built, build


@pytest.fixture(autouse=True)
def umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture(scope="session")
def shared(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("mda02")


@pytest.fixture(scope="session")
def retail_dq(shared) -> Built:
    return build(shared, "retail_sales", "dq", per_day=30)


@pytest.fixture(scope="session")
def retail_clean(shared) -> Built:
    return build(shared, "retail_sales", "clean", per_day=30)


@pytest.fixture(scope="session")
def logistics_dq(shared) -> Built:
    return build(shared, "logistics", "dq", per_day=20)


@pytest.fixture(scope="session")
def logistics_clean(shared) -> Built:
    return build(shared, "logistics", "clean", per_day=20)
