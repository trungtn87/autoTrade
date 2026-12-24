# Tóm tắt Tối ưu hóa Nhóm ICT6 (PLUS49 — Subagent B)

## 1. Quy tắc & Kiểm chứng Anti-Overfit
- Dữ liệu chỉ dùng `DEV [2023-11-01, 2025-11-01)` và `VAL [2025-11-01, 2026-05-01)` (cắt M15 `< 2026-05-01` trước khi tính feature và luôn truyền `end_ms_exclusive=HOLD_START_MS`). **HOLD (`>= 2026-05-01`) hoàn toàn chưa được chạm tới.**
- Kiểm tra đồng bộ tín hiệu baseline (`sl_buffer_atr=0.25, rr_ratio=2.0`) với `baseline_signals_49.parquet`: **PASS 100% (738/738 tín hiệu DEV+VAL, sai số TP/SL = 0.0)**.
- Toàn bộ thay đổi chỉ nằm ở hình học thoát lệnh (SL buffer, safe SL clamp, RR cố định, BE bảo thủ từ nến M1 kế tiếp) — **không thêm lookahead, không dùng bộ lọc ATR tùy tiện**.

## 2. Kết quả Tổng hợp Danh mục ICT6 (6 chiến lược)

| Profile | Kỳ | Số lệnh (Retention) | Net Trước | Net Sau (Δ) | Closed DD (Trước→Sau) | M2M DD (Trước→Sau) | Net/M2M_DD (Trước→Sau) |
|---|---|---:|---:|---:|---:|---:|---:|
| BASE | DEV | 581→580 (99.8%) | +204.11 | +238.49 (+34.38) | 63.24→52.65 | 69.27→55.20 | 2.95→4.32 |
| BASE | VAL | 157→157 (100.0%) | +126.37 | +140.57 (+14.20) | 22.38→20.08 | 31.89→31.94 | 3.96→4.40 |
| BASE | DEV+VAL | 738→737 (99.9%) | +330.48 | +379.06 (+48.58) | 63.24→52.65 | 69.27→55.20 | 4.77→6.87 |
| STRESS | DEV | 581→580 (99.8%) | +174.29 | +211.51 (+37.22) | 64.73→53.72 | 70.77→56.37 | 2.46→3.75 |
| STRESS | VAL | 157→157 (100.0%) | +116.49 | +135.89 (+19.40) | 22.95→20.57 | 32.18→32.24 | 3.62→4.22 |
| STRESS | DEV+VAL | 738→737 (99.9%) | +290.78 | +347.40 (+56.61) | 64.73→53.72 | 70.77→56.37 | 4.11→6.16 |

## 3. Thay đổi Từng Chiến lược & Kiểm chứng Nhạy cảm ±15% TP/SL (STRESS, DEV+VAL)

| Chiến lược | Cấu hình chốt | Retention | DEV Net | VAL Net | DV Net | M2M DD | Net/M2M_DD | minS ±15% |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `BTC_HY08` | buf=0.35, minSL=0.6% | 99.5% | +45.93→+51.91 | +29.01→+30.35 | +74.94→+82.26 | 26.81→25.43 | 2.79→3.23 | +53.6→+65.1 |
| `ETH_HY08` | maxSL=4.0% | 100.0% | +16.47→+21.53 | +22.34→+36.33 | +38.82→+57.86 | 31.77→26.71 | 1.22→2.17 | +15.9→+36.1 |
| `ETH_A2` | RR=2.75, maxSL=4.0% | 100.0% | +50.54→+67.05 | +19.11→+21.33 | +69.66→+88.38 | 17.89→16.93 | 3.89→5.22 | +55.0→+73.2 |
| `ETH_A3` | maxSL=4.0% | 100.0% | +30.52→+31.79 | +22.63→+22.63 | +53.15→+54.42 | 19.71→19.54 | 2.70→2.78 | +38.4→+39.7 |
| `ETH_V3` | maxSL=4.0% | 100.0% | +18.29→+21.71 | +13.66→+13.66 | +31.95→+35.37 | 19.16→18.99 | 1.67→1.86 | +23.0→+26.4 |
| `ETH_ICT07` | maxSL=4.0%, BE=1.0R(+0.12%) | 100.0% | +12.54→+17.52 | +9.74→+11.59 | +22.27→+29.11 | 19.16→11.17 | 1.16→2.61 | +7.7→+20.1 |

## 4. Các Trục Đã Khảo sát và Loại bỏ
- **Guard mode (`M1`/`M2`/`M3` native M15 và chẩn đoán H1 fallback)**: `M1` giống hệt `M0` (0 thay đổi); `M2` giữ 86.4% lệnh nhưng giảm mạnh DEV STRESS (+174.3→+119.8, M2M DD tăng 70.8→86.1); `M3` giữ 87.8% lệnh nhưng giảm DEV STRESS (+174.3→+71.8, M2M DD tăng 70.8→79.3). Toàn bộ 6 chiến lược giữ **`M0`**.
- **Time-stop (`1440`/`2880`/`4320` phút)**: Đều làm giảm Net và tăng M2M DD trên toàn danh mục (DEV+VAL STRESS: +290.8 → +185.0 / +236.3 / +256.3). Loại bỏ.
- **Bộ lọc ATR/rvol M15 nhân quả**: `atr_pct <= 0.015` chỉ loại đúng 1 đợt biến động sốc ETH (quá đặc thù 1 sự kiện lịch sử — dễ overfit). Thay bằng **trần SL thống nhất 4.0% (`max_sl_pct=0.040`)** trên cả 5 chiến lược ETH để khóa rủi ro đuôi cho mọi cú sập tương lai mà vẫn giữ **100% lệnh**.
- **Chọn vùng phẳng thay vì đỉnh nhọn**:
  - `BTC_HY08`: chọn `sl_buffer_atr=0.35, min_sl_pct=0.006` (minS ±15% đạt `+65.1`, phẳng) thay vì `rr=2.25` (đỉnh hẹp, tụt ở `2.10` và `2.40`).
  - `ETH_A2`: chọn `rr=2.75` (điểm giữa vùng phẳng `[2.60, 3.25]`) thay vì điểm biên `3.00` — bản chất BB/KC squeeze breakout bắt nhịp mở rộng biến động xa hơn 2R.
  - `ETH_V3`: không bật BE vì `be_r=1.0` kéo VAL xuống 72% baseline (rớt cổng chấp nhận).
  - `ETH_HY08`: `max_sl_pct=0.040` cắt 4 lệnh SL cực đoan (4.6%–7.1%) — 3 lệnh DEV giảm lỗ trực tiếp, 1 lệnh VAL chuyển từ SL 6.04% sang TP 8.00%.

## 5. File Kết quả
- `research/v3_plus49_opt_and_new_lab/opt_ict6.py`
- `research/v3_plus49_opt_and_new_lab/opt_ict6_config.json`
- `research/v3_plus49_opt_and_new_lab/opt_ict6_results.csv`
- `research/v3_plus49_opt_and_new_lab/opt_ict6_summary.md`
