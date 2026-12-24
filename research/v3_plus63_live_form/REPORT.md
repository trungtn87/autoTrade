# Báo cáo `PLUS63_LIVE_FORM` & Đánh giá bộ lọc vào lệnh (`main@55b05de`)

**Phạm vi:** Local offline (`v3_lab`, dữ liệu M1/M15/funding `[2023-11-01, 2026-11-01)` UTC, notional `\$100/lệnh`, vốn `\$1,000`). Giữ nguyên `v3_plus61_official/`, `v3_plus63_official/`, `main`, live, DB và BingX.
**Kiểm tra khớp (Hard Gate):** **PASS 100%** — 61 chiến lược cũ trùng tuyệt đối `ALL_17_B` (`no_order_edit_portfolio.csv` & `no_order_edit_per_strategy.csv`, `|Δ| ≤ 1e-6`), 2 chiến lược mới (`O2_ETH_H4_44`, `O8_BTC_H6_176`) trùng tuyệt đối `PLUS63_OPT_V1`; `be_count=0`, `time_stop_count=0`.
**Hàm bộ lọc:** gọi trực tiếp `evaluate_entry_veto` nguyên bản trong `55b05de:autotrade_v3/execution_guard/entry_veto.py` (`peer_unavailable=0` trên 1,063 lệnh).

---

## Phần 1. Danh mục `PLUS63_LIVE_FORM` (63 CL, không BE / không time-stop)

| Profile | Kỳ | Trades | PnL (`$`) | PF | M2M DD (`$`) | Net/M2M | ΔPnL vs `PLUS63_OPT_V1` | ΔDD vs `PLUS63_OPT_V1` |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `IDEAL` | FULL | 8,842 | +4,084.58 | 1.561 | 218.06 | 18.73 | −61.27 | +15.58 |
| `IDEAL` | DEV / VAL / HOLD | 5,721 / 1,557 / 1,564 | +2,935.14 / +737.29 / +412.15 | 1.617 / 1.570 / 1.333 | 91.08 / 117.62 / 208.36 | 32.23 / 6.27 / 1.98 | −45.55 / −22.16 / +6.44 | −2.42 / +12.43 / +5.88 |
| `BASE` | FULL | 8,842 | +3,747.81 | 1.504 | 236.46 | 15.85 | −67.79 | +18.40 |
| `BASE` | DEV / VAL / HOLD | 5,721 / 1,557 / 1,564 | +2,735.27 / +672.08 / +340.45 | 1.564 / 1.508 / 1.268 | 100.22 / 130.82 / 213.97 | 27.29 / 5.14 / 1.59 | −46.36 / −20.97 / −0.47 | −1.51 / +14.06 / +1.33 |
| **`STRESS`** | **FULL** | **8,842** | **+3,255.63** | **1.424** | **254.23** | **12.81** | **−67.52** | **+15.69** |
| **`STRESS`** | DEV / VAL / HOLD | 5,721 / 1,557 / 1,564 | +2,412.85 / +601.25 / +241.54 | 1.483 / 1.443 / 1.184 | 104.20 / 142.92 / 238.16 | 23.16 / 4.21 / 1.01 | −49.92 / −22.50 / +4.89 | −1.51 / +17.60 / −0.38 |

---

## Phần 2. Đánh giá 7 bộ lọc vào lệnh (`D6` & `NO_SUN`) trên `PLUS63_LIVE_FORM` (`STRESS`)

*(ΔPnL = có lọc − không lọc; **PnL bị chặn < 0** nghĩa là lọc đã né được lỗ. Quy tắc chọn tự động **không nhìn HOLD**: chỉ giữ nếu ΔPnL > 0 ở cả `DEV` lẫn `VAL`.)*

| Chiến lược (Luật) | Kỳ | Không lọc (n / PnL / PF / DD) | Có lọc (n / PnL / PF / DD) | Chặn (`W`/`L`) | PnL bị chặn | ΔPnL (`DEV` / `VAL` / `HOLD`) | Kết luận |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | --- |
| `BTC-USDT/104` (D6) | FULL | 89 / +22.42 / 1.53 / 8.53 | 77 / +19.52 / 1.53 / 8.15 | 12 (`4W`/`8L`) | **+2.90** | +0.02 / **−1.46** / **−1.46** | **nên tắt** |
|  | HOLD | 18 / +1.64 / 1.18 / 7.55 | 16 / +0.18 / 1.02 / 6.84 | 2 (`1W`/`1L`) | +1.46 | *(BASE: −0.22 / −1.52 / −1.52)* | *(bỏ lỡ lãi, hại cả VAL/HOLD)* |
| `ETH-USDT/31007` (D6) | FULL | 105 / +76.37 / 1.64 / 20.33 | 96 / +91.34 / 1.88 / 18.19 | 9 (**`0W`/`9L`**) | **−14.97** | **+10.11 / +3.21 / +1.65** | **nên giữ** |
|  | HOLD | 18 / +8.28 / 1.39 / 15.35 | 17 / +9.93 / 1.50 / 13.70 | 1 (`0W`/`1L`) | −1.65 | *(3/3 kỳ đều lợi rõ; lưu ý trễ BTC)* |  |
| `ETH-USDT/31008` (D6) | FULL | 248 / +120.99 / 1.47 / 27.15 | 232 / +130.16 / 1.55 / 24.31 | 16 (`2W`/`14L`) | **−9.17** | **+3.48 / +2.84 / +2.85** | **nên giữ** |
|  | HOLD | 40 / +12.96 / 1.31 / 21.67 | 38 / +15.81 / 1.40 / 19.17 | 2 (`0W`/`2L`) | −2.85 | *(3/3 kỳ đều lợi; DD −2.84)* |  |
| `ETH-USDT/31009` (D6) | FULL | 188 / +54.68 / 1.25 / 32.75 | 175 / +56.53 / 1.28 / 29.59 | 13 (`3W`/`10L`) | **−1.85** | +1.78 / **−3.24** / +3.30 | **chưa đủ mẫu** |
|  | HOLD | 30 / −10.29 / 0.74 / 21.43 | 28 / −6.99 / 0.81 / 18.13 | 2 (`0W`/`2L`) | −3.30 | *(DEV+HOLD dương nhưng VAL âm; FULL +1.85 mỏng → nên tắt nếu ưu tiên khớp local)* |  |
| `ETH-USDT/31022` (D6) | FULL | 32 / +36.95 / 2.13 / 11.92 | 26 / +42.91 / 2.92 / 9.90 | 6 (`1W`/`5L`) | **−5.96** | +3.91 / +2.05 / 0.00 | **chưa đủ mẫu** |
|  | HOLD | 3 / +6.72 / 4.32 / 2.63 | 3 / +6.72 / 4.32 / 2.63 | 0 | 0.00 | *(Đạt DEV+VAL nhưng chỉ 6 lệnh bị chặn, 0 lệnh ở HOLD)* |  |
| `ETH-USDT/31030` (D6) | FULL | 43 / +31.97 / 1.76 / 10.60 | 37 / +35.97 / 2.07 / 8.95 | 6 (`1W`/`5L`) | **−4.01** | +2.36 / +1.65 / 0.00 | **chưa đủ mẫu** |
|  | HOLD | 7 / +1.77 / 1.26 / 7.04 | 7 / +1.77 / 1.26 / 7.04 | 0 | 0.00 | *(Đạt DEV+VAL nhưng chỉ 6 lệnh bị chặn, 0 lệnh ở HOLD)* |  |
| `ETH-USDT/1` (NO_SUN) | FULL | 358 / +32.05 / 1.13 / 23.74 | 294 / +52.92 / 1.27 / 20.95 | 64 (`12W`/`52L`) | **−20.88** | **+12.49 / +1.60 / +6.79** | **nên giữ** |
|  | HOLD | 67 / +1.00 / 1.02 / 13.57 | 53 / +7.79 / 1.22 / 11.78 | 14 (`2W`/`12L`) | −6.79 | *(Không phụ thuộc nến BTC; lợi cả 3/3 kỳ)* |  |

### So sánh danh mục 63 chiến lược (`STRESS` / `BASE`, chi tiết xem `entry_veto_portfolio.csv`)

| Phương án | #Lọc | `STRESS` FULL (PnL / PF / DD) | `STRESS` HOLD (PnL / PF / DD) | `BASE` FULL (PnL / DD) | Δ vs `NO_VETO` (`STRESS` FULL / HOLD) |
| --- | :---: | :---: | :---: | :---: | :---: |
| `NO_VETO` (khớp local thuần) | 0 | +3,255.63 / 1.424 / 254.23 | +241.54 / 1.184 / 238.16 | +3,747.81 / 236.46 | — |
| `ALL_7_VETO` (`main@55b05de`) | 7 | +3,309.56 / 1.439 / 252.99 | +254.67 / 1.197 / 233.63 | +3,797.97 / 235.55 | **+53.93** (DD −1.24) / **+13.13** (DD −4.53) |
| **`DEV_VAL_BETTER_ONLY`** | **5** | **+3,310.61 / 1.438 / 250.81** | **+252.83 / 1.195 / 234.35** | **+3,799.77 / 233.34** | **+54.98** (DD **−3.41**) / **+11.29** (DD −3.81) |

*(5 bộ lọc chọn tự động **không nhìn HOLD** ở `STRESS` lẫn `BASE` đều trùng nhau: `ETH-USDT/31007`, `ETH-USDT/31008`, `ETH-USDT/31022`, `ETH-USDT/31030`, `ETH-USDT/1`. Loại `BTC-USDT/104` và `ETH-USDT/31009`.)*

### Lưu ý minh bạch về `HOLD` & vận hành live
- **Tính độc lập của `HOLD`**: Danh mục `DEV_VAL_BETTER_ONLY` được chọn **thuần túy từ `DEV` & `VAL`** (không nhìn `HOLD`), sau đó mới đo trên `HOLD`. Riêng **bất kỳ quyết định giữ/bỏ thêm** nào dựa vào cột `HOLD` (ví dụ thấy `ETH-USDT/31009` có `HOLD +3.30` hay `ETH-USDT/31022`, `ETH-USDT/31030` có 0 lệnh `HOLD`) đều là quyết định **sau khi đã xem `HOLD`** — khi đó `HOLD` không còn là kiểm chứng độc lập.
- **Độ trễ nến BTC trên live (~35s, sự cố 24/12 16:00 UTC ở TV07)**: Riêng **D6** phụ thuộc nến `BTC` đóng kịp cho lệnh `ETH`, nên thực tế live có thể thỉnh thoảng `fail-open`. Với `ETH TV07` (+14.97, 0W/9L) và `ETH TV08` (+9.17, 2W/14L), lợi ích D6 đáng kể nên vẫn đáng giữ (kèm tối ưu retry nến peer nếu cần). Ngược lại `BTC C14` hại (−2.90), còn `ETH TV09` lợi mỏng (+1.85) → tắt để gọn. **`ETH C1` (`NO_SUN`)** không cần nến peer, tránh được `−$20.88` ở cả 3/3 kỳ → **nên giữ rõ rệt nhất**.

**Tệp xuất trong `research/v3_plus63_live_form/`:** `TRADE_LEDGER_PLUS63_LIVE_FORM.parquet`, `REGISTRY_63_LIVE_FORM.csv`, `combo_semantics.csv` (19 cột, BE & `max_bars_held` trống), `PORTFOLIO_SUMMARY.csv`, `entry_veto_per_strategy.csv`, `entry_veto_portfolio.csv`, `entry_veto_blocked_trades_stress.csv`, `build_plus63_live_form.py`, `eval_entry_veto_live_form.py`, `PART1_MANIFEST.json`, `PART2_META.json`.
