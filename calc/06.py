#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-06: NUMA Topology, PCIe Root Complex, IOMMU & CXL.

Models included (pure Python standard library):
  1. numa_cross_hop_model()        -- Dual-socket 1-hop (80/140 ns) and quad-socket 2-hop
                                      (80/200 ns) effective latency across 0%..100% remote
                                      fractions, plus numastat First-Touch skew reconciliation.
  2. pcie_bandwidth_tlp_model()    -- PCIe Gen3/4/5 (128b/130b) & Gen6 (242B/256B PAM4)
                                      x1/x16 and downgraded Gen3 x4 (3.938 GB/s, 1/8 of Gen4 x16),
                                      plus TLP 24 B header efficiency at MPS=128/256/512 B.
  3. cxl_and_iommu_model()         -- Tiered memory latency ratios (80 / 140 / 250 / 15000 ns),
                                      CXL Type 3 Gen5 x8 bandwidth (31.508 GB/s), and IOMMU
                                      strict-mode perf top CPU overhead sum (26.18%).

All parameters reconcile strictly with book/06-numa-pcie-iommu.md.
"""

import argparse
import json
import sys


PCIE_SPECS = {
    3: (8.0, 128.0 / 130.0),
    4: (16.0, 128.0 / 130.0),
    5: (32.0, 128.0 / 130.0),
    6: (64.0, 242.0 / 256.0),
}


def numa_cross_hop_model():
    """Effective NUMA latency across remote fractions and First-Touch skew check."""
    local_ns = 80.0

    def sweep(remote_ns, pcts):
        out = []
        for pct in pcts:
            r = pct / 100.0
            eff = (1.0 - r) * local_ns + r * remote_ns
            out.append({
                "remote_pct": pct,
                "eff_ns": round(eff, 1),
                "slowdown_x": round(eff / local_ns, 2),
            })
        return out

    hop1_rows = sweep(140.0, [0, 25, 50, 75, 100])
    hop2_rows = sweep(200.0, [25, 50, 75, 100])

    # Section 1.3 numastat -p 18420 (mysqld)
    node0_mib = 122_276.60
    node1_mib = 9_444.60
    total_mib = node0_mib + node1_mib
    node0_share_pct = (node0_mib / total_mib) * 100.0

    return {
        "local_ns": local_ns,
        "dual_socket_1hop_140ns": hop1_rows,
        "quad_socket_2hop_200ns": hop2_rows,
        "numastat_skew": {
            "node0_gib": round(node0_mib / 1024.0, 1),
            "node1_gib": round(node1_mib / 1024.0, 1),
            "total_gib": round(total_mib / 1024.0, 1),
            "node0_share_pct": round(node0_share_pct, 1),
        },
    }


def pcie_bandwidth_tlp_model():
    """PCIe 3.0-6.0 physical bandwidths, Gen3 x4 degradation, and TLP MPS efficiency."""
    configs = [
        (3, 1), (3, 4), (3, 16),
        (4, 1), (4, 16),
        (5, 1), (5, 8), (5, 16),
        (6, 1), (6, 16),
    ]
    links = []
    for gen, lanes in configs:
        gt_s, eff = PCIE_SPECS[gen]
        uni = (gt_s * eff * lanes) / 8.0
        links.append({
            "gen": gen,
            "lanes": lanes,
            "gt_s": gt_s,
            "enc_eff_pct": round(eff * 100.0, 2),
            "uni_gb_s": round(uni, 3),
            "bi_gb_s": round(2.0 * uni, 3),
        })

    # Dual-port 200G (400 Gbps) decimal GB/s
    dual_200g_gb_s = 400.0 / 8.0  # 50.0 GB/s

    # TLP header overhead (24 B = 16 B TLP + 6 B DLL + 2 B framing)
    header_b = 24
    mps_rows = []
    for mps in [128, 256, 512]:
        eff_pct = (mps / (mps + header_b)) * 100.0
        mps_rows.append({
            "mps_bytes": mps,
            "header_bytes": header_b,
            "payload_eff_pct": round(eff_pct, 1),
        })

    gen4_x16 = [r["uni_gb_s"] for r in links if r["gen"] == 4 and r["lanes"] == 16][0]
    gen3_x4 = [r["uni_gb_s"] for r in links if r["gen"] == 3 and r["lanes"] == 4][0]

    return {
        "links": links,
        "dual_200g_gb_s": dual_200g_gb_s,
        "downgrade_ratio_gen4x16_to_gen3x4": round(gen4_x16 / gen3_x4, 1),
        "tlp_mps_efficiency": mps_rows,
    }


def cxl_and_iommu_model():
    """CXL tiered memory latency ratios and IOMMU strict-mode CPU overhead."""
    local_ns = 80.0
    tiers = [
        ("Local DDR5 (Node 0)", 80.0),
        ("Remote DDR5 (1-hop UPI)", 140.0),
        ("Direct CXL Type 3 (CPU-less)", 250.0),
        ("PCIe Gen5 NVMe Swap (4 KiB)", 15_000.0),
    ]
    tier_rows = [
        {
            "tier": name,
            "latency_ns": ns,
            "ratio_vs_local": round(ns / local_ns, 2),
        }
        for name, ns in tiers
    ]

    # CXL Type 3 PCIe 5.0 x8 unidirectional bandwidth
    gt_s, eff = PCIE_SPECS[5]
    cxl_x8_uni_gb_s = (gt_s * eff * 8) / 8.0

    # Section 3.2 perf top IOMMU strict-mode symbols & Case 2 throughput drop
    iotlb_perf_sum_pct = 14.82 + 6.45 + 4.91
    case2_bw_before = 18.5
    case2_bw_after = 11.2
    case2_drop_pct = ((case2_bw_before - case2_bw_after) / case2_bw_before) * 100.0

    return {
        "memory_tiers": tier_rows,
        "cxl_gen5_x8_uni_gb_s": round(cxl_x8_uni_gb_s, 3),
        "iommu_strict_perf_top_pct": round(iotlb_perf_sum_pct, 2),
        "iommu_case2_bw_drop_pct": round(case2_drop_pct, 1),
    }


def run_all():
    return {
        "model1_numa_cross_hop": numa_cross_hop_model(),
        "model2_pcie_bandwidth_tlp": pcie_bandwidth_tlp_model(),
        "model3_cxl_and_iommu": cxl_and_iommu_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_numa_cross_hop"]
    h1 = {r["remote_pct"]: r for r in m1["dual_socket_1hop_140ns"]}
    assert h1[0]["eff_ns"] == 80.0 and h1[0]["slowdown_x"] == 1.00
    assert h1[25]["eff_ns"] == 95.0 and h1[25]["slowdown_x"] == 1.19
    assert h1[50]["eff_ns"] == 110.0 and h1[50]["slowdown_x"] == 1.38
    assert h1[75]["eff_ns"] == 125.0 and h1[75]["slowdown_x"] == 1.56
    assert h1[100]["eff_ns"] == 140.0 and h1[100]["slowdown_x"] == 1.75
    h2 = {r["remote_pct"]: r for r in m1["quad_socket_2hop_200ns"]}
    assert h2[25]["eff_ns"] == 110.0 and h2[25]["slowdown_x"] == 1.38
    assert h2[50]["eff_ns"] == 140.0 and h2[50]["slowdown_x"] == 1.75
    assert h2[75]["eff_ns"] == 170.0 and h2[75]["slowdown_x"] == 2.12
    assert h2[100]["eff_ns"] == 200.0 and h2[100]["slowdown_x"] == 2.50
    assert m1["numastat_skew"]["node0_gib"] == 119.4 and m1["numastat_skew"]["total_gib"] == 128.6

    m2 = data["model2_pcie_bandwidth_tlp"]
    lk = {(r["gen"], r["lanes"]): r for r in m2["links"]}
    assert lk[(3, 1)]["uni_gb_s"] == 0.985 and lk[(3, 4)]["uni_gb_s"] == 3.938
    assert lk[(3, 16)]["uni_gb_s"] == 15.754 and lk[(4, 16)]["uni_gb_s"] == 31.508
    assert lk[(5, 16)]["uni_gb_s"] == 63.015 and lk[(5, 16)]["bi_gb_s"] == 126.031
    assert lk[(6, 16)]["uni_gb_s"] == 121.000 and lk[(6, 16)]["bi_gb_s"] == 242.000
    assert lk[(5, 16)]["enc_eff_pct"] == 98.46 and lk[(6, 16)]["enc_eff_pct"] == 94.53
    assert m2["dual_200g_gb_s"] == 50.0
    assert m2["downgrade_ratio_gen4x16_to_gen3x4"] == 8.0
    mps = {r["mps_bytes"]: r["payload_eff_pct"] for r in m2["tlp_mps_efficiency"]}
    assert mps[128] == 84.2 and mps[256] == 91.4 and mps[512] == 95.5

    m3 = data["model3_cxl_and_iommu"]
    tiers = {r["tier"]: r for r in m3["memory_tiers"]}
    assert tiers["Direct CXL Type 3 (CPU-less)"]["ratio_vs_local"] == 3.12  # 250/80 = 3.125
    assert tiers["PCIe Gen5 NVMe Swap (4 KiB)"]["ratio_vs_local"] == 187.5
    assert m3["cxl_gen5_x8_uni_gb_s"] == 31.508
    assert m3["iommu_strict_perf_top_pct"] == 26.18
    assert m3["iommu_case2_bw_drop_pct"] == 39.5
    print("SELFTEST PASS: all 3 SYS-06 models verified.")


def print_text_report(data):
    m1 = data["model1_numa_cross_hop"]
    print("=== MODEL 1: NUMA CROSS-HOP EFFECTIVE LATENCY & FIRST-TOUCH SKEW ===")
    print("Dual-socket 1-hop (80 ns local / 140 ns remote):")
    for r in m1["dual_socket_1hop_140ns"]:
        print(f"  remote={r['remote_pct']:3d}% -> {r['eff_ns']:5.1f} ns ({r['slowdown_x']:.2f}x)")
    print("Quad-socket 2-hop (80 ns local / 200 ns remote):")
    for r in m1["quad_socket_2hop_200ns"]:
        print(f"  remote={r['remote_pct']:3d}% -> {r['eff_ns']:5.1f} ns ({r['slowdown_x']:.2f}x)")
    sk = m1["numastat_skew"]
    print(f"numastat skew: Node0={sk['node0_gib']:.1f} GiB / Total={sk['total_gib']:.1f} GiB ({sk['node0_share_pct']:.1f}%)")

    m2 = data["model2_pcie_bandwidth_tlp"]
    print("\n=== MODEL 2: PCIE GEN3-6 BANDWIDTH & TLP MPS EFFICIENCY ===")
    for r in m2["links"]:
        print(
            f"  Gen{r['gen']} x{r['lanes']:2d} ({r['gt_s']:4.1f} GT/s, {r['enc_eff_pct']:.2f}%): "
            f"uni={r['uni_gb_s']:7.3f} GB/s, bi={r['bi_gb_s']:7.3f} GB/s"
        )
    print(
        f"Dual 200G = {m2['dual_200g_gb_s']:.1f} GB/s | "
        f"Gen4 x16 -> Gen3 x4 downgrade factor = {m2['downgrade_ratio_gen4x16_to_gen3x4']:.1f}x"
    )
    for r in m2["tlp_mps_efficiency"]:
        print(f"  MPS={r['mps_bytes']:3d} B (+{r['header_bytes']} B hdr): payload eff={r['payload_eff_pct']:.1f}%")

    m3 = data["model3_cxl_and_iommu"]
    print("\n=== MODEL 3: CXL TIERED MEMORY & IOMMU STRICT OVERHEAD ===")
    for r in m3["memory_tiers"]:
        print(f"  {r['tier']:28s}: {r['latency_ns']:7.1f} ns ({r['ratio_vs_local']:6.2f}x vs local)")
    print(
        f"CXL Gen5 x8 uni={m3['cxl_gen5_x8_uni_gb_s']:.3f} GB/s | "
        f"IOMMU strict perf top={m3['iommu_strict_perf_top_pct']:.2f}% CPU (Case 2 BW -{m3['iommu_case2_bw_drop_pct']:.1f}%)"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-06 quantitative models.")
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
