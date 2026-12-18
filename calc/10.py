#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-10: Linux Namespaces, PID 1, Mount Storms & Leaks.

Models included (pure Python standard library):
  1. proc_leak_cfs_throttle_model() -- 64-core / 256 GiB host running a 2-core (200/100 ms)
                                       container: legacy JVM ParallelGC (43 threads -> 4.65 ms
                                       burn / 95.35 ms stall, 64 GiB default heap) and legacy Go
                                       (64 threads -> 3.12 ms burn / 96.88 ms stall) vs 2 threads.
  2. zombie_pid_exhaustion_model()  -- 30,000 available PIDs (out of 32,768) leaking 18/min
                                       exhausts host in 1666.7 min (27.8 h) vs 4,194,304 + 4096 cap.
  3. mount_propagation_model()      -- MS_SHARED self-bind 2^k explosion (k=16 -> 65,536;
                                       k=17 -> 131,072 rejected at fs.mount-max=100,000) and
                                       Bidirectional quadratic explosion (N=80, m=10 -> 64,881).
  4. dying_ns_and_shm_model()       -- 20,000 pods/day * 2% leak * 10 days = 4,000 dying netns
                                       * 2.5 MiB = 9.77 GiB Slab/Percpu; /dev/shm 64 MiB vs
                                       workloads (up to 8192 MiB = 128x) and SIGBUS exit 135.

All parameters reconcile strictly with book/10-linux-namespaces.md.
"""

import argparse
import json
import math
import sys


def proc_leak_cfs_throttle_model():
    """Unvirtualized /proc view triggering thread storm & CFS throttling on 2-core container."""
    host_cores = 64
    host_ram_gib = 256.0
    quota_ms = 200.0
    period_ms = 100.0

    # Legacy JVM ParallelGC formula: 8 + floor((N - 8) * 5 / 8)
    jvm_gc_threads = 8 + math.floor((host_cores - 8) * 5 / 8)  # 43
    jvm_default_heap_gib = host_ram_gib / 4.0  # 64.0 GiB

    cases = [
        ("旧版 Go (GOMAXPROCS=64)", host_cores),
        ("旧版 JVM ParallelGC (43 线程)", jvm_gc_threads),
        ("cgroup 感知收敛 (2 线程)", 2),
    ]
    rows = []
    for label, threads in cases:
        burn = min(period_ms, quota_ms / threads)
        stall = max(0.0, period_ms - burn)
        rows.append({
            "label": label,
            "threads": threads,
            "burn_ms": round(burn, 2),
            "stall_ms": round(stall, 2),
        })

    return {
        "host_cores": host_cores,
        "host_ram_gib": host_ram_gib,
        "jvm_gc_threads": jvm_gc_threads,
        "jvm_default_heap_gib": jvm_default_heap_gib,
        "cfs_cases": rows,
    }


def zombie_pid_exhaustion_model():
    """Time to exhaust traditional pid_max=32768 under zombie leak."""
    pid_max_legacy = 32_768
    avail_slots = 30_000
    leak_per_min = 18.0
    exhaust_min = avail_slots / leak_per_min
    exhaust_h = exhaust_min / 60.0

    pid_max_modern = 4_194_304
    pod_pids_limit = 4_096
    single_pod_max_share_pct = (pod_pids_limit / pid_max_modern) * 100.0

    return {
        "pid_max_legacy": pid_max_legacy,
        "avail_slots": avail_slots,
        "leak_per_min": leak_per_min,
        "exhaust_min": round(exhaust_min, 1),
        "exhaust_hours": round(exhaust_h, 1),
        "pid_max_modern": pid_max_modern,
        "pod_pids_limit": pod_pids_limit,
        "single_pod_max_share_pct": round(single_pod_max_share_pct, 3),
    }


def mount_propagation_model():
    """MS_SHARED 2^k self-bind explosion and Bidirectional quadratic cross-replication."""
    mount_max = 100_000
    self_bind = []
    for k in [0, 4, 8, 12, 14, 16, 17]:
        attempted = 2 ** k
        exceeds = attempted > mount_max
        effective = 2 ** (k - 1) if exceeds else attempted
        self_bind.append({
            "round_k": k,
            "attempted_mounts": attempted,
            "effective_mounts": effective,
            "exceeds_mount_max": exceeds,
        })

    # Bidirectional N=80 containers, m=10 submounts each: (N+1)*(N*m + 1)
    n_containers = 80
    m_submounts = 10
    initial_mounts = n_containers + 1  # 81
    total_mounts = (n_containers + 1) * (n_containers * m_submounts + 1)  # 64,881
    net_increase = total_mounts - initial_mounts  # 64,800

    return {
        "fs_mount_max": mount_max,
        "self_bind_table": self_bind,
        "bidirectional_quadratic": {
            "n_containers": n_containers,
            "m_submounts": m_submounts,
            "initial_mounts": initial_mounts,
            "total_mounts": total_mounts,
            "net_increase": net_increase,
        },
    }


def dying_ns_and_shm_model():
    """Dying net_namespace Slab/Percpu leak and /dev/shm 64 MiB SIGBUS model."""
    pods_per_day = 20_000
    leak_rate = 0.02
    days = 10
    per_ns_mib = 2.5
    leaked_per_day = int(pods_per_day * leak_rate)
    leaked_10d = leaked_per_day * days
    leaked_mib = leaked_10d * per_ns_mib
    leaked_gib = leaked_mib / 1024.0

    default_shm_mib = 64.0
    sigbus_num = 7
    sigbus_exit_code = 128 + sigbus_num

    workloads = [
        ("无状态微服务", 4.0),
        ("Headless Chromium", 512.0),
        ("PostgreSQL 并行查询 DSM", 1024.0),
        ("PyTorch 8-Worker DataLoader", 2048.0),
        ("8 卡 NCCL SHM 回退", 8192.0),
    ]
    shm_rows = [
        {
            "workload": name,
            "need_mib": mib,
            "ratio_vs_64m": round(mib / default_shm_mib, 2),
            "exceeds_default": mib > default_shm_mib,
        }
        for name, mib in workloads
    ]

    return {
        "dying_netns": {
            "pods_per_day": pods_per_day,
            "leak_rate_pct": leak_rate * 100.0,
            "leaked_per_day": leaked_per_day,
            "leaked_10d": leaked_10d,
            "leaked_mib": leaked_mib,
            "leaked_gib": round(leaked_gib, 2),
        },
        "shm_default_mib": default_shm_mib,
        "sigbus_exit_code": sigbus_exit_code,
        "shm_workloads": shm_rows,
    }


def run_all():
    return {
        "model1_proc_leak_cfs": proc_leak_cfs_throttle_model(),
        "model2_zombie_pid_exhaustion": zombie_pid_exhaustion_model(),
        "model3_mount_propagation": mount_propagation_model(),
        "model4_dying_ns_and_shm": dying_ns_and_shm_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_proc_leak_cfs"]
    assert m1["jvm_gc_threads"] == 43 and m1["jvm_default_heap_gib"] == 64.0
    by_t = {r["threads"]: r for r in m1["cfs_cases"]}
    assert by_t[64]["burn_ms"] == 3.12 and by_t[64]["stall_ms"] == 96.88
    assert by_t[43]["burn_ms"] == 4.65 and by_t[43]["stall_ms"] == 95.35
    assert by_t[2]["burn_ms"] == 100.00 and by_t[2]["stall_ms"] == 0.00

    m2 = data["model2_zombie_pid_exhaustion"]
    assert m2["exhaust_min"] == 1666.7 and m2["exhaust_hours"] == 27.8
    assert m2["single_pod_max_share_pct"] < 0.1

    m3 = data["model3_mount_propagation"]
    sb = {r["round_k"]: r for r in m3["self_bind_table"]}
    assert sb[12]["effective_mounts"] == 4_096
    assert sb[14]["effective_mounts"] == 16_384
    assert sb[16]["effective_mounts"] == 65_536 and sb[16]["exceeds_mount_max"] is False
    assert sb[17]["attempted_mounts"] == 131_072 and sb[17]["exceeds_mount_max"] is True
    bq = m3["bidirectional_quadratic"]
    assert bq["total_mounts"] == 64_881 and bq["net_increase"] == 64_800

    m4 = data["model4_dying_ns_and_shm"]
    assert m4["dying_netns"]["leaked_10d"] == 4_000
    assert m4["dying_netns"]["leaked_mib"] == 10_000.0
    assert m4["dying_netns"]["leaked_gib"] == 9.77
    assert m4["sigbus_exit_code"] == 135
    assert m4["shm_workloads"][-1]["ratio_vs_64m"] == 128.0
    print("SELFTEST PASS: all 4 SYS-10 models verified.")


def print_text_report(data):
    m1 = data["model1_proc_leak_cfs"]
    print("=== MODEL 1: /PROC VIEW LEAK -> CFS THREAD STORM ===")
    print(f"Host {m1['host_cores']}C/{m1['host_ram_gib']:.0f} GiB -> legacy JVM heap={m1['jvm_default_heap_gib']:.0f} GiB, ParallelGC={m1['jvm_gc_threads']} threads")
    for r in m1["cfs_cases"]:
        print(f"  {r['label']:28s}: burn={r['burn_ms']:6.2f} ms, stall={r['stall_ms']:5.2f} ms")

    m2 = data["model2_zombie_pid_exhaustion"]
    print("\n=== MODEL 2: ZOMBIE PID EXHAUSTION ===")
    print(
        f"30,000 slots / {m2['leak_per_min']:.0f}/min = {m2['exhaust_min']:.1f} min ({m2['exhaust_hours']:.1f} h) | "
        f"modern podPidsLimit={m2['pod_pids_limit']}/{m2['pid_max_modern']} ({m2['single_pod_max_share_pct']:.3f}%)"
    )

    m3 = data["model3_mount_propagation"]
    print("\n=== MODEL 3: MOUNT PROPAGATION EXPLOSION ===")
    for r in m3["self_bind_table"]:
        status = "REJECT (-ENOSPC)" if r["exceeds_mount_max"] else "OK"
        print(f"  k={r['round_k']:2d}: attempted={r['attempted_mounts']:7,d}, effective={r['effective_mounts']:6,d} [{status}]")
    bq = m3["bidirectional_quadratic"]
    print(f"Bidirectional (N={bq['n_containers']}, m={bq['m_submounts']}): total={bq['total_mounts']:,} (+{bq['net_increase']:,})")

    m4 = data["model4_dying_ns_and_shm"]
    print("\n=== MODEL 4: DYING NETNS LEAK & /DEV/SHM SIGBUS ===")
    dn = m4["dying_netns"]
    print(f"10d leak: {dn['leaked_10d']:,} netns -> {dn['leaked_mib']:,.0f} MiB ({dn['leaked_gib']:.2f} GiB)")
    print(f"/dev/shm default={m4['shm_default_mib']:.0f} MiB, SIGBUS exit code={m4['sigbus_exit_code']}:")
    for r in m4["shm_workloads"]:
        print(f"  {r['workload']:28s}: {r['need_mib']:6.0f} MiB ({r['ratio_vs_64m']:6.2f}x default)")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-10 quantitative models.")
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
