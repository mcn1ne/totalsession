"""totalsession claude: 터미널에서 켠 Claude를 웹과 함께 쓴다.

Claude는 서버가 켜고, 이 터미널은 웹 화면처럼 그것을 비추는 창이 된다.
"""

import asyncio
import codecs
import json
import os
import re
import sys
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from aiohttp import ClientSession, WSMsgType

from . import background, system

# Claude가 스스로 정리하지 못하고 끝났을 때 터미널을 원래대로 돌린다: 마우스, 붙여넣기, 키보드, 커서, 색
RESET = b"\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1004l\x1b[?2004l\x1b[<u\x1b[>4m\x1b[?25h\x1b[0m"
ALT_SCREEN = re.compile(rb"\x1b\[\?1049([hl])")

if system.WINDOWS:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.ReadConsoleW.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]  # fmt: skip
    STDIN, STDOUT = 0xFFFFFFF6, 0xFFFFFFF5  # -10, -11
    INPUT_MODE = 0x0200 | 0x0080  # 키를 VT 글자로 받기, 창의 빠른 편집 끄기
    OUTPUT_MODE = 0x0001 | 0x0004 | 0x0008  # VT 출력, 줄바꿈 때 맨 앞으로 옮기지 않기

    def _get_mode(handle) -> int:
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            raise ctypes.WinError(ctypes.get_last_error())
        return mode.value

    @contextmanager
    def raw_terminal():
        """키를 누르는 대로 받고, 화면 명령이 그대로 통하게 한다."""
        stdin, stdout = kernel32.GetStdHandle(STDIN), kernel32.GetStdHandle(STDOUT)
        before = _get_mode(stdin), _get_mode(stdout)
        try:
            for handle, mode in ((stdin, INPUT_MODE), (stdout, OUTPUT_MODE)):
                if not kernel32.SetConsoleMode(handle, mode):
                    raise ctypes.WinError(ctypes.get_last_error())
            yield
        finally:
            kernel32.SetConsoleMode(stdin, before[0])
            kernel32.SetConsoleMode(stdout, before[1])

    def read_input(send: Callable[[str], None]) -> None:
        handle = kernel32.GetStdHandle(STDIN)
        buffer, count = (ctypes.c_uint16 * 4096)(), wintypes.DWORD()
        decoder = codecs.getincrementaldecoder("utf-16-le")("replace")
        while kernel32.ReadConsoleW(handle, buffer, 4096, ctypes.byref(count), None) and count.value:
            if text := decoder.decode(bytes(buffer)[: count.value * 2]):
                send(text)

else:
    import termios
    import tty

    @contextmanager
    def raw_terminal():
        """키를 누르는 대로 받는다."""
        before = termios.tcgetattr(0)
        try:
            tty.setraw(0)
            yield
        finally:
            termios.tcsetattr(0, termios.TCSADRAIN, before)

    def read_input(send: Callable[[str], None]) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while data := os.read(0, 4096):
            if text := decoder.decode(data):
                send(text)


def _size() -> dict:
    size = os.get_terminal_size(1)
    return {"rows": size.lines, "cols": size.columns}


async def _show(socket) -> tuple[bool, bool]:
    """Claude의 화면을 이 터미널에 그린다. (Claude가 끝났는지, 전체 화면인 채로 멈췄는지)"""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    ended = alt = False
    tail = b""
    async for message in socket:
        if message.type == WSMsgType.BINARY:
            if found := ALT_SCREEN.findall(tail + message.data):
                alt = found[-1] == b"h"
            tail = message.data[-7:]
            sys.stdout.write(decoder.decode(message.data))
            sys.stdout.flush()
        elif message.type == WSMsgType.TEXT and json.loads(message.data).get("ended"):
            ended = True
            break
    return ended, alt


async def _attach(port: int, token: str, args: list[str]) -> str:
    """Claude를 켜고 끝날 때까지 이어 준다. 마지막에 보여 줄 말을 돌려준다."""
    cookies = {f"deck_{port}": token}
    async with ClientSession(f"http://127.0.0.1:{port}", cookies=cookies) as client:
        body = _size() | {"cwd": str(Path.cwd()), "args": args, "env": dict(os.environ)}
        async with client.post("/api/claude", json=body) as response:
            if response.status in (404, 405):
                return "옛 버전의 totalsession이 켜져 있습니다. totalsession --stop 으로 끄고 다시 해 주세요."
            if response.status != 200:
                return f"Claude를 켜지 못했습니다. {await response.text()}"
            pane = (await response.json())["id"]

        async with client.ws_connect(f"/ws/panes/{pane}?terminal=1", max_msg_size=0) as socket:
            loop = asyncio.get_running_loop()
            outgoing: asyncio.Queue = asyncio.Queue()
            outgoing.put_nowait(_size() | {"active": True})

            def typed(text: str) -> None:
                try:
                    loop.call_soon_threadsafe(outgoing.put_nowait, {"input": text})
                except RuntimeError:
                    pass  # 이미 끝나는 중이다

            async def send() -> None:
                while True:
                    await socket.send_json(await outgoing.get())

            async def watch_size() -> None:
                last = _size()
                while True:
                    await asyncio.sleep(0.25)
                    if (now := _size()) != last:
                        last = now
                        outgoing.put_nowait(now)

            with raw_terminal():
                threading.Thread(target=read_input, args=(typed,), daemon=True).start()
                helpers = [asyncio.create_task(send()), asyncio.create_task(watch_size())]
                alt = False
                try:
                    ended, alt = await _show(socket)
                finally:
                    for task in helpers:
                        task.cancel()
                    await asyncio.gather(*helpers, return_exceptions=True)
                    sys.stdout.write((RESET + (b"\x1b[?1049l" if alt else b"")).decode())
                    sys.stdout.flush()
    return "" if ended else "\ntotalsession과 연결이 끊겼습니다. 대화 기록은 남아 있습니다."


def run(port: int, args: list[str]) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("totalsession claude 는 터미널에서 직접 실행해 주세요.")
    # 줄바꿈을 바꾸지 않고 화면 명령을 그대로 내보낸다
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="")
    token = background.running(port) or background.start(Path.cwd(), port)
    if message := asyncio.run(_attach(port, token, args)):
        sys.exit(message)
