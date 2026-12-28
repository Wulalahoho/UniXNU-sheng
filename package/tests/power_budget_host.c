/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Host checks for the user-space compute budget. Pure ceiling helpers only. */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include "ShengPowerPolicy.h"
#include "GpuDcvsPolicy.h"

static unsigned checks;
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #x); exit(1); } ++checks; } while (0)

int main(void)
{
    CHECK(!sheng_power_compute_budget_valid(0u));
    CHECK(!sheng_power_compute_budget_valid(49u));
    CHECK(sheng_power_compute_budget_valid(50u));
    CHECK(sheng_power_compute_budget_valid(75u));
    CHECK(sheng_power_compute_budget_valid(100u));
    CHECK(!sheng_power_compute_budget_valid(101u));

    /* CPU: only scales down non-turbo maximum; invalid values are ignored. */
    CHECK(sheng_compute_budget_cap_khz(2016000u, 100u) == 2016000u);
    CHECK(sheng_compute_budget_cap_khz(2016000u, 50u) == 1008000u);
    CHECK(sheng_compute_budget_cap_khz(2016000u, 70u) == 1411200u);
    CHECK(sheng_compute_budget_cap_khz(3187200u, 60u) == 1912320u);
    CHECK(sheng_compute_budget_cap_khz(2016000u, 49u) == 2016000u);
    CHECK(sheng_compute_budget_cap_khz(2016000u, 101u) == 2016000u);
    CHECK(sheng_compute_budget_cap_khz(0u, 50u) == 0u);

    /* GPU: stock max is L8/680 MHz, active floor L6, idle floor L3. */
    ShengGpuDcvsConfig cfg = sheng_gpu_dcvs_make_config(3u, 6u, 400u, true, 95u, 5u);
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 100u);
    CHECK(cfg.max_level == 8u && cfg.active_floor == 6u);
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 90u);
    CHECK(cfg.max_level == 6u && cfg.active_floor == 6u && sheng_gpu_mhz[cfg.max_level] == 550u);
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 70u);
    CHECK(cfg.max_level == 5u && cfg.active_floor == 5u && sheng_gpu_mhz[cfg.max_level] == 475u);
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 60u);
    CHECK(cfg.max_level == 4u && cfg.active_floor == 4u && sheng_gpu_mhz[cfg.max_level] == 401u);
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 50u);
    CHECK(cfg.max_level == 3u && cfg.active_floor == 3u && sheng_gpu_mhz[cfg.max_level] == 348u);
    /* Values below the supported minimum are treated as 50%, never below the floor. */
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 10u);
    CHECK(cfg.max_level == 3u && cfg.active_floor == 3u);

    /* Budget cannot raise an existing stock thermal/power ceiling. */
    cfg = sheng_gpu_dcvs_make_config(3u, 6u, 400u, true, 95u, 5u);
    cfg.max_level = 4u;
    cfg.active_floor = 4u;
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 100u);
    CHECK(cfg.max_level == 4u && cfg.active_floor == 4u);
    sheng_gpu_dcvs_apply_budget_pct(&cfg, 90u);
    CHECK(cfg.max_level == 4u && cfg.active_floor == 4u);

    /* NULL is harmless for callers before GPU DCVS configuration exists. */
    sheng_gpu_dcvs_apply_budget_pct(NULL, 50u);

    printf("PASS: %u compute budget checks (CPU ceiling + GPU OPP budget + safety monotonicity)\n", checks);
    return 0;
}
