# PLUS61: Đánh giá bỏ dời SL (BE) và đóng theo thời gian (time-stop)

**Phạm vi:** Local offline (`v3_lab` commit `330602e`, `backtest_harness.py`, dữ liệu M1/M15/funding 2023-11-01 → 2026-11-01). Không sửa registry/config đã chốt, không đụng `main`, live, DB hay BingX.
**Kiểm tra khớp baseline:** **PASS 100%** — cả 17 chiến lược ở **A** khớp tuyệt đối số lệnh và PnL với `COMPARISON_LEDGERS.parquet` (`PLUS49_OPT_TV04BASE` + `NEW12_OPT`), và 14 chiến lược cũ ở **D** khớp tuyệt đối `PLUS49_GUARD17` trên cả 3 profile `IDEAL`/`BASE`/`STRESS` (`|diff| ≤ 1e-6`).

## 1. Tóm tắt danh mục (61 chiến lược, STRESS; 44 chiến lược khác giữ nguyên)

| Phương án danh mục | Số CL | FULL lệnh | FULL PnL (USD) | ΔPnL vs A | FULL M2M DD (USD) | ΔDD vs A | PF | HOLD PnL (USD) | HOLD DD (USD) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Tất cả 17 ở **A** (PLUS61 hiện tại) | 61 | 8,646 | +3,201.42 | 0.00 | 240.71 | 0.00 | 1.451 | +241.34 | 240.71 |
| Tất cả 17 ở **B** (TP/SL local, bỏ BE/TS) | 61 | 8,646 | +3,133.90 | **−67.52** | 249.20 | +8.49 | 1.425 | +246.23 | 240.33 |
| 14 cũ ở **D** (live cũ) + 3 N ở **B** | 61 | 8,641 | +2,927.20 | **−274.22** | 245.03 | +4.31 | 1.402 | +246.20 | 237.65 |
| 14 cũ ở **D** (live cũ), bỏ 3 N | 58 | 8,411 | +2,809.40 | **−392.02** | 237.54 | −3.17 | 1.405 | +263.61 | 217.85 |
| Chọn B/D theo DEV+VAL STRESS + 3 N ở **B** | 61 | 8,646 | +3,133.90 | **−67.52** | 249.20 | +8.49 | 1.425 | +246.23 | 240.33 |

*Ghi chú:* Trên **DEV+VAL STRESS PnL**, **14/14** chiến lược cũ đều có `B > D` nên phương án chọn tự động trùng hệt **ALL 17 ở B** (không nhìn HOLD khi chọn). Nếu chọn theo `Net/M2M DD` ở DEV+VAL STRESS, chỉ `BTC C13` và `BTC TV12` nghiêng về D. Trên `IDEAL`/`BASE` FULL, `B − A` lần lượt là **−\$61.27** (DD +\$8.59) và **−\$67.79** (DD +\$16.56).

## 2. Kết quả từng chiến lược (STRESS — PnL / MaxDD M2M, USD)

| Chiến lược | n (HOLD) | A: FULL | B: FULL | C: FULL | D: FULL | A: HOLD | B: HOLD | C: HOLD | D: HOLD | Kết luận |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| BTC C1 | 129 (15)\* | +46.83 / 7.3 | +40.64 / 10.4 | +42.98 / 9.6 | +33.31 / 9.0 | +2.37 / 4.4 | +3.05 / 5.4 | +3.05 / 5.4 | +5.28 / 3.2 | Mất nhiều nếu bỏ (−\$6.19; C: −\$3.85) |
| BTC C13 | 113 (19)\* | +52.02 / 11.0 | +50.40 / 16.7 | +50.35 / 14.2 | +33.40 / 8.8 | +16.89 / 6.0 | +19.76 / 5.7 | +15.34 / 5.7 | +12.84 / 5.4 | Bỏ được BE/TS (lưu ý DD B +\$5.6) |
| BTC C14 | 89 (18)\* | +22.05 / 9.1 | +22.42 / 8.5 | — | +23.34 / 9.3 | −1.47 / 9.1 | +1.64 / 7.6 | — | +4.03 / 6.3 | **Nên giữ TP/SL live cũ** (D > B > A) |
| BTC TV10 | 47 (4)\*\* | +22.10 / 8.6 | +20.50 / 9.0 | — | +16.82 / 8.3 | −2.77 / 4.5 | −2.77 / 4.5 | — | −2.11 / 4.1 | Bỏ được BE/TS (ít mẫu HOLD) |
| BTC TV12 | 147 (27) | +58.89 / 20.9 | +55.36 / 24.5 | — | +26.46 / 24.8 | −5.45 / 19.7 | −10.36 / 23.3 | — | −10.76 / 22.8 | Bỏ được BE/TS (HOLD giảm −\$4.90) |
| BTC TV21 | 115 (14)\*\* | +53.54 / 17.8 | +35.18 / 19.4 | — | +25.02 / 18.7 | +11.84 / 9.4 | +12.23 / 9.4 | — | +9.45 / 8.3 | Mất nhiều nếu bỏ (−\$18.36 / −34.3%) |
| BTC TV27 | 51 (5)\*\* | +26.46 / 7.7 | +19.08 / 10.3 | — | +14.74 / 10.7 | +8.55 / 2.5 | +7.23 / 3.8 | — | +5.88 / 3.8 | Mất nhiều nếu bỏ (−\$7.38 / −27.9%) |
| BTC TV28 | 129 (24) | +38.38 / 16.5 | +50.34 / 23.4 | — | +35.85 / 11.6 | −5.49 / 9.4 | −7.08 / 16.3 | — | +1.33 / 11.0 | Bỏ được BE/TS (B +\$11.96, DD +\$6.9) |
| ETH C1 | 358 (67) | +39.67 / 22.1 | +32.05 / 23.7 | +34.11 / 23.8 | −5.13 / 27.1 | +0.97 / 14.8 | +1.00 / 13.6 | +1.12 / 13.6 | +6.46 / 11.1 | Mất nhiều nếu bỏ (−\$7.63; C: −\$5.56) |
| ETH TV07 | 105 (18)\* | +74.16 / 18.7 | +76.37 / 20.3 | — | +44.78 / 18.2 | +2.29 / 15.4 | +8.28 / 15.4 | — | +3.73 / 13.7 | Bỏ được BE/TS (D mất guard M0→M1) |
| ETH TV08 | 248 (40) | +139.24 / 23.0 | +120.99 / 27.2 | — | +105.22 / 25.6 | +18.54 / 20.6 | +12.96 / 21.7 | — | +13.02 / 25.6 | Mất nhiều nếu bỏ (−\$18.25 / −13.1%) |
| ETH TV22 | 32 (3)\*\* | +37.87 / 9.0 | +36.95 / 11.9 | — | +13.37 / 10.4 | +6.72 / 2.6 | +6.72 / 2.6 | — | +5.29 / 2.3 | Bỏ được BE/TS (ít mẫu HOLD) |
| ETH TV30 | 43 (7)\*\* | +33.89 / 9.0 | +31.97 / 10.6 | — | +21.79 / 8.7 | +2.07 / 7.0 | +1.77 / 7.0 | — | −0.02 / 7.0 | Bỏ được BE/TS (ít mẫu HOLD) |
| ETH ICT07 | 110 (24) | +35.22 / 11.2 | +33.42 / 19.0 | — | +30.00 / 19.2 | +6.11 / 10.7 | +7.72 / 12.7 | — | +7.72 / 12.7 | Bỏ được BE/TS (nhưng DD +\$7.8/+70%) |
| N3 BTC H2 | 77 (11)\*\* | +27.31 / 18.3 | +28.47 / 27.2 | — | — | −3.87 / 7.0 | −2.26 / 6.9 | — | — | Bỏ được BE/TS (nhưng DD +\$9.0/+49%) |
| N3 ETH H2 | 78 (14)\*\* | +36.10 / 20.5 | +28.74 / 20.5 | — | — | −4.57 / 16.1 | −2.27 / 17.5 | — | — | Mất nhiều nếu bỏ (−\$7.35 / −20.4%) |
| N5 ETH H6 | 75 (8)\*\* | +67.25 / 19.6 | +60.59 / 19.9 | — | — | −12.89 / 17.4 | −12.89 / 17.4 | — | — | Mất nhiều nếu bỏ (−\$6.66 / −9.9%) |

*Cảnh báo mẫu HOLD:* **\*\*** = quá ít lệnh ở HOLD (`< 15`, 8 CL: TV22, TV10, TV27, TV30, N5 ETH H6, N3 BTC H2, TV21, N3 ETH H2); **\*** = ít mẫu (`15–19`, 4 CL: BTC C1, BTC C14, ETH TV07, BTC C13). Chỉ 5 CL có `n_hold ≥ 20` (ETH C1, ETH TV08, BTC TV12, BTC TV28, ETH ICT07). Riêng ETH TV07 ở D có `n=100` (`HOLD=16`) do guard M1 khác M0.

## 3. Khuyến nghị ngắn gọn

- **Bỏ hoàn toàn BE & time-stop (phương án B)** chỉ làm danh mục 61 chiến lược giảm **−\$67.52 (−2.1%)** FULL STRESS (DD +\$8.49) và **không kém hơn trên HOLD** (+\$4.89, DD −\$0.38). Có thể vận hành BingX không sửa lệnh đang mở nếu chấp nhận đánh đổi nhỏ này.
- **Không quay về hàng loạt TP/SL live cũ (D):** mất **−\$274.22 (−8.6%)** so với A (kém B **−\$206.69**), riêng `ETH C1` ở D lỗ **−\$5.13** FULL. Chỉ **`BTC C14`** rõ ràng tốt hơn ở D.
- **Nhóm mất nhiều nhất khi bỏ BE/TS** (tổng **−\$71.82** ở B): `BTC TV21` (−\$18.36), `ETH TV08` (−\$18.25), `ETH C1` (−\$7.63), `BTC TV27` (−\$7.38), `N3 ETH H2` (−\$7.35), `N5 ETH H6` (−\$6.66), `BTC C1` (−\$6.19). Ngoài ra `ETH ICT07` và `N3 BTC H2` mất ít PnL nhưng tăng mạnh MaxDD đơn lẻ khi bỏ BE (+70% / +49%).
- **3 chiến lược N (dùng B):** đóng góp **+\$117.80** FULL STRESS nhưng **−\$17.41** HOLD STRESS (33 lệnh) — cần theo dõi thêm mẫu ngoài mẫu trước khi đưa live.
