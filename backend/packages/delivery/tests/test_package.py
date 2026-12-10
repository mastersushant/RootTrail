"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_delivery


def test_package_is_typed() -> None:
    assert roottrail_delivery.__doc__
    assert files("roottrail_delivery").joinpath("py.typed").is_file()
