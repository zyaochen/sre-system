#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-13: Security Sandboxes (seccomp, gVisor, Kata, Firecracker).

Models included (pure Python standard library):
  1. seccomp_and_gvisor_model()    -- Linux 6.6 x86_64 365 syscalls & 41 Capabilities (14 kept /
                                      27 dropped), seccomp-bpf JIT overhead (100k/s * 50 ns =
                                      0.5% core), gVisor Systrap getpid (15,400 -> 1,017 ns,
                                      15.1x), and 50,000 cold small-file opens (125 vs 1,750 ms, 14x).
  2. sandbox_1000_density_model()  -- 1,000 sandboxes on 256 GiB host (128 MiB private + 64 MiB
                                      shared RO lib): runc (128.97 GiB), Firecracker snapshot
                                      (128.98 GiB), gVisor (148.50 GiB), Kata+DAX (261.78 GiB),
                                      Kata no-DAX (324.28 GiB).
  3. kata_dax_podoverhead_model()  -- Case 3 double page cache & missing PodOverhead: 1,150 +
                                      820 + 180 = 2,150 MiB > 2,048 MiB limit (VMM OOM) vs
                                      256 MiB PodOverhead + 1,024 MiB DAX (1,480 MiB peak).

All parameters reconcile strictly with book/13-sandbox-microvm.md.
"""

import argparse
import json
import sys


def seccomp_and_gvisor_model():
    """Syscall attack surface, seccomp JIT tax, Systrap speedup, and Gofer I/O penalty."""
    linux66_x86_syscalls = 365
    max_syscall_nr = 453
    empty_gap_slots = 423 - 335 + 1  # 89
    total_caps = 41
    default_kept_caps = 14
    default_dropped_caps = total_caps - default_kept_caps

    # seccomp-bpf JIT overhead at 100,000 syscalls/s, 50 ns/filter
    syscalls_per_s = 100_000
    filter_ns = 50.0
    filter_ms_per_s = (syscalls_per_s * filter_ns) / 1e6  # 5.0 ms
    single_core_pct = (filter_ms_per_s / 1000.0) * 100.0  # 0.5%

    # gVisor getpid() official benchmark
    ptrace_ns = 15_400.0
    systrap_unopt_ns = 2_376.0
    systrap_patched_ns = 1_017.0
    systrap_speedup_x = ptrace_ns / systrap_patched_ns

    # 50,000 cold small-file openat + fstat + close
    files_n = 50_000
    runc_us = 2.5
    gvisor_gofer_us = 35.0
    runc_total_ms = (files_n * runc_us) / 1000.0
    gvisor_total_ms = (files_n * gvisor_gofer_us) / 1000.0
    gofer_slowdown_x = gvisor_total_ms / runc_total_ms

    return {
        "linux66_x86_syscalls": linux66_x86_syscalls,
        "max_syscall_nr": max_syscall_nr,
        "empty_gap_slots": empty_gap_slots,
        "total_caps": total_caps,
        "default_kept_caps": default_kept_caps,
        "default_dropped_caps": default_dropped_caps,
        "seccomp_100k_ms_per_s": round(filter_ms_per_s, 2),
        "seccomp_100k_core_pct": round(single_core_pct, 2),
        "gvisor_getpid": {
            "ptrace_ns": ptrace_ns,
            "systrap_unopt_ns": systrap_unopt_ns,
            "systrap_patched_ns": systrap_patched_ns,
            "systrap_vs_ptrace_x": round(systrap_speedup_x, 1),
        },
        "cold_50k_opens": {
            "runc_ms": round(runc_total_ms, 1),
            "gvisor_gofer_ms": round(gvisor_total_ms, 1),
            "slowdown_x": round(gofer_slowdown_x, 1),
        },
    }


def sandbox_1000_density_model():
    """Host memory footprint of 1,000 concurrent sandboxes on a 256 GiB host."""
    host_gib = 256.0
    n = 1_000
    private_mib = 128.0
    shared_lib_mib = 64.0

    configs = [
        ("runc + seccomp", shared_lib_mib, 4.0, 0.0),
        ("Firecracker 快照克隆 (CoW)", shared_lib_mib + 16.0, 4.0, 0.0),
        ("gVisor Systrap", shared_lib_mib, 24.0, 0.0),
        ("Kata 3.x (开启 DAX)", shared_lib_mib, 140.0, 0.0),
        ("Kata 3.x (漏开 DAX 双份缓存)", shared_lib_mib, 140.0, shared_lib_mib),
    ]
    rows = []
    for label, shared_mib, fixed_mib, dup_cache_mib in configs:
        total_mib = shared_mib + n * (private_mib + fixed_mib + dup_cache_mib)
        total_gib = total_mib / 1024.0
        rows.append({
            "sandbox": label,
            "shared_mib": shared_mib,
            "per_instance_mib": private_mib + fixed_mib + dup_cache_mib,
            "total_mib": int(total_mib),
            "total_gib": round(total_gib, 2),
            "fits_256gib": total_gib <= host_gib,
        })

    # Safe Kata+DAX pod count (~850 leaving OS headroom)
    kata_850_gib = (shared_lib_mib + 850 * (private_mib + 140.0)) / 1024.0

    return {
        "host_gib": host_gib,
        "count": n,
        "configs": rows,
        "kata_dax_850_gib": round(kata_850_gib, 2),
        "kata_nodax_waste_gib": round((n * shared_lib_mib) / 1024.0, 2),
    }


def kata_dax_podoverhead_model():
    """Case 3: Kata missing PodOverhead + missing DAX triggering outer cgroup VMM OOM."""
    container_limit_mib = 2_048.0
    app_rss_mib = 1_150.0
    sample_cache_mib = 820.0
    vmm_fixed_mib = 180.0

    # Before fix: no PodOverhead, no DAX
    parent_before_mib = app_rss_mib + sample_cache_mib + vmm_fixed_mib  # 2,150 MiB
    before_oom = parent_before_mib > container_limit_mib

    # After fix: PodOverhead=256 MiB, DAX=1,024 MiB
    pod_overhead_mib = 256.0
    parent_limit_after_mib = container_limit_mib + pod_overhead_mib  # 2,304 MiB
    parent_peak_after_mib = 1_480.0
    after_margin_mib = parent_limit_after_mib - parent_peak_after_mib

    return {
        "container_limit_mib": container_limit_mib,
        "before_parent_usage_mib": parent_before_mib,
        "before_oom": before_oom,
        "before_overshoot_mib": parent_before_mib - container_limit_mib,
        "pod_overhead_mib": pod_overhead_mib,
        "after_parent_limit_mib": parent_limit_after_mib,
        "after_parent_peak_mib": parent_peak_after_mib,
        "after_margin_mib": after_margin_mib,
    }


def run_all():
    return {
        "model1_seccomp_and_gvisor": seccomp_and_gvisor_model(),
        "model2_sandbox_1000_density": sandbox_1000_density_model(),
        "model3_kata_dax_podoverhead": kata_dax_podoverhead_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_seccomp_and_gvisor"]
    assert m1["linux66_x86_syscalls"] == 365 and m1["empty_gap_slots"] == 89
    assert m1["default_kept_caps"] == 14 and m1["default_dropped_caps"] == 27
    assert m1["seccomp_100k_ms_per_s"] == 5.0 and m1["seccomp_100k_core_pct"] == 0.5
    assert m1["gvisor_getpid"]["systrap_vs_ptrace_x"] == 15.1
    assert m1["cold_50k_opens"]["runc_ms"] == 125.0
    assert m1["cold_50k_opens"]["gvisor_gofer_ms"] == 1750.0
    assert m1["cold_50k_opens"]["slowdown_x"] == 14.0

    m2 = data["model2_sandbox_1000_density"]
    cf = {r["sandbox"]: r for r in m2["configs"]}
    assert cf["runc + seccomp"]["total_mib"] == 132_064 and cf["runc + seccomp"]["total_gib"] == 128.97
    assert cf["Firecracker 快照克隆 (CoW)"]["total_mib"] == 132_080 and cf["Firecracker 快照克隆 (CoW)"]["total_gib"] == 128.98
    assert cf["gVisor Systrap"]["total_mib"] == 152_064 and cf["gVisor Systrap"]["total_gib"] == 148.50
    assert cf["Kata 3.x (开启 DAX)"]["total_mib"] == 268_064 and cf["Kata 3.x (开启 DAX)"]["total_gib"] == 261.78
    assert cf["Kata 3.x (漏开 DAX 双份缓存)"]["total_mib"] == 332_064 and cf["Kata 3.x (漏开 DAX 双份缓存)"]["total_gib"] == 324.28
    assert m2["kata_nodax_waste_gib"] == 62.50

    m3 = data["model3_kata_dax_podoverhead"]
    assert m3["before_parent_usage_mib"] == 2_150.0 and m3["before_oom"] is True
    assert m3["after_parent_limit_mib"] == 2_304.0 and m3["after_margin_mib"] == 824.0
    print("SELFTEST PASS: all 3 SYS-13 models verified.")


def print_text_report(data):
    m1 = data["model1_seccomp_and_gvisor"]
    print("=== MODEL 1: SECCOMP-BPF TAX & GVISOR SYSTRAP/GOFER ===")
    print(
        f"Linux 6.6 x86_64: {m1['linux66_x86_syscalls']} syscalls, {m1['total_caps']} caps "
        f"({m1['default_kept_caps']} kept / {m1['default_dropped_caps']} dropped) | "
        f"seccomp @100k/s = {m1['seccomp_100k_ms_per_s']:.1f} ms ({m1['seccomp_100k_core_pct']:.1f}% core)"
    )
    gp = m1["gvisor_getpid"]
    co = m1["cold_50k_opens"]
    print(f"gVisor getpid: ptrace {gp['ptrace_ns']:.0f} ns -> Systrap {gp['systrap_patched_ns']:.0f} ns ({gp['systrap_vs_ptrace_x']:.1f}x)")
    print(f"50k cold opens: runc {co['runc_ms']:.1f} ms vs Gofer {co['gvisor_gofer_ms']:.1f} ms ({co['slowdown_x']:.1f}x slower)")

    m2 = data["model2_sandbox_1000_density"]
    print("\n=== MODEL 2: 1,000 CONCURRENT SANDBOXES ON 256 GiB HOST ===")
    for r in m2["configs"]:
        print(f"  {r['sandbox']:30s}: {r['total_mib']:7,d} MiB ({r['total_gib']:6.2f} GiB) | fits={r['fits_256gib']}")
    print(f"Kata+DAX @850 pods = {m2['kata_dax_850_gib']:.2f} GiB | missing DAX wastes {m2['kata_nodax_waste_gib']:.2f} GiB")

    m3 = data["model3_kata_dax_podoverhead"]
    print("\n=== MODEL 3: KATA PODOVERHEAD & DAX CASE 3 ===")
    print(
        f"Before fix: {m3['before_parent_usage_mib']:.0f} MiB > {m3['container_limit_mib']:.0f} MiB (OOM={m3['before_oom']}) | "
        f"After (+{m3['pod_overhead_mib']:.0f} MiB overhead + DAX): peak {m3['after_parent_peak_mib']:.0f} / "
        f"{m3['after_parent_limit_mib']:.0f} MiB (margin {m3['after_margin_mib']:.0f} MiB)"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-13 quantitative models.")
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
