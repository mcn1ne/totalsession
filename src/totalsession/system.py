"""운영체제마다 다른 일: 터미널 열기, 프로세스 끄기, claude 찾기.

macOS와 Linux는 pty를, Windows는 ConPTY(pywinpty)를 쓴다. 두 터미널은 쓰는 법이 같다.
"""

import asyncio
import os
import queue
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

WINDOWS = sys.platform == "win32"
if not WINDOWS:
    import fcntl
    import pty
    import termios

# 새 ConPTY는 켜질 때 "너는 어떤 터미널이니?"(DA1)를 묻고, 답이 없으면 몇 초를 기다린다
DEVICE_QUESTION, DEVICE_ANSWER = "\x1b[c", "\x1b[?61c"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_claude() -> str | None:
    """claude 실행 파일의 위치.

    Windows에서 npm으로 설치하면 claude.cmd가 먼저 잡힌다. 이것은 cmd.exe를 거치며 따옴표를
    망가뜨리므로, 그 옆에 있는 진짜 claude.exe를 쓴다.
    """
    found = shutil.which("claude")
    if WINDOWS and found and not found.lower().endswith(".exe"):
        package = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code"
        real = package / "bin" / "claude.exe"
        return str(real) if real.is_file() else None
    return found


def windows_build() -> int | None:
    """화면 부품(xterm.js)이 ConPTY의 줄바꿈 방식을 맞추는 데 쓴다."""
    return sys.getwindowsversion().build if WINDOWS else None


def stop_tree(pid: int, how: str = "SIGTERM") -> None:
    """프로세스와 그 자식들을 함께 끈다. 이미 끝났다면 넘어간다.

    Windows에는 신호가 없어서 how와 관계없이 바로 끈다.
    macOS는 막 끝난 프로세스에 신호를 보내면 PermissionError를 낸다.
    """
    if WINDOWS:
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        subprocess.run(
            [str(taskkill), "/T", "/F", "/PID", str(pid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )  # fmt: skip
        return
    try:
        os.killpg(pid, getattr(signal, how))
    except (ProcessLookupError, PermissionError):
        pass


class UnixTerminal:
    def __init__(
        self, command: list[str], cwd: str, env: dict, size: tuple[int, int],
        on_data: Callable[[bytes], None], on_end: Callable[[], None],
    ):  # fmt: skip
        self.on_data, self.on_end = on_data, on_end
        self.pending = bytearray()
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
        try:
            self.process = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
            )
        except OSError:
            os.close(self.master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(self.master, False)
        asyncio.get_running_loop().add_reader(self.master, self._read)

    def _read(self) -> None:
        try:
            data = os.read(self.master, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self.on_data(data)
        else:
            self._ended()

    def _ended(self) -> None:
        if self.master < 0:
            return
        loop = asyncio.get_running_loop()
        loop.remove_reader(self.master)
        loop.remove_writer(self.master)
        os.close(self.master)
        self.master = -1
        self.on_end()
        loop.run_in_executor(None, self.process.wait)

    def write(self, text: str) -> None:
        if self.master < 0:
            return
        self.pending += text.encode()
        self._flush()

    def _flush(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while self.pending:
                sent = os.write(self.master, self.pending[:4096])
                del self.pending[:sent]
        except BlockingIOError:
            loop.add_writer(self.master, self._flush)
            return
        except OSError:
            self.pending.clear()
        loop.remove_writer(self.master)

    def resize(self, rows: int, cols: int) -> None:
        if self.master >= 0:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def alive(self) -> bool:
        return self.process.poll() is None

    def stop(self, force: bool = False) -> None:
        if self.alive():
            stop_tree(self.process.pid, "SIGKILL" if force else "SIGHUP")


class WindowsTerminal:
    """ConPTY는 asyncio로 기다릴 수 없어서 읽기와 쓰기를 각각 스레드에서 한다."""

    def __init__(
        self, command: list[str], cwd: str, env: dict, size: tuple[int, int],
        on_data: Callable[[bytes], None], on_end: Callable[[], None],
    ):  # fmt: skip
        from winpty import PTY

        self.on_data, self.on_end = on_data, on_end
        self.loop = asyncio.get_running_loop()
        self.input: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self.pty = PTY(size[1], size[0])
        self.pty.spawn(
            command[0],
            cmdline=" " + subprocess.list2cmdline(command[1:]),
            cwd=cwd,
            env="".join(f"{key}={value}\0" for key, value in env.items()),
        )
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._write, daemon=True).start()

    def _read(self) -> None:
        asked = False
        try:
            while True:
                try:
                    text = self.pty.read(blocking=True)
                except Exception:  # WinptyError: 터미널이 닫혔다
                    break
                if not text:
                    if self.pty.iseof():
                        break
                    time.sleep(0.01)
                    continue
                if not asked and DEVICE_QUESTION in text:
                    asked = True
                    text = text.replace(DEVICE_QUESTION, "", 1)
                    self.write(DEVICE_ANSWER)
                self.loop.call_soon_threadsafe(self.on_data, text.encode("utf-8", "replace"))
            self.input.put(None)
            self.loop.call_soon_threadsafe(self.on_end)
        except RuntimeError:
            pass  # 서버가 먼저 꺼졌다

    def _write(self) -> None:
        while (text := self.input.get()) is not None:
            try:
                self.pty.write(text)
            except Exception:  # WinptyError: 터미널이 닫혔다
                return

    def write(self, text: str) -> None:
        self.input.put(text)

    def resize(self, rows: int, cols: int) -> None:
        if self.alive():
            try:
                self.pty.set_size(cols, rows)
            except Exception:  # WinptyError: 그 사이에 닫혔다
                pass

    def alive(self) -> bool:
        return self.pty.isalive()

    def stop(self, force: bool = False) -> None:
        if self.alive():
            stop_tree(self.pty.pid)


Terminal = WindowsTerminal if WINDOWS else UnixTerminal
