"""왼쪽 목록과 폴더 고르기에 쓰는 정보를 읽는다. 고치는 일은 새 폴더 만들기 하나뿐이다.

대화 기록 파일의 형식은 Claude Code 내부용이라 바뀔 수 있다.
그래서 모르는 내용은 건너뛰고, 제목을 못 찾아도 목록에는 나오게 한다.
"""

import json
import os
import stat
import subprocess
from pathlib import Path

from . import system

HEAD_BYTES = 64 * 1024
TAIL_BYTES = 256 * 1024
# 앞에 있을수록 먼저 쓴다: 사용자가 붙인 이름, 자동 제목, 마지막 질문
TITLE_FIELDS = (("custom-title", "customTitle"), ("ai-title", "aiTitle"), ("last-prompt", "lastPrompt"))


def _rows(data: bytes):
    for line in data.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # 잘린 첫 줄이나 쓰는 중인 마지막 줄
        if isinstance(row, dict):
            yield row


def _tail(path: Path) -> bytes:
    with path.open("rb") as file:
        file.seek(max(0, path.stat().st_size - TAIL_BYTES))
        return file.read()


def title(path: Path) -> str:
    """대화 제목. 파일이 아주 커도 끝부분만 읽는다."""
    found = {}
    try:
        for row in _rows(_tail(path)):
            for kind, field in TITLE_FIELDS:
                if row.get("type") == kind and isinstance(row.get(field), str):
                    found[kind] = row[field]
    except OSError:
        return ""
    text = next((found[kind] for kind, _ in TITLE_FIELDS if found.get(kind)), "")
    return " ".join(text.split())[:120]


def _cwd(path: Path) -> str:
    with path.open("rb") as file:
        for row in _rows(file.read(HEAD_BYTES)):
            if isinstance(row.get("cwd"), str):
                return row["cwd"]
    return ""


def past_sessions() -> list[dict]:
    """이 컴퓨터에 저장된 모든 대화. 최근 것이 먼저 온다."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    found = []
    for path in config.glob("projects/*/*.jsonl"):
        try:
            cwd = _cwd(path)
            modified = path.stat().st_mtime
        except OSError:
            continue
        if cwd:  # 폴더가 없는 기록은 실제 대화가 아니다
            found.append(
                {"id": path.stem, "cwd": cwd, "title": title(path), "modified": modified}
            )
    return sorted(found, key=lambda session: session["modified"], reverse=True)


def active(claude: list[str], env: dict) -> dict[str, dict]:
    """지금 이 컴퓨터에서 켜져 있는 모든 대화. 번호로 찾는다."""
    try:
        result = subprocess.run(
            [*claude, "agents", "--json"],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            creationflags=system.NO_WINDOW,
        )  # fmt: skip
        return {row["sessionId"]: row for row in json.loads(result.stdout) if row.get("sessionId")}
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError):
        return {}


def _hidden(entry: os.DirEntry) -> bool:
    if entry.name.startswith("."):
        return True
    return system.WINDOWS and bool(
        entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN
    )


def folders(path: Path) -> dict:
    """폴더 하나와 그 안의 폴더들. 숨은 폴더는 뺀다."""
    names = []
    with os.scandir(path) as entries:
        for entry in entries:
            try:
                if entry.is_dir() and not _hidden(entry):
                    names.append(entry.name)
            except OSError:
                continue
    return {
        "path": str(path),
        "parent": None if path.parent == path else str(path.parent),
        "home": str(Path.home()),
        # Windows는 드라이브마다 맨 위가 따로라서, 맨 위에서는 다른 드라이브로 갈 수 있게 한다
        "drives": os.listdrives() if system.WINDOWS and path.parent == path else [],
        "folders": sorted(names, key=str.casefold),
    }


def make_folder(parent: Path, name: str) -> Path:
    """parent 바로 안에 폴더 하나를 만든다. 이미 있으면 건드리지 않고 오류를 낸다."""
    name = name.strip()
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise ValueError("폴더 이름을 써 주세요. / 는 쓸 수 없습니다.")
    # "C:이름"이나 "..\이름"은 다른 곳을 가리키고, 끝의 점은 Windows가 몰래 지운다
    if system.WINDOWS and (set(name) & set('\\:*?"<>|') or name.endswith(".")):
        raise ValueError('폴더 이름에 \\ : * ? " < > | 를 쓰거나 점으로 끝낼 수 없습니다.')
    if len(name) > 255:
        raise ValueError("폴더 이름이 너무 깁니다.")
    path = parent / name
    path.mkdir()
    return path
