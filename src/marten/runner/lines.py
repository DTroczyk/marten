"""Reading a process's output line by line, shared by every executor."""

from typing import Protocol

from marten.runner.executor import LineCallback
from marten.runner.output import Stream

MAX_LINE_BYTES = 1024 * 1024
"""Longer lines are split into pieces of at most this many bytes.

This only bounds memory: the run service masks secrets in whole lines and splits them for
display afterwards, so a secret is never cut in half before masking unless it crosses this
limit.
"""

READ_SIZE = 64 * 1024


class ByteReader(Protocol):
    """A stream of bytes: ``asyncio.StreamReader`` or asyncssh's ``SSHReader``."""

    async def read(self, n: int = -1) -> bytes:
        """Up to ``n`` bytes; ``b""`` at end of file."""
        ...


def _decode(raw: bytes | bytearray) -> str:
    """Text of one line: invalid UTF-8 is replaced, a trailing carriage return dropped."""
    return raw.decode("utf-8", errors="replace").removesuffix("\r")


def _split_point(buffer: bytearray, start: int, limit: int) -> int:
    """Where to cut an oversized line, moved back so no UTF-8 character is split."""
    cut = start + limit
    while cut > start and buffer[cut] & 0xC0 == 0x80:
        cut -= 1
    return cut if cut > start else start + limit


async def read_lines(
    reader: ByteReader,
    stream: Stream,
    on_line: LineCallback,
    *,
    max_line_bytes: int = MAX_LINE_BYTES,
) -> None:
    """Pass every line of ``reader`` to ``on_line`` until end of file.

    Unlike ``StreamReader.readline`` this never fails on long lines: a line longer than
    ``max_line_bytes`` is delivered in several pieces. A last line without a line break is
    delivered too.
    """
    buffer = bytearray()
    while chunk := await reader.read(READ_SIZE):
        buffer += chunk
        start = 0
        while True:
            newline = buffer.find(b"\n", start)
            if newline != -1 and newline - start <= max_line_bytes:
                await on_line(stream, _decode(buffer[start:newline]))
                start = newline + 1
            elif len(buffer) - start > max_line_bytes:
                cut = _split_point(buffer, start, max_line_bytes)
                await on_line(stream, _decode(buffer[start:cut]))
                start = cut
            else:
                break
        del buffer[:start]
    if buffer:
        await on_line(stream, _decode(buffer))
