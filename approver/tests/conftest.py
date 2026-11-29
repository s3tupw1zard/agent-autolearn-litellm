from __future__ import annotations

import logging

import pytest


@pytest.fixture(autouse=True)
def _reset_approver_logger():
    """Keep a CLI stream handler from leaking into later tests."""

    yield
    logging.getLogger("approver").handlers.clear()
