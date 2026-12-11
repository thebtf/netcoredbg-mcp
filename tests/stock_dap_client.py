"""Test-owned framing for a directly spawned stock adapter."""

import asyncio
import json
from typing import BinaryIO, cast

from .installed_reference_consumer import require


class StockDapClient:
    def __init__(self, process, *, sent: BinaryIO | None = None, received: BinaryIO | None = None):
        self.sink = cast(asyncio.StreamWriter, process.stdin)
        self.source = cast(asyncio.StreamReader, process.stdout)
        self.sent = sent
        self.received = received

    async def send(self, request):
        text = json.dumps(request).encode("utf-8")
        data = f"Content-Length: {len(text)}\r\n\r\n".encode("ascii") + text
        if self.sent is not None:
            self.sent.write(data)
        self.sink.write(data)
        await self.sink.drain()

    async def read_frame(self, *, first_header_byte_already_read=False):
        try:
            header = await self.source.readuntil(b"\r\n\r\n")
            if self.received is not None:
                self.received.write(header)
            if first_header_byte_already_read and header.lower().startswith(b"ontent-length:"):
                header = b"C" + header
            lengths = [
                line.partition(b":")[2].strip()
                for line in header.splitlines()
                if line.lower().startswith(b"content-length:")
            ]
            require(len(lengths) == 1 and 0 < int(lengths[0]) <= 64 * 1024,
                    "Invalid bounded stock DAP frame length")
            payload = await self.source.readexactly(int(lengths[0]))
            if self.received is not None:
                self.received.write(payload)
        except asyncio.IncompleteReadError as error:
            if self.received is not None:
                self.received.write(error.partial)
            raise
        return json.loads(payload)
