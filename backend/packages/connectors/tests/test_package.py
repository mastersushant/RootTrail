"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_connectors


def test_package_is_typed() -> None:
    assert roottrail_connectors.__doc__
    assert files("roottrail_connectors").joinpath("py.typed").is_file()
