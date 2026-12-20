# Đặc tả tích hợp · `D6_C1_NOSUN` (bổ sung cho `V3_LIVE_49_PLUS49_GUARD17_V1`)

**Trạng thái:** Chờ Owner duyệt triển khai qua Claude Code (PR riêng vào `main`).  
**Nguồn baseline live:** `trungtn87/autoTrade` nhánh `main` (`7a1bde76`, tương ứng `D:\AutoTrade_dashboard_monthly`).  
**Bằng chứng backtest local:** `research/v3_lab_plus43/notes/plus49_best_compare_20261220/` (`REPORT.md`, `comparison.csv`, `bootstrap.csv`, `lowo.csv`, `meta.json`).

---

## 1. Phạm vi thay đổi (chỉ 2 quy tắc chặn đầu vào, 0 chồng chéo)

### Quy tắc A — `D6` (Guard chéo BTC–ETH, khóa từ `DEV`)
Áp dụng cho **7 combo**:

| `key` | `strategy_key` | `symbol` | `combo_id` | Khung gốc | `guard_mode` hiện tại |
| --- | --- | --- | ---: | --- | --- |
| `BTC/C14` | `BTC-USDT/104` | `BTC-USDT` | 104 | `1h` | `M0` |
| `ETH/TV07` | `ETH-USDT/31007` | `ETH-USDT` | 31007 | `H4` | `M1` |
| `ETH/TV08` | `ETH-USDT/31008` | `ETH-USDT` | 31008 | `H4` | `M0` |
| `ETH/TV09` | `ETH-USDT/31009` | `ETH-USDT` | 31009 | `H4` | `M0` |
| `ETH/TV17` | `ETH-USDT/31017` | `ETH-USDT` | 31017 | `H8` | `M2` |
| `ETH/TV22` | `ETH-USDT/31022` | `ETH-USDT` | 31022 | `H12` | `M2` |
| `ETH/TV30` | `ETH-USDT/31030` | `ETH-USDT` | 31030 | `D1` | `M3` |

- **Công thức (chính xác theo `seven_filters/rules.py` dòng 47–51, 109):**
  - Lấy **nến M15 đã đóng của coin đối ứng** (`BTC-USDT` ↔ `ETH-USDT`), căn đúng `close_ms == sig.signal_close_ms` (tức chỉ số `i`).
  - Cần tối thiểu 19 nến liên tiếp (`i-18 .. i`).
  - `TR[k] = max(high[k], close[k-1]) - min(low[k], close[k-1])`
  - `ATR14_prior = mean(TR[i-17 : i-3])` — trung bình cộng (SMA) 14 True Range M15 **ngay trước đoạn 4 nến gần nhất**.
  - `sign = +1` nếu `BUY`, `-1` nếu `SELL`.
  - `peer_atr = sign * (close[i] - close[i-4]) / ATR14_prior` (nếu `ATR14_prior > 0`, ngược lại `0.0`).
  - **Veto (`BLOCK`) khi:** `peer_atr <= -1.0`.
- **Fail-safe:** Nếu thiếu nến M15 đối ứng, không đủ 19 nến, có khoảng trống thời gian, hoặc `close_ms` cuối cùng không khớp `sig.signal_close_ms` → **`fail-open`** (cho qua lệnh) và ghi log cảnh báo `D6_PEER_UNAVAILABLE`.

### Quy tắc B — `ETH/C1 · NO_SUN`
Áp dụng cho **1 combo**:

| `key` | `strategy_key` | `symbol` | `combo_id` | Khung gốc | `guard_mode` hiện tại |
| --- | --- | --- | ---: | --- | --- |
| `ETH/C1` | `ETH-USDT/1` | `ETH-USDT` | 1 | `1h` | `M0` |

- **Công thức:** `decision_ts_ms = sig.signal_close_ms + 1`.
- **Veto (`BLOCK`) khi:** `datetime.fromtimestamp(decision_ts_ms / 1000, tz=timezone.utc).weekday() == 6` (Chủ nhật UTC, tương ứng `07:00` Chủ nhật đến trước `07:00` thứ Hai giờ Việt Nam).

---

## 2. Điểm gắn, cấu hình env & rollback

- **Điểm gắn:** Đầu hàm `ExecutionGuardLive.submit()` trong `autotrade_v3/live/l3_guard.py` — **trước** máy trạng thái `Guard17` (`M1`/`M2`/`M3`), để khớp 100% logic backtest (vì `ETH/TV07`, `TV17`, `TV22`, `TV30` đang ở `M1/M2/M3`).
- **Tạo helper thuần (pure, dễ test):** `autotrade_v3/execution_guard/entry_veto.py` (không IO/DB/network).
- **Biến env điều khiển / rollback (trong `autotrade_v3/live/config.py`):**
  - `V3_ENTRY_VETO_MODE`: `off` | `shadow` | `live` (mặc định **`off`** hoặc **`shadow`** để merge an toàn; Owner tự chuyển env trên hosting khi bật).
  - Không thay đổi các biến env bắt buộc hiện có, không đụng `V3_STRATEGY_REGISTRY`, `20FINAL`, `autotrade_v2`, TP/SL hay cơ chế dọn lệnh.
- **Logging:** Ghi rõ `reason` (`D6_CROSS_ATR` | `C1_NO_SUN` | `D6_PEER_UNAVAILABLE`), `action` (`WOULD_BLOCK` khi `shadow`, `BLOCKED` khi `live`), `strategy_key`, `signal_close_ms`, và `peer_atr` (nếu là `D6`) để đối soát hiệu quả thực tế.
- **Không sửa `Guard17` hash/registry gốc** (`V3_LIVE_49_PLUS49_GUARD17_V1.json`), giữ rollback 1 biến env (`V3_ENTRY_VETO_MODE=off`).

---

## 3. Kiểm thử bắt buộc trước khi merge

1. **Unit tests cho `entry_veto.py`:**
   - `D6` biên `peer_atr == -1.0` (chặn) và `-0.999` (giữ), cả chiều `BUY`/`SELL`, `BTC→ETH` và `ETH→BTC`.
   - `D6` `fail-open` khi thiếu nến, lệch `signal_close_ms`, có gap M15, hoặc `ATR14_prior == 0`.
   - `NO_SUN` biên UTC: `23:59:59.999` thứ Bảy (giữ), `00:00:00.000` Chủ nhật (chặn), `23:59:59.999` Chủ nhật (chặn), `00:00:00.000` thứ Hai (giữ).
   - Không tác động lên 41 combo còn lại.
2. **Parity test với sổ lab:** Đối chiếu `research/v3_plus49_execution_guard_lab/SIGNAL_LEDGER.parquet` (nếu chạy local) xác nhận đúng **83 tín hiệu `D6` + 64 tín hiệu `ETH/C1 NO_SUN` = 147 tín hiệu** (0 trùng).
3. **Regression test:** Chạy các test liên quan `autotrade_v3/live/tests/` (đặc biệt `l3_guard`, `l2_strategy`, dashboard payload nếu bị chạm) và xác nhận không thay đổi TP/SL/order lifecycle.

---

## 4. Số liệu đối chiếu (3Y: `2023-11-01` → `2026-10-31`, 50x, vốn 1.000 USD, 100 USD/lệnh)

| Hồ sơ | Cấu hình | Lệnh | WR % | PnL (USD) | ΔPnL | DD đóng | M2M DD | SL15 | Chuỗi thua |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `BASE (2 bps)` | Trước (`BASE`) | 7.405 | 42,36 | 2.148,92 | — | 160,22 | 177,01 | 310 | 53 |
| `BASE (2 bps)` | Sau (`D6_C1_NOSUN`) | 7.258 | 42,79 | 2.206,11 | **+57,19** | 159,84 | 176,57 | 305 | 51 |
| `STRESS (5 bps)` | Trước (`BASE`) | 7.405 | 41,09 | 1.649,17 | — | 184,97 | 202,13 | 342 | 53 |
| `STRESS (5 bps)` | Sau (`D6_C1_NOSUN`) | 7.258 | 41,50 | 1.710,73 | **+61,56** | 184,25 | 201,33 | 337 | 51 |

**Giới hạn bắt buộc ghi trong PR:** `ETH/C1 · NO_SUN` mang thiên lệch hậu kiểm từ báo cáo 2 (đã nhìn `VAL + HOLDOUT`); khoảng tin cậy 95% của `ΔPnL` vẫn chứa 0.
