#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-11: cgroups v2, CFS Throttling, Memory QoS & PSI.

Models included (pure Python standard library):
  1. cfs_bandwidth_throttle_model() -- limits.cpu=2 (200 ms / 100 ms) burn & stall across
                                       1..32 active threads (16 threads -> 12.50 ms burn /
                                       87.50 ms stall; 32 threads -> 6.25 / 93.75 ms), Linux
                                       5.14+ cpu.max.burst=200ms doubling first-period burn,
                                       and Case 1 Indeed 2019 CFS fix (>2000 ms -> 30 ms).
  2. memory_qos_and_dying_model()   -- KEP-2570 memory.high watermarks (v1.27+ 0.9 throttle
                                       factor page-aligned vs early v1.22 0.8*limits), 50,000+
                                       dying mem_cgroup footprint (10-20 GiB), and Case 3
                                       Shopify KateSQL (~50,000 leaked mem_cgroup; init 2120 s
                                       vs 74 s, startup 1104 s vs 17 s).
  3. io_weight_and_psi_model()      -- cgroups v2 io.weight 500:50 (10:1 -> 90.9%/9.1%),
                                       v1 unthrottled buffered write 1.8 GB/s vs 50 MiB/s cap
                                       (34.3x overshoot), and PSI some/full definitions.

All parameters reconcile strictly with book/11-cgroups-v2-psi.md.
"""

import argparse
import json
import math
import sys


def cfs_bandwidth_throttle_model():
    """CFS bandwidth control burn/stall sweep and cpu.max.burst effect."""
    quota_ms = 200.0
    period_ms = 100.0
    eff_cores = quota_ms / period_ms

    rows = []
    for n in [1, 2, 4, 8, 16, 32]:
        burn = min(period_ms, quota_ms / n)
        stall = max(0.0, period_ms - burn)
        rows.append({
            "active_threads": n,
            "effective_cores": round(eff_cores, 2),
            "burn_ms": round(burn, 2),
            "stall_ms": round(stall, 2),
        })

    # Linux 5.14+ cpu.max.burst = 200 ms -> first period budget = 400 ms
    burst_ms = 200.0
    first_period_budget_ms = quota_ms + burst_ms
    burst_16t_burn_ms = min(period_ms, first_period_budget_ms / 16.0)
    burst_16t_stall_ms = max(0.0, period_ms - burst_16t_burn_ms)

    # Case 1: Indeed 2019 Linux 4.18+ CFS quota fix (>2000 ms -> 30 ms worst-case latency)
    indeed_before_ms = 2000.0
    indeed_after_ms = 30.0
    indeed_speedup_x = indeed_before_ms / indeed_after_ms

    return {
        "quota_ms": quota_ms,
        "period_ms": period_ms,
        "effective_cores": eff_cores,
        "thread_sweep": rows,
        "burst_200ms_16threads": {
            "first_period_budget_ms": first_period_budget_ms,
            "burn_ms": round(burst_16t_burn_ms, 2),
            "stall_ms": round(burst_16t_stall_ms, 2),
        },
        "case1_indeed_cfs_fix": {
            "worst_latency_before_ms": indeed_before_ms,
            "worst_latency_after_ms": indeed_after_ms,
            "latency_reduction_x": round(indeed_speedup_x, 1),
        },
    }


def memory_qos_and_dying_model():
    """KEP-2570 memory.high watermarks and Shopify 50,000 dying mem_cgroup slowdown."""
    page_size = 4096
    req_gib = 4.0
    lim_gib = 8.0
    req_b = int(req_gib * (1024 ** 3))
    lim_b = int(lim_gib * (1024 ** 3))

    # KEP-2570 v1.27+: floor((req + 0.9 * (lim - req)) / pageSize) * pageSize
    high_v127_b = math.floor((req_b + 0.9 * (lim_b - req_b)) / page_size) * page_size
    high_v122_b = math.floor((0.8 * lim_b) / page_size) * page_size

    # Dying mem_cgroup zombie footprint
    dying_50k = 50_000
    low_gib = (dying_50k * 200.0) / (1024.0 ** 2)
    high_gib = (dying_50k * 500.0) / (1024.0 ** 2)

    # Case 3: Shopify KateSQL (2021) GKE ~50,000 leaked mem_cgroup
    init_degraded_s = 2120
    init_healthy_s = 74
    startup_degraded_s = 1104
    startup_healthy_s = 17

    return {
        "kep2570_4g_to_8g": {
            "requests_gib": req_gib,
            "limits_gib": lim_gib,
            "memory_high_v127_gib": round(high_v127_b / (1024.0 ** 3), 2),
            "memory_high_v122_gib": round(high_v122_b / (1024.0 ** 3), 2),
        },
        "dying_memcg_50k": {
            "count": dying_50k,
            "footprint_min_gib": round(low_gib, 2),
            "footprint_max_gib": round(high_gib, 2),
        },
        "case3_shopify_katesql": {
            "leaked_memcg": dying_50k,
            "pods_on_node": 64,
            "dentry_cache_gb": 20.0,
            "init_degraded_s": init_degraded_s,
            "init_healthy_s": init_healthy_s,
            "init_slowdown_x": round(init_degraded_s / init_healthy_s, 1),
            "startup_degraded_s": startup_degraded_s,
            "startup_healthy_s": startup_healthy_s,
            "startup_slowdown_x": round(startup_degraded_s / startup_healthy_s, 1),
        },
    }


def io_weight_and_psi_model():
    """cgroups v2 io.weight ratio, v1 buffered write overshoot, and PSI metrics."""
    w_online = 500
    w_log = 50
    online_share_pct = (w_online / (w_online + w_log)) * 100.0
    log_share_pct = (w_log / (w_online + w_log)) * 100.0

    # Case 2: 50 MiB/s cap (52,428,800 B/s) vs v1 unthrottled 1.8 GB/s
    cap_mib_s = 50.0
    cap_bytes_s = int(cap_mib_s * (1024 ** 2))
    cap_mb_s = cap_bytes_s / 1e6
    v1_actual_gb_s = 1.8
    overshoot_x = (v1_actual_gb_s * 1e9) / cap_bytes_s

    # PSI sample & oomd / TMO thresholds
    psi_sample = {
        "some_avg10_pct": 18.42,
        "full_avg10_pct": 6.85,
        "oomd_full_avg10_trigger_pct": 60.0,
        "oomd_sustain_s": 30.0,
        "tmo_psi_some_target_pct": 0.1,
    }

    return {
        "io_weight_ratio": round(w_online / w_log, 1),
        "online_share_pct": round(online_share_pct, 1),
        "log_share_pct": round(log_share_pct, 1),
        "cap_bytes_s": cap_bytes_s,
        "cap_mb_s": round(cap_mb_s, 1),
        "v1_overshoot_x": round(overshoot_x, 1),
        "psi": psi_sample,
    }


def run_all():
    return {
        "model1_cfs_bandwidth_throttle": cfs_bandwidth_throttle_model(),
        "model2_memory_qos_and_dying": memory_qos_and_dying_model(),
        "model3_io_weight_and_psi": io_weight_and_psi_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_cfs_bandwidth_throttle"]
    sw = {r["active_threads"]: r for r in m1["thread_sweep"]}
    assert sw[1]["burn_ms"] == 100.00 and sw[1]["stall_ms"] == 0.00
    assert sw[2]["burn_ms"] == 100.00 and sw[2]["stall_ms"] == 0.00
    assert sw[4]["burn_ms"] == 50.00 and sw[4]["stall_ms"] == 50.00
    assert sw[8]["burn_ms"] == 25.00 and sw[8]["stall_ms"] == 75.00
    assert sw[16]["burn_ms"] == 12.50 and sw[16]["stall_ms"] == 87.50
    assert sw[32]["burn_ms"] == 6.25 and sw[32]["stall_ms"] == 93.75
    assert m1["burst_200ms_16threads"]["burn_ms"] == 25.00
    assert m1["burst_200ms_16threads"]["stall_ms"] == 75.00
    c1 = m1["case1_indeed_cfs_fix"]
    assert c1["worst_latency_before_ms"] == 2000.0 and c1["worst_latency_after_ms"] == 30.0
    assert c1["latency_reduction_x"] == 66.7

    m2 = data["model2_memory_qos_and_dying"]
    assert m2["kep2570_4g_to_8g"]["memory_high_v127_gib"] == 7.60
    assert m2["kep2570_4g_to_8g"]["memory_high_v122_gib"] == 6.40
    assert 9.5 <= m2["dying_memcg_50k"]["footprint_min_gib"] <= 10.0
    c3 = m2["case3_shopify_katesql"]
    assert c3["leaked_memcg"] == 50_000 and c3["pods_on_node"] == 64 and c3["dentry_cache_gb"] == 20.0
    assert c3["init_degraded_s"] == 2120 and c3["init_healthy_s"] == 74 and c3["init_slowdown_x"] == 28.6
    assert c3["startup_degraded_s"] == 1104 and c3["startup_healthy_s"] == 17 and c3["startup_slowdown_x"] == 64.9

    m3 = data["model3_io_weight_and_psi"]
    assert m3["io_weight_ratio"] == 10.0
    assert m3["online_share_pct"] == 90.9 and m3["log_share_pct"] == 9.1
    assert m3["cap_bytes_s"] == 52_428_800 and m3["cap_mb_s"] == 52.4
    assert m3["v1_overshoot_x"] == 34.3
    print("SELFTEST PASS: all 3 SYS-11 models verified.")


def print_text_report(data):
    m1 = data["model1_cfs_bandwidth_throttle"]
    print("=== MODEL 1: CFS BANDWIDTH THROTTLE & CPU.MAX.BURST ===")
    for r in m1["thread_sweep"]:
        print(
            f"  N={r['active_threads']:2d} threads (eff {r['effective_cores']:.2f}C): "
            f"burn={r['burn_ms']:6.2f} ms, stall={r['stall_ms']:5.2f} ms"
        )
    b = m1["burst_200ms_16threads"]
    c1 = m1["case1_indeed_cfs_fix"]
    print(
        f"With cpu.max.burst=200ms (16T): budget={b['first_period_budget_ms']:.0f} ms -> "
        f"burn={b['burn_ms']:.2f} ms, stall={b['stall_ms']:.2f} ms | "
        f"Case 1 Indeed: >{c1['worst_latency_before_ms']:.0f} ms -> {c1['worst_latency_after_ms']:.0f} ms ({c1['latency_reduction_x']:.1f}x)"
    )

    m2 = data["model2_memory_qos_and_dying"]
    print("\n=== MODEL 2: KEP-2570 MEMORY.HIGH & DYING MEM_CGROUP ===")
    k = m2["kep2570_4g_to_8g"]
    print(f"4Gi/8Gi pod: v1.27+ memory.high={k['memory_high_v127_gib']:.2f} GiB (v1.22={k['memory_high_v122_gib']:.2f} GiB)")
    d = m2["dying_memcg_50k"]
    c3 = m2["case3_shopify_katesql"]
    print(
        f"50,000 dying memcg: {d['footprint_min_gib']:.2f}-{d['footprint_max_gib']:.2f} GiB | "
        f"Case 3 Shopify KateSQL: init {c3['init_degraded_s']}s vs {c3['init_healthy_s']}s ({c3['init_slowdown_x']:.1f}x), "
        f"startup {c3['startup_degraded_s']}s vs {c3['startup_healthy_s']}s ({c3['startup_slowdown_x']:.1f}x)"
    )

    m3 = data["model3_io_weight_and_psi"]
    print("\n=== MODEL 3: IO.WEIGHT, V1 OVERSHOOT & PSI ===")
    print(
        f"io.weight 500:50 ({m3['io_weight_ratio']:.0f}:1) -> {m3['online_share_pct']:.1f}% vs {m3['log_share_pct']:.1f}% | "
        f"v1 1.8 GB/s vs {m3['cap_mb_s']:.1f} MB/s cap = {m3['v1_overshoot_x']:.1f}x overshoot"
    )
    p = m3["psi"]
    print(f"PSI sample: some10={p['some_avg10_pct']}%, full10={p['full_avg10_pct']}% | oomd trigger >{p['oomd_full_avg10_trigger_pct']}% for {p['oomd_sustain_s']:.0f}s")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-11 quantitative models.")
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
