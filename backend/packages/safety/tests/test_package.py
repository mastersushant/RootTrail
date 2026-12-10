"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_safety


def test_package_is_typed() -> None:
    assert roottrail_safety.__doc__
    assert files("roottrail_safety").joinpath("py.typed").is_file()
