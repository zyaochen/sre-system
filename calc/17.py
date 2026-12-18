#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-17: Cloud-Native Storage (CSI, NVMe RAID0, FUSE & IO Isolation).

Models included (pure Python standard library):
  1. csi_mount_and_rto_model()      -- 2,000,000 small-file fsGroup recursive lchown at 0.6 ms
                                       (1,200 s = 20.0 min vs <1 s OnRootMismatch), and power-loss
                                       RWO failover RTO (40 s NotReady + 300 s toleration + 360 s
                                       maxWaitForUnmountDuration vs 65 s KEP-2268 out-of-service).
  2. nvme_raid0_reliability_model() -- 1..8 disk NVMe RAID0 (7.0 GB/s per disk -> 56.0 GB/s)
                                       annual failure compounding at AFR 1.2% (9.21% for 8 disks,
                                       ~1 in 11 nodes/yr) and 2.5% (18.33%), plus emptyDir(Memory)
                                       OOM (11+6=17 > 16 GiB) and 3 GB/s * 15 s = 45 GB fill.
  3. fuse_and_io_isolation_model()  -- JuiceFS 64 MiB Chunk / 4 MiB Block (16 blocks/chunk),
                                       --attr-cache=60 s (60x default), EBS gp3 3,000 IOPS minus
                                       800 IOPS batch cap (2,200 online), and iocost 1000:50 (20:1).

All parameters reconcile strictly with book/17-cloud-native-storage.md.
"""

import argparse
import json
import sys


def csi_mount_and_rto_model():
    """CSI fsGroup recursive chown cost and RWO power-loss failover timeline."""
    small_files = 2_000_000
    per_file_ms = 0.6
    recursive_chown_s = (small_files * per_file_ms) / 1000.0
    recursive_chown_min = recursive_chown_s / 60.0

    # Node power-loss RTO timeline
    notready_s = 40
    unreachable_toleration_s = 300
    evict_start_s = notready_s + unreachable_toleration_s  # 340 s
    max_wait_unmount_s = 360  # 6 min
    # KEP-2268 Non-Graceful Node Shutdown with out-of-service taint
    kep2268_rto_s = 40 + 15 + 10  # 65 s

    return {
        "fsgroup_2m_files": {
            "files": small_files,
            "per_file_ms": per_file_ms,
            "total_s": round(recursive_chown_s, 1),
            "total_min": round(recursive_chown_min, 1),
        },
        "rwo_powerloss_rto": {
            "notready_s": notready_s,
            "evict_trigger_s": evict_start_s,
            "max_wait_unmount_s": max_wait_unmount_s,
            "case3_observed_block_s": 520,
            "kep2268_rto_s": kep2268_rto_s,
            "rto_reduction_vs_case3_x": round(520.0 / kep2268_rto_s, 1),
        },
    }


def nvme_raid0_reliability_model():
    """Multi-disk NVMe RAID0 throughput vs annual failure compounding + emptyDir hazards."""
    single_gb_s = 7.0
    disk_counts = [1, 2, 4, 6, 8]

    def sweep(afr_pct):
        p = afr_pct / 100.0
        rows = []
        for n in disk_counts:
            array_afr_pct = (1.0 - (1.0 - p) ** n) * 100.0
            rows.append({
                "disks": n,
                "agg_read_gb_s": round(n * single_gb_s, 1),
                "array_afr_pct": round(array_afr_pct, 2),
            })
        return rows

    std_sweep = sweep(1.2)
    aged_sweep = sweep(2.5)

    # 220-node cluster with 8-disk RAID0 at 1.2% AFR -> failures/year & weeks between losses
    afr8 = 1.0 - (1.0 - 0.012) ** 8
    nodes_per_annual_loss = 1.0 / afr8
    cluster_220_losses_per_yr = 220.0 * afr8
    weeks_between_losses = 52.0 / cluster_220_losses_per_yr

    # emptyDir hazards
    emptydir_mem_total_gib = 11.0 + 6.0  # > 16 GiB limit
    emptydir_disk_burst_gb = 3.0 * 15.0  # 45.0 GB in 15 s

    return {
        "standard_afr_1_2_pct": std_sweep,
        "aged_afr_2_5_pct": aged_sweep,
        "nodes_per_annual_loss_8disk_std": round(nodes_per_annual_loss, 1),
        "cluster_220_weeks_between_loss": round(weeks_between_losses, 2),
        "emptydir_mem_oom_gib": emptydir_mem_total_gib,
        "emptydir_disk_15s_burst_gb": emptydir_disk_burst_gb,
    }


def fuse_and_io_isolation_model():
    """JuiceFS chunking/cache, EBS gp3 io.max carving, and blk-iocost weight split."""
    chunk_mib = 64
    block_mib = 4
    blocks_per_chunk = chunk_mib // block_mib
    attr_cache_s = 60

    # EBS gp3 3,000 IOPS baseline; offline io.max cap 40 MiB/s (41,943,040 B/s) & 800 IOPS
    gp3_iops = 3_000
    batch_wiops = 800
    online_reserved_iops = gp3_iops - batch_wiops
    batch_wbps = 40 * (1024 ** 2)

    # blk-iocost io.weight 1000:50
    w_online = 1000
    w_batch = 50
    online_share_pct = (w_online / (w_online + w_batch)) * 100.0
    batch_share_pct = (w_batch / (w_online + w_batch)) * 100.0

    return {
        "juicefs_blocks_per_chunk": blocks_per_chunk,
        "attr_cache_s": attr_cache_s,
        "ebs_gp3_io_max": {
            "baseline_iops": gp3_iops,
            "batch_wiops_cap": batch_wiops,
            "online_reserved_iops": online_reserved_iops,
            "batch_wbps_bytes": batch_wbps,
        },
        "iocost_weight": {
            "ratio": round(w_online / w_batch, 1),
            "online_share_pct": round(online_share_pct, 1),
            "batch_share_pct": round(batch_share_pct, 1),
            "rlat_p95_us": 2000,
        },
    }


def run_all():
    return {
        "model1_csi_mount_and_rto": csi_mount_and_rto_model(),
        "model2_nvme_raid0_reliability": nvme_raid0_reliability_model(),
        "model3_fuse_and_io_isolation": fuse_and_io_isolation_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_csi_mount_and_rto"]
    assert m1["fsgroup_2m_files"]["total_s"] == 1200.0 and m1["fsgroup_2m_files"]["total_min"] == 20.0
    rto = m1["rwo_powerloss_rto"]
    assert rto["evict_trigger_s"] == 340 and rto["max_wait_unmount_s"] == 360
    assert rto["kep2268_rto_s"] == 65 and rto["rto_reduction_vs_case3_x"] == 8.0

    m2 = data["model2_nvme_raid0_reliability"]
    std = {r["disks"]: r for r in m2["standard_afr_1_2_pct"]}
    aged = {r["disks"]: r for r in m2["aged_afr_2_5_pct"]}
    assert std[1]["array_afr_pct"] == 1.20 and std[2]["array_afr_pct"] == 2.39
    assert std[4]["array_afr_pct"] == 4.71 and std[6]["array_afr_pct"] == 6.99
    assert std[8]["agg_read_gb_s"] == 56.0 and std[8]["array_afr_pct"] == 9.21
    assert aged[1]["array_afr_pct"] == 2.50 and aged[2]["array_afr_pct"] == 4.94
    assert aged[4]["array_afr_pct"] == 9.63 and aged[6]["array_afr_pct"] == 14.09
    assert aged[8]["array_afr_pct"] == 18.33
    assert 10.5 <= m2["nodes_per_annual_loss_8disk_std"] <= 11.2
    assert m2["emptydir_mem_oom_gib"] == 17.0 and m2["emptydir_disk_15s_burst_gb"] == 45.0

    m3 = data["model3_fuse_and_io_isolation"]
    assert m3["juicefs_blocks_per_chunk"] == 16 and m3["attr_cache_s"] == 60
    assert m3["ebs_gp3_io_max"]["online_reserved_iops"] == 2_200
    assert m3["ebs_gp3_io_max"]["batch_wbps_bytes"] == 41_943_040
    assert m3["iocost_weight"]["ratio"] == 20.0
    assert m3["iocost_weight"]["online_share_pct"] == 95.2 and m3["iocost_weight"]["batch_share_pct"] == 4.8
    print("SELFTEST PASS: all 3 SYS-17 models verified.")


def print_text_report(data):
    m1 = data["model1_csi_mount_and_rto"]
    print("=== MODEL 1: CSI FSGROUP CHOWN & RWO POWER-LOSS RTO ===")
    fg = m1["fsgroup_2m_files"]
    rto = m1["rwo_powerloss_rto"]
    print(f"2M small files recursive lchown @0.6 ms = {fg['total_s']:.0f} s ({fg['total_min']:.1f} min) vs <1 s OnRootMismatch")
    print(f"RWO power-loss: NotReady={rto['notready_s']}s, evict={rto['evict_trigger_s']}s, unmountWait={rto['max_wait_unmount_s']}s | KEP-2268={rto['kep2268_rto_s']}s ({rto['rto_reduction_vs_case3_x']:.1f}x faster vs Case 3)")

    m2 = data["model2_nvme_raid0_reliability"]
    print("\n=== MODEL 2: NVME RAID0 BANDWIDTH VS ANNUAL FAILURE RATE ===")
    for s, a in zip(m2["standard_afr_1_2_pct"], m2["aged_afr_2_5_pct"]):
        print(f"  {s['disks']} disks: {s['agg_read_gb_s']:4.1f} GB/s | AFR(1.2%)={s['array_afr_pct']:5.2f}% | AFR(2.5%)={a['array_afr_pct']:5.2f}%")
    print(f"8-disk std: 1 loss per {m2['nodes_per_annual_loss_8disk_std']:.1f} nodes/yr (~every {m2['cluster_220_weeks_between_loss']:.2f} wk on 220 nodes)")

    m3 = data["model3_fuse_and_io_isolation"]
    print("\n=== MODEL 3: FUSE CHUNKING & CGROUPS V2 IO ISOLATION ===")
    eb = m3["ebs_gp3_io_max"]
    ic = m3["iocost_weight"]
    print(f"JuiceFS: {m3['juicefs_blocks_per_chunk']} x 4 MiB blocks/chunk, attr-cache={m3['attr_cache_s']}s")
    print(f"EBS gp3 {eb['baseline_iops']} IOPS - {eb['batch_wiops_cap']} batch = {eb['online_reserved_iops']} online (wbps={eb['batch_wbps_bytes']})")
    print(f"blk-iocost 1000:50 ({ic['ratio']:.0f}:1) -> {ic['online_share_pct']:.1f}% vs {ic['batch_share_pct']:.1f}% (rlat p95={ic['rlat_p95_us']} us)")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-17 quantitative models.")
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
