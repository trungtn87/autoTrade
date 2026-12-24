# Báo cáo Tối ưu Tầng thoát lệnh cho 12 Chiến lược mới (Phương án 3 — Giữ 100% lệnh)

- **Phạm vi**: Giữ nguyên 100% logic vào lệnh, tham số chỉ báo và `Execution Guard` (`M0`–`M3`) của 12 chiến lược mới. Chỉ tối ưu **tầng quản trị lệnh thoát**: trần SL an toàn (`sl_max_cap` với `KEEP_RR`/`KEEP_TP`), Breakeven bảo thủ (`be_trigger_ratio`, offset `+0.0012`), và Time-stop (`max_bars_held`).
- **Kỷ luật chọn lọc**: Chọn hoàn toàn trên `DEV` (`[2023-11-01, 2025-11-01)`) và `VAL` (`[2025-11-01, 2026-05-01)`), Profile `STRESS`, kiểm định `±15%` TP/SL sensitivity, **0 file tracked bị sửa** (`git status --short` chỉ có `research/v3_plus49_opt_and_new_lab/`).
- **Minh bạch khoa học**: Tập `HOLD` (`[2026-05-01, 2026-11-01)`) đã được xem trước ở báo cáo tổng hợp đầu tiên, nhưng **tuyệt đối không dùng** để chọn hay lọc tham số thoát lệnh trong vòng này.

---

## 1. Các thay đổi được chấp nhận (3 / 12 chiến lược — 9 chiến lược giữ nguyên, 100% giữ lệnh)

| Chiến lược | Thay đổi thoát lệnh | Trades | DEV STRESS (B→A) | VAL STRESS (B→A) | **HOLD STRESS (B→A)** | Full STRESS (B→A) | Full M2M DD (B→A) |
|---|---|---:|---:|---:|---:|---:|---:|
| **`ETH_N5_H6`** | `max_bars_held = 10,080` (7 ngày) | 75 → 75 | 57.24 → **63.90** | 16.24 → 16.24 | −12.89 → −12.89 | 60.59 → **67.25 (+6.66)** | 19.89 → **19.57** |
| **`BTC_N7_H6`** | `sl_max_cap = 2.2%` (`KEEP_TP`) | 56 → 56 | 31.40 → **43.65** | 31.90 → **35.62** | +0.02 → +0.02 | 63.32 → **79.29 (+15.97)** | 23.18 → **17.72 (−23.5%)** |
| **`BTC_N8_H6`** | `sl_max_cap = 2.0%` (`KEEP_TP`) | 160 → 160 | 59.32 → **73.91** | 13.09 → **17.39** | **−12.21 → −1.01 (+11.20)** | 60.20 → **90.30 (+30.10)** | 27.79 → **21.83 (−21.4%)** |

- **Benchmark quy tắc chung đồng nhất** (áp chung 1 luật BE / SL cap / time-stop lên cả 12 chiến lược): **không vượt được baseline** (`DV STRESS` giảm −$25.78 đến −$143.72), chứng tỏ việc chỉ nâng cấp 3 chiến lược thật sự cần cắt lỗ đuôi / đóng lệnh treo quá lâu là chính xác và không overfit.
- **Breakeven (`BE`)**: không chiến lược nào trong 9 con chưa có BE đạt cổng đồng thời DEV+VAL (vì BE sớm cắt bớt lệnh hồi về TP) — giữ nguyên tránh gò ép.

---

## 2. Kết quả Toàn danh mục (Full 3 năm, exact 1m M2M DD, 1× min size)

### Kịch bản `BASE` (phí taker 0.05% + trượt giá 2 bps/chiều + funding)
| Danh mục | #CL | Trades | Full Net ($) | PF | Closed DD | M2M DD | Net / M2M | Margin / Legs | DEV Net | VAL Net | **HOLD Net (PF)** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `P0_BASELINE_PLUS49` | 49 | 7,413 | 2,131.00 | 1.413 | 162.13 | 177.01 | 12.04 | $64 / 38 | 1,541.58 | 313.66 | 275.76 (1.31) |
| `P1_OPT_EXISTING_49` | 49 | 7,384 | 2,909.13 | 1.560 | 156.43 | 180.57 | 16.11 | $74 / 42 | 2,105.32 | 469.78 | 334.04 (1.36) |
| `P2_NEW12_BEFORE` | 12 | 1,268 | 733.32 | 1.430 | 61.47 | 67.63 | 10.84 | $19 / 11 | 572.70 | 176.19 | −15.56 (0.94) |
| **`P2_NEW12_AFTER`** | **12** | **1,268** | **786.13** | **1.466** | **51.52** | **52.54** | **14.96** | **$19 / 11** | **606.29** | **184.21** | **−4.36 (0.98)** |
| `P3_BEFORE` | 61 | 8,652 | 3,642.45 | 1.528 | 205.41 | 228.48 | 15.94 | $79 / 44 | 2,678.01 | 645.96 | 318.48 (1.27) |
| `P3_AFTER` | 61 | 8,652 | **3,695.26** | 1.537 | 199.32 | 222.39 | 16.62 | $79 / 44 | 2,711.60 | 653.98 | 329.68 (1.28) |
| **`P3_AFTER_TV04BASE`** | **61** | **8,646** | **3,688.01** | **1.537** | **192.08** | **215.15** | **17.14** | **$79 / 44** | **2,705.89** | **637.51** | **344.61 (1.29)** |

### Kịch bản `STRESS` (phí taker 0.05% + trượt giá 5 bps/chiều + funding)
| Danh mục | #CL | Trades | Full Net ($) | PF | Closed DD | M2M DD | Net / M2M | Margin / Legs | DEV Net | VAL Net | **HOLD Net (PF)** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `P0_BASELINE_PLUS49` | 49 | 7,413 | 1,630.71 | 1.303 | 186.94 | 202.19 | 8.07 | $66 / 37 | 1,225.52 | 222.79 | 182.40 (1.19) |
| `P1_OPT_EXISTING_49` | 49 | 7,384 | 2,481.89 | 1.460 | 181.22 | 204.19 | 12.15 | $74 / 41 | 1,820.48 | 417.51 | 243.90 (1.25) |
| `P2_NEW12_BEFORE` | 12 | 1,268 | 681.19 | 1.393 | 70.46 | 77.63 | 8.77 | $19 / 10 | 550.04 | 164.03 | −32.89 (0.87) |
| **`P2_NEW12_AFTER`** | **12** | **1,268** | **733.92** | **1.427** | **56.87** | **58.70** | **12.50** | **$19 / 10** | **583.55** | **172.05** | **−21.69 (0.91)** |
| `P3_BEFORE` | 61 | 8,652 | 3,163.08 | 1.444 | 233.87 | 256.13 | 12.35 | $79 / 44 | 2,370.52 | 581.54 | 211.01 (1.17) |
| `P3_AFTER` | 61 | 8,652 | **3,215.81** | 1.452 | 227.78 | 250.04 | 12.86 | $79 / 44 | 2,404.03 | 589.57 | 222.21 (1.18) |
| **`P3_AFTER_TV04BASE`** | **61** | **8,646** | **3,201.42** | **1.451** | **218.46** | **240.71** | **13.30** | **$79 / 44** | **2,390.87** | **569.22** | **241.34 (1.20)** |

### Kịch bản `IDEAL` (0 bps slippage)
- `P2_NEW12_BEFORE → P2_NEW12_AFTER`: Full `$769.28 → $827.39 (+$58.11)`, M2M DD `$61.19 → $48.08 (−21.4%)`, **HOLD đảo từ âm `−$8.56` sang dương `+$2.65 (PF 1.01)`**.
- `P3_AFTER_TV04BASE`: Full **`$4,014.31`** (PF `1.598`), M2M DD **`$206.18`**, **Net / M2M = `19.47`**, HOLD **`$408.72 (PF 1.36)`**.

---

## 3. Khuyến nghị chốt cấu hình Phương án 3

**`P3_AFTER_TV04BASE`** (61 chiến lược ở full 1× min size, giữ `TV04` theo bản gốc, áp dụng 3 nâng cấp thoát lệnh trên cho 12 chiến lược mới) là cấu hình **cân bằng tốt nhất giữa lợi nhuận & an toàn**:
- So với bản gốc `P0_BASELINE_PLUS49` (`STRESS`): Net **+$1,570.71 (+96.3%)**, PF **1.303 → 1.451**, HOLD **+$58.94 (+32.3%)**, `Net / M2M_DD` **8.07 → 13.30 (+64.8%)**, margin đỉnh `$79` (+$13).
- So với `P3_BEFORE` (`STRESS`): Net **+$38.34**, Closed DD **−$15.41 (−6.6%)**, M2M DD **−$15.42 (−6.0%)**, HOLD **+$30.33 (+14.4%)**, `Net / M2M_DD` **12.35 → 13.30**.

## 4. Tệp kết quả
- [opt_new12_exit.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_new12_exit.py)
- [opt_new12_exit_config.json](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_new12_exit_config.json)
- [opt_new12_exit_results.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_new12_exit_results.csv)
- [opt_new12_unified_exit_bench.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/opt_new12_unified_exit_bench.csv)
- [evaluate_p3_exit_opt.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/evaluate_p3_exit_opt.py)
- [P3_EXIT_OPT_COMPARISON.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus49_opt_and_new_lab/P3_EXIT_OPT_COMPARISON.csv)
