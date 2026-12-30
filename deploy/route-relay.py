"""Loopback transport for the three 13FLOW Apache routes during a release."""

import asyncio
from contextlib import suppress
import json
from pathlib import Path
import socket
import struct
import sys


LOOPBACK = "127.0.0.1"
PORTS = (19000, 19001, 19849)
TARGETS = ((8000, 8001, 8849), (18000, 18001, 18849))


async def forward(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()
    writer.write_eof()


class Relay:
    def __init__(self, selection, targets=TARGETS):
        self.selection = selection
        self.targets = targets
        self.active = [0, 0]

    def selected(self):
        value = self.selection.read_bytes()
        if value not in (b"0", b"1"):
            raise ValueError("Invalid 13FLOW route")
        return int(value)

    async def stream(self, lane, reader, client):
        backend = None
        slot = None
        try:
            # Read the atomically replaced selection and count the connection
            # before yielding, including time spent connecting to the backend.
            slot = self.selected()
            self.active[slot] += 1
            reply, backend = await asyncio.wait_for(
                asyncio.open_connection(LOOPBACK, self.targets[slot][lane]), timeout=5)
            async with asyncio.TaskGroup() as group:
                group.create_task(forward(reader, backend))
                group.create_task(forward(reply, client))
        except* (OSError, ValueError):
            pass
        finally:
            client.close()
            if backend is not None:
                backend.close()
            try:
                for writer in (backend, client):
                    if writer is not None:
                        with suppress(OSError):
                            await writer.wait_closed()
            finally:
                if slot is not None:
                    self.active[slot] -= 1

    async def status(self, reader, writer):
        try:
            peer = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid == 0:
                writer.write(json.dumps([self.selected(), *self.active]).encode() + b"\n")
                await writer.drain()
        except (OSError, ValueError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


async def serve(directory):
    relay = Relay(directory / "selection")
    relay.selected()
    control = directory / "control/socket"
    # The service exclusively owns this socket inside a private directory.
    control.unlink(missing_ok=True)
    listeners = []
    try:
        for index, port in enumerate(PORTS):
            def accept(reader, writer, lane=index):
                return relay.stream(lane, reader, writer)

            listeners.append(await asyncio.start_server(accept, LOOPBACK, port))
        listeners.append(await asyncio.start_unix_server(relay.status, path=control))
        control.chmod(0o600)
        await asyncio.gather(*(server.serve_forever() for server in listeners))
    finally:
        for server in listeners:
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1])))
