# Báo cáo Subagent C — Xây dựng Chiến lược Intraday Mới (`M15`, `30m`, `H1`, `H2`)

> **Tuân thủ Anti-Overfit (HOLD Untouched)**: Toàn bộ quá trình thiết kế, sàng lọc, kiểm định Guard/BE, kiểm tra tính độc lập, causality và sensitivity ±15% chỉ chạy trên **DEV** `[2023-11-01, 2025-11-01)` và **VAL** `[2025-11-01, 2026-05-01)`. M15 đầu vào bị cắt cứng `< 2026-05-01T00:00:00Z` và `simulate_signals` luôn truyền `end_ms_exclusive=HOLD_START_MS`. Không sử dụng M1 để tính feature hay sinh tín hiệu.

## 1. Tổng quan các họ chiến lược đã thử nghiệm

Tổng cộng **2,472 lượt cấu hình/kiểm toán** (Stage 1: 552, Stage 2: 1,910, Stage 3 Audit: 10 finalist/near-miss) trên cả `BTC-USDT` và `ETH-USDT` (đều lưu đầy đủ trong `new_intraday_results.csv`):

| Họ | Ý tưởng cấu trúc | TF thử | Kết quả Stage 2 (`both DEV & VAL > 0`) | Đạt FULL Gate (Stage 3) |
|---|---|---|---:|---:|
| **N1** | Rolling VWAP Z-Score Mean-Reversion | `M15`, `30m`, `H1` | 13 / 420 | **0** (2 near-miss rất sát) |
| **N2** | Liquidity Sweep / SFP Reversal | `30m`, `H1`, `H2` | 147 / 932 | **1** (`ETH-USDT H2`) |
| **N3** | Volatility Squeeze → Volume-Thrust Breakout | `30m`, `H2` | 25 / 278 | **2** (`ETH-USDT H2`, `BTC-USDT H2` — cùng bộ tham số) |
| **N4** | Deep Trend Pullback Exhaustion (causal `H4` EMA) | `30m`, `H1` | 5 / 280 | **1** (`BTC-USDT H1`) |

**Nhận xét chính từ dữ liệu DEV+VAL**:
- Dưới chi phí `STRESS` (taker 0.05% + trượt giá 0.05% mỗi chiều ≈ 0.20% khứ hồi), các chiến lược `M15`/`30m` có SL hẹp `0.6–0.8%` chịu hao hụt ma sát quá lớn (25–33% rủi ro mỗi lệnh). Khi chuyển sang khung trống **`H2`** hoặc đặt `sl_floor >= 0.8–1.2%`, edge thật nổi lên rõ ràng và tạo thành vùng plateau rộng.

---

## 2. 4 Chiến lược ĐƯỢC CHỌN (Đạt 100% Acceptance Gates)

Tất cả metric dưới đây tính trên **$100 notional / lệnh**, profile **`STRESS`** (kèm xác nhận `BASE > 0` cả DEV & VAL), `M2M_DD` quét chính xác từng nến M1 (`m2m_step=1`).

| Display ID | Family | Sym / TF | Guard / BE | Trades (DV) | DEV Net (PF) | VAL Net (PF) | DV Net (PF / WR) | M2M DD | Net / M2M DD | BUY / SELL Net | Corr Port / Max Corr / Max Ov | Causality / ±15% Sens |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **`N2_ETH_H2_LB48`** | N2 SFP Sweep | `ETH-USDT` / `H2` | `M3` / None | 151 | **+$69.53** (1.37) | **+$8.87** (1.17) | **+$78.40** (1.33 / 37.1%) | $23.80 | **3.29** | +$61.83 / +$16.57 | **-0.160** / 0.045 / 0.062 | PASS / **4/4 PASS** |
| **`N3_ETH_H2_BBKC12`** | N3 Squeeze BO | `ETH-USDT` / `H2` | `M3` / 0.6×TP | 64 | **+$20.79** (1.29) | **+$19.88** (2.92) | **+$40.67** (1.49 / 31.2%) | $20.50 | **1.98** | -$11.23 / +$51.89 | +0.186 / 0.160 / 0.075 | PASS / **4/4 PASS** |
| **`N3_BTC_H2_BBKC12`** | N3 Squeeze BO | `BTC-USDT` / `H2` | `M1` / 0.6×TP | 66 | **+$30.01** (1.58) | **+$1.18** (1.08) | **+$31.19** (1.48 / 37.9%) | $18.26 | **1.71** | +$4.55 / +$26.63 | +0.151 / 0.149 / 0.103 | PASS / **4/4 PASS** |
| **`N4_BTC_H1_RSI4`** | N4 H4-Pullback | `BTC-USDT` / `H1` | `M2` / None | 121 | **+$27.73** (1.35) | **+$4.69** (1.16) | **+$32.42** (1.30 / 33.9%) | $17.46 | **1.86** | +$9.03 / +$23.39 | +0.061 / 0.145 / 0.092 | PASS / **4/4 PASS** |

**Hiệu suất `BASE` (đối chiếu cả 2 giai đoạn)**:
- `N2_ETH_H2_LB48`: DEV `+$73.08`, VAL `+$9.86`
- `N3_ETH_H2_BBKC12`: DEV `+$22.27`, VAL `+$20.30`
- `N3_BTC_H2_BBKC12`: DEV `+$28.76`, VAL `+$1.51`
- `N4_BTC_H1_RSI4`: DEV `+$30.43`, VAL `+$5.64`

**Tổng hợp danh mục 4 chiến lược mới (cộng gộp DEV+VAL `STRESS`)**:
- **402 lệnh** | DEV **+$148.05** (`PF = 1.38`) | VAL **+$34.62** (`PF = 1.32`) | DV **+$182.67** (`PF = 1.37`)
- **M2M DD = $29.99** | **Net / M2M DD = 6.09** | **Corr vs `P3_PLUS49_GUARD17` = +0.0545** (gần như trực giao hoàn toàn!).

**Ma trận tương quan nội bộ & Dedup (Pearson / Signed Overlap)**:
- `N2_ETH_H2_LB48` vs cả 3 chiến lược còn lại đều có tương quan **ÂM** (`-0.108`, `-0.080`, `-0.088`) và overlap rất thấp (`0.012–0.046`).
- `N3_ETH_H2_BBKC12` vs `N3_BTC_H2_BBKC12` (cùng họ, khác symbol): corr `+0.073`, overlap `0.140` — hoàn toàn không trùng lặp!
- `N3_*` vs `N4_BTC_H1_RSI4`: corr `+0.014` đến `+0.103`, overlap `0.041`.

**Lưu ý minh bạch & rủi ro cần theo dõi trên HOLD**:
1. **`N3_ETH_H2_BBKC12`** có lợi nhuận nghiêng mạnh về chiều SELL (`BUY -$11.23 / SELL +$51.89`); nên theo dõi hiệu suất BUY/SELL trên HOLD. Tuy nhiên bộ tham số y hệt cũng thắng trên `BTC-USDT H2` (`N3_BTC_H2_BBKC12`, cả BUY và SELL đều dương), chứng tỏ cơ chế squeeze breakout thực sự tổng quát hóa chéo symbol.
2. **`N4_BTC_H1_RSI4`**: Guard `M2` cho kết quả gần như giống hệt `M0` (`+$32.42` vs `+$32.37`, không giảm lệnh — `drop = 0.0%`).
3. **`N3_BTC_H2_BBKC12` & `N3_ETH_H2_BBKC12`** dùng **`be_trigger_ratio = 0.6` (`be_offset_pct = 0.0012`)**: trên cả 2 symbol, BE tại 0.6×TP đều cải thiện DEV Net và giảm mạnh M2M DD (BTC: `$27.21 → $19.04`, ETH: `$17.22 → $16.77`).

---

## 3. Các Near-Miss đáng chú ý (KHÔNG đưa vào selected để tránh overfit)

| Candidate | Family | Sym / TF | Guard | Trades | DEV Net (PF) | VAL Net (PF) | M2M DD | Corr Port | Lý do chưa đạt gate |
|---|---|---|---|---:|---:|---:|---:|---:|---|
| `N1_BTC_30m_VWSTD` | N1 VWAP Z | `BTC-USDT` / `30m` | `M2` | 71 | +$20.35 (1.52) | +$0.72 (**1.06**) | $10.63 | -0.016 | Thiếu `0.02` ở `VAL PF >= 1.08` (causality & ±15% sens đều PASS!) |
| `N1_ETH_30m_ATRZ` | N1 VWAP Z | `ETH-USDT` / `30m` | `M2` | 143 | +$14.34 (**1.15**) | +$14.47 (1.67) | $23.34 | -0.057 | Thiếu `DEV PF >= 1.20` và `Net/M2M >= 1.5` (hiện `1.23`) |
| `N2_ETH_H2_LB60` | N2 SFP | `ETH-USDT` / `H2` | `M3` | 135 | +$58.72 (1.35) | +$13.58 (1.29) | **$25.15** | -0.153 | Vượt trần `M2M_DD <= $25.00` đúng **$0.15** (cùng họ với `LB48` nên không bị mất đa dạng hóa) |
| `N2_BTC_H2_LB24` | N2 SFP | `BTC-USDT` / `H2` | `M3` | 153 | +$23.99 (**1.16**) | +$7.59 (1.23) | $21.17 | -0.077 | `DEV PF 1.16`, `Net/M2M 1.49`, và 1/4 sens `(-15% TP)` = `-$1.41` |
| `N3_ETH_30m_BBKC8` | N3 Squeeze | `ETH-USDT` / `30m` | `M0` / BE 0.5 | 194 | +$17.45 (**1.15**) | +$29.41 (2.39) | **$29.83** | +0.281 | `DEV PF < 1.20`, `M2M_DD > $25.00` |
| `N4_BTC_H1_WILLR14` | N4 Pullback | `BTC-USDT` / `H1` | `M3` | 386 | +$42.33 (**1.16**) | +$7.52 (1.10) | **$46.74** | +0.274 | Quá nhiều lệnh, `M2M_DD` cao ($46.74), `DEV PF < 1.20` |

> Chủ ý **không** chỉnh tay thông số cho `N1_BTC_30m_VWSTD` chỉ để đẩy `VAL PF` từ `1.06` lên `1.08`, nhằm giữ tính khách quan trước tập `HOLD`.

---

## 4. Tệp đầu ra (trong `research/v3_plus49_opt_and_new_lab/`)

1. `new_strategies_intraday.py` — Mã nguồn module 4 họ chiến lược + `INTRADAY_STRATEGY_REGISTRY` (`N1_VWAP_ZSCORE`, `N2_SFP_SWEEP`, `N3_SQUEEZE_BREAKOUT`, `N4_TREND_PULLBACK`), sẵn sàng để Step 3 import và chạy full 3 năm (gồm HOLD).
2. `new_intraday_selected.json` — 4 cấu hình đã đóng băng kèm đầy đủ `params`, `guard_mode`, `be_trigger_ratio`, `be_offset_pct`, `max_bars_held`, `dev_val_metrics`, `independence`, `causality_pass`, `sensitivity_pass`.
3. `new_intraday_results.csv` — Toàn bộ **2,472 dòng** kết quả sàng lọc và kiểm toán qua 3 giai đoạn (không ẩn cấu hình lỗi/âm).
4. `new_intraday_summary.md` — Báo cáo tóm tắt tiếng Việt này.
