#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-02: Process, Thread & Linux Scheduler (CFS to EEVDF).

Models included (pure Python standard library):
  1. load_average_ewma_model()     -- Linux calc_global_load 11-bit fixed-point decay factors
                                      and 1-minute Load Average rising past 200.5 under 210
                                      uninterruptible D-state threads (r=1, b=210, 180 s).
  2. cfs_nice_pelt_eevdf_model()   -- CFS nice 1.25x weight share (1277 vs 1024 -> 55.5%/44.5%),
                                      PELT 32 ms half-life decay y=0.978572, EEVDF base_slice
                                      scaling & virtual deadline ve = vi + ri/wi, and RT 95% cap.
  3. mm1_little_cfs_queue_model()  -- Single-core M/M/1 queue wait/sojourn across 20%..95%
                                      utilization (S=50 us), Little's Law (20k req/s * 15 ms = 300),
                                      and CFS quota burn/stall (200ms/100ms across 16 threads).
  4. preempt_window_model()        -- 40 ms in-kernel munmap blocking a 1 ms RPC woken at t=2 ms
                                      under preempt=none (38 ms wait) vs preempt=full (0.2 ms wait).

All parameters reconcile strictly with book/02-process-scheduler.md.
"""

import argparse
import json
import math
import sys


def load_average_ewma_model():
    """Linux 5-second damped EWMA Load Average under D-state I/O hang."""
    fixed_1 = 2048
    decays = []
    for mins, exp_int in [(1, 1884), (5, 2014), (15, 2037)]:
        exact = math.exp(-5.0 / (60.0 * mins))
        decays.append({
            "window_min": mins,
            "kernel_exp_fixed11": exp_int,
            "fixed_ratio": round(exp_int / fixed_1, 4),
            "exact_exp": round(exact, 4),
        })

    r_runnable = 1
    b_uninterruptible = 210
    n_active = r_runnable + b_uninterruptible  # 211
    duration_s = 180
    ticks = duration_s // 5  # 36 ticks

    # Continuous approximation: 211 * (1 - exp(-180/60)) = 211 * (1 - e^-3)
    load_1m_continuous = n_active * (1.0 - math.exp(-duration_s / 60.0))

    # Exact 5-second discrete EWMA from 0
    alpha_1 = math.exp(-5.0 / 60.0)
    l1 = 0.0
    for _ in range(ticks):
        l1 = l1 * alpha_1 + n_active * (1.0 - alpha_1)

    return {
        "fixed_1": fixed_1,
        "decays": decays,
        "r_runnable": r_runnable,
        "b_uninterruptible": b_uninterruptible,
        "n_active": n_active,
        "duration_s": duration_s,
        "ticks": ticks,
        "load_1m_after_180s_continuous": round(load_1m_continuous, 1),
        "load_1m_after_180s_discrete": round(l1, 1),
    }


def cfs_nice_pelt_eevdf_model():
    """CFS nice weight share, sched_latency scaling, PELT decay, EEVDF ve, and RT cap."""
    w_nice0 = 1024
    w_nice_m1 = 1277
    share_m1_pct = (w_nice_m1 / (w_nice_m1 + w_nice0)) * 100.0
    share_0_pct = (w_nice0 / (w_nice_m1 + w_nice0)) * 100.0

    # Latency & EEVDF base_slice scaling: base * (1 + ilog2(min(ncpus, 8)))
    scale_rows = []
    for ncpus in [1, 2, 4, 8, 64]:
        mult = 1 + int(math.log2(min(ncpus, 8)))
        scale_rows.append({
            "ncpus": ncpus,
            "scale_factor": mult,
            "cfs_sched_latency_ms": round(6.0 * mult, 2),
            "eevdf_base_slice_ms": round(0.75 * mult, 2),
        })

    # PELT 32 ms half-life: y^32 = 0.5
    pelt_y = 0.5 ** (1.0 / 32.0)

    # EEVDF example: equal weight w=1024, v_i=0
    # Batch A requests r_A = 12 ms, RPC B requests r_B = 0.75 ms
    ve_a_ms = 0.0 + 12.0 * (1024.0 / w_nice0)
    ve_b_ms = 0.0 + 0.75 * (1024.0 / w_nice0)

    # RT throttling cap
    rt_period_us = 1_000_000
    rt_runtime_us = 950_000
    rt_cap_pct = (rt_runtime_us / rt_period_us) * 100.0
    fair_rescue_ms = (rt_period_us - rt_runtime_us) / 1000.0

    return {
        "w_nice0": w_nice0,
        "w_nice_minus1": w_nice_m1,
        "weight_ratio": round(w_nice_m1 / w_nice0, 2),
        "share_nice_minus1_pct": round(share_m1_pct, 1),
        "share_nice0_pct": round(share_0_pct, 1),
        "scale_rows": scale_rows,
        "pelt_y": round(pelt_y, 6),
        "eevdf_batch_ve_ms": ve_a_ms,
        "eevdf_rpc_ve_ms": ve_b_ms,
        "rt_cap_pct": round(rt_cap_pct, 1),
        "fair_rescue_ms": round(fair_rescue_ms, 1),
    }


def mm1_little_cfs_queue_model():
    """M/M/1 queueing sweep (S=50 us), Little's Law, and CFS throttle window."""
    service_us = 50.0
    mm1_rows = []
    for util_pct in [20, 40, 60, 75, 85, 90, 95]:
        rho = util_pct / 100.0
        sojourn_us = service_us / (1.0 - rho)
        wait_us = sojourn_us - service_us
        mm1_rows.append({
            "util_pct": util_pct,
            "service_us": service_us,
            "queue_wait_us": round(wait_us, 1),
            "sojourn_us": round(sojourn_us, 1),
            "wait_to_service_x": round(wait_us / service_us, 2),
        })

    # Exponential M/M/1 P99 sojourn at 95%: -ln(0.01) * W
    p99_at_95_ms = (-math.log(0.01) * 1000.0) / 1000.0

    # Little's Law: 20,000 req/s * 15 ms = 300.0
    lam_rps = 20_000.0
    latency_ms = 15.0
    concurrency_l = lam_rps * (latency_ms / 1000.0)

    # CFS quota throttle: 200 ms / 100 ms across 16 threads
    quota_ms = 200.0
    period_ms = 100.0
    threads = 16
    burn_ms = min(period_ms, quota_ms / threads)
    stall_ms = max(0.0, period_ms - burn_ms)

    return {
        "mm1_rows": mm1_rows,
        "p99_sojourn_at_95_ms": round(p99_at_95_ms, 1),
        "little": {
            "rate_rps": lam_rps,
            "latency_ms": latency_ms,
            "in_flight_concurrency": round(concurrency_l, 1),
        },
        "cfs_throttle": {
            "quota_ms": quota_ms,
            "period_ms": period_ms,
            "threads": threads,
            "effective_cores": round(quota_ms / period_ms, 2),
            "burn_ms": round(burn_ms, 2),
            "stall_ms": round(stall_ms, 2),
        },
    }


def preempt_window_model():
    """Compare preempt=none vs preempt=full when munmap (40 ms) collides with RPC (1 ms)."""
    munmap_ms = 40.0
    rpc_wakeup_ms = 2.0
    rpc_exec_ms = 1.0
    preempt_overhead_ms = 0.2

    none_wait_ms = munmap_ms - rpc_wakeup_ms  # 38.0 ms
    none_rpc_finish_ms = munmap_ms + rpc_exec_ms  # 41.0 ms

    full_wait_ms = preempt_overhead_ms  # 0.2 ms
    full_rpc_start_ms = rpc_wakeup_ms + preempt_overhead_ms  # 2.2 ms
    full_rpc_finish_ms = full_rpc_start_ms + rpc_exec_ms  # 3.2 ms
    full_munmap_finish_ms = munmap_ms + rpc_exec_ms  # 41.0 ms

    return {
        "munmap_ms": munmap_ms,
        "rpc_wakeup_ms": rpc_wakeup_ms,
        "rpc_exec_ms": rpc_exec_ms,
        "preempt_none": {
            "rpc_wait_ms": round(none_wait_ms, 1),
            "rpc_finish_ms": round(none_rpc_finish_ms, 1),
        },
        "preempt_full": {
            "rpc_wait_ms": round(full_wait_ms, 1),
            "rpc_start_ms": round(full_rpc_start_ms, 1),
            "rpc_finish_ms": round(full_rpc_finish_ms, 1),
            "munmap_finish_ms": round(full_munmap_finish_ms, 1),
        },
        "wait_reduction_x": round(none_wait_ms / full_wait_ms, 1),
    }


def run_all():
    return {
        "model1_load_average_ewma": load_average_ewma_model(),
        "model2_cfs_nice_pelt_eevdf": cfs_nice_pelt_eevdf_model(),
        "model3_mm1_little_cfs": mm1_little_cfs_queue_model(),
        "model4_preempt_window": preempt_window_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_load_average_ewma"]
    dec = {r["window_min"]: r for r in m1["decays"]}
    assert dec[1]["exact_exp"] == 0.9200
    assert dec[5]["exact_exp"] == 0.9835
    assert dec[15]["exact_exp"] == 0.9945
    assert m1["load_1m_after_180s_continuous"] == 200.5, m1
    assert m1["load_1m_after_180s_discrete"] == 200.5, m1

    m2 = data["model2_cfs_nice_pelt_eevdf"]
    assert m2["share_nice_minus1_pct"] == 55.5
    assert m2["share_nice0_pct"] == 44.5
    assert abs(m2["pelt_y"] - 0.978572) < 1e-6
    sc = {r["ncpus"]: r for r in m2["scale_rows"]}
    assert sc[1]["cfs_sched_latency_ms"] == 6.0 and sc[1]["eevdf_base_slice_ms"] == 0.75
    assert sc[8]["cfs_sched_latency_ms"] == 24.0 and sc[8]["eevdf_base_slice_ms"] == 3.0
    assert m2["eevdf_rpc_ve_ms"] == 0.75 and m2["eevdf_batch_ve_ms"] == 12.0
    assert m2["rt_cap_pct"] == 95.0 and m2["fair_rescue_ms"] == 50.0

    m3 = data["model3_mm1_little_cfs"]
    mm1 = {r["util_pct"]: r for r in m3["mm1_rows"]}
    assert mm1[20]["queue_wait_us"] == 12.5 and mm1[20]["sojourn_us"] == 62.5
    assert mm1[40]["queue_wait_us"] == 33.3 and mm1[40]["sojourn_us"] == 83.3
    assert mm1[60]["queue_wait_us"] == 75.0 and mm1[60]["sojourn_us"] == 125.0
    assert mm1[75]["queue_wait_us"] == 150.0 and mm1[75]["sojourn_us"] == 200.0
    assert mm1[85]["queue_wait_us"] == 283.3 and mm1[85]["sojourn_us"] == 333.3
    assert mm1[85]["wait_to_service_x"] == 5.67
    assert mm1[90]["queue_wait_us"] == 450.0 and mm1[90]["sojourn_us"] == 500.0
    assert mm1[95]["queue_wait_us"] == 950.0 and mm1[95]["sojourn_us"] == 1000.0
    assert m3["p99_sojourn_at_95_ms"] == 4.6
    assert m3["little"]["in_flight_concurrency"] == 300.0
    assert m3["cfs_throttle"]["burn_ms"] == 12.50 and m3["cfs_throttle"]["stall_ms"] == 87.50

    m4 = data["model4_preempt_window"]
    assert m4["preempt_none"]["rpc_wait_ms"] == 38.0 and m4["preempt_none"]["rpc_finish_ms"] == 41.0
    assert m4["preempt_full"]["rpc_start_ms"] == 2.2 and m4["preempt_full"]["rpc_finish_ms"] == 3.2
    print("SELFTEST PASS: all 4 SYS-02 models verified.")


def print_text_report(data):
    m1 = data["model1_load_average_ewma"]
    print("=== MODEL 1: LINUX LOAD AVERAGE EWMA (R + D STATE) ===")
    for d in m1["decays"]:
        print(
            f"  {d['window_min']:2d}m decay: EXP={d['kernel_exp_fixed11']}/{m1['fixed_1']} "
            f"({d['fixed_ratio']:.4f}), exact={d['exact_exp']:.4f}"
        )
    print(
        f"r={m1['r_runnable']}, b={m1['b_uninterruptible']} (n={m1['n_active']}) for {m1['duration_s']} s: "
        f"1m Load = {m1['load_1m_after_180s_continuous']:.1f} (discrete {m1['load_1m_after_180s_discrete']:.1f})"
    )

    m2 = data["model2_cfs_nice_pelt_eevdf"]
    print("\n=== MODEL 2: CFS NICE WEIGHTS, PELT & EEVDF ===")
    print(
        f"nice -1 ({m2['w_nice_minus1']}) vs nice 0 ({m2['w_nice0']}): "
        f"ratio={m2['weight_ratio']:.2f}x, CPU share={m2['share_nice_minus1_pct']:.1f}% vs {m2['share_nice0_pct']:.1f}%"
    )
    print(
        f"PELT 32 ms half-life y={m2['pelt_y']:.6f} | "
        f"EEVDF ve: RPC={m2['eevdf_rpc_ve_ms']:.2f} ms < Batch={m2['eevdf_batch_ve_ms']:.2f} ms"
    )
    print(f"RT cap: {m2['rt_cap_pct']:.1f}% (fair rescue {m2['fair_rescue_ms']:.1f} ms/s)")
    for s in m2["scale_rows"]:
        print(
            f"  ncpus={s['ncpus']:2d}: CFS sched_latency={s['cfs_sched_latency_ms']:4.1f} ms, "
            f"EEVDF base_slice={s['eevdf_base_slice_ms']:.2f} ms"
        )

    m3 = data["model3_mm1_little_cfs"]
    print("\n=== MODEL 3: M/M/1 QUEUE, LITTLE'S LAW & CFS THROTTLE ===")
    for r in m3["mm1_rows"]:
        print(
            f"  rho={r['util_pct']:2d}%: W_q={r['queue_wait_us']:5.1f} us, "
            f"W={r['sojourn_us']:6.1f} us ({r['wait_to_service_x']:.2f}x service)"
        )
    print(f"At rho=95%, M/M/1 P99 sojourn ~ {m3['p99_sojourn_at_95_ms']:.1f} ms")
    lt = m3["little"]
    cf = m3["cfs_throttle"]
    print(f"Little: {lt['rate_rps']:.0f} req/s * {lt['latency_ms']:.0f} ms -> L={lt['in_flight_concurrency']:.1f}")
    print(
        f"CFS {cf['quota_ms']:.0f}/{cf['period_ms']:.0f} ms x {cf['threads']} threads: "
        f"burn={cf['burn_ms']:.2f} ms, stall={cf['stall_ms']:.2f} ms"
    )

    m4 = data["model4_preempt_window"]
    print("\n=== MODEL 4: PREEMPT_DYNAMIC KERNEL PREEMPTION ===")
    print(
        f"preempt=none: RPC waits {m4['preempt_none']['rpc_wait_ms']:.1f} ms "
        f"(done at {m4['preempt_none']['rpc_finish_ms']:.1f} ms)"
    )
    print(
        f"preempt=full: RPC waits {m4['preempt_full']['rpc_wait_ms']:.1f} ms "
        f"(runs {m4['preempt_full']['rpc_start_ms']:.1f}-{m4['preempt_full']['rpc_finish_ms']:.1f} ms, "
        f"{m4['wait_reduction_x']:.1f}x faster)"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-02 quantitative models.")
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
