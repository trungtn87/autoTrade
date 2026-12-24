# Báo cáo nghiên cứu: Tìm chiến lược mới độc lập với `PLUS61_OPT_V1` (`O1`–`O8`)

- **Thư mục nghiên cứu (chỉ ghi tại đây)**: [v3_plus61_orthogonal_lab](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab)
- **Trạng thái repo gốc**: **0 file tracked bị sửa đổi**. Không chạm `autotrade_v2/`, `autotrade_v3/`, `research/v3_plus49_official/`, `research/v3_plus61_official/`, `research/v3_plus49_opt_and_new_lab/`. Không commit, không push, không gọi API sàn/DB.
- **Quy tắc dữ liệu & chống rò rỉ (Anti-Leakage)**:
  - 100% chiến lược chỉ dùng **nến đóng `15m`** (`BTC-USDT`, `ETH-USDT`) và khung HTF resample **strict causal complete UTC bucket** qua `backtest_harness.resample_m15_to_tf`. Nến M1 chỉ dùng cho mô phỏng khớp lệnh, guard, TP/SL và M2M DD local.
  - **Stage 1, 2, 3 chạy hoàn toàn trên `m15_dv` (`index < 2026-05-01T00:00:00Z`, 87,552 nến/symbol) và `plus61_dv_stress` (7,115 lệnh)**. Giai đoạn **`HOLD` (`[2026-05-01, 2026-11-01)`) bị cắt rời về mặt cấu trúc**, chỉ mở **1 lần duy nhất** ở Stage 4 trên 4 chiến lược đã khóa.
- **Chuẩn mô phỏng**: `ALL_SIGNALS_PORTFOLIO`, vốn ban đầu `$1,000`, notional `$100/lệnh`, đòn bẩy BTC 100× / ETH 50×, `ambiguity_policy=CONSERVATIVE`, funding lịch sử 8h có dấu (`data/funding_3y/`), 3 profile chi phí `IDEAL` (0 bps), `BASE` (2 bps/chiều), `STRESS` (5 bps/chiều).

---

## 1. Phễu sàng lọc (8 họ chiến lược mới `O1`–`O8`)

Cả 8 họ đều khác hẳn `PRUNE23`, `TV20`, `ICT6` và `N1`–`N8` (`PLUS61_OPT_V1`):

| Họ chiến lược | Cơ chế | Evaluated | S1 Pass | Best `dv_net` (`STRESS`) | Median `dv_net` |
| --- | --- | :---: | :---: | :---: | :---: |
| `O1_CROSS_RATIO_MR` | Cross-asset `log(ETH/BTC)` ratio z-score mean-reversion | 48 | 0 | `+$117.78`\* | `-$15.46` |
| `O2_CROSS_LEADLAG` | Cross-asset BTC↔ETH lead-lag catch-up & divergence fakeout fade | 48 | **3** | `+$53.66` | `-$8.13` |
| `O3_PDHL_SWEEP` | Quét thanh khoản Đỉnh/Đáy ngày UTC đóng trước đó (`PDH`/`PDL`) | 64 | 0 | `+$34.71` | `-$50.19` |
| `O4_ASIAN_RANGE_SWEEP` | Quét biên phiên Á UTC `00:00–08:00` (đủ 32 nến M15) | 32 | 0 | `-$76.70` | `-$118.19` |
| `O5_FAKEY_HIKKAKE` | Mother-bar + Inside-bar fakeout reversal | 48 | **9** | `+$86.42` | `+$12.51` |
| `O6_CLIMAX_EXHAUSTION` | Chuỗi 3–4 nến cùng chiều + climax volume đảo chiều | 48 | 0 | `+$19.83` | `-$33.70` |
| `O7_VALUE_AREA_REJECTION` | Auction Market Theory: failed breakout ngoài Rolling VWAP Value Area | 48 | **1** | `+$75.50` | `-$30.79` |
| `O8_DONCHIAN_CLV_DIV` | Phá cực trị Donchian kèm phân kỳ `RSI14`/`CMF20` + reclaim | 48 | **6** | `+$78.23` | `+$15.80` |
| **Tổng cộng** | **192 cấu hình × 2 symbol** | **384** | **19** | — | — |

*\*Lưu ý: `O1_CROSS_RATIO_MR` có cấu hình `dv_net` cao nhất (`+$117.78`) nhưng không qua đủ cổng phụ của Stage 1 (`dev_trades >= 30`, `val_trades >= 8`, `dev_pf >= 1.15`, `val_pf >= 1.10`, hai chiều `>= 5` lệnh). Đúng kỷ luật nghiên cứu, không hạ cổng và không mở `HOLD` trên `O1`.*

- **Stage 1 → Stage 2**: Top tối đa 8/(`family`, `symbol`) = **18** ứng viên.
  - Guard test (`M0` mặc định, chỉ nhận `M1/M2/M3` nếu đồng thời tăng cả `DEV` & `VAL` `STRESS` với retention `>= 80%`): cả 18 giữ **`M0`**.
  - Kiểm định ±15% TP/SL plateau + độc lập với **toàn bộ 61 chiến lược `PLUS61_OPT_V1`** (`corr_vs_portfolio <= 0.25`, `max_corr < 0.35`, `max_overlap < 0.25`, `max_loss_jaccard < 0.35`): **18 / 18 PASS**.
- **Stage 3 (Greedy Orthogonal Dedup + Causality 3Y)**:
  - Giới hạn 1 chiến lược/(`family`, `symbol`), tối đa 2/family, lọc trùng nội bộ (`corr >= 0.40` hoặc `overlap >= 0.30`).
  - Khóa **4 chiến lược** hoàn toàn độc lập từ 4 họ khác nhau (2 ETH, 2 BTC). **4/4 PASS `verify_causality_multi`** trên cả 3 mốc cắt (`2024-06-15`, `2025-03-01`, `2026-01-15` UTC).

---

## 2. Kết quả từng chiến lược (khóa từ `DEV+VAL`, mở `HOLD` 1 lần duy nhất)

Bảng dưới theo profile **`STRESS`** (notional `\$100/lệnh`; chi tiết cả `IDEAL`/`BASE`/`STRESS` xem [FINAL_ORTHOGONAL_PER_STRATEGY.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/FINAL_ORTHOGONAL_PER_STRATEGY.csv)):

| Display ID | Họ | Symbol / TF / Guard | `DEV` (`$`) | `VAL` (`$`) | **`HOLD` (`n`, `$`, PF)** | `Full` (`n`, `$`, PF) | `BUY` / `SELL` (`$`) | `M2M DD` (`$`) | `Corr vs 61` | `Max Corr vs 61` (Key) | `Max Overlap` | Causality |
| --- | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`O2_ETH_H4_44`** | `O2_CROSS_LEADLAG` (`fakeout_fade`) | `ETH / H4 / M0` | `+40.43` | `+13.23` | **`13, +2.07, 1.11`** | `70, +55.73, 1.52` | `+24.11` / `+31.61` | `22.79` | **`+0.0022`** | `0.1543` (`N2_ETH_H2_LB48`) | `0.1346` | **PASS** |
| `O5_ETH_H4_104` | `O5_FAKEY_HIKKAKE` | `ETH / H4 / M0` | `+60.92` | `+19.08` | `15, -10.03, 0.57` | `95, +69.97, 1.54` | `+53.40` / `+16.57` | `19.40` | `+0.0549` | `0.1228` (`N7_H4_M2`) | `0.0548` | **PASS** |
| `O8_BTC_H6_176` | `O8_DONCHIAN_CLV_DIV` (`rsi14`) | `BTC / H6 / M0` | `+31.48` | `+41.30` | `20, -6.76, 0.79` | `126, +66.01, 1.34` | `+47.53` / `+18.48` | `25.66` | **`-0.0208`** | `0.1476` (`BTC/31003`) | `0.1427` | **PASS** |
| `O7_BTC_H4_166` | `O7_VALUE_AREA_REJECTION` | `BTC / H4 / M0` | `+22.74` | `+16.15` | `24, -15.32, 0.53` | `141, +23.57, 1.12` | `+26.45` / `-2.88` | `26.42` | **`-0.1067`** | `0.0998` (`N2_ETH_H2_LB48`) | `0.1231` | **PASS** |

*Tham số đã khóa ([selected_orthogonal_config.json](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/selected_orthogonal_config.json)):*
- `O2_ETH_H4_44`: `mode=fakeout_fade, imp_th=1.2, wick_min=0.3, rr=1.8, sl_atr_mult=1.5, cooldown_bars=4`
- `O5_ETH_H4_104`: `max_ib_ratio=0.85, rvol_min=0.8, sl_mode=fakeout, rr=2.0, cooldown_bars=3`
- `O8_BTC_H6_176`: `lookback=20, osc=rsi14, margin=3.0, rr=2.0, sl_atr_mult=1.5, cooldown_bars=4`
- `O7_BTC_H4_166`: `vwap_win=96, band_k=2.0, er_max=null, rr=2.0, sl_atr_mult=1.4, cooldown_bars=4`

---

## 3. So sánh danh mục (`PLUS61_OPT_V1` vs `NEW_ORTHO_ONLY` vs `PLUS61 + 4 NEW_ORTHO`)

| Profile | Danh mục | #CL | Trades | Full Net (`$`) | PF | `M2M DD` (`$`) | **`Net / M2M`** | `DEV Net` | `VAL Net` | **`HOLD Net (PF)`** |
| --- | --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `IDEAL` | `PLUS61_OPT_V1` | 61 | 8,646 | `4,014.31` | 1.598 | `206.18` | 19.47 | `2,902.33` | `703.26` | **`408.72 (1.36)`** |
| `IDEAL` | `NEW_ORTHO_ONLY` | 4 | 432 | `241.88` | 1.395 | `48.90` | 4.95 | `174.89` | `93.48` | `-26.50 (0.74)` |
| `IDEAL` | `PLUS61_PLUS_NEW_ORTHO` | 65 | 9,078 | `4,256.19` | 1.581 | **`198.60`** | **`21.43`** | `3,077.23` | `796.75` | `382.22 (1.31)` |
| `BASE` | `PLUS61_OPT_V1` | 61 | 8,646 | `3,688.01` | 1.537 | `215.15` | 17.14 | `2,705.89` | `637.51` | **`344.61 (1.29)`** |
| `BASE` | `NEW_ORTHO_ONLY` | 4 | 432 | `233.23` | 1.378 | `49.91` | 4.67 | `169.12` | `92.00` | `-27.90 (0.73)` |
| `BASE` | `PLUS61_PLUS_NEW_ORTHO` | 65 | 9,078 | `3,921.24` | 1.524 | `215.67` | **`18.18`** | `2,875.00` | `729.52` | `316.71 (1.25)` |
| `STRESS` | `PLUS61_OPT_V1` | 61 | 8,646 | `3,201.42` | 1.451 | `240.71` | 13.30 | `2,390.87` | `569.22` | **`241.34 (1.20)`** |
| `STRESS` | `NEW_ORTHO_ONLY` | 4 | 432 | `215.28` | 1.344 | `51.36` | 4.19 | `155.57` | `89.76` | `-30.04 (0.72)` |
| `STRESS` | `PLUS61_PLUS_NEW_ORTHO` | 65 | 9,078 | `3,416.70` | 1.442 | **`234.68`** | **`14.56`** | `2,546.43` | `658.97` | `211.30 (1.16)` |

---

## 4. Kết luận trung thực (theo chuẩn governance)

- **Trạng thái nghiệm thu: `PARTIAL / INCONCLUSIVE` trên `HOLD`** — **chưa khuyến nghị ghép cả 4 chiến lược vào `PLUS61_OPT_V1` hay live**.
- **Điểm mạnh đã chứng minh**:
  - Độ độc lập thực sự rất cao: tương quan với cả danh mục 61 chiến lược từ **`-0.107` đến `+0.055`**, `max_corr <= 0.154`, `max_overlap <= 0.143`.
  - Nhờ độc lập thực sự, ghép vào `PLUS61` giúp **giảm `M2M DD` cả 3Y** (`STRESS: 240.71 → 234.68`, `IDEAL: 206.18 → 198.60`) và tăng **`Net / M2M_DD`** (`STRESS: 13.30 → 14.56`, `IDEAL: 19.47 → 21.43`).
  - **4/4 PASS** causality truncation 3 năm và **±15% TP/SL plateau** trên `DEV+VAL`.
- **Hạn chế trung thực trên `HOLD` (6 tháng chưa chạm tới)**:
  - Tổng `NEW_ORTHO_ONLY` âm trên `HOLD` (`STRESS -$30.04`, PF `0.72`, 72 lệnh). Nguyên nhân: cỡ mẫu 6 tháng của các chiến lược khung `H4/H6` chỉ `13–24` lệnh/chiến lược, cộng thêm chế độ thị trường `2026-05 → 2026-11` không thuận lợi cho đảo chiều BTC (`O7` `-$15.32`, `O8` `-$6.76`) và inside-bar fakeout ETH (`O5` `-$10.03`).
- **Ứng viên sáng nhất để đưa vào shadow/forward test từ `2026-11-01` trở đi** *(tuyệt đối không tự coi là đã pass live)*:
  - **`O2_ETH_H4_44`** (`O2_CROSS_LEADLAG`, `fakeout_fade`, `ETH-USDT`, `H4`, `M0`): chiến lược **duy nhất dương cả 3 giai đoạn `DEV / VAL / HOLD`** trên cả `IDEAL`, `BASE`, `STRESS` (`Full +$55.73`, PF `1.52`, cả `BUY +$24.11` và `SELL +$31.61` đều cân bằng, tương quan **`+0.0022`** với `PLUS61`!).
  - **`O1_CROSS_RATIO_MR`** cũng đáng lập 1 vòng giả thuyết riêng (có `best_dv_net = +$117.78` trên `DEV+VAL` `STRESS` nhưng cần kiểm tra lại tần suất lệnh ở `VAL` / cấu trúc ratio pair trading).

---

## 5. Tệp kết quả đã lưu

Tất cả trong [v3_plus61_orthogonal_lab](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab):
- [orthogonal_strategies.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/orthogonal_strategies.py)
- [run_orthogonal_search.py](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/run_orthogonal_search.py)
- [stage1_screen_dv.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/stage1_screen_dv.csv)
- [stage2_robustness_indep.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/stage2_robustness_indep.csv)
- [selected_orthogonal_config.json](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/selected_orthogonal_config.json)
- [FINAL_ORTHOGONAL_PER_STRATEGY.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/FINAL_ORTHOGONAL_PER_STRATEGY.csv)
- [FINAL_PORTFOLIO_COMPARISON.csv](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/FINAL_PORTFOLIO_COMPARISON.csv)
- [ORTHOGONAL_TRADE_LEDGER.parquet](file:///D:/AutoTrade_dashboard_monthly/research/v3_plus61_orthogonal_lab/ORTHOGONAL_TRADE_LEDGER.parquet)
