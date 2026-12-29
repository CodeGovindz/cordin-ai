"""Keep-alive comments on event streams (Task 15b)."""

import asyncio
from collections.abc import AsyncGenerator

import pytest

from cordin.core.sse import KEEP_ALIVE, keep_alive


def run(source: AsyncGenerator[bytes, None], every: float) -> list[bytes]:
    async def collect() -> list[bytes]:
        return [item async for item in keep_alive(source, every)]

    return asyncio.run(collect())


def test_events_pass_through_in_order_without_comments_when_busy() -> None:
    async def source() -> AsyncGenerator[bytes, None]:
        for number in range(3):
            yield str(number).encode()

    assert run(source(), 5) == [b"0", b"1", b"2"]


def test_silence_is_filled_with_comments() -> None:
    async def source() -> AsyncGenerator[bytes, None]:
        yield b"first"
        await asyncio.sleep(0.35)
        yield b"second"

    seen = run(source(), 0.1)

    assert seen[0] == b"first"
    assert seen[-1] == b"second"
    assert seen[1:-1].count(KEEP_ALIVE) >= 2
    assert set(seen[1:-1]) == {KEEP_ALIVE}


def test_a_failure_in_the_source_reaches_the_caller() -> None:
    async def source() -> AsyncGenerator[bytes, None]:
        yield b"first"
        raise LookupError("broken")

    with pytest.raises(LookupError, match="broken"):
        run(source(), 5)


def test_closing_early_runs_the_source_cleanup() -> None:
    """A run settles its budget in the source's `finally`."""
    cleaned: list[bool] = []

    async def source() -> AsyncGenerator[bytes, None]:
        try:
            yield b"first"
            await asyncio.sleep(60)
            yield b"never"
        finally:
            await asyncio.sleep(0.01)
            cleaned.append(True)

    async def scenario() -> None:
        stream = keep_alive(source(), 5)
        assert await anext(stream) == b"first"
        await stream.aclose()

    asyncio.run(asyncio.wait_for(scenario(), 10))

    assert cleaned == [True]
