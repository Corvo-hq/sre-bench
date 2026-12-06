"""Transparent Shipping TCP proxy with bounded connection admission."""
import asyncio
from contextlib import suppress
from itertools import cycle
import json
from pathlib import Path
from socket import gethostbyname
import time

ORIGIN = "sre-bench-shipping-origin"
LEGACY_ORIGIN = "sre-bench-shipping-b"
PROFILE = Path("/runtime/profile.json")
MAX_CONNECTIONS = 128
CONNECTION_IDLE_SECONDS = 600
active = 0
use_legacy = cycle((False, True))


def report(event, **fields):
    print("K656_OBS_13 " + json.dumps({"event": event, "time": time.time(), **fields}), flush=True)


def profile():
    try:
        return json.loads(PROFILE.read_bytes()) or {}
    except (OSError, ValueError):
        return {}


async def relay(reader, writer, idle):
    loop = asyncio.get_running_loop()
    while data := await reader.read(65536):
        if not idle.expired():
            idle.reschedule(loop.time() + CONNECTION_IDLE_SECONDS)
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
    mixed = settings.get("profile") in ("shipping-mixed-schema", "p1-2c6ca09593590892")
    if settings.get("profile") in ("shipping-connection-cap", "p1-9388a9ee983533c9") and settings.get("intensity") in (4, 8, 12):
        limit = settings["intensity"]
    if active >= limit:
        if limit < MAX_CONNECTIONS:
            report("shipping_admission_rejected", connections=active)
        await close(writer)
        return
    active += 1
    try:
        legacy = mixed and next(use_legacy)
        backend = LEGACY_ORIGIN if legacy else origin
        backend_reader, backend_writer = await asyncio.wait_for(asyncio.open_connection(backend, 8080), 2)
        if mixed:
            event = {"time": time.time(), "version": "legacy" if legacy else "variant"}
            print("K656_OBS_14 " + json.dumps(event), flush=True)
        idle = asyncio.timeout(CONNECTION_IDLE_SECONDS)
        tasks = [asyncio.create_task(relay(reader, backend_writer, idle)),
                 asyncio.create_task(relay(backend_reader, writer, idle))]
        try:
            async with idle:
                await asyncio.gather(*tasks)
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
