"""Claude Code가 부르는 작은 알림이. 세션 상태를 totalsession 서버에 전한다.

표준출력에 아무것도 쓰지 않는다. (SessionStart 훅의 출력은 대화에 섞이기 때문)
실패해도 조용히 끝나서 Claude 작업을 방해하지 않는다.
"""

import json
import os
import sys
import urllib.request


def main() -> None:
    try:
        data = json.load(sys.stdin.buffer)  # Windows의 기본 글자 형식은 UTF-8이 아니다
        body = {
            key: data.get(key)
            for key in ("hook_event_name", "session_id", "transcript_path", "notification_type")
        }
        request = urllib.request.Request(
            os.environ["DECK_HOOK_URL"],
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "X-Deck-Token": os.environ["DECK_HOOK_TOKEN"],
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(request, timeout=2).close()
    except Exception:
        pass


if __name__ == "__main__":
    main()
