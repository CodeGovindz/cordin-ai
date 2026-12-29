"""Keep a quiet event stream open.

API Gateway loses a streamed response that sends nothing for a few minutes (Task 15b spike
F126), and an agent can think or run a tool for that long. Comment lines, which clients
ignore, fill the gaps.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from typing import Final

import anyio

KEEP_ALIVE: Final = b": keep-alive\n\n"


async def keep_alive(
    source: AsyncGenerator[bytes, None], every: float
) -> AsyncGenerator[bytes, None]:
    """`source`, with a comment after every `every` seconds of silence.

    One task reads the whole source, so its timeouts and cancel scopes stay in one task.
    Closing this generator cancels that task, which closes `source`.
    """
    items: asyncio.Queue[tuple[bytes | None, Exception | None]] = asyncio.Queue(maxsize=1)

    async def read() -> None:
        try:
            async with aclosing(source):
                async for item in source:
                    await items.put((item, None))
        except Exception as exc:  # noqa: BLE001 (raised again by the consumer)
            await items.put((None, exc))
        else:
            await items.put((None, None))

    reader = asyncio.create_task(read())
    try:
        while True:
            try:
                item, error = await asyncio.wait_for(items.get(), every)
            except TimeoutError:
                yield KEEP_ALIVE
                continue
            if error is not None:
                raise error
            if item is None:
                return
            yield item
    finally:
        reader.cancel()
        # A client that left cancels this generator's scope; the reader must still finish.
        with anyio.CancelScope(shield=True), suppress(asyncio.CancelledError):
            await reader
