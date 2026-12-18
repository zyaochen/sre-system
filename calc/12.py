#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-12: OverlayFS, Lazy Pulling, containerd/runc & PLEG.

Models included (pure Python standard library):
  1. overlayfs_lookup_copyup_model() -- 40-layer cold negative lookup (40 * 2.5 us = 100.0 us,
                                        1000x warm dcache; 20,000 probes = 2.0 s) and 2 GiB
                                        Copy-up amplification (20 pods = 40 GiB, 4.29 s stall
                                        at 500 MB/s).
  2. lazy_pulling_slacker_model()    -- 20 GiB AI image Slacker 6.4% startup read (1.28 GiB),
                                        full transfer lower bound (42.95 s @ 500 MB/s), 5-method
                                        cold-start comparison (78.0 s -> 3.2 s Nydus, 24.4x),
                                        and 150 MB/s background prefetch (2.24 min).
  3. runtime_and_pleg_model()        -- crun vs runc 100x /bin/true (1.69 s vs 3.34 s, -49.4%),
                                        youki vs runc (111.5 vs 224.6 ms, -50.4%), and Generic
                                        PLEG timing (1 s poll, 120 s timeout, 180 s NotReady).

All parameters reconcile strictly with book/12-overlayfs-oci-cri.md.
"""

import argparse
import json
import sys


def overlayfs_lookup_copyup_model():
    """OverlayFS cold negative lookup and Copy-up write amplification."""
    lower_layers = 40
    cold_stat_us = 2.5
    warm_dcache_us = 0.1
    cold_lookup_us = lower_layers * cold_stat_us  # 100.0 us
    cold_vs_warm_x = cold_lookup_us / warm_dcache_us  # 1000x
    startup_probes = 20_000
    startup_cpu_s = (startup_probes * cold_lookup_us) / 1e6  # 2.0 s

    # Copy-up of 2 GiB file on 1-byte write
    file_gib = 2.0
    disk_mb_s = 500.0
    copyup_stall_s = (file_gib * (1024.0 ** 3)) / (disk_mb_s * 1e6)  # 4.29 s
    pods_20_gib = 20 * file_gib  # 40.0 GiB
    case1_8pods_gib = 8 * file_gib  # 16.0 GiB

    return {
        "lower_layers": lower_layers,
        "cold_stat_us": cold_stat_us,
        "cold_lookup_us": round(cold_lookup_us, 1),
        "cold_vs_warm_x": round(cold_vs_warm_x, 1),
        "startup_20k_probes_s": round(startup_cpu_s, 2),
        "copyup_2gib_stall_500mbs_s": round(copyup_stall_s, 2),
        "copyup_20pods_disk_gib": pods_20_gib,
        "case1_8pods_disk_gib": case1_8pods_gib,
    }


def lazy_pulling_slacker_model():
    """20 GiB AI image Slacker active fraction, cold-start methods, and prefetch time."""
    image_gib = 20.0
    image_bytes = image_gib * (1024.0 ** 3)
    slacker_read_pct = 6.4
    active_startup_gib = image_gib * (slacker_read_pct / 100.0)
    registry_bw_mb_s = 500.0
    full_xfer_min_s = image_bytes / (registry_bw_mb_s * 1e6)

    methods = [
        ("传统 tar.gz 全量拉取+串行解压", 78.0),
        ("zstd:chunked 全量+并发解压", 46.5),
        ("AWS SOCI (外置 4 MiB Span + FUSE)", 11.4),
        ("eStargz (分块 gzip + FUSE)", 8.6),
        ("Nydus RAFS v6 (EROFS + fscache)", 3.2),
    ]
    rows = [
        {
            "method": m,
            "cold_start_s": s,
            "speedup_vs_targz_x": round(78.0 / s, 1),
            "meets_5s_target": s <= 5.0,
        }
        for m, s in methods
    ]

    # Background prefetch of remaining 94% at 150 MB/s
    prefetch_bw_mb_s = 150.0
    rem_bytes = image_bytes * 0.94
    prefetch_min = (rem_bytes / (prefetch_bw_mb_s * 1e6)) / 60.0

    return {
        "image_gib": image_gib,
        "slacker_read_pct": slacker_read_pct,
        "active_startup_gib": round(active_startup_gib, 2),
        "full_xfer_500mbs_s": round(full_xfer_min_s, 1),
        "methods": rows,
        "prefetch_94pct_150mbs_min": round(prefetch_min, 2),
    }


def runtime_and_pleg_model():
    """OCI runtime startup benchmarks (runc/youki/crun) and Generic PLEG thresholds."""
    runc_100_s = 3.34
    crun_100_s = 1.69
    crun_reduction_pct = ((runc_100_s - crun_100_s) / runc_100_s) * 100.0

    runc_lifecycle_ms = 224.6
    youki_lifecycle_ms = 111.5
    youki_reduction_pct = ((runc_lifecycle_ms - youki_lifecycle_ms) / runc_lifecycle_ms) * 100.0

    pleg = {
        "relist_period_s": 1.0,
        "healthy_relist_max_ms": 50.0,
        "cri_request_timeout_s": 120.0,
        "relist_notready_threshold_s": 180.0,
        "case1_crictl_ps_s": 38.0,
        "case1_vs_2s_anomaly_x": round(38.0 / 2.0, 1),
    }

    return {
        "crun_vs_runc_100x": {
            "runc_total_s": runc_100_s,
            "crun_total_s": crun_100_s,
            "runc_per_op_ms": round(runc_100_s * 10.0, 1),
            "crun_per_op_ms": round(crun_100_s * 10.0, 1),
            "reduction_pct": round(crun_reduction_pct, 1),
        },
        "youki_vs_runc_lifecycle": {
            "runc_ms": runc_lifecycle_ms,
            "youki_ms": youki_lifecycle_ms,
            "reduction_pct": round(youki_reduction_pct, 1),
        },
        "pleg": pleg,
    }


def run_all():
    return {
        "model1_overlayfs_lookup_copyup": overlayfs_lookup_copyup_model(),
        "model2_lazy_pulling_slacker": lazy_pulling_slacker_model(),
        "model3_runtime_and_pleg": runtime_and_pleg_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_overlayfs_lookup_copyup"]
    assert m1["cold_lookup_us"] == 100.0
    assert m1["cold_vs_warm_x"] == 1000.0
    assert m1["startup_20k_probes_s"] == 2.0
    assert m1["copyup_2gib_stall_500mbs_s"] == 4.29
    assert m1["copyup_20pods_disk_gib"] == 40.0
    assert m1["case1_8pods_disk_gib"] == 16.0

    m2 = data["model2_lazy_pulling_slacker"]
    assert m2["active_startup_gib"] == 1.28
    assert abs(m2["full_xfer_500mbs_s"] - 42.9) <= 0.2
    assert m2["methods"][-1]["cold_start_s"] == 3.2
    assert m2["methods"][-1]["speedup_vs_targz_x"] == 24.4
    assert m2["methods"][-1]["meets_5s_target"] is True
    assert abs(m2["prefetch_94pct_150mbs_min"] - 2.24) <= 0.05

    m3 = data["model3_runtime_and_pleg"]
    assert m3["crun_vs_runc_100x"]["reduction_pct"] == 49.4
    assert m3["youki_vs_runc_lifecycle"]["reduction_pct"] == 50.4
    assert m3["pleg"]["relist_notready_threshold_s"] == 180.0
    assert m3["pleg"]["case1_vs_2s_anomaly_x"] == 19.0
    print("SELFTEST PASS: all 3 SYS-12 models verified.")


def print_text_report(data):
    m1 = data["model1_overlayfs_lookup_copyup"]
    print("=== MODEL 1: OVERLAYFS COLD LOOKUP & COPY-UP ===")
    print(
        f"40 layers * 2.5 us = {m1['cold_lookup_us']:.1f} us ({m1['cold_vs_warm_x']:.0f}x warm dcache) | "
        f"20k probes = {m1['startup_20k_probes_s']:.2f} s"
    )
    print(
        f"2 GiB Copy-up @500 MB/s: {m1['copyup_2gib_stall_500mbs_s']:.2f} s stall | "
        f"20 pods = {m1['copyup_20pods_disk_gib']:.0f} GiB (Case 1 8 pods = {m1['case1_8pods_disk_gib']:.0f} GiB)"
    )

    m2 = data["model2_lazy_pulling_slacker"]
    print("\n=== MODEL 2: 20 GiB AI IMAGE LAZY PULLING ===")
    print(
        f"Slacker {m2['slacker_read_pct']}% startup read = {m2['active_startup_gib']:.2f} GiB | "
        f"full xfer @500 MB/s >= {m2['full_xfer_500mbs_s']:.1f} s | "
        f"94% prefetch @150 MB/s = {m2['prefetch_94pct_150mbs_min']:.2f} min"
    )
    for r in m2["methods"]:
        print(f"  {r['method']:34s}: {r['cold_start_s']:4.1f} s ({r['speedup_vs_targz_x']:4.1f}x, <=5s={r['meets_5s_target']})")

    m3 = data["model3_runtime_and_pleg"]
    print("\n=== MODEL 3: OCI RUNTIME BENCHMARKS & PLEG ===")
    cr = m3["crun_vs_runc_100x"]
    yk = m3["youki_vs_runc_lifecycle"]
    pl = m3["pleg"]
    print(f"crun vs runc (100x): {cr['crun_total_s']:.2f} s vs {cr['runc_total_s']:.2f} s (-{cr['reduction_pct']:.1f}%)")
    print(f"youki vs runc: {yk['youki_ms']:.1f} ms vs {yk['runc_ms']:.1f} ms (-{yk['reduction_pct']:.1f}%)")
    print(f"PLEG: poll={pl['relist_period_s']:.0f} s, CRI timeout={pl['cri_request_timeout_s']:.0f} s, NotReady={pl['relist_notready_threshold_s']:.0f} s")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-12 quantitative models.")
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
