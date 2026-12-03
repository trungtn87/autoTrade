# v3_lab — Nhánh nghiên cứu độc lập

**Source of truth cho nghiên cứu V3 trên GitHub:** `v3_lab`.  
**Production:** chỉ `main`. Không tạo PR merge toàn bộ `v3_lab` vào `main`.

## Phạm vi đã hợp nhất (2026-11-15)

- V3-07..V3-15C từ lịch sử nhánh Lab, trên đó đã phát triển V3-15D (2 commit sửa kiểm toán).
- ETH/C1 H1_BOTH_1 từ `feat/v3-eth-c1-l2-h1-both-1` (`11d361c`); chỉ nằm trong Lab.
- V3-16 Fixed TP/SL research từ `feat/v3-16-fixed-tpsl-backtest` (`c99e452`): mô phỏng, test, báo cáo và params phiên bản mới; **không thay đổi 20FINAL@1 hoặc Golden lịch sử**.
- Tài liệu governance 5 AI lấy từ `main` PR #126, không đưa mã Live từ `main` sang Lab.

## Baseline chính thức 2026-11-30

- `PLUS49_GUARD17_V1` thay `PLUS43_GUARD17_V1`: 49 combo (BTC 21, ETH 28).
- Guard giữ nguyên 43 combo cũ và thêm sáu ICT ở M0: M0/M1/M2/M3 = 32/4/6/7.
- Nguồn chuẩn: `research/v3_plus49_official/`; dashboard local mặc định đọc
  manifest và dữ liệu hash-locked tại đây, không phụ thuộc BingX runtime.
- Logic sáu ICT được đóng gói tại `autotrade_v3/strategy/plus49/`, nhận trực
  tiếp nến M15 đã đóng và dựng lại state từ cửa sổ 3.400 nến.

Các thay đổi cùng file được hợp nhất có kiểm soát: `autotrade_v3/lab/experiment.py`, `autotrade_v3/lab/run_manager.py`, `autotrade_v3/validation/gates_c.py`. Không ghi đè sửa lỗi V3-15D bằng bản V3-16.

## Cách làm việc từ nay

1. Antigravity làm việc trên nhánh công việc xuất phát từ `v3_lab` hoặc trực tiếp trên local `v3_lab`, test và tạo PR **base `v3_lab`**.
2. ChatGPT nghiệm thu chứng cứ; Codex kiểm toán độc lập khi cần.
3. Owner chốt cải tiến nào đưa Live; Claude Code mở **PR riêng từ `main` sang `main`**, chỉ port logic/config đã duyệt. Không merge nguyên Lab vào Live.
4. M1 chỉ dùng mô phỏng diễn biến TP/SL và kết quả backtest, không phải phụ thuộc bắt buộc của Live. Tín hiệu dùng M15 và nến tổng hợp đã đóng.
5. Dữ liệu M1 Parquet, kết quả P3 local không được tự nhận là đã có trong GitHub. Đồng bộ các file **chưa commit** trên máy Windows phải được Antigravity rà soát và push riêng; tuyệt đối không push API key, DB dump hoặc dataset gốc ngoài phạm vi được Owner đồng ý.
6. Giữ nguyên mọi nhánh cũ để tra cứu, không force-push hoặc xóa lịch sử. Không nâng GitHub `v3_lab` thành default branch nếu chưa được Owner duyệt.

**Tình trạng kiểm thử sau hợp nhất:** Các test trên từng nhánh là bằng chứng theo SHA gốc; chưa chứng minh tích hợp đa nhánh PASS cho commit hợp nhất. CI/Mypy có lỗi tồn tại tại nhánh V3-15D (Dashboard), phải báo cáo chính xác, không âm thầm nâng baseline hay né gate. Kiểm tra tập trung những file hợp nhất trước khi ghi nhận nghiệm thu Lab.

Xem thêm [quy tắc 5 AI](../governance/AI_ROLES_WORKFLOW.md).

### Đồng bộ PLUS49 qua HTTPS (#204)

Đặt RECONCILE_API_URL là HTTPS origin của backend AutoTrade, RECONCILE_SOURCE_ID là định danh nguồn đã xác minh và RECONCILE_READ_TOKEN trong môi trường của tiến trình Streamlit. Route đồng bộ yêu cầu PR #202 được triển khai sau phê duyệt. Nút Đồng bộ lưu snapshot, checksum, watermark và kết quả L1–L5 vào data/reconcile_nhanhoa/current.json. Cập nhật Forward vẫn là tác vụ riêng và giữ pipeline local hiện có. Lỗi kết nối, nguồn, nến stale hoặc trang chưa hoàn chỉnh giữ snapshot đã công bố gần nhất.

RECONCILE_LIVE_CODE_ROOT trỏ tới checkout sạch của mã Live đang chạy và RECONCILE_LIVE_SHA là SHA đã xác minh. Thiếu checkout, SHA hoặc replay bị giới hạn thời gian thì L2 hiện PARTIAL, cùng lý do. Mặc định xem một giờ gần nhất với warmup theo registry. RECONCILE_COMPARE_HOURS cho phép 1–24 giờ. Đối chiếu thời điểm xa hơn có thể bị giới hạn bởi thời gian replay và độ phủ DB. Mỗi lần đọc lại 24 giờ quanh watermark và mỗi ngày quét lại 31 ngày sự kiện cùng cửa sổ warmup của nến. API không có snapshot xuyên các trang và không xuất bằng chứng fill/position bổ sung. PnL lý thuyết M15 dùng giá tín hiệu và notional 100 USDT trước phí/funding. Nến chạm cả TP lẫn SL ghi INCONCLUSIVE.
