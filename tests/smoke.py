"""켜져 있는 totalsession(-b)에서 진짜 Claude Code 화면이 나오는지 본다. 로그인은 필요 없다.

uv run python tests/smoke.py [포트]
"""

import asyncio
import re
import sys

from aiohttp import ClientSession

from totalsession import background


async def main(port: int) -> None:
    token = background.running(port)
    assert token, "totalsession이 켜져 있지 않습니다"
    cookies = {f"deck_{port}": token}
    async with ClientSession(f"http://127.0.0.1:{port}", cookies=cookies) as client:
        response = await client.post("/api/panes", json={})
        assert response.status == 200, await response.text()
        pane = (await response.json())["id"]
        seen = b""
        try:
            async with asyncio.timeout(40), client.ws_connect(f"/ws/panes/{pane}") as socket:
                await socket.send_json({"rows": 40, "cols": 120})
                while b"Claude" not in seen:
                    seen += (await socket.receive()).data
        finally:
            text = re.sub(rb"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\))", b" ", seen)
            print(ascii(b" ".join(text.split()).decode(errors="replace"))[:600])
            await client.delete(f"/api/panes/{pane}")
    print("OK")


asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 8765))
