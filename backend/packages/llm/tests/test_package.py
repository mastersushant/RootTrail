"""Smoke test: the package imports and ships its PEP 561 marker."""

from importlib.resources import files

import roottrail_llm


def test_package_is_typed() -> None:
    assert roottrail_llm.__doc__
    assert files("roottrail_llm").joinpath("py.typed").is_file()
