import asyncio
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from auto_liker.cli import ask
from auto_liker.console import configure_console


class BlockingInput(StringIO):
    def __init__(self, release):
        super().__init__("  Привет ❤️  \n")
        self.release = release

    def readline(self, *args):
        self.release.wait()
        return super().readline(*args)


class ConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_arriving_after_cancellation_does_not_touch_cancelled_future(self):
        release = threading.Event()
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        errors = []
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: errors.append(context))
        try:
            with patch("sys.stdin", BlockingInput(release)), redirect_stdout(StringIO()):
                pending = asyncio.create_task(ask("Продолжить "))
                await asyncio.sleep(0.01)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                release.set()
                await asyncio.sleep(0.05)
            self.assertEqual(errors, [])
        finally:
            loop.set_exception_handler(previous_handler)

    async def test_ide_streams_without_reconfigure_keep_working(self):
        output = StringIO()
        with redirect_stdout(output), patch("sys.stderr", StringIO()):
            configure_console()
            print("Привет ❤️")
        self.assertEqual(output.getvalue(), "Привет ❤️\n")

    async def test_input_does_not_block_the_event_loop_without_add_reader(self):
        release = threading.Event()
        timer = threading.Timer(1, release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        output = StringIO()
        with patch.object(loop, "add_reader", side_effect=NotImplementedError), \
                patch("sys.stdin", BlockingInput(release)), redirect_stdout(output):
            pending = asyncio.create_task(ask("Введите сообщение ❤️ "))
            try:
                await asyncio.sleep(0.01)
                self.assertFalse(pending.done(), "Ожидание ввода заблокировало event loop")
            finally:
                release.set()
            self.assertEqual(await asyncio.wait_for(pending, timeout=2), "Привет ❤️")
        self.assertEqual(output.getvalue(), "Введите сообщение ❤️ ")

    async def test_enter_is_an_empty_answer_but_end_of_input_raises_eof(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "add_reader", side_effect=NotImplementedError), \
                patch("sys.stdin", StringIO("\n")), redirect_stdout(StringIO()):
            self.assertEqual(await asyncio.wait_for(ask("Продолжить "), timeout=2), "")
            with self.assertRaises(EOFError):
                await asyncio.wait_for(ask("Продолжить "), timeout=2)

    async def test_input_error_reaches_the_caller(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "add_reader", side_effect=NotImplementedError), \
                patch("sys.stdin", StringIO()), redirect_stdout(StringIO()):
            with patch("sys.stdin.readline", side_effect=OSError("Ввод закрыт")):
                with self.assertRaisesRegex(OSError, "Ввод закрыт"):
                    await asyncio.wait_for(ask("Продолжить "), timeout=2)


class ConsoleShutdownTests(unittest.TestCase):
    def test_help_can_be_redirected_from_a_legacy_windows_codepage(self):
        source_root = str(Path(__file__).resolve().parents[1] / "src")
        env = {**os.environ, "PYTHONPATH": source_root, "PYTHONIOENCODING": "cp1251"}
        result = subprocess.run([sys.executable, "-m", "auto_liker", "--help"],
                                capture_output=True, env=env, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        output = result.stdout.decode("utf-8")
        self.assertIn("❤️", output)
        self.assertIn("👎", output)
        self.assertIn("--platform", output)

    def test_cancelled_input_does_not_hold_interpreter_shutdown(self):
        source_root = str(Path(__file__).resolve().parents[1] / "src")
        script = """
import asyncio
from auto_liker.cli import ask

async def main():
    loop = asyncio.get_running_loop()
    def unsupported(*args):
        raise NotImplementedError
    loop.add_reader = unsupported
    task = asyncio.create_task(ask('Waiting for input '))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

asyncio.run(main())
print('finished')
"""
        env = {**os.environ, "PYTHONPATH": source_root, "PYTHONIOENCODING": "utf-8"}
        process = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        try:
            try:
                returncode = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                self.fail("Отмена ввода удержала завершение Python")
            stdout, stderr = process.communicate()
            self.assertEqual(returncode, 0, stderr.decode("utf-8", errors="replace"))
            self.assertIn(b"finished", stdout)
            self.assertEqual(stderr, b"")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
