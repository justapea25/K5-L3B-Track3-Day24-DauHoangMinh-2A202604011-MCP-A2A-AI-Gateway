"""Multi-agent workflow điều tra khiếu nại (Day 24).

Kiến trúc (xem ARCHITECTURE.md):

    coordinator ──task_assigned──▶ order / payment / shipment / refund / policy agent
         ▲                                   │ gateway.call(...) → evidence + evidence_ref
         └──────────────handoff──────────────┘
    coordinator ──bản nháp output──▶ verifier ──verification_completed──▶ output cuối

- Coordinator không gọi tool: chỉ đọc lời khách (luật từ khoá), giao việc, ra quyết định.
- Mỗi agent chuyên trách chỉ gọi tool trong miền của mình và trả về *fact* đã tính từ evidence.
- Verifier không gọi tool: kiểm invariant, hạ cấp kết luận nếu có invariant hỏng.
- Lời khách KHÔNG phải sự thật: quyết định dựa trên evidence; lời khách chỉ chọn hướng điều tra.
- Không tự retry: ``gateway.call`` đã có idempotency + retry; lỗi không cứu được thì raise
  ``GatewayError`` và CLI ghi fallback ``insufficient_evidence``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

MONEY_EPS = 0.01  # sai số khi so tiền BRL (làm tròn 2 chữ số)

# Độ tin cậy theo mức chắc chắn của evidence.
CONF_CERTAIN = 0.95  # dữ liệu đủ, luật policy áp thẳng
CONF_CONFLICT = 0.85  # có xung đột nguồn, đã giải bằng policy data_sources
CONF_UNSUPPORTED = 0.9  # evidence nói ngược lời khách
CONF_DEGRADED = 0.6  # kết luận được nhưng còn điểm chưa chắc (ví dụ thiếu shipment)
CONF_INSUFFICIENT = 0.3  # không đủ evidence


# --------------------------------------------------------------------------------------------
# Tiện ích
# --------------------------------------------------------------------------------------------


def _ts(value: str | None) -> datetime | None:
    """Parse '2018-07-15 10:32:58' hoặc '2018-07-21T10:32:58Z'."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("T", " ").replace("Z", ""))


def _money(value: float) -> float:
    return round(float(value) + 1e-9, 2)


def _classify_claim(message: str) -> str:
    """Coordinator đọc lời khách bằng luật từ khoá → hướng điều tra (không phải kết luận)."""
    text = message.lower()
    if any(k in text for k in ("late", "promised date", "never received", "arrived",
                               "delivery", "not delivered", "hasn't arrived")):
        return "CLAIM_DELIVERY"
    if any(k in text for k in ("out of stock", "unavailable")):
        return "CLAIM_UNAVAILABLE"
    if "refund" in text and "cancel" in text:
        return "CLAIM_REFUND"
    if "cancel" in text:
        return "CLAIM_CANCELED"
    if any(k in text for k in ("charge", "charged", "payment", "amount", "paid", "twice")):
        return "CLAIM_PAYMENT"
    if "refund" in text:
        return "CLAIM_REFUND"
    return "CLAIM_UNKNOWN"


# --------------------------------------------------------------------------------------------
# Ngữ cảnh một case: gói gateway + trace, giữ evidence đã nhận
# --------------------------------------------------------------------------------------------


@dataclass
class CaseContext:
    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)  # khoá: tool[:topic]

    @property
    def cid(self) -> str:
        return self.case["case_id"]

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, **attributes: Any) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code,
                        attributes=attributes or None)

    async def fetch(self, agent: str, tool: str, key: str | None = None, **args: str
                    ) -> dict[str, Any]:
        """Agent gọi một tool qua ResilientGateway và ghi tool_result_consumed."""
        evidence = await self.gateway.call(tool, case_id=self.cid, **args)
        self.evidence[key or tool] = evidence
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[evidence["evidence_ref"]])
        return evidence

    def ref(self, key: str) -> str | None:
        ev = self.evidence.get(key)
        return ev["evidence_ref"] if ev else None


# --------------------------------------------------------------------------------------------
# Agent chuyên trách: mỗi agent chỉ gọi tool của miền mình, trả về fact
# --------------------------------------------------------------------------------------------


async def order_agent(ctx: CaseContext, order_id: str, *, with_items: bool) -> dict[str, Any]:
    """Tool: get_order, get_order_items."""
    agent = "order-agent"
    ctx.assign(agent, "LOOKUP_ORDER_ITEMS" if with_items else "LOOKUP_ORDER")
    order = (await ctx.fetch(agent, "get_order", order_id=order_id))["data"]
    facts: dict[str, Any] = {"found": order.get("found", True) is not False, "order": order}
    if not facts["found"]:
        ctx.handoff(agent, "ORDER_NOT_FOUND")
        return facts
    if with_items:
        await order_items(ctx, order_id, facts, announce=False)
    ctx.handoff(agent, "ORDER_FOUND", order_status=order.get("order_status"))
    return facts


async def order_items(ctx: CaseContext, order_id: str, facts: dict[str, Any],
                      *, announce: bool = True) -> None:
    """Order agent lấy item: tổng tiền hàng + ship, seller, shipping_limit_date muộn nhất."""
    agent = "order-agent"
    if announce:
        ctx.assign(agent, "LOOKUP_ITEMS")
    data = (await ctx.fetch(agent, "get_order_items", order_id=order_id))["data"]
    items = data.get("items", []) if data.get("found", True) is not False else []
    facts["items"] = items
    facts["items_total"] = _money(sum(i["price"] + i["freight_value"] for i in items))
    facts["freight_total"] = _money(sum(i["freight_value"] for i in items))
    facts["seller_ids"] = list(dict.fromkeys(i["seller_id"] for i in items if i.get("seller_id")))
    limits = [_ts(i.get("shipping_limit_date")) for i in items]
    facts["latest_shipping_limit"] = max((x for x in limits if x), default=None)
    if announce:
        ctx.handoff(agent, "ITEMS_FOUND" if items else "ITEMS_EMPTY", items=len(items))


async def payment_agent(ctx: CaseContext, order_id: str, expected_total: float | None
                        ) -> dict[str, Any]:
    """Tool: get_payments. So các lần capture với tiền hàng + ship."""
    agent = "payment-agent"
    ctx.assign(agent, "CHECK_PAYMENTS")
    data = (await ctx.fetch(agent, "get_payments", order_id=order_id))["data"]
    payments = data.get("payments", []) if data.get("found", True) is not False else []
    captures = [p for p in payments if p.get("status", "captured") == "captured"]
    total = _money(sum(p["payment_value"] for p in captures))

    # Trùng: cùng authorization_id VÀ cùng số tiền → các lần sau lần đầu là capture thừa.
    groups: dict[tuple[str, float], list[dict[str, Any]]] = {}
    for p in captures:
        groups.setdefault((p.get("authorization_id"), _money(p["payment_value"])), []).append(p)
    duplicates = [p for grp in groups.values() if len(grp) > 1
                  for p in sorted(grp, key=lambda x: x.get("payment_sequential", 0))[1:]]
    duplicate_total = _money(sum(p["payment_value"] for p in duplicates))

    facts: dict[str, Any] = {
        "captures": captures, "captured_total": total,
        "duplicates": duplicates, "duplicate_total": duplicate_total,
        "payment_refs": [p["payment_reference"] for p in captures],
    }
    if expected_total is None:
        code = "PAYMENTS_CAPTURED" if captures else "NO_CAPTURE"
    elif duplicates:
        code = "DUPLICATE_CAPTURE"
    elif total > expected_total + MONEY_EPS:
        code = "OVERCHARGE"
    elif len(captures) > 1 and abs(total - expected_total) <= MONEY_EPS:
        code = "VALID_SPLIT"
    elif abs(total - expected_total) <= MONEY_EPS:
        code = "AMOUNT_MATCHES"
    else:
        code = "UNDERCHARGE"
    if expected_total is not None:
        facts["overcharge"] = _money(max(0.0, total - duplicate_total - expected_total))
    facts["code"] = code
    ctx.handoff(agent, code, captures=len(captures), captured_total=total)
    return facts


async def shipment_agent(ctx: CaseContext, order_id: str, order: dict[str, Any]
                         ) -> dict[str, Any]:
    """Tool: get_shipment. Ngày giao theo hãng vận chuyển, so với ngày hẹn (theo ngày lịch)."""
    agent = "shipment-agent"
    ctx.assign(agent, "CHECK_SHIPMENT")
    data = (await ctx.fetch(agent, "get_shipment", order_id=order_id))["data"]
    found = data.get("found", True) is not False
    order_delivered = order.get("order_delivered_customer_date")
    facts: dict[str, Any] = {"found": found, "shipment": data if found else None,
                             "conflicts": []}
    if found:
        delivered = data.get("delivered_at")
        estimated = data.get("estimated_delivery_date") or order.get(
            "order_estimated_delivery_date")
        handed = data.get("handed_to_carrier_at") or order.get("order_delivered_carrier_date")
        if order_delivered and delivered and order_delivered != delivered:
            facts["conflicts"].append("delivered_at")
    else:  # không có tracking: chỉ còn bản ghi order, kém tin cậy hơn
        delivered = order_delivered
        estimated = order.get("order_estimated_delivery_date")
        handed = order.get("order_delivered_carrier_date")
    d_delivered, d_estimated = _ts(delivered), _ts(estimated)
    facts.update(delivered_at=d_delivered, estimated=d_estimated, handed=_ts(handed))
    if d_delivered is None or d_estimated is None:
        code = "NOT_DELIVERED" if d_estimated else "NO_DELIVERY_DATA"
        facts["late"] = None
    else:
        facts["late"] = d_delivered.date() > d_estimated.date()  # so NGÀY LỊCH, không so giờ
        facts["days_late"] = (d_delivered.date() - d_estimated.date()).days
        code = "LATE_DELIVERY" if facts["late"] else "ON_TIME_DELIVERY"
    if facts["conflicts"]:
        code += "_SOURCE_CONFLICT"
    facts["code"] = code
    ctx.handoff(agent, code)
    return facts


async def refund_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    """Tool: get_refunds. Trạng thái hoàn tiền và hạn xử lý so với lúc khách khiếu nại."""
    agent = "refund-agent"
    ctx.assign(agent, "CHECK_REFUNDS")
    data = (await ctx.fetch(agent, "get_refunds", order_id=order_id))["data"]
    refunds = data.get("refunds", []) if data.get("found", True) is not False else []
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    received = _ts(ctx.case.get("received_at"))
    facts: dict[str, Any] = {"refunds": refunds, "failed": failed, "pending": pending}
    if failed:
        code = "REFUND_FAILED"
    elif pending:
        overdue = [r for r in pending
                   if received and _ts(r.get("expected_by")) and received > _ts(r["expected_by"])]
        facts["overdue"] = overdue
        code = "REFUND_PENDING_OVERDUE" if overdue else "REFUND_PENDING_WITHIN_SLA"
    elif refunds:
        code = "REFUND_OTHER_STATUS"
    else:
        code = "NO_REFUND"
    facts["code"] = code
    ctx.handoff(agent, code, refunds=len(refunds))
    return facts


async def policy_agent(ctx: CaseContext, topic: str, rule: str) -> dict[str, Any]:
    """Tool: get_policy(topic). Trả luật nghiệp vụ; ghi policy_decided cho luật được áp."""
    agent = "policy-agent"
    ctx.assign(agent, f"LOOKUP_POLICY_{topic.upper()}")
    evidence = await ctx.fetch(agent, "get_policy", key=f"policy:{topic}", topic=topic)
    ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor=agent,
                   decision_code=rule, evidence_refs=[evidence["evidence_ref"]])
    ctx.handoff(agent, rule)
    return evidence["data"]


# --------------------------------------------------------------------------------------------
# Ghép output
# --------------------------------------------------------------------------------------------


@dataclass
class Draft:
    issue: str
    status: str
    confidence: float
    causes: list[str]
    parties: list[tuple[str, str | None]] = field(default_factory=list)
    refund_lines: list[tuple[str, float, str | None]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    cite: list[str] = field(default_factory=list)  # khoá evidence trong ctx.evidence
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    entities: dict[str, list[str]] = field(default_factory=dict)


def _build_output(ctx: CaseContext, d: Draft) -> dict[str, Any]:
    refs = [r for r in (ctx.ref(k) for k in d.cite) if r]
    lines = [{"reason_code": code, "amount_brl": _money(amount), "entity_id": entity}
             for code, amount, entity in d.refund_lines]
    entities = {k: list(dict.fromkeys(d.entities.get(k, [])))
                for k in ("order_ids", "item_ids", "seller_ids", "payment_references",
                          "shipment_ids")}
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": ctx.cid,
        "assessment": {"primary_issue": d.issue, "case_status": d.status,
                       "confidence": d.confidence},
        "affected_entities": entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": c, "rank": i + 1} for i, c in enumerate(d.causes)],
            "responsible_parties": [{"party_type": t, "party_id": pid} for t, pid in d.parties],
        },
        "evidence_refs": list(dict.fromkeys(refs)),
        "data_conflicts": d.conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(line["amount_brl"] for line in lines)),
            "refund_lines": lines,
        },
        "resolution_actions": list(dict.fromkeys(d.actions)),
    }


# --------------------------------------------------------------------------------------------
# Verifier: không gọi tool, chỉ kiểm invariant; hỏng thì hạ cấp
# --------------------------------------------------------------------------------------------


def verifier(ctx: CaseContext, output: dict[str, Any]) -> dict[str, Any]:
    received = {ev["evidence_ref"] for ev in ctx.evidence.values()}
    fin = output["financial_resolution"]
    assessment = output["assessment"]
    problems: list[str] = []

    lines_total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(lines_total - fin["recommended_refund_brl"]) > MONEY_EPS:
        problems.append("REFUND_LINES_MISMATCH")
    if not set(output["evidence_refs"]) <= received:
        problems.append("UNKNOWN_EVIDENCE_REF")
    if not output["evidence_refs"]:
        problems.append("NO_EVIDENCE")
    if assessment["case_status"] == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if assessment["primary_issue"] == "insufficient_evidence" and (
            fin["recommended_refund_brl"] > 0 or assessment["confidence"] > 0.5):
        problems.append("INSUFFICIENT_BUT_CONFIDENT")
    if not 0 <= assessment["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    order_ids = set(ctx.case.get("referenced_order_ids", []))
    if not set(output["affected_entities"]["order_ids"]) <= order_ids:
        problems.append("ENTITY_NOT_IN_CASE")

    if problems:
        # Hạ cấp, không "sửa cho đẹp": giữ evidence thật, bỏ tiền hoàn, chuyển người xem.
        output["assessment"] = {"primary_issue": "insufficient_evidence",
                                "case_status": "needs_investigation",
                                "confidence": CONF_INSUFFICIENT}
        output["evidence_refs"] = [r for r in output["evidence_refs"] if r in received]
        output["financial_resolution"] = {"currency": "BRL", "recommended_refund_brl": 0,
                                          "refund_lines": []}
        output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        decision = "DOWNGRADED_" + problems[0]
    else:
        decision = "PASS"
    ctx.trace.emit(case_id=ctx.cid, event_type="verification_completed", actor="verifier",
                   decision_code=decision[:80], evidence_refs=output["evidence_refs"][:20] or None,
                   attributes={"checks_failed": len(problems)})
    return output


# --------------------------------------------------------------------------------------------
# Coordinator
# --------------------------------------------------------------------------------------------


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ctx = CaseContext(case, gateway, trace)
    claim = _classify_claim(case.get("customer_message", ""))
    order_ids = case.get("referenced_order_ids") or []

    if not order_ids:  # không có id để tra cứu: không đoán
        draft = Draft("insufficient_evidence", "needs_investigation", CONF_INSUFFICIENT,
                      ["NO_ORDER_REFERENCED"], [("unknown", None)],
                      actions=["REQUEST_ORDER_ID_FROM_CUSTOMER"])
        return verifier(ctx, _build_output(ctx, draft))

    order_id = order_ids[0]
    facts = await order_agent(ctx, order_id, with_items=False)
    if not facts["found"]:
        draft = _insufficient(order_id, "ORDER_NOT_FOUND")
    else:
        # Trạng thái đơn (evidence) quyết định hướng trước; lời khách chỉ chọn nhánh còn lại.
        status = facts["order"].get("order_status")
        if status in ("canceled", "unavailable"):
            draft = await _resolve_not_fulfilled(ctx, order_id, facts, status)
        elif claim == "CLAIM_DELIVERY":
            draft = await _resolve_delivery(ctx, order_id, facts)
        elif claim == "CLAIM_REFUND":
            draft = await _resolve_refund_claim(ctx, order_id, facts)
        else:
            draft = await _resolve_payment(ctx, order_id, facts)

    draft.entities.setdefault("order_ids", [order_id])
    if "get_order" not in draft.cite:
        draft.cite.insert(0, "get_order")
    output = _build_output(ctx, draft)
    return verifier(ctx, output)


def _insufficient(order_id: str, cause: str) -> Draft:
    return Draft("insufficient_evidence", "needs_investigation", CONF_INSUFFICIENT, [cause],
                 [("unknown", None)], actions=["ESCALATE_TO_MANUAL_REVIEW"],
                 cite=["get_order"], entities={"order_ids": [order_id]})


async def _resolve_not_fulfilled(ctx: CaseContext, order_id: str, facts: dict[str, Any],
                                 status: str) -> Draft:
    """Đơn huỷ / hết hàng: xem refund trước; chưa có refund thì xem tiền đã trừ."""
    refund = await refund_agent(ctx, order_id)
    if refund["code"] != "NO_REFUND":
        return await _refund_draft(ctx, order_id, refund)

    unavailable = status == "unavailable"
    if unavailable:
        await order_items(ctx, order_id, facts)
    pay = await payment_agent(ctx, order_id, expected_total=None)
    if pay["captured_total"] <= 0:
        return Draft("unsupported_claim", "no_action", CONF_UNSUPPORTED,
                     ["NO_CAPTURE_FOUND"], [], actions=["SHARE_EVIDENCE_WITH_CUSTOMER"],
                     cite=["get_order", "get_payments"],
                     entities={"order_ids": [order_id]})

    await policy_agent(ctx, "refund", "FULL_REFUND_OF_CAPTURED_AMOUNT")
    issue = "unavailable_order_paid" if unavailable else "canceled_order_paid"
    cause = "ITEM_UNAVAILABLE_AFTER_CAPTURE" if unavailable else "ORDER_CANCELED_AFTER_CAPTURE"
    reason = "UNAVAILABLE_ORDER_FULL_REFUND" if unavailable else "CANCELED_ORDER_FULL_REFUND"
    if unavailable:
        sellers = facts.get("seller_ids") or [None]
        parties = [("seller", s) for s in sellers]
    else:
        parties = [("platform", None)]
    cite = ["get_order", "get_payments", "policy:refund"]
    entities = {"order_ids": [order_id], "payment_references": pay["payment_refs"]}
    if unavailable:
        cite.insert(1, "get_order_items")
        entities["item_ids"] = [i["item_id"] for i in facts.get("items", [])]
        entities["seller_ids"] = facts.get("seller_ids", [])
    return Draft(issue, "action_required", CONF_CERTAIN, [cause], parties,
                 refund_lines=[(reason, pay["captured_total"], order_id)],
                 actions=["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"],
                 cite=cite, entities=entities)


async def _refund_draft(ctx: CaseContext, order_id: str, refund: dict[str, Any]) -> Draft:
    if refund["code"] == "REFUND_FAILED":
        await policy_agent(ctx, "refund_sla", "REISSUE_FAILED_REFUND")
        lines = [("REFUND_REISSUE", r["amount"], r["refund_id"]) for r in refund["failed"]]
        reasons = list(dict.fromkeys(r.get("failure_reason") for r in refund["failed"]))
        causes = ["REFUND_FAILED_AT_PAYMENT_PROVIDER"] + [
            f"FAILURE_{str(x).upper()}" for x in reasons if x][:4]
        return Draft("refund_failed", "action_required", CONF_CERTAIN, causes,
                     [("payment_provider", None)], refund_lines=lines,
                     actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
                     cite=["get_order", "get_refunds", "policy:refund_sla"],
                     entities={"order_ids": [order_id], "payment_references": [
                         r["payment_reference"] for r in refund["failed"]
                         if r.get("payment_reference")]})
    if refund["code"].startswith("REFUND_PENDING"):
        overdue = refund["code"] == "REFUND_PENDING_OVERDUE"
        await policy_agent(ctx, "refund_sla",
                           "PENDING_PAST_SLA" if overdue else "PENDING_WITHIN_SLA_NO_NEW_REFUND")
        refs = [r["payment_reference"] for r in refund["pending"] if r.get("payment_reference")]
        if overdue:  # luật không nói gì cho trường hợp quá hạn: không đoán, chuyển người xem
            return Draft("refund_pending", "needs_investigation", CONF_DEGRADED,
                         ["REFUND_PENDING_PAST_SLA"], [("platform", None)],
                         actions=["ESCALATE_OVERDUE_REFUND"],
                         cite=["get_order", "get_refunds", "policy:refund_sla"],
                         entities={"order_ids": [order_id], "payment_references": refs})
        return Draft("refund_pending", "no_action", CONF_CERTAIN,
                     ["REFUND_IN_PROGRESS_WITHIN_SLA"], [],
                     actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"],
                     cite=["get_order", "get_refunds", "policy:refund_sla"],
                     entities={"order_ids": [order_id], "payment_references": refs})
    return Draft("insufficient_evidence", "needs_investigation", CONF_INSUFFICIENT,
                 ["REFUND_STATUS_UNCLEAR"], [("unknown", None)],
                 actions=["ESCALATE_TO_MANUAL_REVIEW"], cite=["get_order", "get_refunds"],
                 entities={"order_ids": [order_id]})


async def _resolve_refund_claim(ctx: CaseContext, order_id: str, facts: dict[str, Any]
                                ) -> Draft:
    """Khách hỏi refund trên đơn chưa huỷ: có refund record thì xử lý, không thì xem payment."""
    refund = await refund_agent(ctx, order_id)
    if refund["code"] != "NO_REFUND":
        return await _refund_draft(ctx, order_id, refund)
    return await _resolve_payment(ctx, order_id, facts)


async def _resolve_payment(ctx: CaseContext, order_id: str, facts: dict[str, Any]) -> Draft:
    """Trùng / thu thừa / trả nhiều phần hợp lệ: so tổng capture với tiền hàng + ship."""
    await order_items(ctx, order_id, facts)
    if not facts["items"]:
        return Draft("insufficient_evidence", "needs_investigation", CONF_INSUFFICIENT,
                     ["ORDER_ITEMS_MISSING"], [("unknown", None)],
                     actions=["ESCALATE_TO_MANUAL_REVIEW"],
                     cite=["get_order", "get_order_items"], entities={"order_ids": [order_id]})
    pay = await payment_agent(ctx, order_id, expected_total=facts["items_total"])
    entities = {"order_ids": [order_id],
                "item_ids": [i["item_id"] for i in facts["items"]],
                "seller_ids": facts["seller_ids"],
                "payment_references": pay["payment_refs"]}
    cite = ["get_order", "get_order_items", "get_payments", "policy:payments"]
    code = pay["code"]

    if code == "DUPLICATE_CAPTURE":
        await policy_agent(ctx, "payments", "REFUND_DUPLICATE_CAPTURE")
        lines = [("DUPLICATE_CAPTURE_REFUND", p["payment_value"], p["payment_reference"])
                 for p in pay["duplicates"]]
        causes = ["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"]
        if pay["overcharge"] > MONEY_EPS:
            lines.append(("OVERCHARGE_DIFFERENCE", pay["overcharge"], order_id))
            causes.append("CAPTURED_ABOVE_ORDER_TOTAL")
        entities["payment_references"] = [p["payment_reference"] for p in pay["duplicates"]]
        return Draft("duplicate_charge", "action_required", CONF_CERTAIN, causes,
                     [("payment_provider", None)], refund_lines=lines,
                     actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
                     cite=cite, entities=entities)
    if code == "OVERCHARGE":
        await policy_agent(ctx, "payments", "REFUND_OVERCHARGE_DIFFERENCE")
        entity = pay["payment_refs"][0] if len(pay["payment_refs"]) == 1 else order_id
        return Draft("payment_mismatch", "action_required", CONF_CERTAIN,
                     ["CAPTURED_ABOVE_ORDER_TOTAL"], [("platform", None)],
                     refund_lines=[("OVERCHARGE_DIFFERENCE", pay["overcharge"], entity)],
                     actions=["REFUND_OVERCHARGE_DIFFERENCE", "NOTIFY_CUSTOMER"],
                     cite=cite, entities=entities)
    if code == "VALID_SPLIT":
        await policy_agent(ctx, "payments", "SPLIT_PAYMENT_VALID")
        return Draft("valid_split_payment", "no_action", CONF_CERTAIN,
                     ["SPLIT_PAYMENT_SUM_MATCHES_ORDER_TOTAL"], [],
                     actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"], cite=cite, entities=entities)
    if code == "AMOUNT_MATCHES":
        await policy_agent(ctx, "payments", "CAPTURE_MATCHES_ORDER_TOTAL")
        return Draft("unsupported_claim", "no_action", CONF_UNSUPPORTED,
                     ["CAPTURE_MATCHES_ORDER_TOTAL"], [],
                     actions=["SHARE_EVIDENCE_WITH_CUSTOMER"], cite=cite, entities=entities)
    # Thu thiếu: không thuộc luật nào → không đoán.
    return Draft("insufficient_evidence", "needs_investigation", CONF_INSUFFICIENT,
                 ["CAPTURED_BELOW_ORDER_TOTAL"], [("unknown", None)],
                 actions=["ESCALATE_TO_MANUAL_REVIEW"],
                 cite=["get_order", "get_order_items", "get_payments"], entities=entities)


async def _resolve_delivery(ctx: CaseContext, order_id: str, facts: dict[str, Any]) -> Draft:
    """Giao trễ: ngày giao theo tracking (nguồn được tin), lỗi seller hay hãng vận chuyển."""
    ship = await shipment_agent(ctx, order_id, facts["order"])
    cite = ["get_order", "get_shipment", "policy:late_delivery"]
    entities: dict[str, list[str]] = {"order_ids": [order_id]}
    if ship["shipment"]:
        entities["shipment_ids"] = [ship["shipment"]["shipment_id"]]

    conflicts: list[dict[str, Any]] = []
    if ship["conflicts"]:
        sources = await policy_agent(ctx, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
        selected = "shipment" if "shipment" in str(sources.get("delivery_date", "")).lower() \
            or "carrier" in str(sources.get("delivery_date", "")).lower() else None
        conflicts.append({"field": "delivered_at", "sources": ["order", "shipment"],
                          "selected_source": selected,
                          "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"
                          if selected else "UNRESOLVED"})
        cite.append("policy:data_sources")

    if ship["late"] is None:
        return Draft("insufficient_evidence", "needs_investigation", CONF_INSUFFICIENT,
                     ["DELIVERY_DATE_UNKNOWN"], [("unknown", None)],
                     actions=["ESCALATE_TO_MANUAL_REVIEW"], cite=cite[:2],
                     conflicts=conflicts, entities=entities)

    if not ship["late"]:
        await policy_agent(ctx, "late_delivery", "DELIVERED_ON_OR_BEFORE_ESTIMATE")
        return Draft("unsupported_claim", "no_action",
                     CONF_CONFLICT if conflicts else CONF_UNSUPPORTED,
                     ["DELIVERED_ON_TIME_PER_TRACKING"], [],
                     actions=["SHARE_EVIDENCE_WITH_CUSTOMER"], cite=cite,
                     conflicts=conflicts, entities=entities)

    # Trễ: cần item để biết shipping_limit_date và tiền ship.
    await order_items(ctx, order_id, facts)
    cite.insert(1, "get_order_items")
    entities["item_ids"] = [i["item_id"] for i in facts["items"]]
    limit, handed = facts["latest_shipping_limit"], ship["handed"]
    seller_late = bool(limit and handed and handed > limit)  # so cả ngày VÀ giờ
    await policy_agent(ctx, "late_delivery",
                       "SELLER_LATE_HANDOFF" if seller_late else "LOGISTICS_DELAY")
    if seller_late:
        late_sellers = [i["seller_id"] for i in facts["items"]
                        if _ts(i.get("shipping_limit_date")) and handed > _ts(
                            i["shipping_limit_date"])] or facts["seller_ids"]
        late_sellers = list(dict.fromkeys(late_sellers))
        issue, cause = "late_delivery_seller", "SELLER_HANDED_TO_CARRIER_AFTER_LIMIT"
        parties = [("seller", s) for s in late_sellers]
        entities["seller_ids"] = late_sellers
    else:
        issue, cause = "late_delivery_logistics", "CARRIER_DELIVERED_AFTER_ESTIMATE"
        carrier = (ship["shipment"] or {}).get("carrier_id")
        parties = [("logistics_provider", carrier)]
        entities["seller_ids"] = facts["seller_ids"]
    confidence = CONF_CERTAIN if ship["shipment"] else CONF_DEGRADED
    if conflicts:
        confidence = min(confidence, CONF_CONFLICT)
    return Draft(issue, "action_required", confidence, [cause], parties,
                 refund_lines=[("LATE_DELIVERY_FREIGHT_REFUND", facts["freight_total"],
                                order_id)],
                 actions=["REFUND_FREIGHT", "NOTIFY_CUSTOMER"], cite=cite,
                 conflicts=conflicts, entities=entities)
