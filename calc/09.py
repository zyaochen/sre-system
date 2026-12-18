#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-09: Boot Chain, kpatch, kdump & Hardware Watchdog.

Models included (pure Python standard library):
  1. boot_kexec_nofail_model()     -- Cold POST memory training (300 s mean) vs kexec (10 s,
                                      30x faster) and normal systemd boot (12 s) vs missing
                                      fstab nofail (4 + 90 = 94 s -> emergency.target).
  2. kdump_makedumpfile_model()    -- 512.0 GiB host vmcore size & 1.6 GB/s NVMe dump time
                                      across -d 0 (512.0 GiB / 343.6 s), -d 17 (448.0 GiB),
                                      -d 23 (224.0 GiB), and -d 31 + zstd 2.5x (6.4 GiB /
                                      4.3 s, 80x smaller), plus crashkernel=512M vs 160M budget.
  3. watchdog_ladder_model()       -- Four-layer strictly monotonic timeout hierarchy:
                                      HardLockup (10 s) < SoftLockup (20 s) < systemd/iTCO
                                      (30 s, fed every 15 s) < BMC Hard Reset (60 s), plus
                                      kdump completion margin check.

All parameters reconcile strictly with book/09-boot-kpatch-kdump.md.
"""

import argparse
import json
import sys


def boot_kexec_nofail_model():
    """Cold POST vs kexec switch speed and fstab missing-nofail timeout."""
    cold_post_mean_s = 300.0
    kexec_s = 10.0
    kexec_speedup_x = cold_post_mean_s / kexec_s
    kexec_reduction_pct = ((cold_post_mean_s - kexec_s) / cold_post_mean_s) * 100.0

    # systemd boot timeline
    kernel_switchroot_s = 4.0
    local_fs_s = 2.0
    net_sshd_s = 6.0
    normal_ready_s = kernel_switchroot_s + local_fs_s + net_sshd_s  # 12.0 s

    default_timeout_start_s = 90.0
    missing_nofail_fail_s = kernel_switchroot_s + default_timeout_start_s  # 94.0 s

    return {
        "cold_post_mean_s": cold_post_mean_s,
        "kexec_s": kexec_s,
        "kexec_speedup_x": round(kexec_speedup_x, 1),
        "kexec_reduction_pct": round(kexec_reduction_pct, 1),
        "normal_ready_s": normal_ready_s,
        "missing_nofail_emergency_s": missing_nofail_fail_s,
        "missing_nofail_delay_s": missing_nofail_fail_s - normal_ready_s,
    }


def kdump_makedumpfile_model():
    """makedumpfile -d 0/17/23/31 filtering & zstd dump time + crashkernel sizing."""
    total_gib = 512.0
    nvme_bw_gb_s = 1.6  # decimal 10^9 B/s

    zero_and_free_gib = 64.0
    page_cache_gib = 224.0
    user_pages_gib = 208.0
    kernel_pages_gib = total_gib - zero_and_free_gib - page_cache_gib - user_pages_gib  # 16.0 GiB
    zstd_ratio = 2.5

    levels = [
        ("-d 0 (全量物理页)", 0, total_gib, 1.0),
        ("-d 17 (去零页与空闲页)", 1 + 16, total_gib - zero_and_free_gib, 1.0),
        ("-d 23 (再去全部 Page Cache)", 1 + 2 + 4 + 16, total_gib - zero_and_free_gib - page_cache_gib, 1.0),
        ("-d 31 + zstd (纯内核页压缩)", 1 + 2 + 4 + 8 + 16, kernel_pages_gib, zstd_ratio),
    ]
    rows = []
    for label, mask, raw_gib, comp in levels:
        out_gib = raw_gib / comp
        out_gb = (out_gib * (1024.0 ** 3)) / 1e9
        write_s = out_gb / nvme_bw_gb_s
        rows.append({
            "label": label,
            "mask": mask,
            "uncompressed_gib": round(raw_gib, 1),
            "output_gib": round(out_gib, 1),
            "output_gb": round(out_gb, 2),
            "write_time_s": round(write_s, 1),
        })

    # crashkernel memory budget (MiB) on 512 GiB multi-device host
    ck_min_mib = 95 + 80 + 40  # 215 MiB
    ck_max_mib = 130 + 140 + 70  # 340 MiB
    legacy_ck_mib = 160
    recommended_ck_mib = 512

    return {
        "total_gib": total_gib,
        "nvme_bw_gb_s": nvme_bw_gb_s,
        "kernel_pages_gib": kernel_pages_gib,
        "compression_vs_d0_x": round(total_gib / rows[-1]["output_gib"], 1),
        "levels": rows,
        "crashkernel_budget": {
            "required_min_mib": ck_min_mib,
            "required_max_mib": ck_max_mib,
            "legacy_160m_oom": legacy_ck_mib < ck_min_mib,
            "recommended_mib": recommended_ck_mib,
            "min_headroom_mib": recommended_ck_mib - ck_max_mib,
        },
    }


def watchdog_ladder_model():
    """Four-layer strictly monotonic watchdog timeout hierarchy and kdump margin."""
    watchdog_thresh_s = 10.0
    t_hard_lockup_s = watchdog_thresh_s  # 10 s (PMU NMI)
    t_soft_lockup_s = 2.0 * watchdog_thresh_s  # 20 s (hrtimer every 4 s)
    t_systemd_itco_s = 30.0
    t_systemd_feed_s = t_systemd_itco_s / 2.0  # 15 s
    t_bmc_reset_s = 60.0

    strictly_monotonic = t_hard_lockup_s < t_soft_lockup_s < t_systemd_itco_s < t_bmc_reset_s
    kdump_d31_write_s = 4.3
    nmi_plus_dump_s = t_hard_lockup_s + kdump_d31_write_s

    return {
        "watchdog_thresh_s": watchdog_thresh_s,
        "t_hard_lockup_s": t_hard_lockup_s,
        "t_soft_lockup_s": t_soft_lockup_s,
        "t_systemd_itco_s": t_systemd_itco_s,
        "t_systemd_feed_s": t_systemd_feed_s,
        "t_bmc_reset_s": t_bmc_reset_s,
        "strictly_monotonic": strictly_monotonic,
        "nmi_plus_d31_dump_s": round(nmi_plus_dump_s, 1),
        "bmc_margin_after_dump_s": round(t_bmc_reset_s - nmi_plus_dump_s, 1),
    }


def run_all():
    return {
        "model1_boot_kexec_nofail": boot_kexec_nofail_model(),
        "model2_kdump_makedumpfile": kdump_makedumpfile_model(),
        "model3_watchdog_ladder": watchdog_ladder_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_boot_kexec_nofail"]
    assert m1["kexec_speedup_x"] == 30.0
    assert m1["normal_ready_s"] == 12.0
    assert m1["missing_nofail_emergency_s"] == 94.0

    m2 = data["model2_kdump_makedumpfile"]
    lv = {r["mask"]: r for r in m2["levels"]}
    assert lv[0]["output_gib"] == 512.0 and lv[0]["output_gb"] == 549.76 and lv[0]["write_time_s"] == 343.6
    assert lv[17]["output_gib"] == 448.0
    assert lv[23]["output_gib"] == 224.0
    assert lv[31]["uncompressed_gib"] == 16.0 and lv[31]["output_gib"] == 6.4 and lv[31]["write_time_s"] == 4.3
    assert m2["compression_vs_d0_x"] == 80.0
    ck = m2["crashkernel_budget"]
    assert ck["required_min_mib"] == 215 and ck["required_max_mib"] == 340
    assert ck["legacy_160m_oom"] is True and ck["min_headroom_mib"] == 172

    m3 = data["model3_watchdog_ladder"]
    assert m3["strictly_monotonic"] is True
    assert m3["t_hard_lockup_s"] == 10.0 and m3["t_soft_lockup_s"] == 20.0
    assert m3["t_systemd_itco_s"] == 30.0 and m3["t_systemd_feed_s"] == 15.0
    assert m3["t_bmc_reset_s"] == 60.0
    assert m3["nmi_plus_d31_dump_s"] == 14.3 and m3["bmc_margin_after_dump_s"] == 45.7
    print("SELFTEST PASS: all 3 SYS-09 models verified.")


def print_text_report(data):
    m1 = data["model1_boot_kexec_nofail"]
    print("=== MODEL 1: COLD POST VS KEXEC & FSTAB NOFAIL ===")
    print(
        f"POST {m1['cold_post_mean_s']:.0f} s -> kexec {m1['kexec_s']:.0f} s "
        f"({m1['kexec_speedup_x']:.1f}x faster, -{m1['kexec_reduction_pct']:.1f}%)"
    )
    print(
        f"Normal systemd ready={m1['normal_ready_s']:.0f} s vs missing nofail={m1['missing_nofail_emergency_s']:.0f} s "
        f"(+{m1['missing_nofail_delay_s']:.0f} s -> emergency.target)"
    )

    m2 = data["model2_kdump_makedumpfile"]
    print("\n=== MODEL 2: MAKEDUMPFILE -d 31 & CRASHKERNEL BUDGET ===")
    for r in m2["levels"]:
        print(
            f"  {r['label']:26s}: {r['output_gib']:5.1f} GiB ({r['output_gb']:6.2f} GB) -> "
            f"{r['write_time_s']:5.1f} s @ {m2['nvme_bw_gb_s']:.1f} GB/s"
        )
    ck = m2["crashkernel_budget"]
    print(
        f"Compression vs -d 0: {m2['compression_vs_d0_x']:.1f}x | "
        f"crashkernel need={ck['required_min_mib']}-{ck['required_max_mib']} MiB "
        f"(160M OOM={ck['legacy_160m_oom']}, 512M min headroom={ck['min_headroom_mib']} MiB)"
    )

    m3 = data["model3_watchdog_ladder"]
    print("\n=== MODEL 3: FOUR-LAYER MONOTONIC WATCHDOG HIERARCHY ===")
    print(
        f"HardLockup ({m3['t_hard_lockup_s']:.0f} s) < SoftLockup ({m3['t_soft_lockup_s']:.0f} s) < "
        f"iTCO/systemd ({m3['t_systemd_itco_s']:.0f} s, feed {m3['t_systemd_feed_s']:.0f} s) < "
        f"BMC ({m3['t_bmc_reset_s']:.0f} s) | NMI+dump={m3['nmi_plus_d31_dump_s']:.1f} s "
        f"(BMC margin {m3['bmc_margin_after_dump_s']:.1f} s)"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-09 quantitative models.")
    parser.add_argument("--selftest", action="store_true", help="Run invariant self-tests.")
    parser.add_argument("--json", action="store_true", help="Output all model results as JSON.")
    args = parser.parse_args(argv)

    if args.selftest:
        selftest()
        return 0
    data = run_all()
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print_text_report(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
