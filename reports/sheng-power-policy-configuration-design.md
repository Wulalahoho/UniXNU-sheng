# Sheng charging/thermal policy: kernel mechanism and user-space configuration

Date: 2026-12-28

## Goal

Separate the shipped kernel from tunable policy. The kernel should expose a
small, validated set of actuation and telemetry points. A root user-space
service should own the profiles, parse a configuration file, observe telemetry
and decide setpoints. A crashed or misconfigured service must fail to a known
safe kernel policy rather than leave maximum current enabled.

This document describes the charging current/input-limit policy and the first
bounded CPU/GPU control: a user-space compute-budget ceiling. Fine-grained
CPU/GPU thermal threshold tables still use the existing kernel controllers and
need a separate versioned interface before software can replace them.

## Existing mechanism (previous work in this branch)

The kernel already had:

- `kern.unixnu_charge_speed`: root-only FCC ceiling/target in mA;
- `kern.unixnu_input_limit`: root-only USB-C/PD input limit in mA;
- `kern.unixnu_thermal_policy`: `stock` (0), `relax` (1), `perf` (2), where
  stock/relax use tables in `ShengChargeThermal.h` and perf follows the user cap;
- `kern.unixnu_power_mode`, `kern.unixnu_charge_limit` and other PM controls;
- `kern.unixnu_charger_diag`: read-only battery/charger/thermal telemetry.

`ShengBattery::stepChargeThermal()` polls every 2 s while external power is
present and feeds the pure `sheng_ct_step()` controller. Its output goes through
ShengBattmgr to ADSP (`BATT_CHG_CTRL_LIM`, `BATT_CONSTANT_CURRENT`). JEITA,
USB-NTC and charger-IC guards were always independent hard backstops.

## Mechanism added for software-owned policy

`SHENG_THERMAL_POLICY_MANUAL = 3` (`SHENG_CT_POLICY_MANUAL`) and
`kern.unixnu_charge_heartbeat` are added without changing modes 0..2:

1. Software writes a valid FCC target to `unixnu_charge_speed`.
2. Software writes the optional input limit to `unixnu_input_limit`.
3. Software advances `unixnu_charge_heartbeat` and writes
   `unixnu_thermal_policy=3`.
4. On each 2 s kernel poll, a changed heartbeat resets the miss counter. Five
   consecutive unchanged polls expire the lease. The kernel then selects STOCK
   and clears `manual_timed_out`.
5. If manual is selected with no valid FCC target, it falls back to STOCK.
   Leaving mode 3 clears the timeout state. Disconnect resets the controller.
6. Manual mode bypasses only stock skin PID. The three hardware safety
   backstops remain. The existing `perf` mode remains available for backward
   compatibility but software should use the leased mode for new policies.

`native_charge_thermal_stats[0]` (printed as `fl` by `unixnu_charger_diag`)
already encodes policy in bits 28-29 and now exposes the manual timeout in bit
6. The applied/acked FCC remains in `fcc=applied/acked`. Thus the service and a
human can verify whether the kernel actually accepted the setpoint instead of
assuming a successful sysctl write equals an ADSP ACK.

Kernel tests: `package/tests/charge_thermal_host.c` includes
`test_manual_charge_policy_lease`, verifying fresh renewal, expiry after five
missing ticks, immediate re-arm on a new token, zero-target rejection and JEITA
enforcement in a live lease.

## User-space service (`contrib/sheng-powerd`)

`sheng_powerd.py` is a standard-library-only prototype. It reads a JSON
configuration, polls `kern.unixnu_charger_diag`, and applies the selected
profile through a small backend (`sysctl -n/-w`) that is replaceable by a fake
in unit tests. It refuses `--apply` without effective uid 0. Dry-run is the
default.

The configuration has a schema tag, polling interval, active profile and named
profiles. Kernel profiles delegate to stock/relax/perf. Manual profiles contain
per-sensor temperature/current curves and caps. Every number is range checked;
unknown keys, a non-monotonic curve, an invalid target or a missing temperature
sensor produce STOCK instead of guessing. Curves apply hysteresis on cooling so
current does not oscillate every poll. The effective target is the minimum of
the configured cap, virtual-skin tier and optional battery tier.

The service writes FCC and input limits before refreshing the heartbeat and
manual mode. It handles config reload by file mtime/size and logs the active
policy, sensor temperatures, target, heartbeat and errors. Clean SIGTERM/SIGINT
returns to STOCK. `SIGKILL` or a hung daemon is covered by the independent
kernel lease. A LaunchDaemon configuration is required for real use; no service
or image has been installed by this prototype.

## Compute budget: one bounded knob for CPU and GPU peaks

`kern.unixnu_compute_budget_pct` is root-only, defaults to 100 and accepts
50..100. It is deliberately not a raw-frequency write and cannot relax any
existing limit:

- **CPU:** `CpuFreqProbe` applies it after all stock thermal/priority caps. For
  each domain it computes `floor(non_turbo_max * pct / 100)`, selects the
  highest LUT entry at or below that, and never goes below
  `sheng_cpufreq_min_safe_index` (the E-core floor is preserved). If the
  running domain is above the budget ceiling, the existing `thermalUrgent`
  path drops it without waiting for the slow down-hold window.
- **GPU:** `sheng_gpu_dcvs_apply_budget_pct` is applied after the stock power,
  thermal-level and bright-save config is assembled. It selects the highest
  discrete Adreno OPP not above `pct` of 680 MHz, then respects the configured
  idle floor and caps `active_floor` to the budget. It only lowers
  `cfg.max_level`; 100 is a no-op. For the stock ladder the examples are
  90% ->550 MHz, 70% ->475 MHz and 50% ->348 MHz (the idle floor).
- **Failure behavior:** this is only a performance ceiling, so a missing
  daemon cannot make the device hotter. It does not need a lease. Software
  resets it to 100 on safe fallback or when switching to a profile that omits
  the field. Reboot also resets it. A separate emergency power/thermal kill
  remains the job of the stock kernel gates.

The host test `package/tests/power_budget_host.c` covers valid ranges, CPU
floor rounding, GPU rounded OPP selection, floors and monotonicity against a
pre-existing lower thermal cap. It does not program hardware.

## Mapping to the official HyperOS observations

The captured stock data provides the target behavior and vocabulary, not a
promise that a simple user curve reproduces the vendor PID exactly:

- Stock screen-off settling around 60 W shows that the off-screen policy must
  remain permissive while hard temperature guards hold.
- `TGAME-SIC-BAT` from the performance Game Turbo snapshot already matches
  `kShengCtSicTgame` in `ShengChargeThermal.h`. The built-in stock/relax/perf
  modes can continue to use those verified kernel tables.
- The illustrative `custom-cool` profile is deliberately labelled custom. It
  is not claimed to be the official `MGAME`/`TGAME` PID. Official tables use
  target temperatures and ks/ki/kc gains; reproducing those in software is a
  later step for cases where a kernel-baked table is not desired.
- The config schema leaves `input_limit_ma` at 0 (firmware automatic) by
  default. Overriding input current changes a different control loop than FCC;
  it should be tuned separately and checked against adapter PPS/PD behavior.

## Safety model

1. Hardware/PMIC protections.
2. Kernel JEITA (45/46/47 C), USB-NTC and charger-IC (75/68 C) clamps remain
   active in every policy mode and cannot be disabled by config.
3. Kernel validation of every numeric sysctl and a 10 s manual lease.
4. User-space schema/range validation and automatic STOCK on invalid input,
   missing sensors or a backend error.
5. Bounded hysteresis to avoid current oscillation around tier boundaries.
6. Dry-run default and uid check before any write.

## Remaining work before calling the whole thermal policy user-configurable

- CPU/GPU thermal thresholds: the compute budget controls peak frequency only.
  Per-cluster trip/clear tables, thermal headroom targets and GPU power-cap
  curves are still kernel constants. Exposing editable tables needs a
  versioned profile blob with validation and independent hard thermal trips;
  it is not implemented here. The existing `ThermalPolicy`/`ThermalLevel`
  gates must remain the last word.
- Add an ADSP ACK timeout policy in the service (for example lower target or
  STOCK if `fcc=applied/acked` does not converge). Kernel backstops and lease
  already bound the failure; acknowledgement-based business logic is next.
- Build and hardware verify the modified kernel headers/sysctl with a successful
  CI image. The GitHub-hosted macOS runner queue was unavailable during this
  change set; this is not evidence of a compile failure. Local host tests pass.
