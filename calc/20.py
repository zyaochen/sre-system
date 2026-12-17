#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-20: Heterogeneous Scheduling & 10K-GPU Node SRE.

Models included (pure Python standard library):
  1. llama3_mtbf_breakdown_model() -- 16,384 H100s (2,048 nodes), 54 days, 419 unexpected
                                      interruptions -> cluster MTBF = 3.09 h (6,328 / 2,048),
                                      and exact Table 5 GPU subsystem share = 268 / 419 = 64.0%
                                      (reconciling the paper's 58.7% print typo on 148/419).
  2. straggler_barrier_model()     -- 10,000-H100 synchronous AllReduce barrier T_step(f_slow)
                                      = 1.20 * (1980 / f_slow) + 0.30 across 1980/1650/1320/900 MHz
                                      (1.50 / 1.74 / 2.10 / 2.94 s -> +0/+16/+40/+96% slowdown)
                                      plus DCGM throttle bitmask decoding (0x08/0x20/0x40/0x80).
  3. ras_remapper_mig_model()      -- HBM3 Row Remapper limits (8 spare rows/bank, 512 GPU total
                                      before Xid 64 vs legacy 64 page retirements), hardware MIG
                                      max 7 physical instances, and 3-tier self-healing rules.

All parameters reconcile strictly with book/20-gpu-cluster-sre.md.
"""

import argparse
import json
import sys


def llama3_mtbf_breakdown_model():
    """Meta Llama 3 405B 54-day 419-interruption MTBF and Table 5 GPU subsystem breakdown."""
    gpus = 16_384
    nodes = gpus // 8  # 2,048
    days = 54.0
    total_interruptions = 419
    empirical_mtbf_h = (days * 24.0) / total_interruptions
    formula_mtbf_h = 6_328.0 / nodes

    gpu_categories = {
        "faulty_gpu": 148,
        "hbm3": 72,
        "sram": 19,
        "gsp": 17,
        "sdc": 6,
        "thermal_sensor": 6,
    }
    non_gpu_categories = {
        "software_bug": 54,
        "network_switch_cable": 35,
        "host_unplanned_maint": 32,
        "host_nic": 7,
        "nccl_watchdog": 7,
        "ssd_psu_chassis_other": 16,  # 3+3 + 5*2 = 16
    }

    gpu_total = sum(gpu_categories.values())
    non_gpu_total = sum(non_gpu_categories.values())
    gpu_share_pct = (gpu_total / total_interruptions) * 100.0
    faulty_gpu_exact_pct = (gpu_categories["faulty_gpu"] / total_interruptions) * 100.0

    # Reconcile paper's printed 58.7% (using 30.1% typo for Faulty GPU instead of 35.3%)
    paper_sum_with_typo_pct = (
        30.1
        + round(72 / 419 * 100, 1)
        + round(19 / 419 * 100, 1)
        + round(17 / 419 * 100, 1)
        + round(6 / 419 * 100, 1)
        + round(6 / 419 * 100, 1)
    )

    return {
        "gpus": gpus,
        "nodes": nodes,
        "total_interruptions": total_interruptions,
        "empirical_mtbf_h": round(empirical_mtbf_h, 2),
        "formula_mtbf_h": round(formula_mtbf_h, 2),
        "gpu_total": gpu_total,
        "non_gpu_total": non_gpu_total,
        "gpu_share_exact_pct": round(gpu_share_pct, 1),
        "faulty_gpu_exact_pct": round(faulty_gpu_exact_pct, 1),
        "paper_typo_sum_pct": round(paper_sum_with_typo_pct, 1),
    }


def straggler_barrier_model():
    """Synchronous barrier step time under 1-of-10,000 GPU clock throttling + DCGM masks."""
    f_base = 1980.0
    t_comp = 1.20
    t_comm = 0.30
    t_base = t_comp + t_comm  # 1.50 s

    rows = []
    for label, f_slow in [
        ("满频基线 (1980 MHz)", 1980.0),
        ("轻度功耗节流 (1650 MHz)", 1650.0),
        ("软件热降频 (1320 MHz)", 1320.0),
        ("重度硬件降频/刹车 (900 MHz)", 900.0),
    ]:
        t_step = t_comp * (f_base / f_slow) + t_comm
        slowdown_pct = ((t_step - t_base) / t_base) * 100.0
        rows.append({
            "label": label,
            "freq_mhz": f_slow,
            "step_time_s": round(t_step, 2),
            "slowdown_pct": round(slowdown_pct, 1),
        })

    # DCGM_FI_DEV_CLOCK_THROTTLE_REASONS fatal mask check
    fatal_mask = 0x08 | 0x20 | 0x40 | 0x80  # HwSlowdown | SwThermal | HwThermal | HwPowerBrake
    case2_flags = 0x20 | 0x08  # SwThermal + occasional HwSlowdown

    return {
        "f_base_mhz": f_base,
        "t_comp_s": t_comp,
        "t_comm_s": t_comm,
        "freq_sweep": rows,
        "dcgm_fatal_mask_hex": hex(fatal_mask),
        "case2_triggers_eviction": bool(case2_flags & fatal_mask),
    }


def ras_remapper_mig_model():
    """HBM3 Row Remapper thresholds, MIG isolation limits, and 3-tier self-healing policy."""
    return {
        "hbm3_spare_rows_per_bank": 8,
        "hbm3_max_uncorr_remaps_per_gpu": 512,
        "legacy_dynamic_page_retirement_max": 64,
        "mig_max_physical_instances": 7,
        "xid_app_bug_codes": [13, 31, 43],
        "xid_contained_pending_codes": [63, 94],
        "xid_fatal_cordon_codes": [48, 64, 74, 79, 95, 119, 120],
        "cold_reboot_budget_per_24h": 1,
        "straggler_evict_freq_mhz": 1320,
        "straggler_sustain_s": 60,
    }


def run_all():
    return {
        "model1_llama3_mtbf_breakdown": llama3_mtbf_breakdown_model(),
        "model2_straggler_barrier": straggler_barrier_model(),
        "model3_ras_remapper_mig": ras_remapper_mig_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_llama3_mtbf_breakdown"]
    assert m1["nodes"] == 2_048
    assert m1["empirical_mtbf_h"] == 3.09 and m1["formula_mtbf_h"] == 3.09
    assert m1["gpu_total"] == 268 and m1["gpu_total"] + m1["non_gpu_total"] == 419
    assert m1["gpu_share_exact_pct"] == 64.0 and m1["faulty_gpu_exact_pct"] == 35.3
    assert m1["paper_typo_sum_pct"] == 58.7

    m2 = data["model2_straggler_barrier"]
    sw = {r["freq_mhz"]: r for r in m2["freq_sweep"]}
    assert sw[1980.0]["step_time_s"] == 1.50 and sw[1980.0]["slowdown_pct"] == 0.0
    assert sw[1650.0]["step_time_s"] == 1.74 and sw[1650.0]["slowdown_pct"] == 16.0
    assert sw[1320.0]["step_time_s"] == 2.10 and sw[1320.0]["slowdown_pct"] == 40.0
    assert sw[900.0]["step_time_s"] == 2.94 and sw[900.0]["slowdown_pct"] == 96.0
    assert m2["dcgm_fatal_mask_hex"] == "0xe8" and m2["case2_triggers_eviction"] is True

    m3 = data["model3_ras_remapper_mig"]
    assert m3["hbm3_spare_rows_per_bank"] == 8 and m3["hbm3_max_uncorr_remaps_per_gpu"] == 512
    assert m3["mig_max_physical_instances"] == 7 and m3["cold_reboot_budget_per_24h"] == 1
    print("SELFTEST PASS: all 3 SYS-20 models verified.")


def print_text_report(data):
    m1 = data["model1_llama3_mtbf_breakdown"]
    print("=== MODEL 1: LLAMA 3 16,384-GPU MTBF & TABLE 5 BREAKDOWN ===")
    print(
        f"{m1['gpus']:,} GPUs ({m1['nodes']:,} nodes), 54d / {m1['total_interruptions']} interruptions -> "
        f"MTBF={m1['empirical_mtbf_h']:.2f} h (formula {m1['formula_mtbf_h']:.2f} h)"
    )
    print(
        f"GPU subsystem={m1['gpu_total']}/{m1['total_interruptions']} ({m1['gpu_share_exact_pct']:.1f}%, "
        f"Faulty GPU={m1['faulty_gpu_exact_pct']:.1f}%; paper typo sum={m1['paper_typo_sum_pct']:.1f}%)"
    )

    m2 = data["model2_straggler_barrier"]
    print("\n=== MODEL 2: 10,000-GPU SYNCHRONOUS BARRIER STRAGGLER ===")
    for r in m2["freq_sweep"]:
        print(f"  {r['label']:28s}: step={r['step_time_s']:.2f} s (+{r['slowdown_pct']:4.1f}%)")
    print(f"DCGM fatal throttle mask={m2['dcgm_fatal_mask_hex']}, Case 2 triggers eviction={m2['case2_triggers_eviction']}")

    m3 = data["model3_ras_remapper_mig"]
    print("\n=== MODEL 3: HBM3 ROW REMAPPER, MIG & SELF-HEALING ===")
    print(
        f"HBM3 spare rows/bank={m3['hbm3_spare_rows_per_bank']}, max GPU remaps={m3['hbm3_max_uncorr_remaps_per_gpu']} "
        f"| MIG max={m3['mig_max_physical_instances']} | cold reboot budget={m3['cold_reboot_budget_per_24h']}/24h"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-20 quantitative models.")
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
