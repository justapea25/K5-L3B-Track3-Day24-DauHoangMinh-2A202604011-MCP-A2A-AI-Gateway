"""Tiêu chí hoàn thành bài 1 (MCP Apps), kiểm bằng client in-process `mcp.Client`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from case_review.server import UI_URI, build_server
from mcp import Client

LINKED = "ev_MOCK_linkedlinkedlinkedlinked01"
UNLINKED = "ev_MOCK_unlinkedunlinkedunlinked02"
CASE = "L3A_MOCK_001"


def _event(event_type: str, actor: str, **extra) -> dict:
    return {"schema_version": "day24-trace-event-v1", "event_id": "evt_" + "x" * 16,
            "case_id": CASE, "event_type": event_type, "actor": actor,
            "occurred_at": "2026-12-10T08:00:00Z", **extra}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "schema_version": "day24-l3a-output-v2", "case_id": CASE,
        "assessment": {"primary_issue": "canceled_order_paid", "case_status": "action_required",
                       "confidence": 0.95},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "root_cause_analysis": {"ranked_causes": [{"cause_code": "ORDER_CANCELED", "rank": 1}],
                                "responsible_parties": [{"party_type": "platform",
                                                         "party_id": None}]},
        "evidence_refs": [LINKED, UNLINKED],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 56.47,
                                 "refund_lines": [{"reason_code": "FULL", "amount_brl": 56.47,
                                                   "entity_id": "o1"}]},
        "resolution_actions": ["REFUND_FULL_CAPTURED_AMOUNT"],
    }
    (tmp_path / "outputs" / f"{CASE}.json").write_text(json.dumps(output), encoding="utf-8")
    events = [
        _event("case_received", "coordinator"),
        _event("task_assigned", "coordinator", target="order-agent", decision_code="LOOKUP_ORDER"),
        _event("tool_result_consumed", "order-agent", tool_name="get_order",
               evidence_refs=[LINKED]),
        _event("handoff", "order-agent", target="coordinator", decision_code="ORDER_FOUND"),
        _event("verification_completed", "verifier", decision_code="PASS"),
        _event("case_finalized", "coordinator"),
        {**_event("case_received", "coordinator"), "case_id": "L3A_MOCK_002"},
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return tmp_path


def run(coro):
    return asyncio.run(coro)


def test_tools_have_ui_meta_and_app_only_flag(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    tools = run(go())
    assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(tools)
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
    assert tools["list_cases"].meta is None or "ui" not in tools["list_cases"].meta


def test_ui_resource_served_with_mcp_app_mime(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as c:
            return await c.read_resource(UI_URI)

    content = run(go()).contents[0]
    assert content.mime_type == "text/html;profile=mcp-app"
    assert "ui/initialize" in content.text
    assert "innerHTML" not in content.text  # render bằng textContent
    assert "<script src" not in content.text  # tự chứa, không CDN


def test_review_case_detects_unlinked_evidence_and_has_text(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as c:
            return await c.call_tool("review_case", {"case_id": CASE})

    result = run(go())
    assert not result.is_error
    data = result.structured_content
    assert data["unlinked_refs"] == [UNLINKED]
    by_ref = {e["evidence_ref"]: e for e in data["evidence"]}
    assert by_ref[LINKED]["consumed_by"] == ["order-agent:get_order"]
    assert by_ref[UNLINKED]["consumed_by"] == ["không liên kết"]
    assert [t["event_type"] for t in data["timeline"]][:2] == ["case_received", "task_assigned"]
    assert len(data["timeline"]) == 6  # không lẫn event của case khác
    assert data["recommended_refund_brl"] == 56.47
    text = result.content[0].text  # host không hỗ trợ Apps vẫn đọc được
    assert "canceled_order_paid" in text and UNLINKED in text


@pytest.mark.parametrize("bad", ["../secrets", "..%2Fsecrets", "l3a_mock_001", "A/B", ""])
def test_path_traversal_case_id_rejected(root: Path, bad: str) -> None:
    async def go():
        async with Client(build_server(root)) as c:
            return await c.call_tool("review_case", {"case_id": bad})

    result = run(go())
    assert result.is_error
    assert "invalid case_id" in result.content[0].text


def test_flag_case_is_idempotent_and_never_touches_outputs(root: Path) -> None:
    before = (root / "outputs" / f"{CASE}.json").read_bytes()

    async def go():
        async with Client(build_server(root)) as c:
            first = await c.call_tool("flag_case", {"case_id": CASE,
                                                    "reason_code": "WRONG_REFUND_AMOUNT"})
            second = await c.call_tool("flag_case", {"case_id": CASE,
                                                     "reason_code": "WRONG_REFUND_AMOUNT"})
            other = await c.call_tool("flag_case", {"case_id": CASE,
                                                    "reason_code": "NEEDS_HUMAN_APPROVAL"})
            flagged = await c.call_tool("list_flagged", {})
            return first, second, other, flagged

    first, second, other, flagged = run(go())
    assert first.structured_content["created"] is True
    assert second.structured_content["created"] is False
    assert other.structured_content["created"] is True
    lines = (root / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # cùng (case_id, reason_code) chỉ một dòng
    assert len(flagged.structured_content["result"]) == 2
    assert (root / "outputs" / f"{CASE}.json").read_bytes() == before


@pytest.mark.parametrize("reason", ["bad", "lower_case", "X", "../ETC", "A" * 81])
def test_flag_case_rejects_bad_reason_code(root: Path, reason: str) -> None:
    async def go():
        async with Client(build_server(root)) as c:
            return await c.call_tool("flag_case", {"case_id": CASE, "reason_code": reason})

    assert run(go()).is_error
    assert not (root / "review" / "flags.jsonl").exists()


def test_list_cases(root: Path) -> None:
    async def go():
        async with Client(build_server(root)) as c:
            return await c.call_tool("list_cases", {})

    rows = run(go()).structured_content["result"]
    assert rows == [{"case_id": CASE, "primary_issue": "canceled_order_paid",
                     "case_status": "action_required", "confidence": 0.95}]
