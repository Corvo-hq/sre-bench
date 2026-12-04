"""Transparent Shipping TCP proxy with bounded connection admission."""
import asyncio
from contextlib import suppress
import json
from pathlib import Path
from socket import gethostbyname
import time

ORIGIN = "sre-bench-shipping-origin"
PROFILE = Path("/fault/profile.json")
MAX_CONNECTIONS = 128
active = 0


def report(event, **fields):
    print("TRANSPORT " + json.dumps({"event": event, "time": time.time(), **fields}), flush=True)


def profile():
    try:
        return json.loads(PROFILE.read_bytes()) or {}
    except (OSError, ValueError):
        return {}


async def relay(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def close(writer):
    writer.close()
    with suppress(OSError, RuntimeError):
        await writer.wait_closed()


async def handle(origin, reader, writer):
    global active
    settings = profile()
    limit = MAX_CONNECTIONS
    if settings.get("profile") == "shipping-connection-cap" and settings.get("intensity") in (4, 8, 12):
        limit = settings["intensity"]
    if active >= limit:
        if limit < MAX_CONNECTIONS:
            report("shipping_admission_rejected", connections=active)
        await close(writer)
        return
    active += 1
    try:
        backend_reader, backend_writer = await asyncio.wait_for(asyncio.open_connection(origin, 8080), 2)
        tasks = [asyncio.create_task(relay(reader, backend_writer)),
                 asyncio.create_task(relay(backend_reader, writer))]
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=600)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await close(backend_writer)
    except (OSError, TimeoutError):
        pass
    finally:
        active -= 1
        await close(writer)


async def main():
    origin = gethostbyname(ORIGIN)
    server = await asyncio.start_server(lambda reader, writer: handle(origin, reader, writer),
                                        "0.0.0.0", 8080, backlog=128)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
