"""Runs inside the gateway's container, sent there as text: it imports nothing of ours.

Every new connection reads the file again, so writing it is the whole switch. A connection
that is already open stays with the version it began with.
"""

import asyncio

TARGET = "/tmp/target"  # "<container> <port>"; it survives a restart of the container
PORT = 8000


async def pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def connected(client_reader, client_writer):
    app_writer = None
    try:
        with open(TARGET) as file:
            host, port = file.read().split()
        app_reader, app_writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port)), 10)
        await asyncio.gather(pipe(client_reader, app_writer), pipe(app_reader, client_writer))
    except (OSError, ValueError, TimeoutError):  # no app, or one side is gone: just close
        pass
    finally:
        for writer in (client_writer, app_writer):
            if writer:
                writer.close()


async def main():
    server = await asyncio.start_server(connected, "0.0.0.0", PORT)
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
