"""Tests for waiting on a process in the executors: exit, timeout and stop requests."""

import asyncio

import pytest

from marten.runner.executor import Ending, wait_for_exit


def done_future(result: object = None) -> asyncio.Future[object]:
    future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
    future.set_result(result)
    return future


def pending_future() -> asyncio.Future[object]:
    return asyncio.get_running_loop().create_future()


async def test_exit_is_reported() -> None:
    ending = await wait_for_exit(done_future(), pending_future(), 60, asyncio.Event())
    assert ending is Ending.EXITED


async def test_stop_request_ends_the_wait() -> None:
    stop = asyncio.Event()
    stop.set()
    ending = await wait_for_exit(pending_future(), pending_future(), 60, stop)
    assert ending is Ending.STOPPED


async def test_stop_requested_while_waiting_ends_the_wait() -> None:
    stop = asyncio.Event()
    exited = pending_future()
    waiting = asyncio.create_task(wait_for_exit(exited, pending_future(), 60, stop))
    stop.set()
    assert await asyncio.wait_for(waiting, 5) is Ending.STOPPED
    assert not exited.done()


async def test_exit_wins_over_a_stop_requested_at_the_same_time() -> None:
    stop = asyncio.Event()
    stop.set()
    ending = await wait_for_exit(done_future(), pending_future(), 60, stop)
    assert ending is Ending.EXITED


async def test_exit_seen_together_with_a_stop_wins() -> None:
    stop = asyncio.Event()
    exited = pending_future()
    waiting = asyncio.create_task(wait_for_exit(exited, pending_future(), 60, stop))
    await asyncio.sleep(0)  # one step: the task is now waiting
    # Both happen before the waiting task runs again: the process has exited.
    exited.set_result(0)
    stop.set()
    assert await asyncio.wait_for(waiting, 5) is Ending.EXITED


async def test_timeout_is_reported() -> None:
    ending = await wait_for_exit(pending_future(), pending_future(), 0, asyncio.Event())
    assert ending is Ending.TIMED_OUT


async def test_finished_readers_keep_the_wait_going() -> None:
    stop = asyncio.Event()
    waiting = asyncio.create_task(wait_for_exit(pending_future(), done_future(), 60, stop))
    stop.set()
    assert await asyncio.wait_for(waiting, 5) is Ending.STOPPED


async def test_failing_reader_raises_at_once() -> None:
    readers = pending_future()
    readers.set_exception(RuntimeError("reader failed"))
    with pytest.raises(RuntimeError, match="reader failed"):
        await wait_for_exit(pending_future(), readers, 60, asyncio.Event())
