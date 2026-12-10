"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_knowledge


def test_package_is_typed() -> None:
    assert roottrail_knowledge.__doc__
    assert files("roottrail_knowledge").joinpath("py.typed").is_file()
