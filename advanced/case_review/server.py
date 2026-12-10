"""MCP server `case-review`: người vận hành duyệt kết quả agent trước khi nộp (MCP Apps).

- Chỉ ĐỌC `outputs/` và `traces/trace.jsonl`. Không gọi Evidence Gateway, không tạo/sửa `ev_...`.
- Ghi duy nhất vào `review/flags.jsonl` (qua `flag_case`), không bao giờ sửa `outputs/`.

Chạy cho một host MCP Apps thật (streamable HTTP):

    python -m case_review.server --root . --port 8765     # từ thư mục advanced/
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UNLINKED = "không liên kết"
HTML_PATH = Path(__file__).with_name("review.html")


class ReviewError(ToolError):
    """Lỗi đầu vào: trả về host như tool error có thông báo rõ (is_error=True)."""


class ReviewStore:
    """Đọc output/trace của một lần chạy; ghi flag idempotent."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.outputs = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = self.root / "review" / "flags.jsonl"

    # --- kiểm tra đầu vào -------------------------------------------------------------------
    @staticmethod
    def check_case_id(case_id: str) -> str:
        if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
            raise ReviewError(f"invalid case_id {case_id!r}")
        return case_id

    @staticmethod
    def check_reason(reason_code: str) -> str:
        if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ReviewError(
                f"invalid reason_code {reason_code!r}: expected ^[A-Z][A-Z0-9_]{{2,79}}$")
        return reason_code

    # --- đọc ---------------------------------------------------------------------------------
    def case_ids(self) -> list[str]:
        if not self.outputs.is_dir():
            return []
        return sorted(p.stem for p in self.outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def output(self, case_id: str) -> dict[str, Any]:
        self.check_case_id(case_id)
        path = (self.outputs / f"{case_id}.json").resolve()
        if path.parent != self.outputs.resolve() or not path.is_file():
            raise ReviewError(f"no output for case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def trace(self, case_id: str) -> list[dict[str, Any]]:
        self.check_case_id(case_id)
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("case_id") == case_id:
                    events.append(event)
        return events

    def review(self, case_id: str) -> dict[str, Any]:
        output = self.output(case_id)
        events = self.trace(case_id)
        consumed_by: dict[str, list[str]] = {}
        for event in events:
            if event.get("event_type") == "tool_result_consumed":
                for ref in event.get("evidence_refs") or []:
                    consumed_by.setdefault(ref, []).append(
                        f"{event.get('actor')}:{event.get('tool_name') or '?'}")
        evidence = []
        for ref in output.get("evidence_refs", []):
            agents = list(dict.fromkeys(consumed_by.get(ref, [])))
            evidence.append({"evidence_ref": ref, "linked": bool(agents),
                             "consumed_by": agents or [UNLINKED]})
        timeline = [
            {"occurred_at": e.get("occurred_at"), "actor": e.get("actor"),
             "event_type": e.get("event_type"), "decision_code": e.get("decision_code"),
             "target": e.get("target"), "tool_name": e.get("tool_name")}
            for e in events
        ]
        fin = output.get("financial_resolution", {})
        return {
            "case_id": case_id,
            "assessment": output.get("assessment", {}),
            "recommended_refund_brl": fin.get("recommended_refund_brl", 0),
            "refund_lines": fin.get("refund_lines", []),
            "responsible_parties": output.get("root_cause_analysis", {}).get(
                "responsible_parties", []),
            "data_conflicts": output.get("data_conflicts", []),
            "resolution_actions": output.get("resolution_actions", []),
            "timeline": timeline,
            "evidence": evidence,
            "unlinked_refs": [e["evidence_ref"] for e in evidence if not e["linked"]],
            "flags": [f for f in self.flags() if f["case_id"] == case_id],
        }

    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        text = self.flags_path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()
                if line.strip()]

    # --- ghi ---------------------------------------------------------------------------------
    def flag(self, case_id: str, reason_code: str) -> dict[str, Any]:
        self.check_case_id(case_id)
        self.check_reason(reason_code)
        self.output(case_id)  # chỉ cho flag case có output thật
        for existing in self.flags():
            if existing["case_id"] == case_id and existing["reason_code"] == reason_code:
                return {**existing, "created": False}  # idempotent: không ghi dòng thứ hai
        record = {"case_id": case_id, "reason_code": reason_code,
                  "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}
        self.flags_path.parent.mkdir(parents=True, exist_ok=True)
        with self.flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return {**record, "created": True}


def _summary_text(review: dict[str, Any]) -> str:
    a = review["assessment"]
    parties = ", ".join(f"{p['party_type']}:{p.get('party_id') or '-'}"
                        for p in review["responsible_parties"]) or "none"
    lines = [
        f"Case {review['case_id']}: {a.get('primary_issue')} / {a.get('case_status')} "
        f"(confidence {a.get('confidence')})",
        f"Refund: {review['recommended_refund_brl']} BRL in {len(review['refund_lines'])} line(s)",
        f"Responsible: {parties}",
        f"Data conflicts: {len(review['data_conflicts'])}",
        f"Trace events: {len(review['timeline'])}; evidence refs: {len(review['evidence'])}, "
        f"unlinked: {len(review['unlinked_refs'])}",
    ]
    if review["unlinked_refs"]:
        lines.append("Unlinked refs (no tool_result_consumed): "
                     + ", ".join(review["unlinked_refs"]))
    return "\n".join(lines)


def build_server(root: Path) -> MCPServer:
    store = ReviewStore(root)
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, name="review_case",
               description="Show an agent's case result, its trace timeline and which agent "
                           "consumed each evidence_ref. Read-only.")
    def review_case(case_id: str) -> CallToolResult:
        review = store.review(case_id)
        return CallToolResult(content=[TextContent(type="text", text=_summary_text(review))],
                              structured_content=review)

    @apps.tool(resource_uri=UI_URI, visibility=["app"], name="flag_case",
               description="Mark a case for human re-review (UI only). Idempotent per "
                           "(case_id, reason_code); writes review/flags.jsonl, never outputs/.")
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        record = store.flag(case_id, reason_code)
        verb = "flagged" if record["created"] else "already flagged"
        return CallToolResult(
            content=[TextContent(type="text", text=f"{case_id} {verb} as {reason_code}")],
            structured_content=record)

    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"),
                           name="case-review", title="Case review",
                           description="Operator review screen for one case", prefers_border=True)

    server = MCPServer("case-review", extensions=[apps])

    @server.tool(name="list_cases", description="List case_ids that have an output, with issue.")
    def list_cases() -> list[dict[str, Any]]:
        rows = []
        for cid in store.case_ids():
            a = store.output(cid).get("assessment", {})
            rows.append({"case_id": cid, "primary_issue": a.get("primary_issue"),
                         "case_status": a.get("case_status"), "confidence": a.get("confidence")})
        return rows

    @server.tool(name="list_flagged", description="List cases flagged for human re-review.")
    def list_flagged() -> list[dict[str, Any]]:
        return store.flags()

    return server


def main() -> None:
    """Streamable HTTP ở http://127.0.0.1:<port>/mcp.

    `--cors-origin` cho phép host chạy trong trình duyệt (ví dụ ext-apps `basic-host` ở
    http://localhost:8080) gọi thẳng server; chỉ mở cho đúng origin được liệt kê.
    """
    import uvicorn
    from starlette.middleware.cors import CORSMiddleware

    parser = argparse.ArgumentParser(description="case-review MCP Apps server")
    parser.add_argument("--root", default=".", help="repo root containing outputs/ and traces/")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cors-origin", action="append", default=[],
                        help="browser origin allowed to call the server (repeatable)")
    args = parser.parse_args()
    app = build_server(Path(args.root)).streamable_http_app(host="127.0.0.1")
    if args.cors_origin:
        app = CORSMiddleware(app, allow_origins=args.cors_origin, allow_methods=["*"],
                             allow_headers=["*"],
                             expose_headers=["mcp-session-id", "mcp-protocol-version"])
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
