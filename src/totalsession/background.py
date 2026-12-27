"""터미널 창을 닫아도 계속 도는 서버를 켜고, 다시 열고, 끈다.

켜진 서버의 비밀 주소는 홈 폴더의 .totalsession에 나만 읽을 수 있게 적어 둔다.
"""

import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import system

START_SECONDS = 20
STOP_SECONDS = 10


def _file(port: int, kind: str) -> Path:
    folder = Path.home() / ".totalsession"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / f"{port}.{kind}"


def _open_private(path: Path):
    path.unlink(missing_ok=True)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8")


def _read_token(port: int) -> str:
    try:
        return json.loads(_file(port, "json").read_text(encoding="utf-8"))["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def remember(port: int, token: str) -> None:
    with _open_private(_file(port, "json")) as file:
        json.dump({"token": token}, file)


def forget(port: int, token: str) -> None:
    if _read_token(port) == token:  # 그 사이 새로 켜진 서버의 것은 지우지 않는다
        _file(port, "json").unlink(missing_ok=True)


def _request(port: int, method: str, path: str, token: str) -> int | None:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, headers={"Cookie": f"deck_{port}={token}"})
        return connection.getresponse().status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def running(port: int) -> str:
    """켜져 있는 서버의 비밀 번호. 꺼져 있으면 빈 글."""
    token = _read_token(port)
    return token if token and _request(port, "GET", f"/login?t={token}", token) == 302 else ""


def start(folder: Path, port: int) -> str:
    """서버를 따로 켜고 비밀 번호를 돌려준다."""
    code = "from totalsession.server import main; main()"
    command = [sys.executable, "-I", "-c", code, str(folder), "--port", str(port), "--no-open"]
    log = _file(port, "log")
    with _open_private(log) as output:
        process = subprocess.Popen(
            command, cwd=folder, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
            start_new_session=True,  # 터미널 창을 닫아도 꺼지지 않는다
            creationflags=system.NO_WINDOW,  # Windows에서는 보이지 않는 자기 창을 갖는다
        )  # fmt: skip
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        if token := running(port):
            return token
        time.sleep(0.1)
    if process.poll() is None:
        system.stop_tree(process.pid)
    sys.exit(f"켜지 못했습니다.\n{log.read_text(encoding='utf-8', errors='replace').strip()}")


def stop(port: int) -> None:
    token = running(port)
    if not token:
        sys.exit("켜져 있는 totalsession이 없습니다.")
    _request(port, "POST", "/api/quit", token)
    deadline = time.monotonic() + STOP_SECONDS
    while _read_token(port) == token:
        if time.monotonic() > deadline:
            sys.exit("끄지 못했습니다. 잠시 뒤 다시 해 보세요.")
        time.sleep(0.1)
    print("totalsession을 껐습니다. 대화 기록은 남아 있습니다.")
