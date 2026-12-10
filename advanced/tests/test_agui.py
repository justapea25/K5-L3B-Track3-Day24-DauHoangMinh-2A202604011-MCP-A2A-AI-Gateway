"""Tiêu chí hoàn thành bài 2 (AG-UI): thứ tự event, state, chat theo thread, RUN_ERROR.

Chạy `solve_case` thật trên một Evidence source giả in-process (không cần mock-server),
có tiêm một lỗi 503 để thấy retry.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
from pathlib import Path

import pytest
from ag_ui.core import EventType, RunAgentInput, UserMessage
from ag_ui.encoder import EventEncoder
from agui_app.runner import InvestigationRunner

from student_agent.resilience import ResilientGateway

REPO = Path(__file__).resolve().parents[2]
CASE_ID = "L3A_MOCK_001"
ORDER = "82b564e3b8efa4e060e5c950cb6fa9ad"
CASE = {"case_id": CASE_ID, "channel": "email", "received_at": "2018-07-21T10:32:58Z",
        "customer_id": "c1", "referenced_order_ids": [ORDER],
        "customer_message": f"My order {ORDER} was canceled but I was still charged R$ 56.47."}
WORKFLOW_EVENTS = {"case_received", "task_assigned", "handoff", "verification_completed",
                   "case_finalized"}


class FakeSource:
    """Evidence source giả: đơn huỷ đã bị trừ tiền; `get_payments` lỗi 503 lần đầu."""

    DATA = {
        "get_order": ("order", {"order_id": ORDER, "order_status": "canceled",
                                "order_delivered_customer_date": None}),
        "get_refunds": ("refund", {"order_id": ORDER, "found": True, "refunds": []}),
        "get_payments": ("payment", {"order_id": ORDER, "found": True, "payments": [
            {"payment_reference": "pay_1", "authorization_id": "auth_1", "payment_sequential": 1,
             "payment_value": 56.47, "status": "captured"}]}),
        "get_policy": ("policy", {"topic": "refund"}),
    }

    def __init__(self) -> None:
        self.calls = 0
        self.failed_once = False

    async def list_tools(self) -> list[str]:
        return sorted(self.DATA)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict:
        self.calls += 1
        if tool_name == "get_payments" and not self.failed_once:
            self.failed_once = True
            raise RuntimeError("MCP tool get_payments failed: 503 service unavailable, try again")
        domain, data = self.DATA[tool_name]
        return {"schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": f"ev_MOCK_{tool_name}_{self.calls:04d}_abcdefghij",
                "result_hash": "sha256:" + "0" * 64, "domain": domain, "data": copy.deepcopy(data)}


async def _no_sleep(_: float) -> None:
    return None


def make_runner(tmp_path: Path, solver=None) -> tuple[InvestigationRunner, FakeSource]:
    source = FakeSource()

    @contextlib.asynccontextmanager
    async def factory():
        yield ResilientGateway(source, sleep=_no_sleep)

    kwargs = {"gateway_factory": factory, "trace_path": tmp_path / "agui-trace.jsonl"}
    if solver is not None:
        kwargs["solver"] = solver
    runner = InvestigationRunner(REPO, **kwargs)
    runner._cases = {CASE_ID: CASE}
    return runner, source


def run_input(thread: str, text: str, props: dict | None = None, run: str = "run_1"
              ) -> RunAgentInput:
    return RunAgentInput(thread_id=thread, run_id=run, state={}, tools=[], context=[],
                         messages=[UserMessage(id=f"m_{run}", role="user", content=text)],
                         forwarded_props=props or {})


def collect(runner: InvestigationRunner, inp: RunAgentInput) -> list:
    async def go():
        return [event async for event in runner.run(inp)]
    return asyncio.run(go())


def types(events) -> list[str]:
    return [e.type.value if hasattr(e.type, "value") else str(e.type) for e in events]


def check_ordering(events) -> None:
    t = types(events)
    assert t[0] == "RUN_STARTED"
    assert t[-1] in ("RUN_FINISHED", "RUN_ERROR")
    assert t.count("RUN_STARTED") == 1
    assert t.count("RUN_FINISHED") + t.count("RUN_ERROR") == 1
    # TEXT_MESSAGE: START → CONTENT+ → END cùng messageId
    open_msg = None
    for e in events:
        if e.type == EventType.TEXT_MESSAGE_START:
            assert open_msg is None
            open_msg, n_content = e.message_id, 0
        elif e.type == EventType.TEXT_MESSAGE_CONTENT:
            assert e.message_id == open_msg
            n_content += 1
        elif e.type == EventType.TEXT_MESSAGE_END:
            assert e.message_id == open_msg and n_content >= 1
            open_msg = None
    assert open_msg is None
    # mỗi toolCallId: START → ARGS → END → RESULT
    seq: dict[str, list[str]] = {}
    for e in events:
        if e.type.value.startswith("TOOL_CALL_"):
            seq.setdefault(e.tool_call_id, []).append(e.type.value)
    for call_id, s in seq.items():
        assert s == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"], (
            call_id, s)
    # STEP_STARTED / STEP_FINISHED khớp stepName
    open_steps: list[str] = []
    for e in events:
        if e.type == EventType.STEP_STARTED:
            open_steps.append(e.step_name)
        elif e.type == EventType.STEP_FINISHED:
            assert e.step_name in open_steps
            open_steps.remove(e.step_name)
    assert open_steps == []


def apply_patch(doc, ops):
    for op in ops:
        parts = op["path"].split("/")[1:]
        target = doc
        for key in parts[:-1]:
            target = target[int(key)] if isinstance(target, list) else target[key]
        last = parts[-1]
        if isinstance(target, list):
            if op["op"] == "add":
                target.append(op["value"]) if last == "-" else target.insert(int(last), op["value"])
            elif op["op"] == "replace":
                target[int(last)] = op["value"]
        else:
            target[last] = op["value"]
    return doc


def test_investigation_follows_ordering_rules(tmp_path: Path) -> None:
    runner, source = make_runner(tmp_path)
    events = collect(runner, run_input("t1", f"Điều tra {CASE_ID}", {"case_id": CASE_ID}))
    check_ordering(events)
    t = types(events)
    assert t[-1] == "RUN_FINISHED"
    assert t.count("TOOL_CALL_START") == 4  # order, refunds, payments, policy
    assert {"STEP_STARTED", "STEP_FINISHED", "STATE_SNAPSHOT", "STATE_DELTA"} <= set(t)
    # TOOL_CALL_RESULT chỉ mang tóm tắt, không gửi data
    results = [json.loads(e.content) for e in events if e.type == EventType.TOOL_CALL_RESULT]
    assert all(set(r) == {"ok", "evidence_ref", "domain", "found", "attempts"} for r in results)
    assert [r["attempts"] for r in results] == [1, 1, 2, 1]  # get_payments retry một lần
    # trace demo ghi riêng, không đụng traces/trace.jsonl nộp bài
    assert (tmp_path / "agui-trace.jsonl").is_file()


def test_state_snapshot_plus_deltas_reaches_done(tmp_path: Path) -> None:
    runner, _ = make_runner(tmp_path)
    events = collect(runner, run_input("t1", CASE_ID, {"case_id": CASE_ID}))
    encoder = EventEncoder()
    state = None
    for e in events:  # áp trên đúng dạng frontend nhận qua SSE
        wire = json.loads(encoder.encode(e).removeprefix("data: ").strip())
        if wire["type"] == "STATE_SNAPSHOT":
            state = copy.deepcopy(wire["snapshot"])
        elif wire["type"] == "STATE_DELTA":
            state = apply_patch(state, wire["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE_ID
    assert state["output"]["assessment"]["primary_issue"] == "canceled_order_paid"
    assert {x["event_type"] for x in state["timeline"]} >= WORKFLOW_EVENTS
    assert any(tc["attempts"] == 2 for tc in state["tool_calls"])


def test_follow_up_question_answered_from_output_in_same_thread(tmp_path: Path) -> None:
    runner, source = make_runner(tmp_path)
    collect(runner, run_input("t1", CASE_ID, {"case_id": CASE_ID}))
    calls_before = source.calls
    events = collect(runner, run_input("t1", "hoàn bao nhiêu?", run="run_2"))
    check_ordering(events)
    text = "".join(e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT)
    assert "56.47" in text and CASE_ID in text
    assert source.calls == calls_before  # không gọi lại MCP: chỉ đọc output đã có
    assert "TOOL_CALL_START" not in types(events)
    who = collect(runner, run_input("t1", "ai chịu trách nhiệm?", run="run_3"))
    assert "platform" in "".join(e.delta for e in who if e.type == EventType.TEXT_MESSAGE_CONTENT)
    other = collect(runner, run_input("t2", "hoàn bao nhiêu?", run="run_4"))  # thread khác
    assert "Chưa có kết quả" in "".join(
        e.delta for e in other if e.type == EventType.TEXT_MESSAGE_CONTENT)


@pytest.mark.parametrize("error", [NotImplementedError("Implement the L3A workflow"),
                                   RuntimeError("boom")])
def test_solver_error_ends_with_run_error(tmp_path: Path, error: Exception) -> None:
    async def broken_solver(case, gateway, trace):
        await gateway.call("get_order", case_id=case["case_id"], order_id=ORDER)
        trace.emit(case_id=case["case_id"], event_type="task_assigned", actor="coordinator",
                   target="payment-agent", decision_code="CHECK_PAYMENTS")
        raise error

    runner, _ = make_runner(tmp_path, solver=broken_solver)
    events = collect(runner, run_input("t1", CASE_ID, {"case_id": CASE_ID}))
    check_ordering(events)
    assert types(events)[-1] == "RUN_ERROR"
    assert type(error).__name__ in events[-1].message
    assert "RUN_FINISHED" not in types(events)


def test_invalid_case_id_is_run_error(tmp_path: Path) -> None:
    runner, _ = make_runner(tmp_path)
    events = collect(runner, run_input("t1", "x", {"case_id": "../secrets"}))
    assert types(events) == ["RUN_STARTED", "RUN_ERROR"]
