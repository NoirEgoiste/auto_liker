"""Console input that keeps browser events running on Windows, Linux and in IDEs."""

import asyncio
import sys
import threading


def configure_console() -> None:
    """Keep Cyrillic text and reaction emoji printable in redirected output."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                # IDEs may expose a stream with fixed encoding or an already closed stream.
                pass


async def ask(prompt: str) -> str:
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    stream = sys.stdin
    print(prompt, end="", flush=True)

    def complete(line: str | None, error: Exception | None) -> None:
        if ready.done():
            return
        if error is not None:
            ready.set_exception(error)
        elif not line:
            ready.set_exception(EOFError())
        else:
            ready.set_result(line.strip())

    def read() -> None:
        try:
            line, error = stream.readline(), None
        except Exception as exc:
            line, error = None, exc
        try:
            loop.call_soon_threadsafe(complete, line, error)
        except RuntimeError:
            # Cancellation can close the loop while the console is still waiting for a line.
            pass

    # A console read cannot be cancelled by asyncio. A daemon avoids waiting for a
    # default-executor worker when Ctrl+C ends the application before Enter is pressed.
    threading.Thread(target=read, name="auto-liker-input", daemon=True).start()
    return await ready
