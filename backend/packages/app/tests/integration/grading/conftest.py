"""Fixtures of the grading integration tests (T131, T131a); helpers live in
`roottrail_app.testing.grading` (importlib mode: test modules cannot import this conftest)."""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing import grading


@pytest.fixture
async def grading_api(app_engine: AsyncEngine) -> AsyncIterator[grading.GradingApi]:
    async with grading.grading_api(app_engine) as api:
        yield api
