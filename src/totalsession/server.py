"""totalsession 서버: 진짜 claude CLI를 여러 개 켜고 브라우저 한 창에 이어 준다."""

import argparse
import asyncio
import json
import os
import re
import secrets
import sys
import time
import uuid
import webbrowser
from pathlib import Path

from aiohttp import WSMsgType, web

from . import attach, background, library, side, system

STATIC = Path(__file__).parent / "static"
HOOK = Path(__file__).parent / "hook.py"
REPLAY_BYTES = 1_000_000
UPLOAD_BYTES = 30 * 1024 * 1024  # 끌어다 놓거나 붙여 넣은 파일 하나의 크기 한도
# 받은 파일을 두는 곳. 껐다 켜도 예전 대화의 주소가 통하도록 홈 폴더에 날짜별로 둔다
UPLOADS = Path.home() / ".totalsession" / "uploads"
UPLOAD_DAYS = 7  # 이보다 오래된 파일은 지운다
SWEEP_SECONDS = 6 * 60 * 60
DEFAULT_PORT = 8765
# Claude Code 안에서 totalsession을 켰을 때, 바깥 세션의 표시가 새 세션에 섞이지 않게 뺀다.
OUTER_SESSION_ENV = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS",
    "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_EFFORT",
    "CLAUDE_PID",
)
STATUS_BY_EVENT = {
    "SessionStart": "ready",
    "UserPromptSubmit": "working",
    "PostToolUse": "working",
    "PermissionRequest": "waiting",
    "Stop": "done",
    "StopFailure": "error",
}


# 어느 대화를 열지 고르는 claude 옵션. 이것이 있으면 번호를 따로 정해 주지 않는다
SESSION_OPTIONS = {"-r", "--resume", "-c", "--continue", "--session-id", "--from-pr", "--fork-session"}
# 사람이 누른 키가 아니라 터미널이 스스로 보내는 것: 질문에 대한 답, 창을 벗어남, 마우스가 지나감
AUTOMATIC = re.compile(
    r"(?:\x1b\[[?>=][\d;]*(?:\$y|[cnuR])|\x1b\[[\d;]*[Rnt]|\x1b\[O|\x1b\[<35;\d+;\d+M"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P_][^\x1b]*\x1b\\)+"
)


def clean_env(env: dict | None = None) -> dict:
    return {key: value for key, value in (env or os.environ).items() if key not in OUTER_SESSION_ENV}


def sweep_uploads(now: float | None = None) -> None:
    """받아 둔 지 오래된 파일을 지운다. 폴더 이름이 아니라 파일이 쓰인 때를 본다."""
    cutoff = (now or time.time()) - UPLOAD_DAYS * 24 * 60 * 60
    try:
        days = [entry for entry in os.scandir(UPLOADS) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return  # 아직 받은 파일이 없다
    for day in days:
        try:
            for entry in os.scandir(day.path):
                if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.unlink(entry.path)
            os.rmdir(day.path)  # 비었을 때만 지워진다
        except OSError:
            continue


def hook_settings() -> str:
    # args가 있으면 셸을 거치지 않는다. Windows의 Git Bash와 PowerShell 차이를 타지 않게 한다.
    hook = {"type": "command", "command": sys.executable, "args": ["-I", str(HOOK)], "timeout": 5}
    entry = [{"hooks": [hook]}]
    return json.dumps({"hooks": {event: entry for event in STATUS_BY_EVENT}})


class Pane:
    """claude 프로세스 하나와 그 화면."""

    def __init__(
        self, deck: "Deck", cwd: str, resume: str | None = None, fork: bool = False,
        args: list[str] | None = None, env: dict | None = None, size: tuple[int, int] = (30, 100),
    ):  # fmt: skip
        self.id = secrets.token_hex(4)
        self.deck = deck
        self.cwd = cwd
        # args는 터미널에서 totalsession claude 뒤에 쓴 옵션이다. 웹에서 열면 None
        chosen = any(arg.split("=")[0] in SESSION_OPTIONS for arg in args or [])
        # 복사본이나 옵션으로 고른 대화의 번호는 Claude가 정하므로 훅으로 알게 된다
        self.session_id = None if fork or chosen else resume or str(uuid.uuid4())
        self.title = ""
        self.transcript: Path | None = None
        self.status = "starting"
        self.output = bytearray()
        # 화면 하나를 여러 창이 함께 본다. 크기는 지금 쓰는 창(active)에 맞춘다
        self.viewers: set[asyncio.Queue] = set()
        self.sizes: dict[asyncio.Queue, tuple[int, int]] = {}
        self.active: asyncio.Queue | None = None
        self.size = size
        # 터미널에서 연 칸은 그 터미널이 떠났고 Claude도 끝났으면 웹에서 치운다
        self.terminal_left = False

        command = [*deck.claude, "--settings", hook_settings()]
        if resume:
            command += ["--resume", resume] + (["--fork-session"] if fork else [])
        elif self.session_id:
            command += ["--session-id", self.session_id]
        command += args or []
        env = clean_env(env) | {
            "TERM": "xterm-256color",
            "COLORTERM": "truecolor",
            "DECK_HOOK_URL": f"http://127.0.0.1:{deck.port}/hook/{self.id}",
            "DECK_HOOK_TOKEN": deck.hook_token,
        }
        self.terminal = system.Terminal(command, cwd, env, size, self._output, self._ended)

    def info(self) -> dict:
        return {
            "id": self.id,
            "cwd": self.cwd,
            "status": self.status,
            "title": self.title,
            "session_id": self.session_id,
            "windows_build": system.windows_build(),
        }

    def _output(self, data: bytes) -> None:
        self.output += data
        if len(self.output) > REPLAY_BYTES:
            del self.output[: len(self.output) - REPLAY_BYTES]
        self.tell(data)

    def _ended(self) -> None:
        self.tell({"ended": True})
        self.set_status("ended")
        self.tidy()

    def tell(self, item) -> None:
        for queue in self.viewers:
            queue.put_nowait(item)

    def first(self) -> list:
        """새로 보는 창에 처음 보낼 것. 크기를 먼저 맞춰야 글이 제자리에 그려진다."""
        items = [{"rows": self.size[0], "cols": self.size[1]}, bytes(self.output)]
        return items + ([{"ended": True}] if self.status == "ended" else [])

    def on_message(self, viewer: asyncio.Queue, message: dict) -> None:
        if "input" in message:
            automatic = AUTOMATIC.fullmatch(message["input"])
            if not automatic:
                self.active = viewer
            elif viewer is not self.active:
                return  # 같은 질문에 창마다 답하면 Claude가 헷갈린다. 쓰는 창만 답한다
        if "rows" in message:
            rows, cols = int(message["rows"]), int(message["cols"])
            self.sizes[viewer] = max(2, min(rows, 500)), max(10, min(cols, 1000))
            if message.get("active") or self.active is None:
                self.active = viewer
        self.fit()
        if message.get("redraw"):
            # 크기를 한 번 바꿨다 되돌리면 Claude가 화면을 새로 그린다 (새로 보는 창의 깨짐 방지)
            self.terminal.resize(max(2, self.size[0] - 1), self.size[1])
            asyncio.get_running_loop().call_later(0.15, lambda: self.terminal.resize(*self.size))
        if "input" in message:
            self.terminal.write(message["input"])

    def fit(self) -> None:
        size = self.sizes.get(self.active, self.size)
        if size != self.size:
            self.size = size
            self.tell({"rows": size[0], "cols": size[1]})
            self.terminal.resize(*size)

    def leave(self, viewer: asyncio.Queue, terminal: bool) -> None:
        self.sizes.pop(viewer, None)
        if self.active is viewer:
            self.active = next(iter(self.sizes), None)
            self.fit()
        if terminal:
            self.terminal_left = True
            self.tidy()

    def tidy(self) -> None:
        if self.terminal_left and self.status == "ended" and self.deck.panes.pop(self.id, None):
            self.deck.broadcast()

    def set_status(self, status: str) -> None:
        self.status = status
        self.deck.broadcast()

    def on_hook(self, event: dict) -> None:
        # /clear 나 /resume 을 하면 세션 번호가 바뀌므로 매번 새로 받아 적는다.
        if event.get("session_id"):
            self.session_id = event["session_id"]
        if event.get("transcript_path"):
            self.transcript = Path(event["transcript_path"])
            self.title = library.title(self.transcript)
        status = STATUS_BY_EVENT.get(event.get("hook_event_name"))
        if status and self.status != "ended":
            self.set_status(status)


class Deck:
    def __init__(self, claude: list[str], port: int, cwd: str):
        self.claude = claude
        self.port = port
        self.cwd = cwd
        self.token = secrets.token_urlsafe(32)
        self.hook_token = secrets.token_urlsafe(32)
        self.panes: dict[str, Pane] = {}
        self.watchers: set[asyncio.Queue] = set()

    def snapshot(self) -> dict:
        return {"panes": [pane.info() for pane in self.panes.values()], "cwd": self.cwd}

    def broadcast(self) -> None:
        for queue in self.watchers:
            queue.put_nowait(self.snapshot())

    # ---- 문지기: 이 컴퓨터의, 이 화면에서 온 요청만 받는다 ----

    @web.middleware
    async def guard(self, request: web.Request, handler):
        hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if request.host not in hosts:
            raise web.HTTPForbidden(text="허용되지 않은 주소입니다.")
        origin = request.headers.get("Origin")
        if origin and origin not in {f"http://{host}" for host in hosts}:
            raise web.HTTPForbidden(text="다른 사이트에서 온 요청입니다.")
        if request.path.startswith("/hook/"):
            given, expected = request.headers.get("X-Deck-Token", ""), self.hook_token
        elif request.path == "/login":
            given, expected = request.query.get("t", ""), self.token
        else:
            given, expected = request.cookies.get(f"deck_{self.port}", ""), self.token
        if not secrets.compare_digest(given.encode(), expected.encode()):
            raise web.HTTPForbidden(text="터미널에 나온 주소로 다시 열어 주세요.")
        response = await handler(request)
        if not response.prepared:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Cache-Control"] = "no-store"
        return response

    async def login(self, request: web.Request):
        response = web.Response(status=302, headers={"Location": "/"})
        response.set_cookie(f"deck_{self.port}", self.token, httponly=True, samesite="Strict")
        return response

    async def index(self, request: web.Request):
        return web.FileResponse(STATIC / "index.html")

    def pane(self, request: web.Request) -> Pane:
        pane = self.panes.get(request.match_info["id"])
        if pane is None:
            raise web.HTTPNotFound(text="없는 세션입니다.")
        return pane

    async def create(self, request: web.Request):
        body = await request.json()
        resume, fork = None, False
        cwd = Path(str(body.get("cwd") or self.cwd)).expanduser()
        if body.get("resume"):
            sessions = await asyncio.to_thread(library.past_sessions)
            session = next((s for s in sessions if s["id"] == body["resume"]), None)
            if session is None:
                raise web.HTTPNotFound(text="저장된 대화를 찾을 수 없습니다.")
            resume, cwd = session["id"], Path(session["cwd"])
            # 같은 대화를 두 곳에서 쓰면 내용이 빠질 수 있다. 이미 켜져 있으면 복사본으로 연다.
            active = await self.active()
            fork = resume in active or resume in self.open_ids()
        if not cwd.is_dir():
            raise web.HTTPBadRequest(text=f"폴더가 없습니다: {cwd}")
        pane = Pane(self, str(cwd.resolve()), resume, fork)
        self.panes[pane.id] = pane
        self.broadcast()
        return web.json_response(pane.info())

    async def active(self) -> dict[str, dict]:
        return await asyncio.to_thread(library.active, self.claude, clean_env())

    async def create_from_terminal(self, request: web.Request):
        body = await request.json()
        cwd = Path(str(body["cwd"]))
        if not cwd.is_dir():
            raise web.HTTPBadRequest(text=f"폴더가 없습니다: {cwd}")
        args = [str(arg) for arg in body["args"]]
        env = {str(key): str(value) for key, value in body["env"].items()}
        size = max(2, min(int(body["rows"]), 500)), max(10, min(int(body["cols"]), 1000))
        pane = Pane(self, str(cwd), args=args, env=env, size=size)
        self.panes[pane.id] = pane
        self.broadcast()
        return web.json_response(pane.info())

    def open_ids(self) -> set[str]:
        return {
            pane.session_id
            for pane in self.panes.values()
            if pane.session_id and pane.status != "ended"
        }

    async def sessions(self, request: web.Request):
        past, active = await asyncio.gather(asyncio.to_thread(library.past_sessions), self.active())
        here = self.open_ids()
        return web.json_response(
            [
                s | {"elsewhere": s["id"] in active, "busy": active.get(s["id"], {}).get("status") == "busy"}
                for s in past
                if s["id"] not in here
            ]
        )

    async def folders(self, request: web.Request):
        path = Path(request.query.get("path") or self.cwd).expanduser()
        try:
            return web.json_response(await asyncio.to_thread(library.folders, path.resolve()))
        except (FileNotFoundError, NotADirectoryError):
            raise web.HTTPNotFound(text=f"폴더가 없습니다: {path}") from None
        except PermissionError:
            raise web.HTTPForbidden(text=f"이 폴더를 볼 권한이 없습니다: {path}") from None

    async def make_folder(self, request: web.Request):
        body = await request.json()
        parent, name = Path(str(body.get("parent") or "")), str(body.get("name") or "")
        if not parent.is_absolute():
            raise web.HTTPBadRequest(text="어디에 만들지 알 수 없습니다.")
        try:
            path = await asyncio.to_thread(library.make_folder, parent, name)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        except FileExistsError:
            raise web.HTTPConflict(text=f"같은 이름이 이미 있습니다: {name.strip()}") from None
        except FileNotFoundError:
            raise web.HTTPNotFound(text=f"폴더가 없습니다: {parent}") from None
        except PermissionError:
            raise web.HTTPForbidden(text=f"여기에 폴더를 만들 권한이 없습니다: {parent}") from None
        except OSError as error:
            raise web.HTTPBadRequest(text=f"폴더를 만들지 못했습니다: {error.strerror}") from None
        return web.json_response({"path": str(path)})

    async def upload(self, request: web.Request):
        """화면에 끌어다 놓거나 붙여 넣은 파일을 받아 두고 주소를 돌려준다.

        브라우저는 파일이 원래 있던 주소를 알려 주지 않는다. 그래서 내용을 받아 UPLOADS에 두고,
        화면이 그 주소를 Claude의 입력 칸에 써 넣는다.
        """
        self.pane(request)  # 없는 세션이면 받지 않는다
        # 이름은 주소의 일부가 되므로 폴더 표시와 띄어쓰기, 터미널이 다르게 읽을 글자를 뺀다
        name = re.sub(r"[^\w.-]+", "_", Path(request.query.get("name", "")).name).strip("._")[-80:]
        folder = UPLOADS / time.strftime("%Y-%m-%d")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)  # 화면 캡처가 들어오므로 나만 보게 한다
        path = folder / f"{secrets.token_hex(3)}-{name or 'file'}"
        size = 0
        try:
            with path.open("xb") as file:
                async for chunk in request.content.iter_chunked(256 * 1024):
                    size += len(chunk)
                    if size > UPLOAD_BYTES:
                        raise web.HTTPRequestEntityTooLarge(UPLOAD_BYTES, size)
                    file.write(chunk)
        except BaseException:
            path.unlink(missing_ok=True)  # 받다 만 파일은 남기지 않는다
            raise
        if not size:
            path.unlink(missing_ok=True)
            raise web.HTTPBadRequest(text="빈 파일입니다.")
        return web.json_response({"path": str(path)})

    async def close(self, request: web.Request):
        pane = self.pane(request)
        del self.panes[pane.id]
        await asyncio.to_thread(pane.terminal.stop)
        self.broadcast()
        return web.json_response({})

    async def hook(self, request: web.Request):
        self.pane(request).on_hook(await request.json())
        return web.json_response({})

    async def pump(self, request: web.Request, queues: set, queue: asyncio.Queue, on_text=None):
        """큐에 쌓인 것을 웹소켓으로 보내고, 받은 글은 on_text에 넘긴다."""
        socket = web.WebSocketResponse(heartbeat=30, max_msg_size=8 * 1024 * 1024)
        queues.add(queue)  # 준비하는 동안 나온 화면도 놓치지 않게 먼저 넣는다
        try:
            await socket.prepare(request)
        except BaseException:
            queues.discard(queue)
            raise

        async def send():
            while True:
                item = await queue.get()
                if isinstance(item, bytes):
                    await socket.send_bytes(item)
                else:
                    await socket.send_json(item)

        sender = asyncio.create_task(send())
        try:
            async for message in socket:
                if message.type == WSMsgType.TEXT and on_text:
                    on_text(json.loads(message.data))
        finally:
            queues.discard(queue)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        return socket

    async def pane_socket(self, request: web.Request):
        pane = self.pane(request)

        viewer: asyncio.Queue = asyncio.Queue()
        for item in pane.first():
            viewer.put_nowait(item)
        try:
            return await self.pump(request, pane.viewers, viewer, lambda message: pane.on_message(viewer, message))
        finally:
            pane.leave(viewer, terminal="terminal" in request.query)

    async def events(self, request: web.Request):
        watcher: asyncio.Queue = asyncio.Queue()
        watcher.put_nowait(self.snapshot())
        return await self.pump(request, self.watchers, watcher)

    async def ask(self, request: web.Request):
        pane = self.pane(request)
        body = await request.json()
        mode = "light" if body.get("mode") == "light" else "context"
        selection = str(body.get("selection", ""))[:8000]
        question = str(body.get("question", ""))[:8000]
        history = [
            {"q": str(turn["q"])[:4000], "a": str(turn["a"])[:8000]}
            for turn in body.get("history", [])[-6:]
        ]

        saved = bool(pane.transcript and pane.transcript.exists())
        if mode == "context" and not saved:
            raise web.HTTPConflict(text="이 세션에는 아직 저장된 대화가 없습니다.")
        context = ""
        if mode == "light" and saved:
            messages = await asyncio.to_thread(side.assistant_messages, pane.transcript)
            context = side.surrounding(selection, messages)

        prompt = side.build_prompt(selection, question, history, context)
        command = side.build_command(self.claude, mode, pane.session_id or "")
        response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        await response.prepare(request)
        stream = side.ask(command, prompt, pane.cwd, clean_env())
        try:
            async for item in stream:
                await response.write(json.dumps(item).encode() + b"\n")
        finally:
            await stream.aclose()  # 창을 닫거나 "멈춤"을 누르면 프로세스도 끝낸다
        return response

    async def quit(self, request: web.Request):
        # 답을 먼저 보내고 Ctrl+C와 같은 길로 끝낸다
        asyncio.get_running_loop().call_later(0.2, _exit)
        return web.json_response({})

    async def shutdown(self, app: web.Application) -> None:
        panes = list(self.panes.values())
        for pane in panes:
            pane.terminal.stop()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and any(p.terminal.alive() for p in panes):
            await asyncio.sleep(0.05)
        for pane in panes:
            pane.terminal.stop(force=True)
        background.forget(self.port, self.token)

    async def keep_tidy(self, app: web.Application):
        """켤 때와 그 뒤 몇 시간마다 오래된 파일을 치운다. 며칠씩 켜 두어도 쌓이지 않는다."""

        async def sweep():
            while True:
                await asyncio.to_thread(sweep_uploads)
                await asyncio.sleep(SWEEP_SECONDS)

        task = asyncio.create_task(sweep())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.guard], client_max_size=1024 * 1024)
        app.add_routes(
            [
                web.get("/login", self.login),
                web.get("/", self.index),
                web.get("/api/sessions", self.sessions),
                web.get("/api/folders", self.folders),
                web.post("/api/folders", self.make_folder),
                web.post("/api/panes", self.create),
                web.post("/api/claude", self.create_from_terminal),
                web.delete("/api/panes/{id}", self.close),
                web.post("/api/panes/{id}/ask", self.ask),
                web.post("/api/panes/{id}/files", self.upload),
                web.post("/api/quit", self.quit),
                web.get("/ws/events", self.events),
                web.get("/ws/panes/{id}", self.pane_socket),
                web.post("/hook/{id}", self.hook),
                web.static("/static", STATIC),
            ]
        )
        app.cleanup_ctx.append(self.keep_tidy)
        app.on_cleanup.append(self.shutdown)
        return app


def _exit() -> None:
    raise web.GracefulExit


def main() -> None:
    if system.WINDOWS:  # Git Bash처럼 출력이 파이프로 이어진 창에서도 한글이 깨지지 않게
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    if sys.argv[1:2] == ["claude"]:  # 뒤의 옵션은 모두 claude에게 그대로 준다
        return attach.run(DEFAULT_PORT, sys.argv[2:])
    parser = argparse.ArgumentParser(
        prog="totalsession", description="Claude Code 여러 세션을 한 창에서",
        epilog="totalsession claude [옵션]: 이 터미널에서 Claude를 켜고 웹과 함께 쓰기",
    )  # fmt: skip
    parser.add_argument("folder", nargs="?", default=".", help="세션을 열 기본 폴더")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-open", action="store_true", help="브라우저를 자동으로 열지 않음")
    parser.add_argument("-b", "--background", action="store_true", help="창을 닫아도 계속 돌게 켜기. 이미 켜져 있으면 다시 열기")
    parser.add_argument("--stop", action="store_true", help="켜져 있는 totalsession 끄기")
    args = parser.parse_args()
    if args.stop:
        return background.stop(args.port)

    claude = system.find_claude()
    if not claude:
        sys.exit("claude 명령을 찾을 수 없습니다. Claude Code를 먼저 설치해 주세요.")
    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        sys.exit(f"폴더가 없습니다: {folder}")

    address = f"http://127.0.0.1:{args.port}/login?t="
    if args.background:
        already = background.running(args.port)
        url = address + (already or background.start(folder, args.port))
        print("이미 켜져 있어서 다시 엽니다." if already else "백그라운드에서 켰습니다. 이 창은 닫아도 됩니다.")
        print(f"\n  주소 (다른 사람에게 보여 주지 마세요)\n  {url}\n\n  끄기: totalsession --stop")
        if not args.no_open:
            webbrowser.open(url)
        return

    deck = Deck([claude], args.port, str(folder))
    url = address + deck.token

    def ready(*_):
        background.remember(args.port, deck.token)
        print(f"\n  totalsession 주소 (다른 사람에게 보여 주지 마세요)\n  {url}\n\n  끄기: Ctrl+C", flush=True)
        if not args.no_open:
            webbrowser.open(url)

    try:
        web.run_app(
            deck.app(), host="127.0.0.1", port=args.port, print=ready,
            access_log=None, handler_cancellation=True, shutdown_timeout=1,
        )  # fmt: skip
    except OSError as error:
        sys.exit(f"{args.port}번 포트를 쓸 수 없습니다. --port 로 다른 번호를 주세요. ({error})")
