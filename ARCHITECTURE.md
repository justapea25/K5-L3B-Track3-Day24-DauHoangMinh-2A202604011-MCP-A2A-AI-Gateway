# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case()` trong [`src/student_agent/workflow.py`](src/student_agent/workflow.py).
Tài liệu chỉ mô tả quyết định kiểm chứng được (tool, decision code, invariant), không ghi prompt
hay chain-of-thought.

## 1. System overview

```text
inputs/<case_id>.json
      │  (CLI ghi case_received)
      ▼
┌──────────────────────────── solve_case() ─────────────────────────────┐
│ Coordinator: _classify_claim(lời khách) → hướng điều tra               │
│   │ task_assigned                                                     │
│   ├──▶ order-agent ── get_order (luôn gọi đầu tiên)                    │
│   │       found=false ──────────────────────────▶ insufficient_evidence│
│   │       order_status ∈ {canceled, unavailable}                       │
│   │          └▶ refund-agent ── get_refunds                            │
│   │               có refund ─▶ policy(refund_sla) ─▶ refund_failed /   │
│   │                                                  refund_pending    │
│   │               không ─▶ [order-agent get_order_items nếu unavailable]│
│   │                        payment-agent get_payments ─▶ policy(refund)│
│   │       delivered + CLAIM_DELIVERY                                   │
│   │          └▶ shipment-agent get_shipment                            │
│   │               xung đột ngày giao ─▶ policy(data_sources)           │
│   │               trễ ─▶ order-agent get_order_items ─▶ policy(late_delivery)
│   │       delivered + CLAIM_REFUND ─▶ refund-agent (rồi nhánh payment) │
│   │       delivered + còn lại ─▶ order-agent get_order_items           │
│   │                              payment-agent get_payments            │
│   │                              policy(payments)                      │
│   │ handoff (decision_code = fact tìm được)                            │
│   ▼                                                                   │
│ Draft (issue, status, refund_lines, parties, cite) ─▶ _build_output    │
│   ▼                                                                   │
│ Verifier: invariant §6 ─▶ PASS hoặc DOWNGRADED_<lý do>                 │
└────────────────────────────────────────────────────────────────────────┘
      │  (CLI ghi output, case_finalized)
      ▼
outputs/<case_id>.json · traces/trace.jsonl · results/runs.csv

Mọi gateway.call ─▶ ResilientGateway (idempotency, retry, timeout) ─▶ MCP Evidence Gateway
```

Nguyên tắc: **trạng thái đơn (evidence) quyết định trước, lời khách chỉ chọn nhánh còn lại**.
Ví dụ đơn `canceled` luôn đi nhánh refund/payment dù khách viết gì; đơn `delivered` mới dùng lời
khách để chọn giữa nhánh giao hàng và nhánh thanh toán.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (input), handoff của các agent | Đọc lời khách bằng luật từ khoá → `CLAIM_*`; chọn agent theo trạng thái đơn; áp luật nghiệp vụ thành `Draft`; chọn evidence cần trích dẫn. **Không gọi tool.** | `task_assigned(target, decision_code)`; bản nháp output cho verifier |
| Order/item (`order-agent`) | `order_id` | `get_order`: tồn tại không, trạng thái, ngày giao theo order. `get_order_items`: item, seller, tổng tiền hàng + ship, tổng ship, `shipping_limit_date` muộn nhất | `handoff`: `ORDER_FOUND` / `ORDER_NOT_FOUND` / `ITEMS_FOUND` / `ITEMS_EMPTY` |
| Payment (`payment-agent`) | `order_id`, tổng tiền hàng + ship (nếu có) | `get_payments`: tổng capture; nhóm capture theo `(authorization_id, số tiền)` để tìm trùng; so với tổng đơn | `DUPLICATE_CAPTURE` / `OVERCHARGE` / `VALID_SPLIT` / `AMOUNT_MATCHES` / `UNDERCHARGE` / `PAYMENTS_CAPTURED` / `NO_CAPTURE` |
| Shipment (`shipment-agent`) | `order_id`, bản ghi order | `get_shipment`: ngày giao theo tracking, ngày hẹn, lúc bàn giao; so **ngày lịch** giao với hẹn; phát hiện lệch `delivered_at` giữa order và shipment | `LATE_DELIVERY` / `ON_TIME_DELIVERY` / `NOT_DELIVERED` / `NO_DELIVERY_DATA`, hậu tố `_SOURCE_CONFLICT` |
| Refund (`refund-agent`) | `order_id`, `received_at` | `get_refunds`: refund `failed` / `pending`; so `received_at` với `expected_by` | `REFUND_FAILED` / `REFUND_PENDING_WITHIN_SLA` / `REFUND_PENDING_OVERDUE` / `NO_REFUND` |
| Policy (`policy-agent`) | `topic` | `get_policy(topic)` với topic ∈ {`refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`}; ghi `policy_decided` cho luật được áp | `handoff` với mã luật, ví dụ `REFUND_DUPLICATE_CAPTURE`, `SELLER_LATE_HANDOFF`, `CARRIER_TRACKING_AUTHORITATIVE` |
| Verifier | output nháp + mọi evidence đã nhận trong case | Kiểm invariant §6; hỏng thì hạ cấp. **Không gọi tool.** | `verification_completed(PASS | DOWNGRADED_<lý do>)` kèm ref đã trích |

Quyền gọi tool:

| Tool | Agent duy nhất được gọi |
| --- | --- |
| `get_order`, `get_order_items` | order-agent |
| `get_payments` | payment-agent |
| `get_shipment` | shipment-agent |
| `get_refunds` | refund-agent |
| `get_policy` | policy-agent |
| `get_seller`, `get_customer`, `get_product` | không agent nào dùng: kết luận không cần, gọi thêm chỉ tăng audit và rủi ro trích evidence không liên quan |

## 3. Giao tiếp giữa các agent

- **Envelope**: mỗi agent là một hàm `async` nhận `CaseContext` (gói `case`, `gateway`, `trace`
  và dict `evidence` của **riêng case đó**) cùng tham số tối thiểu (`order_id`, tổng tiền dự kiến,
  bản ghi order). Agent trả về dict *fact* đã tính (ví dụ `captured_total`, `duplicates`, `late`,
  `handed`, `conflicts`) và một `code`. Coordinator chỉ đọc fact, không đọc lại dữ liệu thô.
- **Correlation**: mọi trace event và mọi lời gọi tool mang `case_id` của case hiện tại;
  `CaseContext` mới cho mỗi case, và CLI gọi `gateway.forget_case(case_id)` sau mỗi case.
- **Điều kiện handoff**: mỗi `task_assigned` đi cặp với đúng một `handoff` về `coordinator` khi
  agent xong việc. Agent sau chỉ được giao khi fact của agent trước cho thấy cần, ví dụ:
  - `ORDER_NOT_FOUND` → dừng, không giao thêm agent nào;
  - `get_order_items` cho nhánh giao hàng chỉ gọi khi đơn **trễ** (cần `shipping_limit_date` và
    tiền ship);
  - `policy(data_sources)` chỉ gọi khi shipment-agent báo `_SOURCE_CONFLICT`.
- **Timeout, vòng lặp**: luồng là cây quyết định cố định, không có vòng lặp và không agent nào giao
  việc cho agent khác. Mỗi case gọi tối đa 5 tool (ví dụ nhánh giao trễ có xung đột: order,
  shipment, `policy(data_sources)`, items, `policy(late_delivery)`); verifier không gọi tool. Timeout mỗi lời gọi là 60 s (`RetryPolicy.call_timeout`).
- **Trace**: chỉ ghi event quan sát được: `task_assigned`, `tool_result_consumed`, `handoff`,
  `policy_decided`, `verification_completed`, với `decision_code`, `tool_name`, `evidence_refs` và
  vài attribute số (`captures`, `captured_total`, `refunds`, `items`). Không ghi lời khách, prompt
  hay suy luận.

## 4. Evidence lifecycle

1. `EvidenceGateway.call` (có sẵn) kiểm response theo `mcp-evidence-response-v1.schema.json`;
   sai contract thì `ValueError` → `ErrorKind.INVALID_RESPONSE` → fallback.
2. `CaseContext.fetch(agent, tool, ...)` gọi `ResilientGateway.call`, lưu evidence vào
   `ctx.evidence[tool]` (policy lưu theo `policy:<topic>`), rồi **ngay lập tức** ghi
   `tool_result_consumed(actor=agent, tool_name, evidence_refs=[ref])`.
3. Coordinator ghi vào `Draft.cite` danh sách khoá evidence thật sự hỗ trợ kết luận, theo bảng
   "Evidence cần xem" của GUIDE, ví dụ:
   - `duplicate_charge`: order, items, payments, `policy:payments`;
   - `late_delivery_*`: order, items, shipment, `policy:late_delivery` (+ `policy:data_sources`);
   - `refund_failed` / `refund_pending`: order, refunds, `policy:refund_sla`;
   - `insufficient_evidence` (đơn không tồn tại): chỉ `get_order` với `found=false`.

   Evidence đã gọi nhưng không hỗ trợ kết luận (ví dụ `get_refunds` trả rỗng ở nhánh
   `canceled_order_paid`) vẫn có `tool_result_consumed` nhưng không được trích dẫn.
4. `_build_output` đổi khoá thành `evidence_ref`, khử trùng. Không bao giờ tạo, sửa hay chép ref.
5. Evidence không dùng lại giữa các case: `CaseContext` mới cho mỗi case, idempotency key chứa
   `case_id`, và `forget_case` xoá cache sau mỗi case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Entity `found=false` (đơn không tồn tại) | Không (đây là evidence hợp lệ, không phải lỗi) | `insufficient_evidence`, `needs_investigation`, confidence 0,3, trích ref `found=false` làm bằng chứng vắng mặt | `handoff(ORDER_NOT_FOUND)`, `verification_completed(PASS)` |
| Source conflict (`order.delivered_at` ≠ `shipment.delivered_at`) | Không | Policy-agent gọi `get_policy(data_sources)`; dùng nguồn policy chỉ định (shipment/tracking), ghi `data_conflicts` với `selected_source` và `resolution_code = CARRIER_TRACKING_AUTHORITATIVE`; confidence hạ từ 0,95 xuống 0,85. Nếu policy không chỉ định được nguồn thì `selected_source = null`, `UNRESOLVED` | `handoff(..._SOURCE_CONFLICT)`, `policy_decided(CARRIER_TRACKING_AUTHORITATIVE)` |
| Không có luật áp được (thu thiếu tiền, refund quá SLA, không có ngày giao) | Không | Không đoán: `insufficient_evidence` / `needs_investigation` (hoặc `refund_pending` + `needs_investigation` cho refund quá hạn), không tiền hoàn, `ESCALATE_*` | `handoff(UNDERCHARGE / REFUND_PENDING_OVERDUE / NO_DELIVERY_DATA)` |
| Invalid specialist result (output nháp hỏng invariant §6) | Không | Verifier hạ cấp: `insufficient_evidence`, `needs_investigation`, confidence 0,3, bỏ refund_lines, chỉ giữ ref thật đã nhận, `ESCALATE_TO_MANUAL_REVIEW` | `verification_completed(DOWNGRADED_<invariant>)`, attribute `checks_failed` |

Agent dùng `gateway.call` (không phải `try_call`): một evidence bắt buộc mất hẳn thì cả case
không đủ cơ sở kết luận, nên để CLI ghi fallback thống nhất thay vì kết luận một nửa.

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

## 6. Verification invariants

Verifier (`verifier()` trong `workflow.py`) kiểm trước khi chốt; hỏng bất kỳ mục nào thì hạ cấp:

| # | Invariant | Mã khi hỏng |
| --- | --- | --- |
| 1 | `sum(refund_lines.amount_brl) == recommended_refund_brl` (sai số 0,01) | `REFUND_LINES_MISMATCH` |
| 2 | Mọi `evidence_ref` trong output thuộc tập evidence nhận được **trong case này** (evidence ownership) | `UNKNOWN_EVIDENCE_REF` |
| 3 | Output có ít nhất một evidence_ref | `NO_EVIDENCE` |
| 4 | `case_status = no_action` thì tiền hoàn bằng 0 | `NO_ACTION_WITH_REFUND` |
| 5 | `case_status = action_required` thì có ít nhất một `resolution_action` | `ACTION_REQUIRED_WITHOUT_ACTION` |
| 6 | `insufficient_evidence` thì confidence ≤ 0,5 và tiền hoàn bằng 0 | `INSUFFICIENT_BUT_CONFIDENT` |
| 7 | `0 ≤ confidence ≤ 1` | `CONFIDENCE_OUT_OF_RANGE` |
| 8 | `affected_entities.order_ids` ⊆ `referenced_order_ids` của case (entity scope) | `ENTITY_NOT_IN_CASE` |

Ngoài ra, nhất quán theo cấu trúc (đảm bảo khi dựng `Draft`):
- `late_delivery_seller` luôn có `seller` (đúng `seller_id` của item bàn giao muộn);
  `late_delivery_logistics` luôn có `logistics_provider` (`carrier_id`);
- tiền hoàn lấy đúng theo policy: toàn bộ capture (đơn huỷ/hết hàng), tổng `freight_value`
  (giao trễ), capture trùng (trùng), phần chênh (thu thừa), số tiền refund lỗi (refund_failed);
- confidence theo mức chắc chắn: 0,95 khi luật áp thẳng; 0,9 khi evidence bác lời khách;
  0,85 khi có xung đột nguồn; 0,6 khi thiếu tracking hoặc refund quá hạn; 0,3 khi không đủ
  evidence.

Schema output được CLI kiểm thêm (`contracts.validate_output`) trước khi ghi file.

## 7. Reproducibility

- **Model/config**: không dùng LLM (`LLM_PROVIDER` để trống); phân loại lời khách bằng luật từ
  khoá, nên kết quả tất định với cùng dữ liệu.
- **Dependency**: Python 3.11, cài bằng `pip install -e ".[dev]"` theo `pyproject.toml`.
- **Dữ liệu**: `day26-cases-v2.zip` (SHA-256 kiểm trong `download_data.sh`) + Olist Kaggle;
  `day24 build-world` kiểm mã băm của `world.json`.
- **Concurrency**: tuần tự, một case một lần, các lời gọi trong case cũng tuần tự (theo CLI).
  Không có random seed trong workflow; chỉ backoff jitter của `ResilientGateway` là ngẫu nhiên và
  không ảnh hưởng kết quả.
- **Lệnh chạy**:

  ```sh
  day24 mock-server                 # terminal riêng, không --fault-rate
  day24 run --note "final"
  day24 validate
  day24 package
  day24 verify --mssv 2A202604011
  ```

- **Tài nguyên**: 100 case khoảng 10 s ở fault 0 (361 lời gọi MCP); ở `--fault-rate 0.2` khoảng
  1 phút do backoff.
- Không ghi API key; `.env` không được commit.
