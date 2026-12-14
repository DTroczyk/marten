"""Tests for marking the app process non-dumpable."""

import ctypes
import errno
import logging
import sys

import pytest

from marten.hardening import PR_SET_DUMPABLE, make_process_undumpable


class FakeLibc:
    def __init__(self, result: int) -> None:
        self.result = result
        self.calls: list[tuple[int, ...]] = []

    def prctl(self, *args: int) -> int:
        self.calls.append(args)
        return self.result


def test_does_nothing_outside_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert make_process_undumpable() is False


def test_sets_the_process_non_dumpable(monkeypatch: pytest.MonkeyPatch) -> None:
    libc = FakeLibc(0)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: libc)
    assert make_process_undumpable() is True
    assert libc.calls == [(PR_SET_DUMPABLE, 0, 0, 0, 0)]


def test_failure_is_logged_as_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: FakeLibc(-1))
    monkeypatch.setattr(ctypes, "get_errno", lambda: errno.EPERM)
    with caplog.at_level(logging.WARNING):
        assert make_process_undumpable() is False
    assert "prctl failed: Operation not permitted" in caplog.text


def test_real_call_succeeds_on_linux() -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("prctl exists only on Linux")
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        assert make_process_undumpable() is True
    finally:
        libc.prctl(PR_SET_DUMPABLE, 1, 0, 0, 0)
