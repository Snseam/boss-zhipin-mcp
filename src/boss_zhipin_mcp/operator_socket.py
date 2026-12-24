import asyncio
import os
import stat
from contextlib import asynccontextmanager


@asynccontextmanager
async def private_listener(path, handle):
    directory = path.parent.lstat()
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_mode & 0o077
        or directory.st_uid != os.getuid()
    ):
        raise ValueError(
            "Use a private operator socket directory owned by the service user."
        )
    handlers = set()

    def connected(reader, writer):
        task = asyncio.create_task(handle(reader, writer))
        handlers.add(task)
        task.add_done_callback(handlers.discard)

    listener = await asyncio.start_unix_server(connected, path=path)
    try:
        yield
    finally:
        listener.close()
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        await listener.wait_closed()
