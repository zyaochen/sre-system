#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-01: CPU Microarchitecture & Hardware Exceptions.

Models included (pure Python standard library):
  1. pipeline_throughput_model()   -- 3.2 GHz 5-wide superscalar core cycle/CPI/GIPS across
                                      IPC=1.25 / 0.35 / 4.00 / 0.80, plus DRAM stall cycles.
  2. tmam_topdown_model()          -- Top-Down (TMAM) 4-subtree slot breakdown and perf stat
                                      counter ratios (IPC, branch-miss, L1d-miss, LLC-miss).
  3. usl_false_sharing_model()     -- Amdahl (kappa=0) vs Gunther USL (sigma=0.02, kappa=0.0005)
                                      across 1..128 cores with retrograde peak N_max=44, plus
                                      alignas(64) padding overhead and throughput recovery.
  4. cache_and_cstate_model()      -- L1d/L2/L3/local-DRAM/remote-DRAM latency ladder in ns
                                      and 3.2 GHz cycles, plus C-state wake-up latency ratios.

All parameters reconcile strictly with book/01-cpu-cache-hw.md.
"""

import argparse
import json
import math
import sys


def pipeline_throughput_model():
    """Single-core cycle time, CPI, GIPS, and 5-wide retiring share at 3.2 GHz."""
    ghz = 3.2
    width = 5
    cycle_ns = 1.0 / ghz  # 0.3125 ns
    max_gips = ghz * width  # 16.00 GIPS

    workloads = [
        ("状态 A：在线 RPC/序列化", 1.25),
        ("状态 B：大哈希表/链表指针追逐", 0.35),
        ("状态 C：紧凑循环数值运算", 4.00),
        ("TMAM 示例：高 LLC 未命中服务", 0.80),
    ]
    rows = []
    for label, ipc in workloads:
        cpi = 1.0 / ipc
        gips = ghz * ipc
        retiring_pct = (ipc / width) * 100.0
        rows.append({
            "label": label,
            "ipc": ipc,
            "cpi": round(cpi, 2),
            "gips": round(gips, 2),
            "retiring_slot_pct": round(retiring_pct, 1),
        })

    gips_a = ghz * 1.25
    gips_b = ghz * 0.35
    loss_b_vs_a_pct = ((gips_a - gips_b) / gips_a) * 100.0

    return {
        "ghz": ghz,
        "width": width,
        "cycle_ns": round(cycle_ns, 4),
        "max_gips": round(max_gips, 2),
        "workloads": rows,
        "loss_b_vs_a_pct": round(loss_b_vs_a_pct, 1),
    }


def tmam_topdown_model():
    """Reconcile perf stat counters and Top-Down (TMAM) Level-1/Level-2 slot breakdown."""
    task_clock_ms = 47_612.40
    wall_s = 5.0
    cpus_utilized = task_clock_ms / (wall_s * 1000.0)
    cycles = 152_359_680_000
    instructions = 121_887_744_000
    branches = 24_105_310_000
    branch_misses = 192_842_480
    l1d_loads = 38_912_400_000
    l1d_misses = 3_502_116_000
    llc_loads = 1_820_440_000
    llc_misses = 983_037_600

    ipc = instructions / cycles
    branch_miss_pct = (branch_misses / branches) * 100.0
    l1d_miss_pct = (l1d_misses / l1d_loads) * 100.0
    llc_miss_pct = (llc_misses / llc_loads) * 100.0

    tmam_l1 = {
        "retiring_pct": 16.0,
        "bad_speculation_pct": 4.0,
        "frontend_bound_pct": 12.0,
        "backend_bound_pct": 68.0,
    }
    tmam_l2_backend = {
        "memory_cache_pct": 14.0,
        "memory_dram_pct": 42.0,
        "memory_total_pct": 56.0,
        "core_bound_pct": 12.0,
    }

    return {
        "cpus_utilized": round(cpus_utilized, 3),
        "ipc": round(ipc, 2),
        "branch_miss_pct": round(branch_miss_pct, 2),
        "l1d_miss_pct": round(l1d_miss_pct, 2),
        "llc_miss_pct": round(llc_miss_pct, 2),
        "tmam_l1": tmam_l1,
        "tmam_l1_sum_pct": sum(tmam_l1.values()),
        "tmam_l2_backend": tmam_l2_backend,
    }


def usl_false_sharing_model():
    """Compare Amdahl (sigma=0.02, kappa=0) vs USL (sigma=0.02, kappa=0.0005)."""
    sigma = 0.02
    kappa = 0.0005
    n_max = math.floor(math.sqrt((1.0 - sigma) / kappa))

    rows = []
    for n in [1, 8, 16, 32, 44, 64, 96, 128]:
        amdahl = n / (1.0 + sigma * (n - 1.0))
        usl = n / (1.0 + sigma * (n - 1.0) + kappa * n * (n - 1.0))
        gap_pct = ((amdahl - usl) / amdahl) * 100.0
        rows.append({
            "cores": n,
            "amdahl_x": round(amdahl, 2),
            "usl_x": round(usl, 2),
            "gap_vs_amdahl_pct": round(gap_pct, 1),
        })

    # Case 2: 64 worker counters padded from 8 B to 64 B (alignas(64))
    workers = 64
    extra_bytes = workers * (64 - 8)
    extra_kib = extra_bytes / 1024.0
    qps_before_m = 0.88
    qps_after_m = 3.45
    recovery_x = qps_after_m / qps_before_m

    return {
        "sigma": sigma,
        "kappa": kappa,
        "n_max": n_max,
        "scaling_table": rows,
        "padding_case": {
            "workers": workers,
            "extra_padding_kib": round(extra_kib, 2),
            "qps_before_million": qps_before_m,
            "qps_after_million": qps_after_m,
            "recovery_factor_x": round(recovery_x, 2),
        },
    }


def cache_and_cstate_model():
    """Memory hierarchy latency ladder at 3.2 GHz and C-State exit penalties."""
    ghz = 3.2
    cycle_ns = 1.0 / ghz

    tiers = [
        ("L1d (48 KiB)", 1.2),
        ("L2 (2 MiB)", 4.5),
        ("L3 LLC (64 MiB)", 16.0),
        ("Local NUMA DRAM", 80.0),
        ("Remote NUMA DRAM", 140.0),
    ]
    ladder = []
    for name, ns in tiers:
        ladder.append({
            "tier": name,
            "latency_ns": ns,
            "cycles_at_3p2ghz": round(ns / cycle_ns, 1),
            "ratio_vs_l1d": round(ns / 1.2, 1),
        })

    cstates = [
        {"state": "C0", "exit_us": 0.0, "cache_flushed": False},
        {"state": "C1", "exit_us": 2.0, "cache_flushed": False},
        {"state": "C1E", "exit_us": 10.0, "cache_flushed": False},
        {"state": "C6 (Skylake-SP)", "exit_us": 133.0, "cache_flushed": True},
        {"state": "C6 (Sapphire Rapids)", "exit_us": 290.0, "cache_flushed": True},
    ]

    return {
        "ghz": ghz,
        "memory_ladder": ladder,
        "cstates": cstates,
        "c6_skx_vs_c1_ratio": round(133.0 / 2.0, 1),
        "c6_spr_vs_c1_ratio": round(290.0 / 2.0, 1),
    }


def run_all():
    return {
        "model1_pipeline_throughput": pipeline_throughput_model(),
        "model2_tmam_topdown": tmam_topdown_model(),
        "model3_usl_false_sharing": usl_false_sharing_model(),
        "model4_cache_and_cstate": cache_and_cstate_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_pipeline_throughput"]
    assert m1["cycle_ns"] == 0.3125, m1
    assert m1["max_gips"] == 16.0, m1
    w = {r["ipc"]: r for r in m1["workloads"]}
    assert w[1.25]["cpi"] == 0.80 and w[1.25]["gips"] == 4.00, w[1.25]
    assert w[0.35]["cpi"] == 2.86 and w[0.35]["gips"] == 1.12 and w[0.35]["retiring_slot_pct"] == 7.0, w[0.35]
    assert w[4.00]["cpi"] == 0.25 and w[4.00]["gips"] == 12.80, w[4.00]
    assert w[0.80]["retiring_slot_pct"] == 16.0, w[0.80]
    assert m1["loss_b_vs_a_pct"] == 72.0, m1

    m2 = data["model2_tmam_topdown"]
    assert m2["cpus_utilized"] == 9.522, m2
    assert m2["ipc"] == 0.80, m2
    assert m2["branch_miss_pct"] == 0.80, m2
    assert m2["l1d_miss_pct"] == 9.00, m2
    assert m2["llc_miss_pct"] == 54.00, m2
    assert m2["tmam_l1_sum_pct"] == 100.0, m2
    assert m2["tmam_l2_backend"]["memory_total_pct"] + m2["tmam_l2_backend"]["core_bound_pct"] == 68.0

    m3 = data["model3_usl_false_sharing"]
    assert m3["n_max"] == 44, m3
    by_n = {r["cores"]: r for r in m3["scaling_table"]}
    assert by_n[8]["amdahl_x"] == 7.02 and by_n[8]["usl_x"] == 6.85 and by_n[8]["gap_vs_amdahl_pct"] == 2.4
    assert by_n[16]["amdahl_x"] == 12.31 and by_n[16]["usl_x"] == 11.27
    assert by_n[32]["amdahl_x"] == 19.75 and by_n[32]["usl_x"] == 15.12
    assert by_n[44]["amdahl_x"] == 23.66 and by_n[44]["usl_x"] == 15.68
    assert by_n[64]["amdahl_x"] == 28.32 and by_n[64]["usl_x"] == 14.97
    assert by_n[96]["amdahl_x"] == 33.10 and by_n[96]["usl_x"] == 12.87
    assert by_n[128]["amdahl_x"] == 36.16 and by_n[128]["usl_x"] == 10.97
    assert m3["padding_case"]["extra_padding_kib"] == 3.5
    assert abs(m3["padding_case"]["recovery_factor_x"] - 3.92) < 0.02

    m4 = data["model4_cache_and_cstate"]
    tiers = {r["tier"]: r for r in m4["memory_ladder"]}
    assert tiers["Local NUMA DRAM"]["cycles_at_3p2ghz"] == 256.0
    assert tiers["Remote NUMA DRAM"]["cycles_at_3p2ghz"] == 448.0
    assert m4["c6_skx_vs_c1_ratio"] == 66.5
    assert m4["c6_spr_vs_c1_ratio"] == 145.0
    print("SELFTEST PASS: all 4 SYS-01 models verified.")


def print_text_report(data):
    m1 = data["model1_pipeline_throughput"]
    print("=== MODEL 1: 3.2 GHz 5-WIDE PIPELINE THROUGHPUT ===")
    print(f"f={m1['ghz']:.1f} GHz, cycle={m1['cycle_ns']:.4f} ns, 5-wide peak={m1['max_gips']:.2f} GIPS")
    for r in m1["workloads"]:
        print(
            f"  {r['label']}: IPC={r['ipc']:.2f}, CPI={r['cpi']:.2f}, "
            f"throughput={r['gips']:.2f} GIPS, retiring={r['retiring_slot_pct']:.1f}%"
        )
    print(f"State B vs State A throughput loss: {m1['loss_b_vs_a_pct']:.1f}%")

    m2 = data["model2_tmam_topdown"]
    print("\n=== MODEL 2: PERF STAT & TMAM TOP-DOWN BREAKDOWN ===")
    print(
        f"CPUs={m2['cpus_utilized']:.3f}, IPC={m2['ipc']:.2f}, "
        f"branch-miss={m2['branch_miss_pct']:.2f}%, L1d-miss={m2['l1d_miss_pct']:.2f}%, "
        f"LLC-miss={m2['llc_miss_pct']:.2f}%"
    )
    l1 = m2["tmam_l1"]
    l2 = m2["tmam_l2_backend"]
    print(
        f"TMAM L1: Retiring={l1['retiring_pct']:.0f}% + BadSpec={l1['bad_speculation_pct']:.0f}% "
        f"+ Frontend={l1['frontend_bound_pct']:.0f}% + Backend={l1['backend_bound_pct']:.0f}% = {m2['tmam_l1_sum_pct']:.0f}%"
    )
    print(
        f"Backend L2: Memory={l2['memory_total_pct']:.0f}% "
        f"(Cache={l2['memory_cache_pct']:.0f}% + DRAM={l2['memory_dram_pct']:.0f}%) "
        f"+ Core={l2['core_bound_pct']:.0f}%"
    )

    m3 = data["model3_usl_false_sharing"]
    print("\n=== MODEL 3: AMDAHL VS USL FALSE SHARING RETROGRADE ===")
    print(f"sigma={m3['sigma']}, kappa={m3['kappa']} -> retrograde peak N_max={m3['n_max']}")
    for r in m3["scaling_table"]:
        print(
            f"  N={r['cores']:3d}: Amdahl={r['amdahl_x']:5.2f}x | "
            f"USL={r['usl_x']:5.2f}x (gap {r['gap_vs_amdahl_pct']:4.1f}%)"
        )
    pc = m3["padding_case"]
    print(
        f"Case 2 alignas(64): +{pc['extra_padding_kib']:.1f} KiB RAM -> "
        f"{pc['qps_before_million']:.2f}M to {pc['qps_after_million']:.2f}M QPS ({pc['recovery_factor_x']:.2f}x)"
    )

    m4 = data["model4_cache_and_cstate"]
    print("\n=== MODEL 4: MEMORY LATENCY LADDER & C-STATE EXIT ===")
    for r in m4["memory_ladder"]:
        print(
            f"  {r['tier']:18s}: {r['latency_ns']:5.1f} ns "
            f"({r['cycles_at_3p2ghz']:5.1f} cycles @ 3.2 GHz, {r['ratio_vs_l1d']:5.1f}x L1d)"
        )
    for c in m4["cstates"]:
        print(f"  {c['state']:22s}: exit={c['exit_us']:5.1f} us, flush_L1L2={c['cache_flushed']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-01 quantitative models.")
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
