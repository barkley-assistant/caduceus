"""Plugin-suite fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _hermetic_oci_identity(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Keep doctor checks independent of the host OCI engine when adapter is used.

    Dedicated identity-probe tests override this via ``_patch_engine_probe``.
    """
    if "adapter" not in request.fixturenames:
        return
    from tests.plugin._helpers import _stub_oci_identity_not_applicable

    adapter = request.getfixturevalue("adapter")
    _stub_oci_identity_not_applicable(adapter, monkeypatch)
