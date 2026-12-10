"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_investigation


def test_package_is_typed() -> None:
    assert roottrail_investigation.__doc__
    assert files("roottrail_investigation").joinpath("py.typed").is_file()
