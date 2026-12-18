#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-19: AI Storage, GPUDirect Storage & Checkpoint Engineering.

Models included (pure Python standard library):
  1. io_profile_kv_gds_model()     -- 4 KiB 1M IOPS (3,906.2 MiB/s, 64.0 us) vs 4 MiB 28k IOPS
                                      (112,000.0 MiB/s, 1,142.9 us), 70B KV Cache (320 KiB/tok ->
                                      40.0 GiB @128K), 70B BF16 weights (140 GB / 130.4 GiB), and
                                      8xNVMe GDS speedup (24.0 -> 56.0 GB/s, 2.33x).
  2. checkpoint_stall_model()      -- 70B mixed-precision Adam/AdamW (16 B/param -> 1,120.0 GB /
                                      1,043.1 GiB) sync write stall across 10..200 GB/s (112.00..
                                      5.60 s), 671B state (10,736.0 GB, 53.68 s @200 GB/s), and
                                      16-node two-phase async snapshot (70 GB/node, 1.80 s D2H).
  3. young_daly_mtbf_sweep_model() -- Node MTBF=43,800 h across 64..16,384 nodes (cluster MTBF
                                      684.38 -> 2.67 h): sync C=2.0 min (15.79% waste @16,384)
                                      vs async C=0.05 min (2.50% waste @16,384), plus Llama 3
                                      54 d / 419 interruptions = 3.09 h empirical MTBF.

All parameters reconcile strictly with book/19-ai-storage-checkpoint.md.
"""

import argparse
import json
import math
import sys


def io_profile_kv_gds_model():
    """Small-file vs sequential TAR I/O, 70B KV Cache sizing, and 8xNVMe GDS speedup."""
    def iops_calc(iops, bs_kib, qd):
        mib_s = (iops * bs_kib) / 1024.0
        mb_s = (iops * bs_kib * 1024.0) / 1e6
        lat_us = (qd / iops) * 1e6
        return {
            "iops": iops,
            "bs_kib": bs_kib,
            "qd": qd,
            "mib_s": round(mib_s, 1),
            "mb_s": round(mb_s, 1),
            "avg_latency_us": round(lat_us, 1),
        }

    rand_4k = iops_calc(1_000_000, 4, 64)
    seq_4m = iops_calc(28_000, 4096, 32)

    # 70B KV Cache: 80 layers * 8 KV heads * 128 dim * 2 (K+V) * 2 B (BF16)
    kv_bytes_per_tok = 2 * 80 * 8 * 128 * 2
    kv_kib_per_tok = kv_bytes_per_tok / 1024.0  # 320 KiB
    kv_128k_gib = (kv_kib_per_tok * (128 * 1024)) / (1024.0 ** 2)  # 40.0 GiB

    weights_70b_bf16_gb = 70.0 * 2.0  # 140.0 GB
    weights_70b_bf16_gib = (weights_70b_bf16_gb * 1e9) / (1024.0 ** 3)  # 130.39 GiB

    # 8xNVMe GDS vs CPU_GPU bounce
    gds_gb_s = 8 * 7.0  # 56.0 GB/s
    gds_gib_s = (gds_gb_s * 1e9) / (1024.0 ** 3)  # 52.154 GiB/s
    trad_gb_s = 24.0
    trad_gib_s = (trad_gb_s * 1e9) / (1024.0 ** 3)  # 22.352 GiB/s

    return {
        "rand_4k_1m_iops": rand_4k,
        "seq_4m_28k_iops": seq_4m,
        "kv_70b_kib_per_tok": kv_kib_per_tok,
        "kv_70b_128k_gib": round(kv_128k_gib, 1),
        "weights_70b_bf16_gb": weights_70b_bf16_gb,
        "weights_70b_bf16_gib": round(weights_70b_bf16_gib, 1),
        "gds_8xnvme": {
            "trad_gb_s": trad_gb_s,
            "trad_gib_s": round(trad_gib_s, 3),
            "gds_gb_s": gds_gb_s,
            "gds_gib_s": round(gds_gib_s, 3),
            "speedup_x": round(gds_gb_s / trad_gb_s, 2),
        },
    }


def checkpoint_stall_model():
    """70B & 671B mixed-precision checkpoint state size and sync vs two-phase async stall."""
    bytes_per_param = 2 + 2 + 4 + 4 + 4  # BF16 w + grad + FP32 master + m_t + v_t = 16 B
    state_70b_gb = 70.0 * bytes_per_param  # 1,120.0 GB
    state_70b_gib = (state_70b_gb * 1e9) / (1024.0 ** 3)  # 1,043.1 GiB

    bw_sweep = []
    for bw in [10.0, 25.0, 56.0, 100.0, 200.0]:
        bw_sweep.append({
            "storage_bw_gb_s": bw,
            "sync_stall_s": round(state_70b_gb / bw, 2),
        })

    # 671B model @ 200 GB/s
    state_671b_gb = 671.0 * bytes_per_param  # 10,736.0 GB
    state_671b_gib = (state_671b_gb * 1e9) / (1024.0 ** 3)  # 9,998.7 GiB
    stall_671b_200gbs_s = state_671b_gb / 200.0

    # Two-phase async on 16 nodes (128 GPUs): 70.0 GB/node, 1.80 s D2H stall
    per_node_gb = state_70b_gb / 16.0
    d2h_stall_s = 1.80
    d2h_eff_gb_s = per_node_gb / d2h_stall_s

    return {
        "bytes_per_param": bytes_per_param,
        "state_70b_gb": state_70b_gb,
        "state_70b_gib": round(state_70b_gib, 1),
        "bw_sweep_70b": bw_sweep,
        "state_671b_gb": state_671b_gb,
        "state_671b_gib": round(state_671b_gib, 1),
        "stall_671b_200gbs_s": round(stall_671b_200gbs_s, 2),
        "async_16node_70b": {
            "per_node_gb": per_node_gb,
            "d2h_stall_s": d2h_stall_s,
            "d2h_eff_gb_s": round(d2h_eff_gb_s, 1),
        },
    }


def young_daly_mtbf_sweep_model():
    """Cluster MTBF collapse and Young-Daly optimal interval & waste for sync vs async."""
    node_mtbf_h = 43_800.0  # 5 years
    c_sync_min = 2.0
    c_async_min = 0.05  # 3.0 s

    rows = []
    for n in [64, 256, 1024, 4096, 16384]:
        mtbf_h = node_mtbf_h / n
        mtbf_min = mtbf_h * 60.0
        t_opt_sync = math.sqrt(2.0 * c_sync_min * mtbf_min)
        w_sync_pct = math.sqrt((2.0 * c_sync_min) / mtbf_min) * 100.0
        t_opt_async = math.sqrt(2.0 * c_async_min * mtbf_min)
        w_async_pct = math.sqrt((2.0 * c_async_min) / mtbf_min) * 100.0
        rows.append({
            "nodes": n,
            "cluster_mtbf_h": round(mtbf_h, 2),
            "sync_t_opt_min": round(t_opt_sync, 1),
            "sync_waste_pct": round(w_sync_pct, 2),
            "async_t_opt_min": round(t_opt_async, 1),
            "async_waste_pct": round(w_async_pct, 2),
        })

    # Llama 3 405B empirical: 54 days, 419 interruptions, 2,048 nodes (16,384 H100s)
    llama3_mtbf_h = (54.0 * 24.0) / 419.0
    llama3_implied_node_mtbf_h = llama3_mtbf_h * 2048.0

    return {
        "node_mtbf_h": node_mtbf_h,
        "sweep": rows,
        "llama3_empirical_cluster_mtbf_h": round(llama3_mtbf_h, 2),
        "llama3_implied_node_mtbf_h": round(llama3_implied_node_mtbf_h, 0),
    }


def run_all():
    return {
        "model1_io_profile_kv_gds": io_profile_kv_gds_model(),
        "model2_checkpoint_stall": checkpoint_stall_model(),
        "model3_young_daly_mtbf": young_daly_mtbf_sweep_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_io_profile_kv_gds"]
    assert m1["rand_4k_1m_iops"]["mib_s"] == 3906.2 and m1["rand_4k_1m_iops"]["avg_latency_us"] == 64.0
    assert m1["seq_4m_28k_iops"]["mib_s"] == 112000.0 and m1["seq_4m_28k_iops"]["avg_latency_us"] == 1142.9
    assert m1["kv_70b_kib_per_tok"] == 320.0 and m1["kv_70b_128k_gib"] == 40.0
    assert m1["weights_70b_bf16_gb"] == 140.0 and m1["weights_70b_bf16_gib"] == 130.4
    assert m1["gds_8xnvme"]["gds_gib_s"] == 52.154 and m1["gds_8xnvme"]["trad_gib_s"] == 22.352

    m2 = data["model2_checkpoint_stall"]
    assert m2["state_70b_gb"] == 1120.0 and m2["state_70b_gib"] == 1043.1
    sw = {r["storage_bw_gb_s"]: r["sync_stall_s"] for r in m2["bw_sweep_70b"]}
    assert sw[10.0] == 112.00 and sw[25.0] == 44.80 and sw[56.0] == 20.00
    assert sw[100.0] == 11.20 and sw[200.0] == 5.60
    assert m2["state_671b_gb"] == 10736.0 and m2["state_671b_gib"] == 9998.7
    assert m2["stall_671b_200gbs_s"] == 53.68
    assert m2["async_16node_70b"]["per_node_gb"] == 70.0 and m2["async_16node_70b"]["d2h_eff_gb_s"] == 38.9

    m3 = data["model3_young_daly_mtbf"]
    tb = {r["nodes"]: r for r in m3["sweep"]}
    assert tb[64]["cluster_mtbf_h"] == 684.38 and tb[64]["sync_t_opt_min"] == 405.3 and tb[64]["sync_waste_pct"] == 0.99
    assert tb[256]["cluster_mtbf_h"] == 171.09 and tb[256]["sync_waste_pct"] == 1.97 and tb[256]["async_waste_pct"] == 0.31
    assert tb[1024]["cluster_mtbf_h"] == 42.77 and tb[1024]["sync_t_opt_min"] == 101.3 and tb[1024]["sync_waste_pct"] == 3.95
    assert tb[4096]["cluster_mtbf_h"] == 10.69 and tb[4096]["sync_waste_pct"] == 7.90 and tb[4096]["async_waste_pct"] == 1.25
    assert tb[16384]["cluster_mtbf_h"] == 2.67 and tb[16384]["sync_t_opt_min"] == 25.3 and tb[16384]["sync_waste_pct"] == 15.79
    assert tb[16384]["async_t_opt_min"] == 4.0 and tb[16384]["async_waste_pct"] == 2.50
    assert m3["llama3_empirical_cluster_mtbf_h"] == 3.09
    assert 6330 <= m3["llama3_implied_node_mtbf_h"] <= 6340
    print("SELFTEST PASS: all 3 SYS-19 models verified.")


def print_text_report(data):
    m1 = data["model1_io_profile_kv_gds"]
    print("=== MODEL 1: AI I/O PROFILES, 70B KV CACHE & GDS ===")
    r4, s4 = m1["rand_4k_1m_iops"], m1["seq_4m_28k_iops"]
    print(f"4K 1M IOPS={r4['mib_s']:.1f} MiB/s ({r4['avg_latency_us']:.1f} us) vs 4M 28k IOPS={s4['mib_s']:.1f} MiB/s ({s4['avg_latency_us']:.1f} us)")
    g = m1["gds_8xnvme"]
    print(f"70B KV={m1['kv_70b_kib_per_tok']:.0f} KiB/tok (128K={m1['kv_70b_128k_gib']:.1f} GiB) | GDS 8xNVMe={g['gds_gb_s']:.1f} GB/s vs {g['trad_gb_s']:.1f} GB/s ({g['speedup_x']:.2f}x)")

    m2 = data["model2_checkpoint_stall"]
    print("\n=== MODEL 2: 70B / 671B CHECKPOINT STALL ===")
    print(f"70B state={m2['state_70b_gb']:.1f} GB ({m2['state_70b_gib']:.1f} GiB) | 671B={m2['state_671b_gb']:.1f} GB ({m2['stall_671b_200gbs_s']:.2f} s @200 GB/s)")
    for r in m2["bw_sweep_70b"]:
        print(f"  BW={r['storage_bw_gb_s']:5.1f} GB/s -> sync stall={r['sync_stall_s']:6.2f} s")
    a = m2["async_16node_70b"]
    print(f"Two-phase async (16 nodes): {a['per_node_gb']:.1f} GB/node -> {a['d2h_stall_s']:.2f} s D2H ({a['d2h_eff_gb_s']:.1f} GB/s eff)")

    m3 = data["model3_young_daly_mtbf"]
    print("\n=== MODEL 3: YOUNG-DALY MTBF COLLAPSE (NODE MTBF=43,800 h) ===")
    for r in m3["sweep"]:
        print(
            f"  N={r['nodes']:5d}: MTBF={r['cluster_mtbf_h']:6.2f} h | "
            f"sync(2m) T_opt={r['sync_t_opt_min']:5.1f}m ({r['sync_waste_pct']:5.2f}%) | "
            f"async(3s) T_opt={r['async_t_opt_min']:4.1f}m ({r['async_waste_pct']:4.2f}%)"
        )
    print(f"Llama 3 405B empirical: cluster MTBF={m3['llama3_empirical_cluster_mtbf_h']:.2f} h (implied node MTBF={m3['llama3_implied_node_mtbf_h']:.0f} h)")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-19 quantitative models.")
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
