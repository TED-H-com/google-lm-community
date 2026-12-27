"""Let the load runner stop pytest between tests, after fixture cleanup."""

import os
from collections.abc import Generator
from pathlib import Path

import pytest


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, object, object]:
    result = yield
    if Path(os.environ["GLM_LOAD_STOP_FILE"]).exists():
        item.session.shouldstop = "Load measurement finished (cooperative stop)"
    return result
