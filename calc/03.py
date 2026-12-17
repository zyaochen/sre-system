#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-03: Virtual Memory, TLB, HugePages, Reclaim & OOM.

Models included (pure Python standard library):
  1. pagetable_tlb_model()         -- 512 GiB RSS page counts, leaf PTE footprint, and 1536-entry
                                      STLB reach for 4 KiB / 2 MiB / 1 GiB pages, plus perf stat
                                      dTLB walk_active penalty.
  2. watermark_buffer_model()      -- 256 GiB host Buddy watermarks (WMARK_MIN/LOW/HIGH) at
                                      default watermark_scale_factor=10 vs tuned 150, and 25 Gbps
                                      microburst time-to-breach.
  3. oom_badness_and_smaps_model() -- smaps_rollup RSS/PSS/USS reconciliation, fork() CoW 30%
                                      allocation, and oom_badness() scoring (48+1 GiB adj=0 vs
                                      16 GiB adj=+500 on 128 GiB host).
  4. buddy_fragmentation_model()   -- /proc/buddyinfo order=0..10 external fragmentation with
                                      24 GiB total free yet zero order>=2 (16 KiB stack) blocks.

All parameters reconcile strictly with book/03-virtual-memory-oom.md.
"""

import argparse
import json
import math
import sys


def pagetable_tlb_model():
    """Leaf PTE footprint and STLB reach across 4 KiB, 2 MiB, and 1 GiB pages."""
    rss_gib = 512.0
    tlb_entries = 1536

    rows = []
    for label, page_kib in [("4 KiB", 4), ("2 MiB", 2048), ("1 GiB", 1048576)]:
        pages = int((rss_gib * 1024 * 1024) // page_kib)
        pte_bytes = pages * 8
        pte_mib = pte_bytes / (1024.0 ** 2)
        pte_kib = pte_bytes / 1024.0
        tlb_reach_mib = (tlb_entries * page_kib) / 1024.0
        rows.append({
            "page_size": label,
            "page_kib": page_kib,
            "pages": pages,
            "leaf_pte_mib": round(pte_mib, 4),
            "leaf_pte_kib": round(pte_kib, 2),
            "tlb_reach_mib": round(tlb_reach_mib, 2),
        })

    # 200 PostgreSQL backends without shared page tables
    pg_backends = 200
    pg_unshared_pte_gib = (pg_backends * rows[0]["leaf_pte_mib"]) / 1024.0

    # perf stat dTLB walk_active example
    dtlb_loads = 48_210_492_110
    dtlb_misses = 1_928_419_684
    walk_active = 34_711_554_312
    cycles = 152_390_118_400

    return {
        "rss_gib": rss_gib,
        "tlb_entries": tlb_entries,
        "page_configs": rows,
        "pte_reduction_2m_vs_4k": int(rows[0]["leaf_pte_mib"] / rows[1]["leaf_pte_mib"]),
        "pg_200_unshared_pte_gib": round(pg_unshared_pte_gib, 1),
        "perf_dtlb_miss_pct": round((dtlb_misses / dtlb_loads) * 100.0, 2),
        "perf_walk_active_pct": round((walk_active / cycles) * 100.0, 2),
    }


def watermark_buffer_model():
    """Linux Zone WMARK_MIN/LOW/HIGH and 25 Gbps burst breach time on 256 GiB host."""
    managed_gib = 256.0
    managed_mib = managed_gib * 1024.0  # 262,144 MiB
    wmark_min_mib = 256.0  # vm.min_free_kbytes = 262144

    scenarios = []
    for label, scale_factor in [
        ("默认 watermark_scale_factor=10 (0.1%)", 10),
        ("调优 watermark_scale_factor=150 (1.5%)", 150),
    ]:
        gap_mib = max(wmark_min_mib / 4.0, managed_mib * (scale_factor / 10000.0))
        wmark_low_mib = wmark_min_mib + gap_mib
        wmark_high_mib = wmark_min_mib + 2.0 * gap_mib
        # 25 Gbps = 3.125 GB/s (decimal)
        breach_ms = (gap_mib * (1024.0 ** 2)) / 3.125e9 * 1000.0
        scenarios.append({
            "label": label,
            "scale_factor": scale_factor,
            "gap_mib": round(gap_mib, 2),
            "gap_gib": round(gap_mib / 1024.0, 2),
            "wmark_min_mib": round(wmark_min_mib, 2),
            "wmark_low_mib": round(wmark_low_mib, 2),
            "wmark_high_mib": round(wmark_high_mib, 2),
            "breach_at_25gbps_ms": round(breach_ms, 1),
        })

    return {
        "managed_gib": managed_gib,
        "managed_mib": managed_mib,
        "scenarios": scenarios,
    }


def oom_badness_and_smaps_model():
    """smaps_rollup RSS/PSS/USS, fork() CoW 30% pressure, and oom_badness() scoring."""
    rss_kb = 41_943_040
    pss_kb = 23_068_672
    shared_dirty_kb = 36_700_160
    priv_clean_kb = 65_536
    priv_dirty_kb = 4_128_768
    uss_kb = priv_clean_kb + priv_dirty_kb

    cow_dirty_frac = 0.30
    cow_new_gib = (rss_kb / (1024.0 ** 2)) * cow_dirty_frac

    # OOM badness on 128 GiB RAM, 0 Swap
    total_gib = 128.0
    # Process A: 48 GiB RSS + 1 GiB PageTables, adj=0
    proc_a_p = 48.0 + 1.0
    proc_a_adj = 0
    proc_a_badness = math.floor(proc_a_p * 1000.0 / total_gib) + proc_a_adj
    proc_a_oom_score = math.floor((1000 + proc_a_badness) * 2 / 3)

    # Process B: 16 GiB RSS, adj=+500
    proc_b_p = 16.0
    proc_b_adj = 500
    proc_b_badness = math.floor(proc_b_p * 1000.0 / total_gib) + proc_b_adj
    proc_b_oom_score = math.floor((1000 + proc_b_badness) * 2 / 3)

    return {
        "smaps_rollup": {
            "rss_gib": round(rss_kb / (1024.0 ** 2), 2),
            "pss_gib": round(pss_kb / (1024.0 ** 2), 2),
            "shared_dirty_gib": round(shared_dirty_kb / (1024.0 ** 2), 2),
            "uss_gib": round(uss_kb / (1024.0 ** 2), 2),
            "cow_30pct_new_gib": round(cow_new_gib, 2),
        },
        "oom_scoring": {
            "total_ram_gib": total_gib,
            "proc_a_badness": proc_a_badness,
            "proc_a_oom_score": proc_a_oom_score,
            "proc_b_badness": proc_b_badness,
            "proc_b_oom_score": proc_b_oom_score,
            "victim": "proc_b" if proc_b_badness > proc_a_badness else "proc_a",
        },
    }


def buddy_fragmentation_model():
    """Reconcile /proc/buddyinfo order=0..10 external fragmentation (24 GiB free, order>=2 zero)."""
    buddy_counts = [4_194_304, 1_048_576, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    orders = []
    total_mib = 0.0
    for order, cnt in enumerate(buddy_counts):
        block_kib = 4 * (2 ** order)
        mib = (cnt * block_kib) / 1024.0
        total_mib += mib
        orders.append({
            "order": order,
            "block_kib": block_kib,
            "free_blocks": cnt,
            "free_mib": round(mib, 1),
        })

    return {
        "orders": orders,
        "total_free_mib": round(total_mib, 1),
        "total_free_gib": round(total_mib / 1024.0, 2),
        "order2_16k_blocks": buddy_counts[2],
        "costly_order_threshold": 3,
    }


def run_all():
    return {
        "model1_pagetable_tlb": pagetable_tlb_model(),
        "model2_watermark_buffer": watermark_buffer_model(),
        "model3_oom_and_smaps": oom_badness_and_smaps_model(),
        "model4_buddy_fragmentation": buddy_fragmentation_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_pagetable_tlb"]
    cfgs = {r["page_size"]: r for r in m1["page_configs"]}
    assert cfgs["4 KiB"]["pages"] == 134_217_728
    assert cfgs["4 KiB"]["leaf_pte_mib"] == 1024.0
    assert cfgs["4 KiB"]["tlb_reach_mib"] == 6.0
    assert cfgs["2 MiB"]["pages"] == 262_144
    assert cfgs["2 MiB"]["leaf_pte_mib"] == 2.0
    assert cfgs["2 MiB"]["tlb_reach_mib"] == 3072.0
    assert cfgs["1 GiB"]["pages"] == 512 and cfgs["1 GiB"]["leaf_pte_kib"] == 4.0
    assert m1["pte_reduction_2m_vs_4k"] == 512
    assert m1["pg_200_unshared_pte_gib"] == 200.0
    assert m1["perf_dtlb_miss_pct"] == 4.00
    assert m1["perf_walk_active_pct"] == 22.78

    m2 = data["model2_watermark_buffer"]
    s0, s1 = m2["scenarios"][0], m2["scenarios"][1]
    assert s0["gap_mib"] == 262.14
    assert s0["wmark_min_mib"] == 256.0
    assert s0["wmark_low_mib"] == 518.14
    assert s0["wmark_high_mib"] == 780.29
    assert abs(s0["breach_at_25gbps_ms"] - 88.0) < 0.2
    assert s1["gap_gib"] == 3.84

    m3 = data["model3_oom_and_smaps"]
    assert m3["smaps_rollup"]["rss_gib"] == 40.0
    assert m3["smaps_rollup"]["pss_gib"] == 22.0
    assert m3["smaps_rollup"]["shared_dirty_gib"] == 35.0
    assert m3["smaps_rollup"]["uss_gib"] == 4.0
    assert m3["smaps_rollup"]["cow_30pct_new_gib"] == 12.0
    assert m3["oom_scoring"]["proc_a_badness"] == 382
    assert m3["oom_scoring"]["proc_a_oom_score"] == 921
    assert m3["oom_scoring"]["proc_b_badness"] == 625
    assert m3["oom_scoring"]["victim"] == "proc_b"

    m4 = data["model4_buddy_fragmentation"]
    assert m4["orders"][0]["free_mib"] == 16384.0
    assert m4["orders"][1]["free_mib"] == 8192.0
    assert m4["total_free_gib"] == 24.0
    assert m4["order2_16k_blocks"] == 0
    print("SELFTEST PASS: all 4 SYS-03 models verified.")


def print_text_report(data):
    m1 = data["model1_pagetable_tlb"]
    print("=== MODEL 1: 512 GiB PAGE TABLE & TLB REACH ===")
    for r in m1["page_configs"]:
        print(
            f"  {r['page_size']:5s}: pages={r['pages']:11,d}, "
            f"leaf_PTE={r['leaf_pte_mib']:8.4f} MiB ({r['leaf_pte_kib']:.1f} KiB), "
            f"TLB_reach={r['tlb_reach_mib']:7.2f} MiB"
        )
    print(
        f"2 MiB vs 4 KiB PTE reduction: {m1['pte_reduction_2m_vs_4k']}x | "
        f"200 unshared PG backends: {m1['pg_200_unshared_pte_gib']:.1f} GiB"
    )
    print(f"perf stat: dTLB-miss={m1['perf_dtlb_miss_pct']:.2f}%, walk_active/cycles={m1['perf_walk_active_pct']:.2f}%")

    m2 = data["model2_watermark_buffer"]
    print("\n=== MODEL 2: BUDDY WATERMARKS ON 256 GiB HOST ===")
    for s in m2["scenarios"]:
        print(
            f"  {s['label']}: gap={s['gap_mib']:.2f} MiB ({s['gap_gib']:.2f} GiB), "
            f"MIN/LOW/HIGH={s['wmark_min_mib']:.2f}/{s['wmark_low_mib']:.2f}/{s['wmark_high_mib']:.2f} MiB, "
            f"25Gbps breach={s['breach_at_25gbps_ms']:.1f} ms"
        )

    m3 = data["model3_oom_and_smaps"]
    print("\n=== MODEL 3: SMAPS_ROLLUP, FORK COW & OOM BADNESS ===")
    sm = m3["smaps_rollup"]
    print(
        f"smaps_rollup: RSS={sm['rss_gib']:.1f} GiB, PSS={sm['pss_gib']:.1f} GiB, "
        f"Shared_Dirty={sm['shared_dirty_gib']:.1f} GiB, USS={sm['uss_gib']:.2f} GiB, "
        f"30% CoW={sm['cow_30pct_new_gib']:.1f} GiB"
    )
    oo = m3["oom_scoring"]
    print(
        f"OOM on {oo['total_ram_gib']:.0f} GiB: Proc A badness={oo['proc_a_badness']} (oom_score={oo['proc_a_oom_score']}), "
        f"Proc B badness={oo['proc_b_badness']} (oom_score={oo['proc_b_oom_score']}) -> kill {oo['victim']}"
    )

    m4 = data["model4_buddy_fragmentation"]
    print("\n=== MODEL 4: /PROC/BUDDYINFO EXTERNAL FRAGMENTATION ===")
    print(
        f"order=0: {m4['orders'][0]['free_blocks']:,} ({m4['orders'][0]['free_mib']:.0f} MiB), "
        f"order=1: {m4['orders'][1]['free_blocks']:,} ({m4['orders'][1]['free_mib']:.0f} MiB), "
        f"order=2..10: 0 -> total free={m4['total_free_gib']:.1f} GiB, order=2 blocks={m4['order2_16k_blocks']}"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-03 quantitative models.")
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
