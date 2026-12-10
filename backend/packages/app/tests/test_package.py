"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_app


def test_package_is_typed() -> None:
    assert roottrail_app.__doc__
    assert files("roottrail_app").joinpath("py.typed").is_file()
