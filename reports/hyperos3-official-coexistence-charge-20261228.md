# HyperOS 3.0.306 official coexistence, charging and thermal reference

Date: 2026-12-28 (Asia/Shanghai)

Reference device: Xiaomi Pad 6S Pro / sheng, official HyperOS `OS3.0.306.0.WNXCNXM`,
Android 16. Root was used only to read event nodes, power telemetry and vendor
thermal files. No partition or thermal setting was changed.

These are reference observations from the stock system. They are not presented
as a reproduction of the macOS BLE pressure failure.

## Pen input while the Bluetooth keyboard is active

Capture method: rooted on-device `getevent -lt`, `logcat -b all -v threadtime`,
plus before/after input, Bluetooth and battery snapshots. The active pen motion
node was `/dev/input/event7` (`NVTCapacitivePenM80p`). The BLE pen nodes did not
publish the continuous motion stream on stock; actual pen X/Y/pressure came
through the vendor pen node. Timestamps below are device boot-monotonic seconds.

| Scenario | Pen reports (`SYN_REPORT`) | Pen events | BT keyboard events | Contact strokes | Worst report gap inside a contact |
|---|---:|---:|---:|---:|---:|
| P1 pen only | 12,994 | 44,617 | 0 | 186 | 16.78 ms |
| P2 pen + VK 75 idle | 12,754 | 46,100 | 0 | 161 | 24.56 ms |
| P3 pen + VK 75 continuously typing | 13,783 | 48,860 | 1,551 (`608 SYN_REPORT`) | 168 | 21.05 ms |
| P4 after keyboard disconnect | 10,306 | 36,903 | 0 | 177 | 16.8 ms |

- During typing, the pen kept reporting at roughly 240 Hz; median report spacing
  was 4.176 ms and P95 was 4.906 ms. No contact frame gap exceeded 25 ms.
- The contact threshold in this tree used `capHistoryMaxGapNs = 25 ms` to decide
  whether a capacitive rising run could recover its pre-anchor coordinate when
  delayed BLE pressure arrived. The measured worst gap (24.56 ms) left under
  0.5 ms of margin for macOS host scheduling while the keyboard was busy.
- Change: raise the rising-run bridge limit to **40 ms**. It remains below the
  50 ms coordinate-filter reset and the 100 ms stale-hover limit. A gap above
  40 ms is still rejected as a real dropout.
- Added host regression `test_pen_cap_history_contention_gap`: a 30 ms bridge
  recovers the earlier frame at 10040, while a 60 ms gap does not reach back
  across it. The pre-existing fast-retouch, late-zero-BLE and hover-noise tests
  remain unchanged.
- Limit: this only protects recovery from irregular capacitive history. The
  stock vendor pen path is not the same as macOS's BLE pressure path; a macOS
  HCI trace is still required to measure the actual keyboard-contention delay.

## Charging telemetry

Vendor telemetry: `/sys/class/power_supply/battery` and `/sys/class/qcom-battery`.
Battery-side power is computed as `abs(current_now_uA) * voltage_now_uV / 1e12`.
The stock 90 W charger enumerated as `PD_PPS`, `authentic=1`, `power_max=90`,
`fastchg_mode=1`, `quick_charge_type=4`, `pdo2=00064190`.

| Scenario | Effective PD_PPS interval | Battery SOC | Battery temperature | Battery-side power |
|---|---|---|---:|---:|
| C1 screen off | 18:50:37–18:52:15 | 59 → 63% | 28.5 → 31.8 C | peak 67.6 W; median 60.8 W; still 53.9–62.4 W after sampling gaps began |
| C2 screen on, desktop idle | 18:56:05–18:58:37 | 69 → 72% | 31.3 → 32.0 C | early plateau about 37.8 W, peak 38.8 W; late taper to about 20 W |
| C3 ordinary high load | 19:01:41–19:03:58 | 73 → 76% | 30.6 → 32.8 C | median net charge 21.73 W, early peak 67.3 W, late 12.8–17.9 W |

- C1 was deliberately started with no wakelock. After CPU suspend the sampler
  woke intermittently; gaps were 5–15 s, while the readings on resume remained
  near 60 W. C2 was kept lit throughout and had no gap above 1.99 s.
- C1 and C2 did not begin at the same SOC; the power difference is therefore
  not an isolated measurement of screen state.
- The stock measurements validate the direction of the charging policy: screen
  off sustains high charge power instead of holding the screen-on thermal cap.

## mi_thermald profiles actually selected by Game Turbo

The `/odm/etc/thermal-*.conf` files are encrypted. Running `mi_thermald` exposes
the selected plaintext copy at `/data/vendor/thermal/decrypt.txt`; its section
prefix and the latest `/data/vendor/thermal/thermal.dump` action prefix agree.

| Foreground and accelerator mode | Selected prefix | Decrypted table |
|---|---|---:|
| non-game foreground | `CLASS0` | 2,772 bytes |
| Minecraft China (com.netease.x19), balanced | `MGAME` | 2,310 bytes |
| same game, performance | `TGAME` | 2,306 bytes |

The non-game snapshot was taken with `com.xiaomi.vipaccount` in front. The
balanced snapshot was verified with `com.netease.x19/com.mojang.minecraftpe.MainActivity`
in front; the performance snapshot had the same package's login activity in
front. Both game captures changed both `decrypt.txt` and live `thermal.dump`
prefixes; switching away from the game is not what produced the second table.

### Key differences

- **CPU thermal limits (SS-CPU0/3/7):**
  - `CLASS0` uses progressive tables (CPU3: 1.92 GHz at 39 C down through
    614.4 MHz at 48 C; CPU7: 2.0928 GHz down to 729.6 MHz).
  - `MGAME` uses one step at 46 C / clear 44 C: CPU3 -> 844.8 MHz,
    CPU7 -> 729.6 MHz (CPU0 -> 1017.6 MHz).
  - `TGAME` keeps the same low targets but raises the step to 48 C / clear 45 C.
- **GPU (`MONITOR-GPU`):** `CLASS0` trigger/clear is 15/13 C; `MGAME` is
  46/44 C; `TGAME` is 48/46 C. Snapshot `devfreq/max_freq` was 550 MHz in the
  non-game snapshot and 680 MHz in both game snapshots; instantaneous `cur_freq`
  is workload-dependent and is not used to identify the mode.
- **Battery SIC (`SIC-BAT`, `thermal_fcc_override`):** all three use different
  ten-tier tables. At 36 C `CLASS0` has `max=4500`; `MGAME` and `TGAME` still
  have `max=22000` at 36 C and `18000` at 38 C. `TGAME` differs from `MGAME`
  only at the 38 C tier: `target 38800 -> 39000` and `kc 50000 -> 0`.
  Thresholds, clear temperatures, `max`, `min`, `ks` and `ki` are otherwise
  equal for the two game modes.
- `MONITOR-WIFI-LIMIT` is present only in `CLASS0`; both game profiles omit it.
- Both game profiles still use the same monitor/flash/backlight/LMH/etc. rules
  for the remaining sections except for the `TEMP_STATE` first step moving
  from 45/43 C to 46/44 C.

### Relation to this kernel tree

`package/ShengChargeThermal.h` already carries a ten-tier
`kShengCtSicTgame` table. Its thresholds, targets, gains and max/min limits
match the captured `TGAME-SIC-BAT` table exactly. Its existing NORMAL,
CHG-ONLY, monitor and custom-policy logic was not replaced with the newly
captured game snapshots because macOS has no equivalent Game Turbo mode
selector. The balanced `MGAME` table is retained here as official evidence and
as input for a future explicit game-mode interface; it is not silently mapped
onto the existing custom `kern.unixnu_thermal_policy` modes.

## Local host validation of this change set

Windows validation used the workspace-local portable Zig 0.17.1 C/C++ compiler
because the machine has no system clang. The upstream checks were not edited.

- `check-sheng-pen-host.py` with `SHENG_PEN_ENABLED=1`: PASS, 9/9 tests plus C11,
  `-mgeneral-regs-only` and Python syntax checks.
- `check-charge-thermal-host.py`: PASS, 249 checks plus C++17 header check and
  25 `ShengBattery.cpp` contract checks.
- `check-power-policy-host.py`: PASS, 8441 pure-C + 44 C++ checks.
- `check-battery-host.py`: PASS, 16762 checks plus 25 battery contract checks.
- `check-touch-diag-export-host.py`: PASS, 100 checks.
- `check-aks-diag-export-host.py`: PASS.
- `check-thermal-policy-host.py` and `check-thermal-level-host.py`: PASS.
- New `check-sheng-touch-core-host.py`: PASS for the modified NvtTouchCore
  model (drift, warm nodes, far-field, reference rebuild/self-healing and
  common-mode suppression).
- The full `check-touch-host.py` could not run in this Windows workspace because
  the offline handoff does not include the unrelated QcomGeniSpi sources; this
  is why the focused NVT-core check is a separate script.

The package workflow now runs the pen suite, then the charging/power/battery,
diagnostic-export and focused NVT-core suites before any toolchain or image
build. CI remains the authoritative build validation.
