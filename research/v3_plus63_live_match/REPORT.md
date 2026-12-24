# Báo cáo Benchmark Local `PLUS63_LIVE_MATCH_V1`

**Quyết định chủ dự án (24/12/2026):** giữ nguyên cả 7 bộ lọc vào lệnh trên live (`main@6075e4b`) và tích hợp chúng vào benchmark local chính thức (`PLUS63_LIVE_MATCH_V1`), trên nền `PLUS63_LIVE_FORM` (commit `163513d`: 63 chiến lược, không hòa vốn BE, không time-stop). Bản trước `PLUS63_OPT_V1` (`research/v3_plus63_official/`), `v3_plus61_official/`, `v3_plus63_live_form/`, `main`, live, DB và BingX được giữ nguyên không sửa đổi.

## Cấu hình bộ lọc vào lệnh (`entry_veto`)
- Gọi trực tiếp hàm nguyên bản `evaluate_entry_veto` trong `main@6075e4b:autotrade_v3/execution_guard/entry_veto.py` (**SHA-256:** `b886ce1fabbde84215a6409d5713d422df398127d87ded7399c3bd2c62bbdb7c`, giống hệt `55b05de`).
- **Chạy trước guard** trên toàn bộ tín hiệu ứng viên của 7 chiến lược:
  - **`D6` (6 chiến lược):** `BTC-USDT/104` (C14), `ETH-USDT/31007` (TV07), `ETH-USDT/31008` (TV08), `ETH-USDT/31009` (TV09), `ETH-USDT/31022` (TV22), `ETH-USDT/31030` (TV30).
  - **`NO_SUN` (1 chiến lược):** `ETH-USDT/1` (C1).
  - **`NONE` (56 chiến lược còn lại):** giữ nguyên từng lệnh từ `PLUS63_LIVE_FORM`.
- `peer_unavailable_count = 0` trên toàn bộ 3 năm dữ liệu local.

## Bảng đối chiếu điều kiện đạt (`tol ≤ 1e-3`)

### 1. Mốc `STRESS` theo yêu cầu

| Giai đoạn | Số lệnh (Thực tế / Mốc) | PnL `\$` (Thực tế / Mốc) | Drawdown M2M `\$` (Thực tế / Mốc) | ΔPnL / ΔDD | Kết quả |
| :---: | :---: | :---: | :---: | :---: | :---: |
| **FULL** | 8,716 / 8,716 | +3,309.559 / +3,309.559 | 252.990 / 252.990 | −0.000027 / −0.000033 | **PASS** |
| **DEV** | 5,642 / 5,642 | +2,447.001 / +2,447.001 | 101.542 / 101.542 | −0.000011 / −0.000025 | **PASS** |
| **VAL** | 1,531 / 1,531 | +607.890 / +607.890 | 142.460 / 142.460 | +0.000022 / +0.000035 | **PASS** |
| **HOLD** | 1,543 / 1,543 | +254.668 / +254.669 | 233.631 / 233.632 | −0.000038 / −0.000031 | **PASS** |

### 2. Toàn bộ 3 profile × 4 giai đoạn vs `ALL_7_VETO` (`entry_veto_portfolio.csv`)

| Profile | Giai đoạn | Trades | PnL (`\$`) | PF | M2M DD (`\$`) | ΔPnL vs `ALL_7_VETO` | ΔDD vs `ALL_7_VETO` | Kết quả |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `IDEAL` | FULL | 8,716 | +4,132.3344 | 1.5767 | 217.3712 | −0.000027 | +0.000026 | **PASS** |
| `IDEAL` | DEV | 5,642 | +2,965.4697 | 1.6344 | 89.2706 | +0.000041 | +0.000010 | **PASS** |
| `IDEAL` | VAL | 1,531 | +742.6282 | 1.5843 | 117.5101 | +0.000025 | +0.000008 | **PASS** |
| `IDEAL` | HOLD | 1,543 | +424.2364 | 1.3480 | 205.8432 | +0.000007 | +0.000044 | **PASS** |
| `BASE` | FULL | 8,716 | +3,797.9678 | 1.5190 | 235.5491 | +0.000011 | +0.000026 | **PASS** |
| `BASE` | DEV | 5,642 | +2,767.0715 | 1.5803 | 97.6230 | −0.000006 | +0.000026 | **PASS** |
| `BASE` | VAL | 1,531 | +677.9384 | 1.5212 | 130.5770 | +0.000042 | −0.000034 | **PASS** |
| `BASE` | HOLD | 1,543 | +352.9579 | 1.2825 | 211.3292 | −0.000025 | +0.000021 | **PASS** |
| `STRESS` | FULL | 8,716 | +3,309.5593 | 1.4387 | 252.9900 | −0.000027 | −0.000033 | **PASS** |
| `STRESS` | DEV | 5,642 | +2,447.0009 | 1.4978 | 101.5419 | −0.000011 | −0.000025 | **PASS** |
| `STRESS` | VAL | 1,531 | +607.8899 | 1.4556 | 142.4600 | +0.000022 | +0.000035 | **PASS** |
| `STRESS` | HOLD | 1,543 | +254.6685 | 1.1967 | 233.6315 | −0.000038 | −0.000031 | **PASS** |

### 3. Kiểm tra bổ sung
- **Số lệnh bị bỏ so với `PLUS63_LIVE_FORM` (`STRESS`):** đúng **126 lệnh** (thêm 0 lệnh), tất cả thuộc 7 chiến lược có bộ lọc (`BTC-USDT/104`: 12, `ETH-USDT/1`: 64, `ETH-USDT/31007`: 9, `ETH-USDT/31008`: 16, `ETH-USDT/31009`: 13, `ETH-USDT/31022`: 6, `ETH-USDT/31030`: 6) — **PASS**.
- **56 chiến lược còn lại (`entry_veto=NONE`):** trùng tuyệt đối từng lệnh trên cả `IDEAL`, `BASE`, `STRESS` (`strategy_key`, `signal_close_ms`, `side`, `entry_time_ms`, `exit_time_ms`, `exit_reason`, `pnl_own_entry`) — **PASS**.
- **BE & time-stop:** `be_count = 0`, `time_stop_count = 0` trên toàn bộ 3 profile × 4 giai đoạn — **PASS**.

## Ghi chú bắt buộc khi đối chiếu với live
- Backtest coi nến của đồng coin kia luôn có đúng giờ (`peer_unavailable = 0`). Ở live, nến BTC đôi khi về chậm và D6 của 5 chiến lược ETH bị bỏ qua (`fail-open`), nên live có thể có thêm vài lệnh mà local không có. Khi đối chiếu, xếp các lệnh đó vào nhóm **"D6 thiếu nến BTC"**, không tính là lỗi.
- Quyết định giữ `ETH-USDT/31009` (TV09) và `BTC-USDT/104` (C14) được đưa ra sau khi đã xem dữ liệu `HOLD`, nên `HOLD` không còn là kiểm chứng độc lập cho hai chiến lược đó.

## Tệp xuất trong `research/v3_plus63_live_match/`
- `TRADE_LEDGER_PLUS63_LIVE_MATCH.parquet` (có cột `entry_veto`: `D6` / `NO_SUN` / `NONE`)
- `REGISTRY_63_LIVE_MATCH.csv` (63 dòng, có cột `entry_veto`, BE & `max_bars_held` trống)
- `combo_semantics.csv` (63 dòng × 20 cột: 19 cột chuẩn + `entry_veto`)
- `BLOCKED_SIGNALS.csv` (126 tín hiệu bị chặn kèm lý do, `peer_atr`, `would_fill_no_veto`)
- `PORTFOLIO_SUMMARY.csv`, `COMPARISON_PORTFOLIOS.csv`, `PER_STRATEGY.csv`, `MONTHLY_SUMMARY.csv`
- `dashboard/index.html`, `dashboard/data.json`, `open_dashboard.bat`
- `RUN_MANIFEST.json`, `build_plus63_live_match.py`, `build_dashboard.py`, `REPORT.md`
