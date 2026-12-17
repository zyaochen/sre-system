#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-08: Virtio, vhost-user, SR-IOV/VFIO & DPU Offload.

Models included (pure Python standard library):
  1. five_tier_io_path_model()     -- 4 KiB QD=8 throughput & latency across QEMU emulation
                                      (180k IOPS, 703.1 MiB/s, 44.4 us), kernel vhost (600k,
                                      2343.8 MiB/s, 13.3 us), SPDK vhost-user (2.4M, 9375.0 MiB/s,
                                      3.3 us), DPU (5.0M, p99 3.6 us = -82% vs vhost 20.0 us),
                                      and SR-IOV VF (p99 2.1 us).
  2. virtqueue_and_polling_model() -- Split (16+2+8 B) vs Packed (16 B, 4 descs / 64 B line),
                                      vhost-user M/M/1 queueing at 80% busy (3.5 us -> 17.5 us),
                                      and Case 3 Cloudflare 2023 TAP / virtio_net_hdr offload
                                      (320k-500k pps vs 2.7 Mpps, 5.4x-8.4x gain, 56k batches/s).
  3. vfio_and_dpu_offload_model()  -- SR-IOV/VFIO 128 GiB VM live migration at 8 Gbps DMA
                                      dirty rate (44.0 s, 32.0%, 894.1 MiB), 128-core host
                                      virtualization tax (12 pCPUs = 9.4% / 24 vCPUs), DPU
                                      PCIe Gen5 x16 (63.015 GB/s), and VFIO memlock budget.

All parameters reconcile strictly with book/08-virtio-vfio-offload.md.
"""

import argparse
import json
import sys


def five_tier_io_path_model():
    """Five-tier virtualized 4 KiB I/O throughput, Little latency, and p99 comparison."""
    qd = 8.0
    block_kib = 4.0
    tiers = [
        ("QEMU 纯软件全模拟", 180_000, 45.0, 68.0, "4-6"),
        ("内核态 vhost-scsi", 600_000, 12.0, 20.0, "2-4"),
        ("SPDK vhost-user", 2_400_000, 3.5, 4.2, "2-8"),
        ("DPU 硬件卸载 (vDPA/NVMe)", 5_000_000, 1.8, 3.6, "0"),
        ("SR-IOV VF 直通", 5_000_000, 1.8, 2.1, "0"),
    ]
    rows = []
    for label, iops, mean_us, p99_us, host_cores in tiers:
        bw_mib_s = (iops * block_kib) / 1024.0
        little_lat_us = (qd / iops) * 1e6
        rows.append({
            "tier": label,
            "iops": iops,
            "bw_mib_s": round(bw_mib_s, 1),
            "little_lat_qd8_us": round(little_lat_us, 1),
            "modeled_mean_us": mean_us,
            "modeled_p99_us": p99_us,
            "host_cores": host_cores,
        })

    iops_gain_dpu_vs_emu = rows[3]["iops"] / rows[0]["iops"]
    p99_drop_dpu_vs_vhost_pct = ((rows[1]["modeled_p99_us"] - rows[3]["modeled_p99_us"]) / rows[1]["modeled_p99_us"]) * 100.0

    return {
        "qd": qd,
        "block_kib": block_kib,
        "tiers": rows,
        "iops_gain_dpu_vs_emu_x": round(iops_gain_dpu_vs_emu, 1),
        "p99_drop_dpu_vs_vhost_pct": round(p99_drop_dpu_vs_vhost_pct, 1),
    }


def virtqueue_and_polling_model():
    """Virtqueue layout, polling-core M/M/1 queueing, and Cloudflare TAP offload."""
    split_meta_bytes = 16 + 2 + 8  # Descriptor + Avail + Used
    packed_desc_bytes = 16
    packed_descs_per_64b_line = 64 // packed_desc_bytes

    # M/M/1 on polling core at 80% effective busy, S=3.5 us
    service_us = 3.5
    rho = 0.80
    sojourn_us = service_us / (1.0 - rho)
    wait_us = sojourn_us - service_us

    # Case 3: Cloudflare 2023 TAP / virtio_net_hdr offload (MTU 1500 single-core echo)
    no_offload_min_pps = 320_000
    no_offload_max_pps = 500_000
    offload_pps = 2_700_000
    offload_batch_reads_s = 56_000
    default_txqueuelen = 1000
    gain_min_x = offload_pps / no_offload_max_pps
    gain_max_x = offload_pps / no_offload_min_pps
    pkts_per_batch_read = offload_pps / offload_batch_reads_s

    return {
        "split_meta_bytes": split_meta_bytes,
        "packed_desc_bytes": packed_desc_bytes,
        "packed_descs_per_64b_line": packed_descs_per_64b_line,
        "polling_mm1_80pct": {
            "service_us": service_us,
            "util_pct": 80.0,
            "queue_wait_us": round(wait_us, 1),
            "sojourn_us": round(sojourn_us, 1),
        },
        "cloudflare_tap_case3": {
            "no_offload_min_pps": no_offload_min_pps,
            "no_offload_max_pps": no_offload_max_pps,
            "offload_pps": offload_pps,
            "gain_min_x": round(gain_min_x, 1),
            "gain_max_x": round(gain_max_x, 1),
            "offload_batch_reads_s": offload_batch_reads_s,
            "pkts_per_batch_read": round(pkts_per_batch_read, 1),
            "default_txqueuelen": default_txqueuelen,
        },
    }


def vfio_and_dpu_offload_model():
    """VFIO live migration dirty math, DPU host core reclamation, and memlock rule."""
    # VFIO/SR-IOV 128 GiB VM, 8 Gbps DMA dirty rate, 25 Gbps link, 300 ms cap
    ram_gib = 128.0
    dirty_gbps = 8.0
    link_gbps = 25.0
    downtime_ms = 300.0
    round1_s = (ram_gib * (1024.0 ** 3) * 8.0) / (link_gbps * 1e9)
    ratio_pct = (dirty_gbps / link_gbps) * 100.0
    stop_copy_mib = ((link_gbps * 1e9 / 8.0) * (downtime_ms / 1000.0)) / (1024.0 ** 2)

    # Host virtualization tax on 128-core server
    host_pcpus = 128
    reserved_pcpus = 12
    reserved_vcpus_smt = reserved_pcpus * 2
    tax_pct = (reserved_pcpus / host_pcpus) * 100.0

    # DPU PCIe Gen5 x16 physical ceiling
    pcie5_x16_uni = (32.0 * (128.0 / 130.0) * 16) / 8.0
    pcie5_x16_bi = 2.0 * pcie5_x16_uni

    # Case 2 VFIO memlock budget
    guest_ram_gib = 256
    bar_headroom_gib = 4
    memlock_min_gib = guest_ram_gib + bar_headroom_gib

    return {
        "vfio_livemig": {
            "round1_s": round(round1_s, 1),
            "dirty_link_ratio_pct": round(ratio_pct, 1),
            "stop_copy_mib": round(stop_copy_mib, 1),
        },
        "host_tax": {
            "host_pcpus": host_pcpus,
            "reserved_pcpus": reserved_pcpus,
            "reserved_vcpus_smt": reserved_vcpus_smt,
            "tax_pct": round(tax_pct, 2),
        },
        "dpu_pcie5_x16_uni_gb_s": round(pcie5_x16_uni, 3),
        "dpu_pcie5_x16_bi_gb_s": round(pcie5_x16_bi, 3),
        "vfio_memlock_min_gib": memlock_min_gib,
    }


def run_all():
    return {
        "model1_five_tier_io_path": five_tier_io_path_model(),
        "model2_virtqueue_and_polling": virtqueue_and_polling_model(),
        "model3_vfio_and_dpu_offload": vfio_and_dpu_offload_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_five_tier_io_path"]
    t = m1["tiers"]
    assert t[0]["bw_mib_s"] == 703.1 and t[0]["little_lat_qd8_us"] == 44.4
    assert t[1]["bw_mib_s"] == 2343.8 and t[1]["little_lat_qd8_us"] == 13.3
    assert t[2]["bw_mib_s"] == 9375.0 and t[2]["little_lat_qd8_us"] == 3.3
    assert m1["iops_gain_dpu_vs_emu_x"] == 27.8
    assert m1["p99_drop_dpu_vs_vhost_pct"] == 82.0

    m2 = data["model2_virtqueue_and_polling"]
    assert m2["split_meta_bytes"] == 26 and m2["packed_descs_per_64b_line"] == 4
    assert m2["polling_mm1_80pct"]["queue_wait_us"] == 14.0
    assert m2["polling_mm1_80pct"]["sojourn_us"] == 17.5
    cf = m2["cloudflare_tap_case3"]
    assert cf["no_offload_min_pps"] == 320_000 and cf["no_offload_max_pps"] == 500_000
    assert cf["offload_pps"] == 2_700_000
    assert cf["gain_min_x"] == 5.4 and cf["gain_max_x"] == 8.4
    assert cf["offload_batch_reads_s"] == 56_000 and cf["pkts_per_batch_read"] == 48.2
    assert cf["default_txqueuelen"] == 1000

    m3 = data["model3_vfio_and_dpu_offload"]
    assert m3["vfio_livemig"]["round1_s"] == 44.0
    assert m3["vfio_livemig"]["dirty_link_ratio_pct"] == 32.0
    assert m3["vfio_livemig"]["stop_copy_mib"] == 894.1
    assert m3["host_tax"]["reserved_vcpus_smt"] == 24
    assert 8.0 <= m3["host_tax"]["tax_pct"] <= 16.0
    assert m3["dpu_pcie5_x16_uni_gb_s"] == 63.015 and m3["dpu_pcie5_x16_bi_gb_s"] == 126.031
    assert m3["vfio_memlock_min_gib"] == 260
    print("SELFTEST PASS: all 3 SYS-08 models verified.")


def print_text_report(data):
    m1 = data["model1_five_tier_io_path"]
    print("=== MODEL 1: FIVE-TIER VIRTUALIZED 4 KiB I/O PATHS (QD=8) ===")
    for r in m1["tiers"]:
        print(
            f"  {r['tier']:24s}: {r['iops']:9,d} IOPS ({r['bw_mib_s']:7.1f} MiB/s), "
            f"mean={r['modeled_mean_us']:4.1f} us, p99={r['modeled_p99_us']:4.1f} us, cores={r['host_cores']}"
        )
    print(
        f"DPU vs Emulation IOPS gain: {m1['iops_gain_dpu_vs_emu_x']:.1f}x | "
        f"DPU vs vhost-scsi p99 reduction: {m1['p99_drop_dpu_vs_vhost_pct']:.1f}%"
    )

    m2 = data["model2_virtqueue_and_polling"]
    print("\n=== MODEL 2: VIRTQUEUE LAYOUT, POLLING M/M/1 & CLOUDFLARE TAP OFFLOAD ===")
    print(
        f"Split={m2['split_meta_bytes']} B (3 tables) vs Packed={m2['packed_desc_bytes']} B "
        f"({m2['packed_descs_per_64b_line']} descs / 64 B line)"
    )
    pm = m2["polling_mm1_80pct"]
    print(f"Polling core @80% (S={pm['service_us']} us): wait={pm['queue_wait_us']:.1f} us, sojourn={pm['sojourn_us']:.1f} us")
    cf = m2["cloudflare_tap_case3"]
    print(
        f"Case 3 Cloudflare TAP (MTU 1500): {cf['no_offload_min_pps']:,}-{cf['no_offload_max_pps']:,} pps "
        f"-> {cf['offload_pps']:,} pps ({cf['gain_min_x']:.1f}x-{cf['gain_max_x']:.1f}x), "
        f"{cf['offload_batch_reads_s']:,} batches/s ({cf['pkts_per_batch_read']:.1f} pkts/batch)"
    )

    m3 = data["model3_vfio_and_dpu_offload"]
    print("\n=== MODEL 3: VFIO LIVE MIGRATION & DPU OFFLOAD ===")
    vl = m3["vfio_livemig"]
    print(f"VFIO 128 GiB @8 Gbps dirty / 25 Gbps: r1={vl['round1_s']} s, ratio={vl['dirty_link_ratio_pct']}%, stop={vl['stop_copy_mib']} MiB")
    ht = m3["host_tax"]
    print(
        f"Host tax: {ht['reserved_pcpus']}/{ht['host_pcpus']} pCPUs ({ht['tax_pct']:.2f}%, {ht['reserved_vcpus_smt']} vCPUs) | "
        f"DPU PCIe Gen5 x16={m3['dpu_pcie5_x16_uni_gb_s']:.3f}/{m3['dpu_pcie5_x16_bi_gb_s']:.3f} GB/s | "
        f"VFIO memlock>={m3['vfio_memlock_min_gib']} GiB"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-08 quantitative models.")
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
