"""Host MCP Apps tối giản để demo `case-review` trong trình duyệt.

Đóng vai host (như `examples/basic-host` của ext-apps): giữ một MCP client in-process tới
server `case-review`, đọc resource `ui://case-review/review.html`, render nó trong iframe
sandbox (`allow-scripts`, không `allow-same-origin`) và chuyển JSON-RPC qua `postMessage`.
Host chỉ cho view gọi tool có `_meta.ui.visibility` chứa "app".

    cd advanced && python -m case_review.dev_host --root .. --port 8766
    # mở http://127.0.0.1:8766/?case=L3A_MOCK_021
"""

from __future__ import annotations

import argparse
import contextlib
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import UI_URI, build_server

HOST_HTML = Path(__file__).with_name("host.html")


def _dump(model: Any) -> Any:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def create_app(root: Path) -> Starlette:
    server = build_server(root)
    state: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            state["client"] = client
            state["visibility"] = {
                t.name: ((t.meta or {}).get("ui") or {}).get("visibility", ["model", "app"])
                for t in tools}
            yield

    async def index(request: Request) -> HTMLResponse:
        return HTMLResponse(HOST_HTML.read_text(encoding="utf-8"))

    async def resource(request: Request) -> JSONResponse:
        result = await state["client"].read_resource(UI_URI)
        content = result.contents[0]
        return JSONResponse({"uri": content.uri, "mimeType": content.mime_type,
                             "text": content.text})

    async def call_tool(request: Request) -> JSONResponse:
        body = await request.json()
        name, arguments = body.get("name"), body.get("arguments") or {}
        caller = body.get("caller", "app")
        allowed = state["visibility"].get(name)
        if allowed is None or caller not in allowed:
            return JSONResponse({"error": f"tool {name!r} is not visible to {caller}"},
                                status_code=403)
        result = await state["client"].call_tool(name, arguments)
        return JSONResponse(_dump(result))

    return Starlette(routes=[Route("/", index), Route("/api/resource", resource),
                             Route("/api/tools/call", call_tool, methods=["POST"])],
                     lifespan=lifespan)


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="minimal MCP Apps host for case-review")
    parser.add_argument("--root", default="..", help="repo root containing outputs/ and traces/")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    uvicorn.run(create_app(Path(args.root)), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
