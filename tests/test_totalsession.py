import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from aiohttp import ClientSession, web

from totalsession import background, library, server, side, system
from totalsession.server import Deck

# 운영체제와 관계없이 돌도록 가짜 claude를 파이썬으로 쓴다
FAKE = """
import json, os, sys
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
args = sys.argv[1:]
if args == ["agents", "--json"]:
    print(json.dumps([{"sessionId": "busy"}]))
elif "-p" in args and "--fork-session" in args:
    sys.stdin.read()
    print(json.dumps({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "답"}}}))
    usage = {"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5, "output_tokens": 1}
    print(json.dumps({"type": "result", "is_error": False, "usage": usage}))
else:
    json.loads(args[args.index("--settings") + 1])  # 따옴표가 망가지지 않고 왔는지
    print("ARGS", *args[2:])
    for line in sys.stdin:
        if line.strip() == "exit":
            break
        if line.strip() == "size":
            print("size:%dx%d" % tuple(reversed(os.get_terminal_size(1))))
        print("got:" + line.strip())
"""


def test_surrounding_ignores_wrapping_and_markdown():
    messages = ["다른 답변", "**연쇄 법칙**은 곱하는 규칙입니다."]
    assert side.surrounding("연쇄\n  법칙은 곱하는", messages) == messages[1]
    assert side.surrounding("없는 말", messages) == ""


def test_surrounding_is_short_for_long_answers():
    text = "가" * 9000 + "핵심" + "나" * 9000
    result = side.surrounding("핵심", [text])
    assert "핵심" in result and len(result) <= side.LIGHT_CONTEXT_CHARS


def test_context_command_never_writes_to_original():
    command = side.build_command(["claude"], "context", "abc")
    assert "--fork-session" in command and "--no-session-persistence" in command
    settings = json.loads(command[command.index("--settings") + 1])
    hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]
    done = subprocess.run([hook["command"], *hook["args"]], input=b"{}", capture_output=True)
    assert done.returncode == 2 and "도구를 쓸 수 없습니다" in done.stderr.decode()
    assert hook["onFailure"] == "block"
    # 도구 목록을 바꾸는 옵션이 들어가면 캐시가 깨진다
    assert not {"--tools", "--disallowedTools", "--model", "--system-prompt"} & set(command)


@pytest.fixture
def run_deck(tmp_path, monkeypatch, unused_port=18765):
    monkeypatch.setattr(server, "UPLOADS", tmp_path / "uploads")  # 진짜 홈 폴더는 건드리지 않는다
    fake = tmp_path / "claude.py"
    fake.write_text(FAKE, encoding="utf-8")

    def run(scenario):
        async def main():
            deck = Deck([sys.executable, str(fake)], unused_port, str(tmp_path))
            runner = web.AppRunner(deck.app(), handler_cancellation=True)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", unused_port).start()
            try:
                cookies = {f"deck_{unused_port}": deck.token}
                async with ClientSession(f"http://127.0.0.1:{unused_port}", cookies=cookies) as client:
                    async with asyncio.timeout(15):
                        await scenario(deck, client)
            finally:
                await runner.cleanup()
            assert not any(pane.terminal.alive() for pane in deck.panes.values())

        asyncio.run(main())

    return run


def test_guard(run_deck):
    async def scenario(deck, client):
        assert (await client.get("/")).status == 200
        evil = {"Origin": "http://evil.example"}
        assert (await client.post("/api/panes", json={}, headers=evil)).status == 403
        assert (await client.get("/", headers={"Host": "evil.example"})).status == 403
        assert (await client.get("/ws/events", headers=evil)).status == 403
        async with ClientSession() as stranger:
            base = f"http://127.0.0.1:{deck.port}"
            assert (await stranger.get(base + "/")).status == 403
            assert (await stranger.get(base + "/login?t=wrong")).status == 403
            assert (await stranger.post(base + "/hook/x", json={})).status == 403

    run_deck(scenario)


async def read_until(socket, text):
    seen = b""
    while text.encode() not in seen:
        message = await socket.receive()
        if isinstance(message.data, bytes):
            seen += message.data


def test_pane_and_side_question(run_deck, tmp_path):
    async def scenario(deck, client):
        assert (await client.post("/api/panes", json={"cwd": "/없는폴더"})).status == 400
        info = await (await client.post("/api/panes", json={})).json()
        async with client.ws_connect(f"/ws/panes/{info['id']}") as socket:
            await socket.send_json({"rows": 20, "cols": 60})
            await socket.send_json({"input": "안녕\r"})
            assert "rows" in await socket.receive_json()  # 크기가 먼저 와야 글이 제자리에 그려진다
            await read_until(socket, "got:안녕")

        ask = f"/api/panes/{info['id']}/ask"
        body = {"selection": "x", "question": "뭐예요?", "history": []}
        assert (await client.post(ask, json=body)).status == 409  # 아직 대화가 없음

        transcript = tmp_path / "t.jsonl"
        transcript.write_text("{}\n")
        hook = {"hook_event_name": "Stop", "session_id": "new", "transcript_path": str(transcript)}
        headers = {"X-Deck-Token": deck.hook_token}
        assert (await client.post(f"/hook/{info['id']}", json=hook, headers=headers)).status == 200
        pane = deck.panes[info["id"]]
        assert (pane.session_id, pane.status) == ("new", "done")

        lines = (await (await client.post(ask, json=body)).text()).splitlines()
        assert json.loads(lines[0]) == {"text": "답"}
        assert json.loads(lines[1])["usage"] == {"cached": 100, "fresh": 7, "output": 1}
        assert transcript.read_text() == "{}\n"

    run_deck(scenario)


def write_session(config, name, cwd, *rows):
    folder = config / "projects" / "x"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "user", "cwd": str(cwd)}), *map(json.dumps, rows)]
    (folder / f"{name}.jsonl").write_text("\n".join(lines) + '\n{"잘린 줄', encoding="utf-8")


def test_past_sessions_and_titles(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    auto = {"type": "ai-title", "aiTitle": "자동 제목"}
    write_session(tmp_path, "a", "/x", auto, {"type": "custom-title", "customTitle": "내 이름"})
    big = {"type": "user", "text": "가" * library.TAIL_BYTES}
    write_session(tmp_path, "b", "/y", big, auto, {"type": "last-prompt", "lastPrompt": "질문"})
    write_session(tmp_path, "c", "/z")
    found = {s["id"]: (s["cwd"], s["title"]) for s in library.past_sessions()}
    assert found == {"a": ("/x", "내 이름"), "b": ("/y", "자동 제목"), "c": ("/z", "")}


def test_folders(run_deck, tmp_path):
    for name in ("나", "가", ".숨김"):
        (tmp_path / name).mkdir()

    async def scenario(deck, client):
        found = await (await client.get("/api/folders")).json()
        assert found["folders"] == ["가", "나"] and found["parent"] == str(tmp_path.resolve().parent)
        assert (await client.get("/api/folders?path=/없음")).status == 404

    run_deck(scenario)


def test_make_folder(run_deck, tmp_path):
    async def scenario(deck, client):
        async def make(name, parent=str(tmp_path)):
            return await client.post("/api/folders", json={"parent": parent, "name": name})

        made = await make(" 새 폴더 ")
        assert made.status == 200 and (await made.json())["path"] == str(tmp_path / "새 폴더")
        assert (tmp_path / "새 폴더").is_dir()
        (tmp_path / "새 폴더" / "글.txt").write_text("그대로", encoding="utf-8")
        assert (await make("새 폴더")).status == 409
        assert (tmp_path / "새 폴더" / "글.txt").read_text(encoding="utf-8") == "그대로"
        for bad in ("", " ", ".", "..", "../밖", "가/나", "a\0b", "가" * 300):
            assert (await make(bad)).status == 400, bad
        assert not (tmp_path.parent / "밖").exists()
        assert (await make("가", "상대/주소")).status == 400
        assert (await make("가", str(tmp_path / "없음"))).status == 404

    run_deck(scenario)


def test_resume_copies_only_when_open_elsewhere(run_deck, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    for name in ("busy", "idle"):
        write_session(tmp_path / "config", name, tmp_path)

    async def scenario(deck, client):
        listed = await (await client.get("/api/sessions")).json()
        assert {s["id"]: s["elsewhere"] for s in listed} == {"busy": True, "idle": False}
        assert (await client.post("/api/panes", json={"resume": "--evil"})).status == 404
        for name, copied in (("busy", True), ("idle", False), ("idle", True)):
            info = await (await client.post("/api/panes", json={"resume": name})).json()
            pane = deck.panes[info["id"]]
            while b"\n" not in pane.output:
                await asyncio.sleep(0.01)
            shown = pane.output.decode()
            assert f"--resume {name}" in shown and ("--fork-session" in shown) is copied
        listed = await (await client.get("/api/sessions")).json()
        assert [s["id"] for s in listed] == ["busy"]  # 여기서 연 것은 "이전 대화"에서 빠진다

    run_deck(scenario)


def test_hook_script_reports_korean_paths(run_deck, tmp_path):
    async def scenario(deck, client):
        info = await (await client.post("/api/panes", json={})).json()
        transcript = tmp_path / "한글 기록.jsonl"
        transcript.write_text(json.dumps({"type": "ai-title", "aiTitle": "제목"}), encoding="utf-8")
        event = {"hook_event_name": "Stop", "session_id": "s", "transcript_path": str(transcript)}
        script = str(Path(library.__file__).parent / "hook.py")
        env = system.os.environ | {
            "DECK_HOOK_URL": f"http://127.0.0.1:{deck.port}/hook/{info['id']}",
            "DECK_HOOK_TOKEN": deck.hook_token,
        }
        await asyncio.to_thread(
            subprocess.run, [sys.executable, "-I", script],
            input=json.dumps(event, ensure_ascii=False).encode(), env=env, check=True,
        )  # fmt: skip
        pane = deck.panes[info["id"]]
        assert (pane.title, pane.status, pane.transcript) == ("제목", "done", transcript)

    run_deck(scenario)


def test_dropped_files_are_kept_for_a_week(run_deck, tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    monkeypatch.setattr("totalsession.server.UPLOAD_BYTES", 2000)
    day = 24 * 60 * 60
    old = uploads / "2020-01-01"
    old.mkdir(parents=True)
    for name, age in (("오래됨.png", 8), ("아직.png", 6)):
        (old / name).write_bytes(b"x")
        system.os.utime(old / name, (time.time() - age * day,) * 2)
    (uploads / "남의 글.txt").write_text("폴더 밖의 것은 건드리지 않는다", encoding="utf-8")
    system.os.utime(uploads / "남의 글.txt", (0, 0))

    async def scenario(deck, client):
        while (old / "오래됨.png").exists():  # 켤 때 오래된 것을 치운다
            await asyncio.sleep(0.01)
        assert (old / "아직.png").exists() and (uploads / "남의 글.txt").exists()
        info = await (await client.post("/api/panes", json={})).json()
        url = f"/api/panes/{info['id']}/files"

        async def drop(name, data):
            return await client.post(url, params={"name": name}, data=data)

        saved = Path((await (await drop("화면 캡처 (1).png", b"\x89PNG")).json())["path"])
        today = uploads / time.strftime("%Y-%m-%d")
        assert saved.read_bytes() == b"\x89PNG" and saved.name.endswith("-화면_캡처_1_.png")
        # 이름에 폴더 표시가 있어도 받는 폴더 밖에 쓰지 않는다
        outside = Path((await (await drop("../../밖.png", b"x")).json())["path"])
        assert outside.parent == saved.parent == today and outside.name.endswith("-밖.png")
        again = Path((await (await drop("화면 캡처 (1).png", b"y")).json())["path"])
        assert again != saved and saved.read_bytes() == b"\x89PNG"  # 같은 이름도 덮어쓰지 않는다
        assert (await drop("", b"x")).status == 200
        assert (await drop("빈.png", b"")).status == 400
        assert (await drop("큰.png", b"x" * 5000)).status == 413
        assert len(list(today.iterdir())) == 4  # 받다 만 것은 남지 않는다
        assert (await client.post("/api/panes/없음/files", data=b"x")).status == 404
        assert (await client.post(url, data=b"x", headers={"Origin": "http://evil.example"})).status == 403

    run_deck(scenario)
    today = uploads / time.strftime("%Y-%m-%d")
    assert len(list(today.iterdir())) == 4  # 꺼도 남아 있어서 다시 켠 뒤에도 주소가 통한다
    server.sweep_uploads(time.time() + 6 * day)
    assert len(list(today.iterdir())) == 4 and not old.exists()  # 빈 날짜 폴더도 치운다
    server.sweep_uploads(time.time() + 8 * day)
    assert not today.exists() and (uploads / "남의 글.txt").exists()


def test_closing_a_pane_stops_claude(run_deck):
    async def scenario(deck, client):
        info = await (await client.post("/api/panes", json={})).json()
        pane = deck.panes[info["id"]]
        assert (await client.delete(f"/api/panes/{info['id']}")).status == 200
        while pane.terminal.alive() or pane.status != "ended":
            await asyncio.sleep(0.01)

    run_deck(scenario)


def test_windows_folder_names(tmp_path, monkeypatch):
    monkeypatch.setattr(system, "WINDOWS", True)
    for bad in ("C:밖", "..\\밖", "a?", "끝에 점."):
        with pytest.raises(ValueError):
            library.make_folder(tmp_path, bad)


def test_windows_npm_install_uses_real_exe(tmp_path, monkeypatch):
    monkeypatch.setattr(system, "WINDOWS", True)
    monkeypatch.setattr(system.shutil, "which", lambda name: str(tmp_path / "claude.CMD"))
    assert system.find_claude() is None
    real = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    real.parent.mkdir(parents=True)
    real.touch()
    assert system.find_claude() == str(real)


def test_background_start_reopen_stop(tmp_path):
    for name in ("claude", "claude.exe"):  # 켤 때는 있는지만 본다
        (tmp_path / name).touch(mode=0o755)
    env = system.os.environ | {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PATH": str(tmp_path)}

    def run(*args):
        code = "from totalsession.server import main; main()"
        command = [sys.executable, "-I", "-c", code, "--port", "18766", *args]
        done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, timeout=30)
        return done.returncode, done.stdout.decode("utf-8") + done.stderr.decode("utf-8")

    start = ("-b", "--no-open")
    try:
        code, first = run(*start)
        assert code == 0 and "백그라운드에서 켰습니다" in first, first
        saved = tmp_path / ".totalsession" / "18766.json"
        if not system.WINDOWS:
            assert saved.stat().st_mode & 0o077 == 0
        code, second = run(*start)
        assert code == 0 and "이미 켜져" in second, second
        assert json.loads(saved.read_text())["token"] in first and first.split("t=")[1][:43] in second
    finally:
        code, stopped = run("--stop")
    assert code == 0 and "껐습니다" in stopped, stopped
    assert not saved.exists()
    assert run("--stop")[0] == 1


def test_terminal_and_web_share_one_claude(run_deck, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    async def scenario(deck, client):
        background.remember(deck.port, deck.token)
        seen, ended = bytearray(), asyncio.Event()
        code = f"from totalsession import attach; attach.run({deck.port}, ['--model', 'x y'])"
        env = dict(system.os.environ) | {"ONLY_HERE": "1", "TERM": "xterm-256color"}
        # 사용자의 터미널 창 역할
        window = system.Terminal(
            [sys.executable, "-I", "-c", code], str(tmp_path), env, (25, 90), seen.extend, ended.set
        )

        async def shown(text):
            while text.encode() not in seen:
                assert not ended.is_set(), seen.decode(errors="replace")
                await asyncio.sleep(0.01)

        try:
            await shown("--model x y")
            [pane] = deck.panes.values()
            async with client.ws_connect(f"/ws/panes/{pane.id}") as web_view:
                first = await web_view.receive_json()
                assert (first["rows"], first["cols"]) == (25, 90)
                await web_view.send_json({"rows": 20, "cols": 60, "redraw": True})
                await web_view.send_json({"input": "\x1b[?1;2c"})  # 자동 답장은 쓰는 창만 보낸다
                await asyncio.sleep(0.4)  # 새 창을 위해 다시 그리는 동안은 크기가 잠깐 다르다
                window.write("size\r")
                await read_until(web_view, "size:25x90")
                assert pane.size == (25, 90)

                await web_view.send_json({"input": "웹에서\r"})
                await shown("got:웹에서")
                assert pane.size == (20, 60)

                window.write("터미널에서\r")
                await read_until(web_view, "got:터미널에서")
                assert pane.size == (25, 90)

                window.resize(28, 95)
                while pane.size != (28, 95):
                    await asyncio.sleep(0.01)
                window.write("exit\r")
                await asyncio.wait_for(ended.wait(), 10)
                while deck.panes:  # Claude도 터미널도 끝났으면 웹에서 사라진다
                    await asyncio.sleep(0.01)
        finally:
            window.stop(force=True)

    run_deck(scenario)


def test_closing_the_terminal_keeps_claude_on_the_web(run_deck, tmp_path):
    async def scenario(deck, client):
        body = {"cwd": str(tmp_path), "args": ["--resume=abc"], "env": dict(system.os.environ), "rows": 25, "cols": 90}
        info = await (await client.post("/api/claude", json=body)).json()
        assert info["session_id"] is None  # 옵션으로 고른 대화의 번호는 훅으로 안다
        path = f"/ws/panes/{info['id']}"
        async with client.ws_connect(path) as web_view:
            await web_view.send_json({"rows": 20, "cols": 60})
            async with client.ws_connect(path + "?terminal=1") as terminal:
                await terminal.send_json({"rows": 25, "cols": 90, "active": True})
                await read_until(terminal, "ARGS --resume=abc")
            pane = deck.panes[info["id"]]
            while pane.size != (20, 60):  # 남은 창에 크기를 맞춘다
                await asyncio.sleep(0.01)
            await web_view.send_json({"input": "계속\r"})
            await read_until(web_view, "got:계속")

    run_deck(scenario)
