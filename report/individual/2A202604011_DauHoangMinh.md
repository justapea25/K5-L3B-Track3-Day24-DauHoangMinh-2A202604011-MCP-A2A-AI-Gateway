# Báo cáo Day 24 · Track 3 · Dau Hoang Minh · 2A202604011

Fork: https://github.com/justapea25/K5-L3B-Track3-Day24-DauHoangMinh-2A202604011-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `94afbd2` ("Du doan thi nghiem", 2026-12-10 08:39:38Z; lần chạy thí nghiệm
đầu tiên `fault=0` ở `results/runs.csv` có `at = 2026-12-10T08:39:57Z`).

Cơ sở: lần chạy `dev` (fault 0) cho `requests = 361` lời gọi logic cho 100 case (khoảng 3,6
lời gọi/case; luồng gọi tool chỉ phụ thuộc dữ liệu nên số này cố định giữa các lần chạy).
`RetryPolicy` cho tối đa 3 lần thử. Với tỉ lệ lỗi `f` độc lập mỗi lần gọi server:

- số retry kỳ vọng ≈ `requests × (f + f²)` (lần 1 lỗi thì retry, lần 2 lỗi thì retry tiếp);
- một lời gọi chỉ thất bại hẳn khi lỗi cả 3 lần, xác suất `f³`; khi đó `gateway.call` raise
  `GatewayError(transient)` và cả case thành fallback;
- `server_calls ≈ requests + retries`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm; `server_calls = requests = 361` |
| `fault=0.05` | khoảng 19 (361 × 0,0525) | 0 | `f³ = 0,000125`/lời gọi → kỳ vọng 0,05 lời gọi hỏng trên 361: retry che gần hết |
| `fault=0.2` | khoảng 87 (361 × 0,24) | khoảng 3 (1–5) | `f³ = 0,008`/lời gọi → kỳ vọng 361 × 0,008 ≈ 2,9 lời gọi hỏng, mỗi lời gọi hỏng kéo một case về fallback; case bị fallback dừng sớm nên số lời gọi giảm nhẹ |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

Không có dự đoán nào sai về bậc độ lớn; chỉ lệch do ngẫu nhiên:

- `fault=0`: đúng hoàn toàn (`retries = 0`, `fallback_cases = 0`, `server_calls = requests = 361`).
- `fault=0.05`: đo được `retries = 22` so với dự đoán khoảng 19 (lệch +3, tức +16 %). Lỗi được
  tiêm ngẫu nhiên độc lập mỗi lời gọi, nên số retry là biến ngẫu nhiên có độ lệch chuẩn khoảng
  √(361 × 0,05) ≈ 4,2; 22 nằm trong 1 độ lệch chuẩn. `fallback_cases = 0` đúng như dự đoán.
- `fault=0.2`: đo được `retries = 84` so với dự đoán khoảng 87 (lệch −3), `fallback_cases = 3`
  đúng như dự đoán. `requests` giảm từ 361 xuống 359 đúng cơ chế đã nêu: 3 case fallback dừng
  ở lời gọi hỏng nên không gọi các tool phía sau (case 003 dừng ở `get_payments`, bỏ
  `get_policy`; case 046 dừng ở `get_order_items`, bỏ `get_policy(late_delivery)`; case 094 dừng
  ở `get_policy` cuối cùng nên không mất lời gọi nào). Tổng hụt 2 lời gọi.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `415e43f71660` | 361 | 361 | 0 | 0 | 0 |
| `fault=0.05` | `415e43f71660` | 361 | 383 | 22 | 0 | 0 |
| `fault=0.2` | `415e43f71660` | 359 | 443 | 84 | 3 (transient) | 3 |

Lần chạy chấm điểm: `final` (fault 0, cùng `workflow_sha = 415e43f71660`): `requests = 361`,
`server_calls = 361`, `retries = 0`, `fallback_cases = 0`.

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Ở `fault=0.05`, 22 lần lỗi 503 đều được retry che
  hết: `failures = 0`, `fallback_cases = 0`, output giống hệt `fault=0`. Ở `fault=0.2`, retry che
  được 84 trong 87 lần lỗi phải xử lý (3 lời gọi lỗi cả 3 lần thử → `failures = 3`), tức 356/359
  lời gọi logic vẫn thành công (99,2 %), nhưng 3/100 case (3 %) rơi về fallback. Ngưỡng bắt đầu có
  fallback nằm giữa 0,05 và 0,2: kỳ vọng số lời gọi hỏng là `361 × f³`, bằng 0,05 ở `f = 0,05` và
  2,9 ở `f = 0,2`; vượt 1 khi `f ≈ 0,14`.
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Mỗi retry là một
  lần gọi server nữa cho cùng một request logic (cùng idempotency key), nên
  `server_calls = requests + retries` khi không có cache hit: `fault=0.05`: 383 = 361 + 22
  (+6,1 %); `fault=0.2`: 443 = 359 + 84 (+23,4 %). Lần thử thứ 3 thất bại không tính là retry
  nhưng vẫn là một `server_call`, nên 3 lời gọi hỏng mỗi cái tốn 3 `server_calls`.
  `cache_hits = 0` ở cả 4 lần chạy vì workflow không gọi lại cùng `(case_id, tool, args)` trong
  một case.
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?**
  `L3A_MOCK_003` (`get_payments` lỗi 3 lần), `L3A_MOCK_046` (`get_order_items`), `L3A_MOCK_094`
  (`get_policy`). Cả 3 thành `insufficient_evidence` / `needs_investigation`, confidence 0,2,
  refund 0, theo `fallback.py`. Ở `fault=0` chúng lần lượt là `canceled_order_paid` (hoàn
  187,67 BRL), `late_delivery_seller` (hoàn 18,23 BRL) và `late_delivery_seller` (hoàn 92,51 BRL):
  tổng 298,41 BRL tiền hoàn đúng bị bỏ lỡ, và 3 case này mất gần hết điểm nghiệp vụ. Hệ không
  đoán nên không có kết luận sai, chỉ có kết luận bị hoãn. Vì vậy bài nộp dùng lần chạy `final`
  với server không lỗi.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Tổng: naive crash 8/11 kịch bản; resilient không crash kịch bản nào (7 OK, 4 FALLBACK có kiểm soát).

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- **`server_503_twice`**: naive crash ngay lời gọi đầu (1 call). Resilient dùng
  `classify()` nhận chuỗi `"503"` / `"unavailable"` trong `TRANSIENT_MARKERS` là
  `ErrorKind.TRANSIENT`, rồi `_call_with_retry` thử lại với backoff mũ có jitter
  (`RetryPolicy.delay`: 0,5 s, 1 s, ±25 %), thành công ở lần thứ 3: 4 calls, 2 retry, case OK.
- **`duplicate_calls`**: naive gửi 5 lời gọi giống nhau lên server (5 calls, 5 evidence_ref khác
  nhau cho cùng một dữ liệu). Resilient chỉ gọi server 2 lần, 3 lời gọi được dedup: `idempotency_key`
  băm `(case_id, tool, args)`; lời gọi trùng khi đang chờ sẽ dùng chung future trong `_inflight`,
  lời gọi trùng sau khi xong lấy từ `_results`. Một request logic chỉ cho một `evidence_ref`,
  và `forget_case` xoá cache khi xong case để evidence không bị dùng chéo case.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.
Ref lấy từ lần chạy `final`.

### 3.1 Một case `insufficient_evidence`

**`L3A_MOCK_007`**. Khách nói: *"I paid for order 17730abf... and never heard back. What
happened?"*

- coordinator → `task_assigned(order-agent, LOOKUP_ORDER)`.
- order-agent gọi `get_order` → `ev_MOCK_Jb6MOp36PUJ9npydXboynmxjA369FKFn`, `data.found = false`
  (warning "entity not found in source system") → `handoff(ORDER_NOT_FOUND)`.
- Coordinator dừng: không gọi `get_payments` với đơn không tồn tại, không tin "I paid".
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,3, hoàn 0 BRL, hành động
  `ESCALATE_TO_MANUAL_REVIEW`, trích đúng 1 ref là bằng chứng của sự vắng mặt.
  Verifier: `PASS` (insufficient đi với confidence ≤ 0,5 và không có tiền hoàn).
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần evidence **nói ngược** lời khách
  (ví dụ có đơn, có payment khớp tiền). Ở đây không có bản ghi nào để đối chiếu, nên không thể
  bác bỏ, chỉ có thể nói "không đủ evidence". 9 case cùng dạng: 007, 019, 027, 028, 031, 036,
  042, 061, 079.

### 3.2 Một case có `data_conflicts`

**`L3A_MOCK_021`**. Khách nói: *"Order be8e8221... arrived 22 days late. I want compensation."*

- order-agent `get_order` → `ev_MOCK_cSf8s-tCBhaR0yu7BYFtTIahVTMstxn3`:
  `order_delivered_customer_date = 2018-01-08 17:35:24`, ngày hẹn 2017-12-18.
- shipment-agent `get_shipment` → `ev_MOCK_3T6XOQ-3YMtcN3h6b3RWCfozEBzoww4T`:
  `delivered_at = 2018-01-09 19:35:24`, `handed_to_carrier_at = 2017-11-29 18:59:01`. Hai nguồn
  lệch nhau 1 ngày → `handoff(LATE_DELIVERY_SOURCE_CONFLICT)`.
- policy-agent `get_policy(data_sources)` → `ev_MOCK_bdz8eqWvEogGEhymHTr8q43uxEhOWO31`: *"Carrier
  tracking (shipment) is authoritative over the order record"* → chọn `shipment`, ghi
  `data_conflicts = [{field: delivered_at, sources: [order, shipment], selected_source: shipment,
  resolution_code: CARRIER_TRACKING_AUTHORITATIVE}]`.
- Theo shipment: giao 2018-01-09 so với hẹn 2017-12-18 → trễ 22 ngày lịch (khớp lời khách; theo
  order thì chỉ 21 ngày).
- order-agent `get_order_items` → `ev_MOCK_d5m5An7ZUMmAbuah0gTTKlk4W_VNNCSq`: `shipping_limit_date`
  muộn nhất 2017-12-04 03:31:44; bàn giao 2017-11-29 sớm hơn → lỗi hãng vận chuyển.
- policy-agent `get_policy(late_delivery)` → `ev_MOCK_AQOwh0Vr5AyeJWfLZMlSHZWxqSbW8lDS`: hoàn toàn bộ
  `freight_value`.
- Kết luận: `late_delivery_logistics`, `action_required`, bên chịu trách nhiệm
  `logistics_provider: carrier_loggi`, hoàn 14,10 BRL (`LATE_DELIVERY_FREIGHT_REFUND`, entity là
  order_id). Confidence hạ từ 0,95 xuống 0,85 vì có xung đột nguồn, dù xung đột không đổi kết luận
  (cả hai nguồn đều trễ). 6 case có xung đột: 021, 022, 046, 063, 092, 094.

### 3.3 Một case bạn làm sai hoặc không chắc

**`L3A_MOCK_040`**. Khách nói: *"My order 94362515... was canceled and I still haven't received my
refund."*

- order-agent `get_order` → `ev_MOCK_IMdn8yqMVud9tuWYZCvGNQ0Pve2XFu6U`: `order_status = canceled`.
- refund-agent `get_refunds` → `ev_MOCK_xzn4cBe3MoXwtjO6vXdwHjRPq_zYsxM6`: refund 50,63 BRL
  `pending`, `expected_by = 2018-03-07 10:10:26`; khách gửi lúc 2018-02-24 10:10:26, vẫn trong SLA.
- policy-agent `get_policy(refund_sla)` → `ev_MOCK_iq3hctvHTRMRAZHyOveCCozpgwR4knaX`: 15 ngày xử lý,
  *"No new refund; inform the customer of the expected date."*
- Kết luận: `refund_pending`, `no_action`, confidence 0,95, hoàn 0 BRL, hành động
  `INFORM_CUSTOMER_EXPECTED_REFUND_DATE`, `responsible_parties = []`.

Vì sao không chắc:

1. Lúc khám phá dữ liệu, mình thấy đơn này **có shipment `in_transit`** (bàn giao 2018-02-20
   16:48:58) dù order ghi `canceled`. Đó có thể là một xung đột nguồn khác (trạng thái đơn) mà
   workflow không kiểm, vì refund-agent không gọi `get_shipment` và policy `data_sources` chỉ nói
   về `delivery_date`. Nếu đáp án coi đây là `data_conflicts`, output của mình thiếu mục đó.
2. `responsible_parties` cho `refund_pending` (và cho `canceled_order_paid`, mình chọn `platform`)
   là lựa chọn của mình; policy không nói rõ ai chịu trách nhiệm. Nếu scorer kỳ vọng `seller` hoặc
   `payment_provider`, điểm nhất quán sẽ thấp ở các case này.

Cách sửa: cho order-agent so `order_status` với `shipment.status` ở mọi đơn `canceled`, ghi
`data_conflicts` (field `order_status`, `selected_source = null`, `resolution_code =
UNRESOLVED_NO_POLICY`) và hạ confidence xuống khoảng 0,8 thay vì 0,95, để confidence phản ánh
đúng phần chưa chắc.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Mỗi loại vấn đề có đúng một "dấu hiệu sạch" (ví dụ trùng thì luôn cùng `authorization_id` và cùng số tiền, mọi refund `pending` đều còn trong SLA). Luật if/else của mình đạt 0 fallback ở `fault=0` nhờ dữ liệu sạch như vậy; nhánh `REFUND_PENDING_OVERDUE` và `UNDERCHARGE` chưa gặp case nào, nên chưa được kiểm chứng trên dữ liệu thật. |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại từ khoá (`_classify_claim`) chỉ cần khoảng 15 từ khoá để chọn đúng nhánh cho cả 100 case, vì chỉ có khoảng 15 mẫu câu tiếng Anh. Với tin nhắn thật (tiếng Việt, mơ hồ, nhiều vấn đề cùng lúc), tỉ lệ chọn sai nhánh sẽ cao hơn nhiều; khi đó cần LLM qua `llm_gateway.py`, giữ luật làm fallback. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 độc lập, không tương quan theo thời gian, nên retry 3 lần đủ cho 99,2 % lời gọi ở `fault=0.2`. Sự cố thật thường kéo dài (outage vài phút), lúc đó các lần retry cách nhau 0,5–1 s sẽ lỗi cùng nhau, số fallback có thể cao hơn nhiều so với 3/100 đo được. |
| Chấm bằng scorer so với đáp án có sẵn | Một số lựa chọn như `responsible_parties` cho đơn huỷ, tên `reason_code` hay `resolution_actions` là quy ước của mình; scorer có thể kỳ vọng giá trị khác dù kết luận nghiệp vụ đúng. Điểm cao trên scorer không chứng minh hệ đưa ra quyết định đúng với nhân viên chăm sóc khách hàng thật. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- **AI**: Claude Code (Claude Opus 5.5) để cài môi trường, viết script khám phá dữ liệu qua MCP,
  viết `solve_case` trong `src/student_agent/workflow.py`, chạy thí nghiệm, soạn bản nháp
  `ARCHITECTURE.md` cùng báo cáo này, và viết code, test, ảnh chụp cho hai bài bonus trong `advanced/`. Mình đã đọc lại code và số liệu, và chịu trách nhiệm giải
  thích từng dòng.
- **Tài liệu**: README, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `contracts/schemas/l3a-output-v2.schema.json`, `contracts/scoring/scoring-policy-v2.json`, mã
  nguồn `resilience.py`, `trace.py`, `fallback.py`, `cli.py`.
- **Người trao đổi**: không có.

## 6. Bonus (nếu làm)

Làm cả hai bài, code trong `advanced/` (hướng dẫn chạy: [advanced/README.md](../../advanced/README.md)).
Test: `pytest -q advanced` cho **21 passed** (15 test MCP Apps, 6 test AG-UI). Không sửa
`src/student_agent/`.

### 6.1 MCP Apps: `advanced/case_review/`

- Server `case-review`: `review_case` gắn `ui://case-review/review.html`
  (`text/html;profile=mcp-app`), `flag_case` chỉ cho app (`visibility=["app"]`), `list_cases`,
  `list_flagged`. Chỉ đọc `outputs/` và `traces/`, ghi `review/flags.jsonl`.
- Test bằng client in-process `mcp.Client`, đủ các tiêu chí: tool có `_meta.ui`, resource đúng MIME,
  phát hiện ref không có `tool_result_consumed`, chặn `../secrets`, `flag_case` gọi 2 lần chỉ tạo 1 dòng.
- Demo trên **host chính thức `examples/basic-host` của ext-apps** (commit `87bcdc8`; host ở :8080,
  sandbox proxy ở :8081, view nằm trong `srcdoc`): server chạy qua streamable HTTP ở `:3001/mcp`.
  Đã duyệt 3 case 007, 021, 040 và bấm **Flag case** trong UI để đánh dấu 040 là
  `MISSING_DATA_CONFLICT` (đúng điểm không chắc ở mục 3.3). Bấm lần thứ hai thì UI báo
  "Đã đánh dấu từ trước (idempotent)", và `review/flags.jsonl` vẫn chỉ có 1 dòng.
- Ngoài ra có host tối giản `dev_host.py` (Python) để thử nhanh; host này chặn model gọi
  `flag_case` (403).

![basic-host · L3A_MOCK_021](../../advanced/docs/basic-host-021.png)
![basic-host · L3A_MOCK_040 flag idempotent](../../advanced/docs/basic-host-040-idempotent.png)

### 6.2 AG-UI: `advanced/agui_app/`

- `POST /agent` nhận `RunAgentInput`, trả SSE. `ObservingGateway` và `ObservingTrace` bọc gateway và
  trace mà không sửa `solve_case`. Trace demo ghi riêng vào `traces/agui-trace.jsonl`.
- Một lần điều tra `L3A_MOCK_021` (đo bằng `curl` trên SSE, server `--fault-rate 0.05`; số event không phụ thuộc retry): 64 event, 13 loại. Gồm 5 cặp
  STEP_STARTED/FINISHED, 5 bộ TOOL_CALL_START/ARGS/END/RESULT, 1 STATE_SNAPSHOT, 26 STATE_DELTA và
  1 tin nhắn (START, 3 CONTENT, END).
- Test: đúng thứ tự event; snapshot cộng các delta cho `status="done"` và timeline có đủ 5 event bắt
  buộc; câu hỏi tiếp theo cùng `threadId` được trả lời từ output mà không gọi thêm MCP (số lời gọi
  source không đổi); solver ném `NotImplementedError` hoặc `RuntimeError` thì kết thúc bằng `RUN_ERROR`.
- Demo với `--fault-rate 0.05`: `get_shipment` của `L3A_MOCK_021` lỗi 503 một lần, UI hiện
  "lần thử 2", case vẫn hoàn tất với cùng kết luận như lần `final` (late_delivery_logistics,
  14,10 BRL).

![AG-UI · retry và chat](../../advanced/docs/agui-done-retry-chat.png)

Trả lời ngắn các câu hỏi thảo luận:

- **Tách server duyệt khỏi Evidence Gateway**: server duyệt chỉ đọc kết quả, không cấp
  `evidence_ref`. Nếu gộp, mỗi lần duyệt sẽ sinh audit mới và trộn quyền người vận hành với quyền
  lấy dữ liệu khách hàng.
- **Khi nào cần người duyệt trước khi hoàn tiền**: khi confidence < 0,9, khi có `data_conflicts`,
  hoặc khi số tiền hoàn lớn. Ví dụ case 010 hoàn 1 528,99 BRL.
- **Không đi qua `postMessage`, `TOOL_CALL_RESULT`**: `.env`, key, prompt, dữ liệu thô của khách
  hàng. Chỉ gửi tóm tắt `evidence_ref` / `domain` / `found`; người cần chi tiết thì tra audit.
- **Snapshot hay delta**: gửi `STATE_SNAPSHOT` khi bắt đầu một lần điều tra mới hoặc khi client
  kết nối lại; các thay đổi nhỏ trong lúc chạy dùng delta.
- **Đóng tab giữa chừng**: `finally` trong generator huỷ task điều tra, nên không còn tool call
  chạy ngầm.
