#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-05: Syscalls, Locks, perf & eBPF Tracing.

Models included (pure Python standard library):
  1. vdso_clocksource_model()      -- vDSO tsc (15 ns) vs degraded hpet (1400 ns, 93.3x slower)
                                      CPU core consumption at 500k calls/s (0.75% vs 70.0%),
                                      KPTI PCID / no-PCID syscall tax, and Case 2 Netflix 2014
                                      Ubuntu EC2 xen -> tsc vDSO (32.1% -> 1.6% CPU, -95.0%,
                                      >20x speedup, Cassandra write latency -43%).
  2. lock_amdahl_usl_model()       -- 5% serial lock Amdahl ceiling (20.00x, 15.42x @ 64 cores)
                                      vs USL (sigma=0.02, kappa=0.0005) retrograde peak N_max=44
                                      (15.68x -> 10.97x @ 128 cores, -30.0% drop).
  3. qspinlock_and_ptrace_model()  -- 4-byte qspinlock bit layout capacity (4 contexts x 14-bit
                                      tail_cpu = 16,384 CPUs) vs Ticket O(K)/O(K^2) invalidation,
                                      plus strace/ptrace Case 1 (85k -> 5.2k req/s, -93.9%,
                                      420k syscalls/s -> 840k SIGTRAP/s & 1.68M cswch/s).

All parameters reconcile strictly with book/05-syscall-lock-ebpf.md.
"""

import argparse
import json
import math
import sys


def vdso_clocksource_model():
    """Syscall KPTI tax, vDSO tsc vs hpet CPU impact, and Netflix 2014 xen -> tsc."""
    tsc_ns = 15.0
    hpet_ns = 1400.0
    rate_base = 500_000.0  # 500k calls/s

    tsc_cpu_pct = (rate_base * tsc_ns / 1e9) * 100.0  # 0.75%
    hpet_cpu_pct = (rate_base * hpet_ns / 1e9) * 100.0  # 70.0%
    slowdown_x = hpet_ns / tsc_ns  # 93.33x

    # Case 2: Netflix 2014 Ubuntu EC2 Xen (os::javaTimeMillis xen -> tsc vDSO)
    netflix_xen_cpu_pct = 32.1
    netflix_tsc_cpu_pct = 1.6
    netflix_cpu_drop_pct = ((netflix_xen_cpu_pct - netflix_tsc_cpu_pct) / netflix_xen_cpu_pct) * 100.0
    netflix_speedup_x = netflix_xen_cpu_pct / netflix_tsc_cpu_pct
    netflix_cassandra_write_drop_pct = 43.0

    syscall_ladder = [
        {"path": "vDSO clock_gettime (tsc)", "latency_ns": 15.0},
        {"path": "getpid (mitigations=off)", "latency_ns": 75.0},
        {"path": "getpid (KPTI + PCID)", "latency_ns": 210.0},
        {"path": "getpid (KPTI no-PCID)", "latency_ns": 850.0},
        {"path": "clock_gettime (hpet fallback)", "latency_ns": 1400.0},
    ]

    return {
        "tsc_ns": tsc_ns,
        "hpet_ns": hpet_ns,
        "slowdown_x": round(slowdown_x, 1),
        "at_500k_calls_s": {
            "tsc_single_core_pct": round(tsc_cpu_pct, 2),
            "hpet_single_core_pct": round(hpet_cpu_pct, 1),
        },
        "case2_netflix_xen_to_tsc": {
            "xen_cpu_pct": netflix_xen_cpu_pct,
            "tsc_cpu_pct": netflix_tsc_cpu_pct,
            "cpu_drop_pct": round(netflix_cpu_drop_pct, 1),
            "speedup_x": round(netflix_speedup_x, 1),
            "cassandra_write_latency_drop_pct": netflix_cassandra_write_drop_pct,
        },
        "syscall_ladder": syscall_ladder,
    }


def lock_amdahl_usl_model():
    """Amdahl (p=0.95) and USL (sigma=0.02, kappa=0.0005) scaling across 1..128 cores."""
    p = 0.95
    sigma = 0.02
    kappa = 0.0005
    ceiling = 1.0 / (1.0 - p)
    n_max = math.floor(math.sqrt((1.0 - sigma) / kappa))

    rows = []
    for n in [1, 4, 8, 16, 32, 44, 64, 128]:
        amdahl = 1.0 / ((1.0 - p) + p / n)
        usl = n / (1.0 + sigma * (n - 1.0) + kappa * n * (n - 1.0))
        rows.append({
            "cores": n,
            "amdahl_x": round(amdahl, 2),
            "usl_x": round(usl, 2),
        })

    peak_usl = [r["usl_x"] for r in rows if r["cores"] == n_max][0]
    usl_128 = [r["usl_x"] for r in rows if r["cores"] == 128][0]
    drop_128_vs_peak_pct = ((peak_usl - usl_128) / peak_usl) * 100.0

    return {
        "parallel_frac": p,
        "amdahl_ceiling_x": round(ceiling, 2),
        "sigma": sigma,
        "kappa": kappa,
        "n_max": n_max,
        "drop_128_vs_peak_pct": round(drop_128_vs_peak_pct, 1),
        "scaling_table": rows,
    }


def qspinlock_and_ptrace_model():
    """qspinlock 32-bit encoding capacity vs Ticket storm, and strace/ptrace Case 1."""
    # 4-byte qspinlock: [0:7] locked, [8] pending, [16:17] 2-bit idx, [18:31] 14-bit tail_cpu
    idx_levels = 2 ** 2  # 4 (process, softirq, hardirq, NMI)
    max_cpus = 2 ** 14  # 16,384
    contending_k = 64
    ticket_total_invalidations = contending_k * contending_k  # O(K^2)

    # Case 1: strace -fp on 85k req/s gateway
    rps_before = 85_000.0
    rps_after = 5_200.0
    rps_drop_pct = ((rps_before - rps_after) / rps_before) * 100.0

    syscalls_per_s = 420_000
    sigtraps_per_s = syscalls_per_s * 2
    cswch_per_s = syscalls_per_s * 4

    probes = [
        {"probe": "eBPF fentry/fexit", "min_ns": 20, "max_ns": 50},
        {"probe": "Static Tracepoint", "min_ns": 40, "max_ns": 100},
        {"probe": "kprobe/kretprobe", "min_ns": 80, "max_ns": 250},
        {"probe": "uprobe", "min_ns": 600, "max_ns": 1500},
        {"probe": "strace (ptrace)", "min_ns": 5000, "max_ns": 20000},
    ]

    return {
        "qspinlock_bytes": 4,
        "qspinlock_context_levels": idx_levels,
        "qspinlock_max_cpus": max_cpus,
        "ticket_k64_handoff_invalidations": contending_k,
        "ticket_k64_total_invalidations": ticket_total_invalidations,
        "ptrace_case1": {
            "rps_before": rps_before,
            "rps_after": rps_after,
            "rps_drop_pct": round(rps_drop_pct, 1),
            "syscalls_per_s": syscalls_per_s,
            "sigtraps_per_s": sigtraps_per_s,
            "cswch_per_s": cswch_per_s,
        },
        "probe_overheads": probes,
    }


def run_all():
    return {
        "model1_vdso_clocksource": vdso_clocksource_model(),
        "model2_lock_amdahl_usl": lock_amdahl_usl_model(),
        "model3_qspinlock_ptrace": qspinlock_and_ptrace_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_vdso_clocksource"]
    assert m1["slowdown_x"] == 93.3
    assert m1["at_500k_calls_s"]["tsc_single_core_pct"] == 0.75
    assert m1["at_500k_calls_s"]["hpet_single_core_pct"] == 70.0
    nf = m1["case2_netflix_xen_to_tsc"]
    assert nf["xen_cpu_pct"] == 32.1 and nf["tsc_cpu_pct"] == 1.6
    assert nf["cpu_drop_pct"] == 95.0 and nf["speedup_x"] > 20.0
    assert nf["cassandra_write_latency_drop_pct"] == 43.0

    m2 = data["model2_lock_amdahl_usl"]
    assert m2["amdahl_ceiling_x"] == 20.0
    assert m2["n_max"] == 44
    assert m2["drop_128_vs_peak_pct"] == 30.0
    by_n = {r["cores"]: r for r in m2["scaling_table"]}
    assert by_n[4]["amdahl_x"] == 3.48 and by_n[4]["usl_x"] == 3.75
    assert by_n[8]["amdahl_x"] == 5.93 and by_n[8]["usl_x"] == 6.85
    assert by_n[16]["amdahl_x"] == 9.14 and by_n[16]["usl_x"] == 11.27
    assert by_n[32]["amdahl_x"] == 12.55 and by_n[32]["usl_x"] == 15.12
    assert by_n[44]["amdahl_x"] == 13.97 and by_n[44]["usl_x"] == 15.68
    assert by_n[64]["amdahl_x"] == 15.42 and by_n[64]["usl_x"] == 14.97
    assert by_n[128]["amdahl_x"] == 17.41 and by_n[128]["usl_x"] == 10.97

    m3 = data["model3_qspinlock_ptrace"]
    assert m3["qspinlock_context_levels"] == 4 and m3["qspinlock_max_cpus"] == 16_384
    assert m3["ticket_k64_total_invalidations"] == 4096
    p1 = m3["ptrace_case1"]
    assert p1["rps_drop_pct"] == 93.9
    assert p1["sigtraps_per_s"] == 840_000
    assert p1["cswch_per_s"] == 1_680_000
    print("SELFTEST PASS: all 3 SYS-05 models verified.")


def print_text_report(data):
    m1 = data["model1_vdso_clocksource"]
    print("=== MODEL 1: VDSO CLOCKSOURCE & KPTI SYSCALL TAX ===")
    print(
        f"tsc ({m1['tsc_ns']:.0f} ns) vs hpet ({m1['hpet_ns']:.0f} ns, {m1['slowdown_x']:.1f}x slower): "
        f"@500k/s -> {m1['at_500k_calls_s']['tsc_single_core_pct']:.2f}% vs "
        f"{m1['at_500k_calls_s']['hpet_single_core_pct']:.1f}% of 1 core"
    )
    nf = m1["case2_netflix_xen_to_tsc"]
    print(
        f"Case 2 Netflix (2014) xen->tsc: {nf['xen_cpu_pct']:.1f}% -> {nf['tsc_cpu_pct']:.1f}% CPU "
        f"(-{nf['cpu_drop_pct']:.1f}%, {nf['speedup_x']:.1f}x), Cassandra write latency -{nf['cassandra_write_latency_drop_pct']:.0f}%"
    )

    m2 = data["model2_lock_amdahl_usl"]
    print("\n=== MODEL 2: 5% SERIAL LOCK AMDAHL VS USL ===")
    print(
        f"Amdahl ceiling={m2['amdahl_ceiling_x']:.2f}x | "
        f"USL peak N_max={m2['n_max']} (128-core drop {m2['drop_128_vs_peak_pct']:.1f}%)"
    )
    for r in m2["scaling_table"]:
        print(f"  N={r['cores']:3d}: Amdahl={r['amdahl_x']:5.2f}x | USL={r['usl_x']:5.2f}x")

    m3 = data["model3_qspinlock_ptrace"]
    print("\n=== MODEL 3: QSPINLOCK ENCODING & STRACE/PTRACE IMPACT ===")
    print(
        f"qspinlock ({m3['qspinlock_bytes']} B): {m3['qspinlock_context_levels']} levels x "
        f"{m3['qspinlock_max_cpus']:,} CPUs; Ticket K=64 total invalidations={m3['ticket_k64_total_invalidations']:,}"
    )
    p1 = m3["ptrace_case1"]
    print(
        f"Case 1 strace: {p1['rps_before']:,.0f} -> {p1['rps_after']:,.0f} req/s (-{p1['rps_drop_pct']:.1f}%), "
        f"{p1['sigtraps_per_s']:,} SIGTRAP/s, {p1['cswch_per_s']:,} cswch/s"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-05 quantitative models.")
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
