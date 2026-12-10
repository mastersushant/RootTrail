"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_domain


def test_package_is_typed() -> None:
    assert roottrail_domain.__doc__
    assert files("roottrail_domain").joinpath("py.typed").is_file()
