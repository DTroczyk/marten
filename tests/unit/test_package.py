"""Smoke test for the package skeleton."""

import marten


def test_package_is_importable() -> None:
    """The package imports and documents itself."""
    assert marten.__doc__
