"""Run the ACP connector: `python -m macp_connector_acp`.

Standard input and output carry the process protocol and nothing else. Standard
error is the diagnostic log.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from ._acp_rpc import _MAX_LINE
from .server import Server


async def _run() -> int:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=_MAX_LINE)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    transport, protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, sys.stdout.buffer
    )
    writer = asyncio.StreamWriter(transport, protocol, None, loop)

    async def write(data: bytes) -> None:
        writer.write(data)
        await writer.drain()

    try:
        return await Server().serve(reader, write)
    finally:
        writer.close()


def main() -> int:
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    return asyncio.run(_run())


if __name__ == "__main__":
    raise SystemExit(main())
