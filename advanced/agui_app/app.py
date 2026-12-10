"""Web app AG-UI: POST /agent nhận RunAgentInput, trả SSE; GET / là giao diện hai khung.

    day24 mock-server --fault-rate 0.05          # terminal 1 (Evidence Gateway)
    cd advanced && python -m agui_app.app --root .. --port 8767
    # mở http://127.0.0.1:8767/
"""

from __future__ import annotations

import argparse
from pathlib import Path

from ag_ui.core import RunAgentInput, RunErrorEvent
from ag_ui.encoder import EventEncoder
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from .runner import InvestigationRunner

INDEX_HTML = Path(__file__).with_name("index.html")


def create_app(root: Path, runner: InvestigationRunner | None = None) -> Starlette:
    runner = runner or InvestigationRunner(root)

    async def index(request: Request) -> HTMLResponse:
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))

    async def cases(request: Request) -> JSONResponse:
        return JSONResponse(sorted(runner.cases()))

    async def agent(request: Request) -> StreamingResponse | JSONResponse:
        try:
            run_input = RunAgentInput.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        encoder = EventEncoder(accept=request.headers.get("accept"))

        async def stream():
            try:
                async for event in runner.run(run_input):
                    yield encoder.encode(event)
            except Exception as exc:  # không để stream treo
                yield encoder.encode(RunErrorEvent(message=str(exc), code=type(exc).__name__))

        return StreamingResponse(stream(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-cache"})

    return Starlette(routes=[Route("/", index), Route("/api/cases", cases),
                             Route("/agent", agent, methods=["POST"])])


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="AG-UI investigation timeline + chat")
    parser.add_argument("--root", default="..", help="repo root (inputs/, contracts/, .env)")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()
    uvicorn.run(create_app(Path(args.root).resolve()), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
