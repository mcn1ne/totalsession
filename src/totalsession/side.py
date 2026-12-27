"""곁질문: 원래 대화는 읽기만 하고, 답은 따로 받는다.

두 가지 방식이 있다.
- context: 대화를 복사(fork)해서 전체 맥락으로 답한다. 원본과 앞부분이 똑같아서 캐시를 다시 쓴다.
- light:   고른 글과 그 글이 들어 있는 답변만 작은 모델에 보낸다.
"""

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path

from . import system

LIGHT_MODEL = "haiku"
LIGHT_CONTEXT_CHARS = 3000
TIMEOUT_SECONDS = 180
STYLE = "쉬운 한국어로 짧게 답하세요. 전문 용어를 쓰면 바로 뜻을 풀어 주세요."

# 도구를 목록에서 빼면 요청의 앞부분이 달라져 캐시를 못 쓴다.
# 그래서 목록은 두고, 실행하려는 순간에 전부 막는다. (종료 코드 2 = 차단)
BLOCK_TOOLS = json.dumps(
    {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": sys.executable,
                            "args": ["-I", str(Path(__file__).parent / "block.py")],
                            "onFailure": "block",  # 훅이 고장 나도 도구는 막는다
                        }
                    ]
                }
            ]
        }
    }
)


def squash(text: str) -> str:
    """줄바꿈·공백·마크다운 기호를 없애 화면 글과 저장된 글을 비교할 수 있게 한다."""
    return re.sub(r"[\s*`#_|>]+", "", text)


def assistant_messages(transcript: Path) -> list[str]:
    """대화 기록에서 Claude의 답변 글을 순서대로 꺼낸다.

    기록 파일의 형식은 Claude Code 내부용이라 바뀔 수 있다. "가볍게" 방식만 이것에 기댄다.
    """
    found = []
    with transcript.open(encoding="utf-8") as lines:
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue  # 지금 쓰이고 있는 마지막 줄일 수 있다
            if row.get("type") != "assistant" or row.get("isSidechain"):
                continue
            content = row.get("message", {}).get("content")
            if isinstance(content, list):
                found.append(
                    "\n".join(part["text"] for part in content if part.get("type") == "text")
                )
    return found


def surrounding(selection: str, messages: list[str]) -> str:
    """고른 글이 들어 있는 가장 최근 답변을 찾아 필요한 만큼만 돌려준다."""
    needle = squash(selection)
    for text in reversed(messages):
        if not needle or needle not in squash(text):
            continue
        if len(text) <= LIGHT_CONTEXT_CHARS:
            return text
        spot = max(text.find(selection.strip()), 0)
        start = max(0, spot - LIGHT_CONTEXT_CHARS // 2)
        return text[start : start + LIGHT_CONTEXT_CHARS]
    return ""


def build_prompt(selection: str, question: str, history: list[dict], context: str = "") -> str:
    parts = ["[곁질문] 하던 작업은 이어서 하지 말고, 아래 질문에만 답하세요. 도구는 쓰지 마세요.", STYLE]
    if context:
        parts.append(f"<답변_일부>\n{context}\n</답변_일부>")
    if selection:
        parts.append(f"<고른_글>\n{selection}\n</고른_글>")
    for turn in history:
        parts.append(f"<이전_곁질문>\n질문: {turn['q']}\n답: {turn['a']}\n</이전_곁질문>")
    parts.append(f"질문: {question}")
    return "\n\n".join(parts)


def build_command(claude: list[str], mode: str, session_id: str) -> list[str]:
    command = [
        *claude, "-p",
        "--no-session-persistence",
        "--output-format", "stream-json", "--include-partial-messages", "--verbose",
    ]  # fmt: skip
    if mode == "context":
        return command + [
            "--resume", session_id, "--fork-session",
            "--permission-mode", "dontAsk",
            "--settings", BLOCK_TOOLS,
        ]  # fmt: skip
    return command + ["--model", LIGHT_MODEL, "--tools", "", "--safe-mode", "--system-prompt", STYLE]


async def ask(command: list[str], prompt: str, cwd: str, env: dict) -> AsyncIterator[dict]:
    """곁질문 하나를 실행하며 {"text"}, {"usage"}, {"error"}를 차례로 내보낸다."""
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,  # Windows에서는 무시된다
        creationflags=system.NO_WINDOW,
        limit=32 * 1024 * 1024,
    )
    try:
        # 질문은 명령줄이 아니라 표준입력으로 보낸다. "-"로 시작해도 옵션으로 오해받지 않는다.
        process.stdin.write(prompt.encode())
        await process.stdin.drain()
        process.stdin.close()
        finished = False
        async with asyncio.timeout(TIMEOUT_SECONDS):
            async for line in process.stdout:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("type") == "stream_event":
                    delta = row["event"].get("delta", {})
                    if delta.get("type") == "text_delta":
                        yield {"text": delta["text"]}
                elif row.get("type") == "result":
                    finished = True
                    if row.get("is_error"):
                        yield {"error": str(row.get("result") or row.get("subtype"))}
                    usage = row.get("usage", {})
                    yield {
                        "usage": {
                            "cached": usage.get("cache_read_input_tokens", 0),
                            "fresh": usage.get("input_tokens", 0)
                            + usage.get("cache_creation_input_tokens", 0),
                            "output": usage.get("output_tokens", 0),
                        }
                    }
                    break  # 답은 다 받았다. 프로세스 뒤처리를 기다리지 않는다
        if not finished:
            yield {"error": "답을 받지 못했습니다. 이 세션에 아직 대화가 없을 수 있습니다."}
    except TimeoutError:
        yield {"error": f"{TIMEOUT_SECONDS}초 안에 답이 오지 않아 멈췄습니다."}
    finally:
        if process.returncode is None:
            await asyncio.to_thread(system.stop_tree, process.pid)
        await process.wait()
