#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-16: Colocation Isolation (RDT/CAT/MBA, sched_ext & Reclaim).

Models included (pure Python standard library):
  1. microarch_degradation_and_dirty_model() -- 3.2 GHz pipeline clean IPC=1.25 (CPI 0.80,
                                                4.00 GIPS, 1.00 ms/4M instr) vs noisy IPC=0.40
                                                (CPI 2.50, 1.28 GIPS, 3.125 ms -> 3.125x),
                                                256 GiB dirty wall (25.60 / 51.20 GiB, 34.95 s),
                                                and 50% remote NUMA (80/140 -> 110.0 ns, 1.38x).
  2. rdt_cat_mba_queue_model()               -- 12-way 64 MiB L3 CAT bitmasks (0xfff / 0x7ff /
                                                0x003), IMC M/M/1 latency T0/(1-rho) at T0=80 ns
                                                (rho=0.10..0.85 -> 88.9..533.3 ns vs MBA=10%
                                                <=90 ns), and Case 1 Redis 1.2 -> 4.2 ms (3.5x).
  3. colocation_reclaim_budget_model()       -- 64-core / 256 GiB node dual-track reclaim budget:
                                                batch-cpu = 64*0.85 - 14 - 2 = 38.4 cores and
                                                WorkingSet 180.0 / avail 76.0 / margin +68.0 GiB
                                                -> batch-memory = 29.6 GiB after 15% buffer.

All parameters reconcile strictly with book/16-colocation-isolation.md.
"""

import argparse
import json
import sys


def microarch_degradation_and_dirty_model():
    """Single-core CPI degradation, 256 GiB dirty wall, and cross-NUMA latency."""
    ghz = 3.2
    cycle_ns = 1.0 / ghz
    rpc_instr = 4_000_000.0

    def pipeline_point(ipc):
        cpi = 1.0 / ipc
        gips = ghz * ipc
        rpc_ms = (rpc_instr / (gips * 1e9)) * 1000.0
        return {
            "ipc": ipc,
            "cpi": round(cpi, 2),
            "gips": round(gips, 2),
            "rpc_cpu_ms": round(rpc_ms, 3),
        }

    clean = pipeline_point(1.25)
    noisy = pipeline_point(0.40)
    cpi_inflation_x = noisy["cpi"] / clean["cpi"]

    # 256 GiB node dirty wall (10% / 20%, 1500 MiB/s drain)
    mem_gib = 256.0
    bg_gib = mem_gib * 0.10
    wall_gib = mem_gib * 0.20
    drain_s = (wall_gib * 1024.0) / 1500.0

    # Cross-NUMA 50% remote (80 ns local, 140 ns remote)
    numa_eff_ns = 0.5 * 80.0 + 0.5 * 140.0
    numa_slowdown_x = numa_eff_ns / 80.0

    return {
        "cycle_ns": cycle_ns,
        "clean_baseline": clean,
        "noisy_neighbor": noisy,
        "cpi_inflation_x": round(cpi_inflation_x, 3),
        "dirty_wall": {
            "bg_wakeup_gib": round(bg_gib, 2),
            "sync_wall_gib": round(wall_gib, 2),
            "drain_1500mibs_s": round(drain_s, 2),
        },
        "numa_50pct_remote": {
            "eff_ns": round(numa_eff_ns, 1),
            "slowdown_x": round(numa_slowdown_x, 2),
        },
    }


def rdt_cat_mba_queue_model():
    """Intel RDT CAT L3 ways, M/M/1 IMC memory bandwidth latency knee, and Case 1."""
    total_ways = 12
    l3_mib = 64.0
    ls_mask = 0x7FF
    be_mask = 0x003
    ls_ways = bin(ls_mask).count("1")
    be_ways = bin(be_mask).count("1")

    t0_ns = 80.0
    imc_rows = []
    for rho in [0.10, 0.20, 0.55, 0.75, 0.85]:
        lat = t0_ns / (1.0 - rho)
        imc_rows.append({
            "bandwidth_util_pct": round(rho * 100.0, 1),
            "avg_latency_ns": round(lat, 1),
            "multiplier_x": round(1.0 / (1.0 - rho), 2),
        })

    # Case 1: 98.5 GB/s on 115 GB/s DDR4 peak, Redis p99 1.2 -> 4.2 ms
    case1_bw_pct = (98.5 / 115.0) * 100.0
    case1_redis_x = 4.2 / 1.2

    return {
        "l3_mib": l3_mib,
        "total_ways": total_ways,
        "ls_mask_hex": hex(ls_mask),
        "ls_ways": ls_ways,
        "be_mask_hex": hex(be_mask),
        "be_ways": be_ways,
        "be_l3_share_pct": round((be_ways / total_ways) * 100.0, 1),
        "imc_mm1_curve": imc_rows,
        "mba_10pct_max_latency_ns": 90.0,
        "case1_bw_util_pct": round(case1_bw_pct, 1),
        "case1_redis_p99_x": round(case1_redis_x, 1),
    }


def colocation_reclaim_budget_model():
    """64-core / 256 GiB dual-track batch-cpu and batch-memory reclaim equations."""
    alloc_cpu = 64.0
    beta_safety = 0.15
    online_p95_cpu = 14.0
    sys_cpu = 2.0
    batch_cpu = max(0.0, alloc_cpu * (1.0 - beta_safety) - online_p95_cpu - sys_cpu)

    # Memory side: 256 GiB total, 210 GiB used, 30 GiB inactive_file, 8 GiB evict_hard
    mem_total = 256.0
    mem_used = 210.0
    inactive_file = 30.0
    evict_hard = 8.0
    working_set = mem_used - inactive_file  # 180.0
    available = mem_total - working_set  # 76.0
    margin = available - evict_hard  # 68.0
    burst_buf = mem_total * beta_safety  # 38.4
    batch_mem = max(0.0, margin - burst_buf)  # 29.6

    return {
        "cpu_reclaim": {
            "allocatable_cores": alloc_cpu,
            "safety_buffer_pct": round(beta_safety * 100.0, 1),
            "online_p95_cores": online_p95_cpu,
            "system_cores": sys_cpu,
            "batch_cpu_cores": round(batch_cpu, 1),
            "batch_cpu_milli": int(round(batch_cpu * 1000)),
        },
        "memory_reclaim": {
            "working_set_gib": round(working_set, 1),
            "available_gib": round(available, 1),
            "eviction_margin_gib": round(margin, 1),
            "burst_buffer_gib": round(burst_buf, 1),
            "batch_memory_gib": round(batch_mem, 1),
        },
    }


def run_all():
    return {
        "model1_microarch_and_dirty": microarch_degradation_and_dirty_model(),
        "model2_rdt_cat_mba_queue": rdt_cat_mba_queue_model(),
        "model3_reclaim_budget": colocation_reclaim_budget_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_microarch_and_dirty"]
    assert m1["clean_baseline"]["cpi"] == 0.80 and m1["clean_baseline"]["gips"] == 4.00
    assert m1["clean_baseline"]["rpc_cpu_ms"] == 1.000
    assert m1["noisy_neighbor"]["cpi"] == 2.50 and m1["noisy_neighbor"]["gips"] == 1.28
    assert m1["noisy_neighbor"]["rpc_cpu_ms"] == 3.125
    assert m1["cpi_inflation_x"] == 3.125
    dw = m1["dirty_wall"]
    assert dw["bg_wakeup_gib"] == 25.60 and dw["sync_wall_gib"] == 51.20 and dw["drain_1500mibs_s"] == 34.95
    assert m1["numa_50pct_remote"]["eff_ns"] == 110.0 and m1["numa_50pct_remote"]["slowdown_x"] == 1.38

    m2 = data["model2_rdt_cat_mba_queue"]
    assert m2["ls_ways"] == 11 and m2["be_ways"] == 2 and m2["be_l3_share_pct"] == 16.7
    imc = {r["bandwidth_util_pct"]: r for r in m2["imc_mm1_curve"]}
    assert imc[10.0]["avg_latency_ns"] == 88.9
    assert imc[20.0]["avg_latency_ns"] == 100.0
    assert imc[75.0]["avg_latency_ns"] == 320.0 and imc[75.0]["multiplier_x"] == 4.0
    assert imc[85.0]["avg_latency_ns"] == 533.3
    assert m2["case1_bw_util_pct"] == 85.7 and m2["case1_redis_p99_x"] == 3.5

    m3 = data["model3_reclaim_budget"]
    assert m3["cpu_reclaim"]["batch_cpu_cores"] == 38.4 and m3["cpu_reclaim"]["batch_cpu_milli"] == 38_400
    mr = m3["memory_reclaim"]
    assert mr["working_set_gib"] == 180.0 and mr["available_gib"] == 76.0
    assert mr["eviction_margin_gib"] == 68.0 and mr["batch_memory_gib"] == 29.6
    print("SELFTEST PASS: all 3 SYS-16 models verified.")


def print_text_report(data):
    m1 = data["model1_microarch_and_dirty"]
    print("=== MODEL 1: MICROARCH CPI DEGRADATION, DIRTY WALL & NUMA ===")
    c, n = m1["clean_baseline"], m1["noisy_neighbor"]
    print(f"3.2 GHz pipeline: clean CPI={c['cpi']:.2f} ({c['gips']:.2f} GIPS, {c['rpc_cpu_ms']:.3f} ms) -> noisy CPI={n['cpi']:.2f} ({n['gips']:.2f} GIPS, {n['rpc_cpu_ms']:.3f} ms, {m1['cpi_inflation_x']:.3f}x)")
    dw = m1["dirty_wall"]
    nm = m1["numa_50pct_remote"]
    print(f"256 GiB dirty wall: bg={dw['bg_wakeup_gib']:.2f} GiB, wall={dw['sync_wall_gib']:.2f} GiB, drain={dw['drain_1500mibs_s']:.2f} s | 50% remote NUMA={nm['eff_ns']:.1f} ns ({nm['slowdown_x']:.2f}x)")

    m2 = data["model2_rdt_cat_mba_queue"]
    print("\n=== MODEL 2: RDT CAT MASKS & IMC M/M/1 BANDWIDTH KNEE ===")
    print(f"12-way {m2['l3_mib']:.0f} MiB L3: ls_online={m2['ls_mask_hex']} ({m2['ls_ways']} ways), be_batch={m2['be_mask_hex']} ({m2['be_ways']} ways, {m2['be_l3_share_pct']}%)")
    for r in m2["imc_mm1_curve"]:
        print(f"  rho={r['bandwidth_util_pct']:4.1f}% -> avg DRAM latency={r['avg_latency_ns']:5.1f} ns ({r['multiplier_x']:.2f}x)")

    m3 = data["model3_reclaim_budget"]
    print("\n=== MODEL 3: DUAL-TRACK BATCH RECLAIM BUDGET ===")
    cr, mr = m3["cpu_reclaim"], m3["memory_reclaim"]
    print(f"CPU reclaim: {cr['batch_cpu_cores']:.1f} cores ({cr['batch_cpu_milli']:,} batch-cpu)")
    print(f"Memory reclaim: WS={mr['working_set_gib']:.1f}, avail={mr['available_gib']:.1f}, margin=+{mr['eviction_margin_gib']:.1f}, batch-memory={mr['batch_memory_gib']:.1f} GiB")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-16 quantitative models.")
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
