# Báo cáo Day 24 · Track 3 · Dau Hoang Minh · 2A202604011

Fork: https://github.com/justapea25/K5-L3B-Track3-Day24-DauHoangMinh-2A202604011-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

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

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
