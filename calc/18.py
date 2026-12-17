#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-18: AI Node Architecture (HGX/NVL72, Drivers, Pinned RAM & BAR1).

Models included (pure Python standard library):
  1. interconnect_and_acs_model()       -- PCIe Gen5 x16 (63.015 unidir / 126.031 bidir GB/s),
                                           NVLink 4 H100 (18*50=900 GB/s bidir), NVLink 5 B200
                                           (18*100=1800 GB/s bidir), NVLink-C2C (900 GB/s bidir),
                                           and Case 1 ACS drop (365->145 GB/s = -60.3%, 48.2->19.1).
  2. pinned_memory_and_cow_model()      -- M_pinned = G * W * B_mib / 1024 for 8 GPUs * 512 MiB
                                           across num_workers = 1, 2, 4, 6, 8, 16 (4..64 GiB), plus
                                           Python Fork CoW 64 workers * 4 GiB = 256 GiB worst-case.
  3. bar1_persistenced_sharing_model()  -- Power-of-2 Resizable BAR1 for 80 GiB H100 (128 GiB =
                                           131,072 MiB vs default 256 MiB -> 512x shortfall),
                                           8-GPU cold init without persistenced (8..24 s, ~20 s),
                                           and MPS (48-60 clients) vs hardware MIG (max 7).

All parameters reconcile strictly with book/18-ai-node-architecture.md.
"""

import argparse
import json
import math
import sys


def interconnect_and_acs_model():
    """HGX/NVL72 interconnect bandwidths and PCIe ACS throughput collapse."""
    pcie5_x16_unidir = (32.0 * (128.0 / 130.0) * 16.0) / 8.0
    pcie5_x16_bidir = pcie5_x16_unidir * 2.0
    rnic_400g_gb_s = 400.0 / 8.0  # 50.0 GB/s

    nvlink4_bidir = 18 * 50.0  # 900 GB/s (H100)
    nvlink5_bidir = 18 * 100.0  # 1,800 GB/s (B200)
    nvlink_c2c_bidir = 900.0

    # Case 1: BIOS upgrade re-enabled PCIe ACS
    allreduce_drop_pct = ((365.0 - 145.0) / 365.0) * 100.0
    ib_bw_drop_pct = ((48.2 - 19.1) / 48.2) * 100.0
    step_slowdown_x = 4.20 / 1.85

    return {
        "pcie5_x16_unidir_gb_s": round(pcie5_x16_unidir, 3),
        "pcie5_x16_bidir_gb_s": round(pcie5_x16_bidir, 3),
        "rnic_400g_line_gb_s": rnic_400g_gb_s,
        "nvlink4_h100_unidir_gb_s": nvlink4_bidir / 2.0,
        "nvlink4_h100_bidir_gb_s": nvlink4_bidir,
        "nvlink5_b200_unidir_gb_s": nvlink5_bidir / 2.0,
        "nvlink5_b200_bidir_gb_s": nvlink5_bidir,
        "nvlink_c2c_unidir_gb_s": nvlink_c2c_bidir / 2.0,
        "nvlink_c2c_bidir_gb_s": nvlink_c2c_bidir,
        "case1_acs_degradation": {
            "allreduce_drop_pct": round(allreduce_drop_pct, 1),
            "ib_write_bw_drop_pct": round(ib_bw_drop_pct, 1),
            "step_time_slowdown_x": round(step_slowdown_x, 2),
        },
    }


def pinned_memory_and_cow_model():
    """8-GPU pin_memory=True locked RAM sweep and Python Fork CoW amplification."""
    gpus = 8
    buf_mib = 512.0
    rows = []
    for w in [1, 2, 4, 6, 8, 16]:
        total_workers = gpus * w
        pinned_gib = (gpus * w * buf_mib) / 1024.0
        rows.append({
            "num_workers_per_gpu": w,
            "total_workers": total_workers,
            "pinned_ram_gib": round(pinned_gib, 2),
        })

    # Fork CoW worst-case: 64 workers * 4 GiB Python list = 256 GiB (>200 GiB)
    cow_64w_4g_gib = 64 * 4.0

    return {
        "gpus": gpus,
        "buf_per_worker_mib": buf_mib,
        "worker_sweep": rows,
        "fork_cow_64w_4g_worst_gib": cow_64w_4g_gib,
    }


def bar1_persistenced_sharing_model():
    """Resizable BAR1 power-of-2 sizing, persistenced cold init, and MPS/MIG limits."""
    h100_hbm_gib = 80
    h100_bar1_gib = 2 ** math.ceil(math.log2(h100_hbm_gib))  # 128 GiB
    h100_bar1_mib = h100_bar1_gib * 1024  # 131,072 MiB
    default_bar1_mib = 256
    bar1_shortfall_x = h100_bar1_mib // default_bar1_mib  # 512x

    # 8 GPUs * 1-3 s ECC scrubbing without nvidia-persistenced
    cold_init_min_s = 8 * 1.0
    cold_init_max_s = 8 * 3.0

    return {
        "h100_hbm_gib": h100_hbm_gib,
        "h100_bar1_gib": h100_bar1_gib,
        "h100_bar1_mib": h100_bar1_mib,
        "default_bar1_mib": default_bar1_mib,
        "bar1_shortfall_x": bar1_shortfall_x,
        "persistenced_8gpu_init_min_s": cold_init_min_s,
        "persistenced_8gpu_init_max_s": cold_init_max_s,
        "mps_max_clients_volta": 48,
        "mps_max_clients_default_new": 60,
        "mig_max_physical_instances": 7,
    }


def run_all():
    return {
        "model1_interconnect_and_acs": interconnect_and_acs_model(),
        "model2_pinned_memory_and_cow": pinned_memory_and_cow_model(),
        "model3_bar1_persistenced_sharing": bar1_persistenced_sharing_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_interconnect_and_acs"]
    assert m1["pcie5_x16_unidir_gb_s"] == 63.015 and m1["pcie5_x16_bidir_gb_s"] == 126.031
    assert m1["rnic_400g_line_gb_s"] == 50.0
    assert m1["nvlink4_h100_bidir_gb_s"] == 900.0 and m1["nvlink5_b200_bidir_gb_s"] == 1800.0
    assert m1["case1_acs_degradation"]["allreduce_drop_pct"] == 60.3
    assert m1["case1_acs_degradation"]["ib_write_bw_drop_pct"] == 60.4
    assert m1["case1_acs_degradation"]["step_time_slowdown_x"] == 2.27

    m2 = data["model2_pinned_memory_and_cow"]
    sw = {r["num_workers_per_gpu"]: r for r in m2["worker_sweep"]}
    assert sw[1]["pinned_ram_gib"] == 4.00 and sw[2]["pinned_ram_gib"] == 8.00
    assert sw[4]["pinned_ram_gib"] == 16.00 and sw[6]["pinned_ram_gib"] == 24.00
    assert sw[8]["pinned_ram_gib"] == 32.00 and sw[16]["pinned_ram_gib"] == 64.00
    assert m2["fork_cow_64w_4g_worst_gib"] == 256.0

    m3 = data["model3_bar1_persistenced_sharing"]
    assert m3["h100_bar1_gib"] == 128 and m3["h100_bar1_mib"] == 131_072
    assert m3["bar1_shortfall_x"] == 512
    assert m3["persistenced_8gpu_init_min_s"] == 8.0 and m3["persistenced_8gpu_init_max_s"] == 24.0
    assert m3["mig_max_physical_instances"] == 7
    print("SELFTEST PASS: all 3 SYS-18 models verified.")


def print_text_report(data):
    m1 = data["model1_interconnect_and_acs"]
    print("=== MODEL 1: HGX/NVL72 INTERCONNECTS & ACS DEGRADATION ===")
    print(
        f"PCIe5 x16={m1['pcie5_x16_unidir_gb_s']:.3f}/{m1['pcie5_x16_bidir_gb_s']:.3f} GB/s | "
        f"NVLink4={m1['nvlink4_h100_bidir_gb_s']:.0f} GB/s | NVLink5={m1['nvlink5_b200_bidir_gb_s']:.0f} GB/s"
    )
    ac = m1["case1_acs_degradation"]
    print(f"Case 1 ACS enabled: all_reduce -{ac['allreduce_drop_pct']:.1f}%, ib_write_bw -{ac['ib_write_bw_drop_pct']:.1f}%, step {ac['step_time_slowdown_x']:.2f}x")

    m2 = data["model2_pinned_memory_and_cow"]
    print("\n=== MODEL 2: 8-GPU PIN_MEMORY LOCKED RAM & FORK COW ===")
    for r in m2["worker_sweep"]:
        print(f"  num_workers={r['num_workers_per_gpu']:2d} ({r['total_workers']:3d} procs): {r['pinned_ram_gib']:5.2f} GiB pinned RAM")
    print(f"Fork CoW worst case (64 workers * 4 GiB list): {m2['fork_cow_64w_4g_worst_gib']:.0f} GiB")

    m3 = data["model3_bar1_persistenced_sharing"]
    print("\n=== MODEL 3: RESIZABLE BAR1, PERSISTENCED & MPS/MIG ===")
    print(
        f"H100 80 GiB BAR1={m3['h100_bar1_gib']} GiB ({m3['h100_bar1_mib']} MiB, {m3['bar1_shortfall_x']}x default 256 MiB) | "
        f"8-GPU cold init={m3['persistenced_8gpu_init_min_s']:.0f}-{m3['persistenced_8gpu_init_max_s']:.0f} s | "
        f"MPS {m3['mps_max_clients_volta']}-{m3['mps_max_clients_default_new']} vs MIG {m3['mig_max_physical_instances']}"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-18 quantitative models.")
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
