# sheng-powerd — user-space charging policy prototype

This directory is a policy-owner prototype for sheng macOS. It is **not yet
installed in an image**. The kernel exposes bounded actuation points and hard
safety backstops; this Python program owns profile selection, configuration
reload, temperature hysteresis and a heartbeat lease.

The daemon drives both charging current policy and a conservative CPU/GPU
compute-budget ceiling. The compute budget is only a cap: it can lower peak
frequency but cannot relax stock thermal or hardware limits.

## Kernel contract used by the daemon

All knobs are under `kern.` and are root-writable integer sysctls. Existing
knobs retain their prior behavior:

| Sysctl | Meaning | Accepted values |
|---|---|---|
| `unixnu_charge_speed` | FCC ceiling/target in mA (`0` = automatic) | `0`, `1000..22000` |
| `unixnu_input_limit` | USB-C/PD input current limit in mA | `0`, `500..5000` |
| `unixnu_thermal_policy` | `0` stock PID, `1` relaxed stock, `2` direct FCC, `3` leased manual | `0..3` |
| `unixnu_charge_heartbeat` | new in this change: token that must advance for mode `3` | non-negative 31-bit integer |
| `unixnu_compute_budget_pct` | ceiling for CPU/GPU peaks (`100` stock; lower values reduce only) | `50..100` |
| `unixnu_charger_diag` | read-only input telemetry | string |

`unixnu_charge_speed` is the kernel's `in.user_fcc_cap_ua` (mA converted to uA).
`unixnu_thermal_policy=3` does not trust a missing target: a zero/out-of-range
speed falls back to stock. Every 2 s `ShengBattery::stepChargeThermal()` passes
the current heartbeat into the pure controller. A changed heartbeat resets the
five-tick miss counter. Five unchanged polls (about 10 s) expire the lease and
select STOCK. Disconnect/reconnect and clean daemon exit also restore STOCK.

Manual mode bypasses only the stock skin PID table. The kernel still applies
its pack JEITA tiers (battery 45/46/47 C), USB NTC guard (60/55 C) and
charger-IC guard (75/68 C). Those backstops cannot be disabled by JSON.

`charger-thermal: fl=... v=... fcc=applied/acked ...` is parsed from
`kern.unixnu_charger_diag`. `v` is virtual-skin millidegree C. `battery.temp` is
deci-degree C and is converted to millidegree C. `fl` bit 6 reports a rejected
or expired manual lease; bits 28-29 hold the actually applied policy mode.
`fcc` is the applied/acked FCC in mA. Missing or sentinel temperatures make the
daemon choose STOCK instead of extrapolating a curve.

The compute budget is applied after all stock CPU/GPU thermal and power limits.
For CPU it scales each domain's non-turbo maximum and preserves the existing
E-cluster floor; for GPU it selects the highest discrete OPP at or below the
percentage of 680 MHz, clamped to the GPU idle floor. It never raises an
existing cap. Because lowering the budget is fail-safe, it persists in the
kernel until reset to 100 and does not use the charging heartbeat lease. The
daemon writes the configured value (or 100 when omitted) and resets it on the
safe-STOCK path.

## JSON configuration

Run the daemon with a config path; the default is
`/Library/Application Support/ShengPower/power.json`. `config.example.json`
is a conservative, illustrative example whose `active_profile` is `stock`.

- `schema`: must be `sheng-power-config/v1`.
- `poll_ms`: `500..4000`; use 2000 to match the kernel's charging poll. Slower
  values are rejected because the manual lease requires frequent renewal.
- `profiles`: named profiles, either `kernel` or `manual`.
- Kernel profiles select `thermal_policy` = `stock`, `relax`, or `perf`, with
  optional bounded `charge_speed_ma` and `input_limit_ma` overrides.
- Manual profiles need `skin_limit` and/or `battery_limit`, plus optional
  `max_fcc_ma` (default 22000), `input_limit_ma` (default 0 automatic) and
  `hysteresis_mc` (default 500). A curve is a non-empty, strictly ascending list
  of `{up_to_mc, limit_ma}`. The limit may not increase with temperature.
- Both profile modes accept optional `compute_budget_pct` in `50..100`.
  Omitting it means 100 (stock compute ceiling). The example's `custom-cool`
  uses 80. Because the GPU OPP ladder is discrete, 90 selects 550 MHz,
  70 selects 475 MHz and 50 reaches the 348 MHz idle floor for the default
  configuration.
- The effective FCC is the minimum of `max_fcc_ma` and every configured sensor
  tier. The first matching (coolest allowed) tier sets the sensor's limit.
- Hysteresis is per sensor. When the last tier is hotter than the newly selected
  tier, the temperature must be at least `hysteresis_mc` below the upper bound
  before the daemon raises current. Warming applies at the upper bound without
  an added delay.

Changing `active_profile` in the file takes effect on the next poll. Unknown
fields, malformed JSON, bad ranges, non-monotonic curves and missing sensor
readings fall back to kernel STOCK rather than keeping a stale high-current
profile. The daemon logs JSON-line decisions and errors to stdout.

## Running

Dry run is the default: it reads the config and prints decisions but does not
write any sysctl.

```sh
python3 contrib/sheng-powerd/sheng_powerd.py --config contrib/sheng-powerd/config.example.json --once
sudo python3 contrib/sheng-powerd/sheng_powerd.py --config \
  "/Library/Application Support/ShengPower/power.json" --apply --once
sudo python3 contrib/sheng-powerd/sheng_powerd.py --status
```

For persistent use, install the script under a root-owned path and run it from a
LaunchDaemon with `RunAtLoad=true`, `KeepAlive=true`, `--apply`, and a root-owned
configuration file. Do not run it as a user LaunchAgent: the sysctls are
root-only. Only reload a config after validating it with `--once` in dry-run
mode. Clean SIGTERM/SIGINT restores STOCK. On `SIGKILL` the kernel heartbeat
lease expires independently.

`--apply` checks the effective uid before opening any sysctl. The config and
sysctl values are never sourced as shell code. This prototype does not install
a daemon or change any permission on its own.

## Tests

```sh
python3 contrib/sheng-powerd/test_sheng_powerd.py
```

The 16 host cases cover config schema/range rejection, monotonic curves,
temperature hysteresis, effective-current min selection, unknown sensors,
kernel-profile ordering, heartbeat advancement, compute-budget reset and
backend failures. The
kernel side has its own C host case in `package/tests/charge_thermal_host.c`
(`test_manual_charge_policy_lease`), including actual lease expiry, target-zero
rejection and JEITA enforcement. `package/tests/power_budget_host.c` adds 21
CPU/GPU budget ceiling and monotonicity checks. Hardware verification on macOS
is still required after the next build.
