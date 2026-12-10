"""Chạy `solve_case` và chuyển tiến trình thành sự kiện AG-UI, không sửa `solve_case`.

- `ObservingGateway` bọc `ResilientGateway`: mỗi lời gọi MCP → TOOL_CALL_START/ARGS/END/RESULT.
  RESULT chỉ mang tóm tắt `{evidence_ref, domain, found, attempts}`, không gửi `data`.
- `ObservingTrace` bọc `TraceWriter` (ghi `traces/agui-trace.jsonl`, KHÔNG trộn vào trace nộp
  bài): `task_assigned` → STEP_STARTED, `handoff` → STEP_FINISHED, mọi event → STATE_DELTA
  `add /timeline/-`.
- Câu hỏi tiếp theo trong cùng `threadId` được trả lời bằng luật, chỉ từ output đã có.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.fallback import emit_fallback_trace, insufficient_evidence_output
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], contextlib.AbstractAsyncContextManager[ResilientGateway]]
CASE_IN_TEXT = re.compile(r"\b[A-Z0-9][A-Z0-9]*_[A-Z0-9_-]{2,62}\b")


class _Done:
    def __init__(self, output: dict[str, Any] | None = None,
                 error: BaseException | None = None) -> None:
        self.output, self.error = output, error


class ObservingGateway:
    """Cùng interface `call()` / `try_call()` với ResilientGateway; đẩy TOOL_CALL_* vào queue."""

    def __init__(self, inner: ResilientGateway, queue: asyncio.Queue) -> None:
        self._inner, self._queue = inner, queue

    def __getattr__(self, name: str) -> Any:  # stats, forget_case, list_tools, policy...
        return getattr(self._inner, name)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id = f"tc_{uuid.uuid4().hex[:12]}"
        put = self._queue.put_nowait
        put(ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        put(ToolCallArgsEvent(tool_call_id=call_id,
                              delta=json.dumps({"case_id": case_id, **arguments})))
        put(ToolCallEndEvent(tool_call_id=call_id))
        retries_before = self._inner.stats.retries
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            summary = {"ok": False, "error": str(exc.kind), "attempts": exc.attempts}
            self._result(call_id, tool_name, summary)
            raise
        data = evidence.get("data") or {}
        summary = {"ok": True, "evidence_ref": evidence.get("evidence_ref"),
                   "domain": evidence.get("domain"), "found": data.get("found", True) is not False,
                   "attempts": 1 + self._inner.stats.retries - retries_before}
        self._result(call_id, tool_name, summary)
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, "")

    def _result(self, call_id: str, tool_name: str, summary: dict[str, Any]) -> None:
        self._queue.put_nowait(ToolCallResultEvent(
            message_id=f"msg_{uuid.uuid4().hex[:12]}", tool_call_id=call_id,
            content=json.dumps(summary), role="tool"))
        self._queue.put_nowait(StateDeltaEvent(delta=[
            {"op": "add", "path": "/tool_calls/-",
             "value": {"tool_call_id": call_id, "tool": tool_name, **summary}}]))


class ObservingTrace:
    """Ghi trace như TraceWriter rồi đẩy STEP_* và STATE_DELTA tương ứng vào queue."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue) -> None:
        self._inner, self._queue = inner, queue
        self.open_steps: list[str] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        put = self._queue.put_nowait
        if event["event_type"] == "task_assigned" and event.get("target"):
            self.open_steps.append(event["target"])
            put(StepStartedEvent(step_name=event["target"]))
        put(StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": {
            k: event.get(k) for k in ("occurred_at", "actor", "event_type", "target",
                                      "tool_name", "decision_code")}}]))
        if event["event_type"] == "handoff" and event["actor"] in self.open_steps:
            self.open_steps.remove(event["actor"])
            put(StepFinishedEvent(step_name=event["actor"]))
        return event


def answer_from_output(question: str, output: dict[str, Any] | None) -> str:
    """Trả lời câu hỏi tiếp theo CHỈ từ output đã có (luật từ khoá, không LLM, không gọi tool)."""
    if not output:
        return ("Chưa có kết quả điều tra trong cuộc trò chuyện này. "
                "Hãy chọn một case để điều tra trước.")
    q = question.lower()
    cid = output["case_id"]
    a = output["assessment"]
    fin = output["financial_resolution"]
    parties = output["root_cause_analysis"]["responsible_parties"]
    if any(k in q for k in ("chịu trách nhiệm", "responsible", "lỗi của", "ai chịu", "who")):
        if not parties:
            return f"{cid}: không có bên nào chịu trách nhiệm ({a['primary_issue']})."
        return f"{cid}: bên chịu trách nhiệm là " + ", ".join(
            f"{p['party_type']}" + (f" ({p['party_id']})" if p.get("party_id") else "")
            for p in parties) + "."
    if any(k in q for k in ("hoàn", "refund", "bao nhiêu", "tiền", "amount", "how much")):
        lines = "; ".join(f"{x['reason_code']} {x['amount_brl']:.2f} BRL → {x['entity_id']}"
                          for x in fin["refund_lines"])
        return (f"{cid}: đề xuất hoàn {fin['recommended_refund_brl']:.2f} BRL"
                + (f" ({lines})." if lines else " (không có dòng hoàn tiền)."))
    if any(k in q for k in ("bằng chứng", "evidence", "ref", "chứng cứ")):
        return f"{cid}: {len(output['evidence_refs'])} evidence_ref: " + ", ".join(
            output["evidence_refs"]) + "."
    if any(k in q for k in ("xung đột", "conflict", "lệch")):
        conflicts = output["data_conflicts"]
        if not conflicts:
            return f"{cid}: không có xung đột nguồn dữ liệu."
        return f"{cid}: " + "; ".join(
            f"{c['field']} lệch giữa {' và '.join(c['sources'])}, chọn {c['selected_source']} "
            f"({c['resolution_code']})" for c in conflicts) + "."
    causes = ", ".join(c["cause_code"] for c in output["root_cause_analysis"]["ranked_causes"])
    return (f"{cid}: kết luận {a['primary_issue']} ({a['case_status']}, confidence "
            f"{a['confidence']}); nguyên nhân: {causes}; hoàn {fin['recommended_refund_brl']:.2f} "
            f"BRL; hành động: {', '.join(output['resolution_actions']) or 'không'}.")


def _last_user_text(run_input: RunAgentInput) -> str:
    for message in reversed(run_input.messages or []):
        if getattr(message, "role", None) == "user":
            content = getattr(message, "content", "")
            return content if isinstance(content, str) else json.dumps(content)
    return ""


class InvestigationRunner:
    def __init__(self, root: Path, *, solver: Solver = solve_case,
                 gateway_factory: GatewayFactory | None = None,
                 trace_path: Path | None = None) -> None:
        self.root = root
        self.solver = solver
        self.contracts = Contracts(root / "contracts" / "schemas")
        self.trace_path = trace_path or root / "traces" / "agui-trace.jsonl"
        self.gateway_factory = gateway_factory or self._real_gateway
        self.threads: dict[str, dict[str, Any]] = {}
        self._cases: dict[str, dict[str, Any]] | None = None

    @contextlib.asynccontextmanager
    async def _real_gateway(self) -> AsyncIterator[ResilientGateway]:
        settings = Settings.load(self.root)
        async with connect_gateway(settings.mcp_endpoint, settings.team_api_key,
                                   self.contracts) as raw:
            yield ResilientGateway(raw)

    def cases(self) -> dict[str, dict[str, Any]]:
        if self._cases is None:
            self._cases = load_case_set(self.root).cases
        return self._cases

    async def run(self, run_input: RunAgentInput) -> AsyncIterator[BaseEvent]:
        thread_id, run_id = run_input.thread_id, run_input.run_id
        yield RunStartedEvent(thread_id=thread_id, run_id=run_id)
        props = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
        text = _last_user_text(run_input)
        case_id = props.get("case_id")
        if not case_id:
            match = CASE_IN_TEXT.search(text)
            case_id = match.group(0) if match else None
        if case_id:
            async for event in self._investigate(thread_id, run_id, case_id):
                yield event
            return
        answer = answer_from_output(text, self.threads.get(thread_id, {}).get("output"))
        for event in _text_message(answer):
            yield event
        yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)

    async def _investigate(self, thread_id: str, run_id: str, case_id: str
                           ) -> AsyncIterator[BaseEvent]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            yield RunErrorEvent(message=f"invalid case_id {case_id!r}", code="INVALID_CASE_ID")
            return
        try:
            case = self.cases()[case_id]
        except (KeyError, FileNotFoundError, ValueError) as exc:
            yield RunErrorEvent(message=f"unknown case {case_id}: {exc}", code="UNKNOWN_CASE")
            return

        yield StateSnapshotEvent(snapshot={"status": "running", "case_id": case_id,
                                           "timeline": [], "tool_calls": [], "output": None})
        queue: asyncio.Queue = asyncio.Queue()
        trace = ObservingTrace(TraceWriter(self.trace_path, self.contracts), queue)
        task = asyncio.create_task(self._solve(case, trace, queue))
        try:
            while True:
                item = await queue.get()
                if isinstance(item, _Done):
                    break
                yield item
            for step in reversed(trace.open_steps):  # agent chưa handoff (lỗi giữa chừng)
                yield StepFinishedEvent(step_name=step)
            trace.open_steps.clear()
            if item.error is not None:
                yield StateDeltaEvent(delta=[{"op": "replace", "path": "/status",
                                              "value": "error"}])
                yield RunErrorEvent(message=f"solve_case failed: {type(item.error).__name__}: "
                                            f"{item.error}", code=type(item.error).__name__)
                return
            output = item.output
            self.threads[thread_id] = {"case_id": case_id, "output": output}
            yield StateDeltaEvent(delta=[{"op": "replace", "path": "/output", "value": output},
                                         {"op": "replace", "path": "/status", "value": "done"}])
            for event in _text_message(answer_from_output("", output)):
                yield event
            yield RunFinishedEvent(thread_id=thread_id, run_id=run_id,
                                   result={"case_id": case_id})
        finally:
            if not task.done():  # client đóng tab giữa chừng: huỷ lần điều tra
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _solve(self, case: dict[str, Any], trace: ObservingTrace,
                     queue: asyncio.Queue) -> None:
        cid = case["case_id"]
        try:
            async with self.gateway_factory() as resilient:
                gateway = ObservingGateway(resilient, queue)
                trace.emit(case_id=cid, event_type="case_received", actor="coordinator")
                try:
                    output = await self.solver(case, gateway, trace)
                except GatewayError as exc:  # giống CLI: không đoán, ghi fallback
                    output = insufficient_evidence_output(cid, reason=f"TOOL_{exc.kind}")
                    emit_fallback_trace(trace, cid, f"TOOL_{exc.kind}")
                finally:
                    resilient.forget_case(cid)
                self.contracts.validate_output(output, f"agui output {cid}")
                trace.emit(case_id=cid, event_type="case_finalized", actor="coordinator")
            queue.put_nowait(_Done(output=output))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # gồm NotImplementedError: phải thành RUN_ERROR
            queue.put_nowait(_Done(error=exc))


def _text_message(text: str) -> list[BaseEvent]:
    message_id = f"msg_{uuid.uuid4().hex[:12]}"
    chunks = [text[i:i + 80] for i in range(0, len(text), 80)] or [" "]
    return [TextMessageStartEvent(message_id=message_id, role="assistant"),
            *(TextMessageContentEvent(message_id=message_id, delta=c) for c in chunks),
            TextMessageEndEvent(message_id=message_id)]
