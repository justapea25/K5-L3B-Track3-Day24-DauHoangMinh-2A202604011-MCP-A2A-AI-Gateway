# Bài nâng cao (bonus) · Day 24

Hai bài, không sửa `src/student_agent/` (dùng lại `solve_case`, `ResilientGateway`, `TraceWriter`).

```text
advanced/
  conftest.py                 thêm advanced/ vào sys.path cho pytest
  case_review/                Bài 1 · MCP Apps
    server.py                 MCP server `case-review` (review_case, flag_case, list_cases, list_flagged)
    review.html               UI ui://case-review/review.html (HTML tự chứa, postMessage JSON-RPC)
    dev_host.py, host.html    host MCP Apps tối giản để demo trong trình duyệt
  agui_app/                   Bài 2 · AG-UI
    runner.py                 ObservingGateway / ObservingTrace → sự kiện AG-UI; chat từ output
    app.py                    Starlette: POST /agent (SSE), GET / (UI), GET /api/cases
    index.html                hai khung: timeline điều tra + chat; tự parse SSE và JSON Patch
  tests/                      test_case_review.py (15), test_agui.py (6)
  docs/                       ảnh chụp demo
```

## Cài và test

```sh
python -m pip install -e ".[dev,advanced]"      # thêm ag-ui-protocol, uvicorn
pytest -q advanced                              # 21 passed
```

## Bài 1 · MCP Apps: `case-review`

Server chỉ **đọc** `outputs/` và `traces/trace.jsonl`; ghi duy nhất `review/flags.jsonl`.

| Tool | Hiển thị cho | Việc |
| --- | --- | --- |
| `review_case(case_id)` | model + app, `_meta.ui.resourceUri = ui://case-review/review.html` | assessment, refund + `refund_lines`, `responsible_parties`, `data_conflicts`, timeline trace, mỗi `evidence_ref` do agent nào `tool_result_consumed` (hoặc "không liên kết"); `content` text cho host không hỗ trợ Apps |
| `flag_case(case_id, reason_code)` | chỉ app (`visibility=["app"]`) | idempotent theo `(case_id, reason_code)` |
| `list_cases()`, `list_flagged()` | model | liệt kê |

- `case_id` kiểm bằng `CASE_ID_PATTERN` trước khi đọc file (chặn `../secrets`); `reason_code` theo
  `^[A-Z][A-Z0-9_]{2,79}$`. Lỗi trả `isError` có thông báo rõ.
- UI: `ui/initialize` → `ui/notifications/initialized` → nhận `tool-input` / `tool-result` →
  `tools/call flag_case` → `ui/notifications/size-changed`. Chỉ nhận message có
  `event.source === window.parent`; render bằng `textContent`, không `innerHTML`, không CDN.

### Demo trên host chính thức `examples/basic-host` (ext-apps)

```sh
# terminal 1: server case-review qua streamable HTTP, cho phép origin của basic-host
cd advanced
python -m case_review.server --root .. --port 3001 \
  --cors-origin http://localhost:8080 --cors-origin http://127.0.0.1:8080

# terminal 2: basic-host (https://github.com/modelcontextprotocol/ext-apps, commit 87bcdc8)
git clone --depth 1 https://github.com/modelcontextprotocol/ext-apps.git
cd ext-apps/examples/basic-host && npm install
npx tsc --noEmit && npx cross-env INPUT=index.html vite build && npx cross-env INPUT=sandbox.html vite build
SERVERS='["http://localhost:3001/mcp"]' npx tsx serve.ts      # (npm run start nếu có bun)
# mở http://localhost:8080 → Server: case-review, Tool: review_case, Input: {"case_id": "L3A_MOCK_021"}
```

`basic-host` render UI theo mô hình hai iframe (host :8080 → sandbox proxy :8081 → `srcdoc`), nói
chuyện với view qua `AppBridge` / `PostMessageTransport`. Ảnh demo (duyệt 3 case, đánh dấu 1 case
bằng nút **Flag case** trong UI; bấm lần hai vẫn chỉ 1 dòng trong `review/flags.jsonl`):

| Case | Ảnh trên `basic-host` |
| --- | --- |
| `L3A_MOCK_007` insufficient_evidence | [docs/basic-host-007.png](docs/basic-host-007.png) |
| `L3A_MOCK_021` có `data_conflicts` | [docs/basic-host-021.png](docs/basic-host-021.png) |
| `L3A_MOCK_040` bấm Flag `MISSING_DATA_CONFLICT` | [docs/basic-host-040-flag.png](docs/basic-host-040-flag.png) |
| `L3A_MOCK_040` bấm lại: "Đã đánh dấu từ trước (idempotent)" | [docs/basic-host-040-idempotent.png](docs/basic-host-040-idempotent.png) |

### Host tối giản trong repo (không cần Node)

`dev_host.py` là host nhỏ viết bằng Starlette, dùng để thử nhanh: iframe `sandbox="allow-scripts"`,
và host chặn model gọi tool chỉ dành cho app (trả 403).

```sh
cd advanced
python -m case_review.dev_host --root .. --port 8766
# mở http://127.0.0.1:8766/?case=L3A_MOCK_021
```

Ảnh trên host tối giản: [mcp-apps-007](docs/mcp-apps-007.png),
[mcp-apps-021](docs/mcp-apps-021.png), [mcp-apps-040](docs/mcp-apps-040.png).

## Bài 2 · AG-UI: timeline điều tra + chat

- `ObservingGateway` bọc `ResilientGateway`: mỗi lời gọi MCP → `TOOL_CALL_START` → `ARGS` →
  `END` → `RESULT`. `RESULT` chỉ mang `{ok, evidence_ref, domain, found, attempts}`;
  `attempts > 1` nghĩa là gateway đã retry.
- `ObservingTrace` bọc `TraceWriter` (ghi `traces/agui-trace.jsonl`, không trộn vào
  `traces/trace.jsonl` nộp bài): `task_assigned` → `STEP_STARTED`, `handoff` → `STEP_FINISHED`, mọi
  event → `STATE_DELTA add /timeline/-`; output cuối → `STATE_DELTA replace /output` + tin nhắn
  tóm tắt.
- `solve_case` lỗi (kể cả `NotImplementedError`) → đóng các step còn mở → `RUN_ERROR`, không gửi
  gì sau đó. Client đóng tab → generator bị đóng → task điều tra bị huỷ.
- Chat: cùng `threadId` thì câu hỏi tiếp theo được trả lời bằng luật từ khoá **chỉ từ output đã
  có** (không gọi MCP, không LLM): tiền hoàn, bên chịu trách nhiệm, evidence, xung đột, kết luận.

```sh
day24 mock-server --fault-rate 0.05             # terminal 1
cd advanced && python -m agui_app.app --root .. --port 8767
# mở http://127.0.0.1:8767/  (hoặc ?case=L3A_MOCK_021&ask=hoàn%20bao%20nhiêu%3F để tự chạy)
```

Ảnh demo với `--fault-rate 0.05`:

- [docs/agui-live-retry.png](docs/agui-live-retry.png): đang chạy `L3A_MOCK_094`;
  `get_order_items` bị 503, đang chờ retry (step `order-agent` còn mở, output chưa có).
- [docs/agui-done-retry-chat.png](docs/agui-done-retry-chat.png): `L3A_MOCK_021` hoàn tất
  (`done`) dù `get_shipment` phải thử 2 lần; khung chat trả lời 3 câu hỏi tiếp theo từ output.

Ảnh chụp bằng Chrome headless điều khiển qua DevTools Protocol.
