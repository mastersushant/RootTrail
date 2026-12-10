"""Fixtures: the API app wired to the test IdP stub (`roottrail_app.testing.bff`)."""

from collections.abc import AsyncIterator

import pytest

from roottrail_app.testing.bff import Harness, bff_harness
from roottrail_app.testing.oidc_stub import OidcStub


@pytest.fixture
def stub() -> OidcStub:
    return OidcStub()


@pytest.fixture
async def harness(stub: OidcStub) -> AsyncIterator[Harness]:
    async with bff_harness(stub) as running:
        yield running
