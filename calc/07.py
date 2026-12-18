#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-07: KVM/QEMU, VM-Exit, EPT 2D Walk & Live Migration.

Models included (pure Python standard library):
  1. ept_2d_pagewalk_model()       -- Nested 2D page walk worst-case memory refs G*H+G+H
                                      across 4x4 (24), 5x5 LA57 (35), 4x3 (19), 3x3 (15),
                                      and 2x2 (8), plus 128 GiB VM 4 KiB vs 2 MiB TLB reach.
  2. apicv_and_vmexit_model()      -- 200k intr/s * 2 VM-Exits * 1.0 us = 40% core burn
                                      without APICv vs 0% with Posted Interrupts, plus
                                      perf kvm stat sample share breakdown.
  3. precopy_livemig_model()       -- 128 GiB VM over 25 Gbps link (round-1 43.98 s, 300 ms
                                      stop-copy cap 894.1 MiB / 0.87 GiB) across 4 / 20 / 28 Gbps
                                      dirty rates, plus Case 2 single-thread Redis freeze (4.2 s).

All parameters reconcile strictly with book/07-kvm-qemu-memory.md.
"""

import argparse
import json
import sys


def ept_2d_pagewalk_model():
    """Nested EPT/NPT 2D page walk amplification and 128 GiB VM TLB coverage."""
    configs = [
        ("默认 48-bit 标准页 (4x4)", 4, 4),
        ("LA57 57-bit 五级页表 (5x5)", 5, 5),
        ("仅宿主机 2 MiB 大页 (4x3)", 4, 3),
        ("双侧对齐 2 MiB 大页 (3x3)", 3, 3),
        ("双侧对齐 1 GiB 大页 (2x2)", 2, 2),
    ]
    walks = []
    for label, g, h in configs:
        nested = g * h + g + h
        walks.append({
            "label": label,
            "guest_levels": g,
            "host_ept_levels": h,
            "nested_refs": nested,
            "native_refs": g,
            "amplification_x": round(nested / g, 2),
        })

    # 128 GiB VM with 1536-entry L2 dTLB
    rss_gib = 128.0
    tlb = 1536
    vm_tlb = []
    for page_kib in [4, 2048]:
        pages = int((rss_gib * 1024 * 1024) // page_kib)
        pte_mib = (pages * 8.0) / (1024.0 ** 2)
        reach_mib = (tlb * page_kib) / 1024.0
        vm_tlb.append({
            "page_kib": page_kib,
            "pages": pages,
            "leaf_pte_mib": round(pte_mib, 2),
            "tlb_reach_mib": round(reach_mib, 2),
        })

    return {
        "walks": walks,
        "vm_128gib_tlb": vm_tlb,
    }


def apicv_and_vmexit_model():
    """Interrupt VM-Exit core tax without APICv and perf kvm stat sample breakdown."""
    intr_per_s = 200_000
    exits_per_intr = 2
    exit_us = 1.0
    burn_ms_per_s = (intr_per_s * exits_per_intr * exit_us) / 1000.0
    core_burn_pct = (burn_ms_per_s / 1000.0) * 100.0

    total_samples = 129_720
    pause_samples = 76_510
    hlt_samples = 18_420
    ept_samples = 14_890

    return {
        "intr_per_s": intr_per_s,
        "exits_per_intr_no_apicv": exits_per_intr,
        "exit_us": exit_us,
        "no_apicv_burn_ms_per_s": round(burn_ms_per_s, 1),
        "no_apicv_core_pct": round(core_burn_pct, 1),
        "apicv_exits_running_vcpu": 0,
        "perf_kvm_stat": {
            "total_samples": total_samples,
            "pause_pct": round((pause_samples / total_samples) * 100.0, 2),
            "hlt_pct": round((hlt_samples / total_samples) * 100.0, 2),
            "ept_violation_pct": round((ept_samples / total_samples) * 100.0, 2),
        },
    }


def precopy_livemig_model():
    """Pre-Copy live migration convergence across 4 / 20 / 28 Gbps dirty rates + Case 2."""
    ram_gib = 128.0
    link_gbps = 25.0
    downtime_ms = 300.0

    round1_s = (ram_gib * (1024.0 ** 3) * 8.0) / (link_gbps * 1e9)
    stop_copy_mib = ((link_gbps * 1e9 / 8.0) * (downtime_ms / 1000.0)) / (1024.0 ** 2)
    stop_copy_gib = stop_copy_mib / 1024.0

    scenarios = []
    for label, dirty_gbps in [
        ("场景 A：低写脏 4 Gbps", 4.0),
        ("场景 B：重载事务主库 20 Gbps", 20.0),
        ("场景 C：高吞吐 Redis 28 Gbps", 28.0),
    ]:
        ratio = dirty_gbps / link_gbps
        rounds_gib = [ram_gib]
        for _ in range(4):
            rounds_gib.append(min(ram_gib, rounds_gib[-1] * ratio))

        converges = ratio < 1.0
        iters_to_cap = None
        cum_gib = None
        retrans_gib = None
        if converges:
            v = ram_gib
            k = 1
            total = v
            while v > stop_copy_gib and k < 500:
                v = v * ratio
                k += 1
                total += v
            iters_to_cap = k
            cum_gib = round(total, 1)
            retrans_gib = round(total - ram_gib, 1)

        scenarios.append({
            "label": label,
            "dirty_gbps": dirty_gbps,
            "dirty_link_ratio_pct": round(ratio * 100.0, 1),
            "first_5_rounds_gib": [round(x, 2) for x in rounds_gib],
            "converges": converges,
            "iters_to_stop_cap": iters_to_cap,
            "cumulative_xfer_gib": cum_gib,
            "retransmitted_gib": retrans_gib,
        })

    # Scenario A round-4 exact stop-copy size & downtime
    a_r4_mib = (ram_gib * (0.16 ** 3)) * 1024.0
    a_r4_downtime_ms = (a_r4_mib * (1024.0 ** 2) * 8.0) / (link_gbps * 1e9) * 1000.0

    # Case 2: Redis 565k dirty 4 KiB pages/s over 9.4 Gbps single-thread link
    redis_pages_s = 565_000.0
    redis_dirty_gbps = (redis_pages_s * 4096.0 * 8.0) / 1e9
    single_thread_gbps = 9.4
    redis_ratio_pct = (redis_dirty_gbps / single_thread_gbps) * 100.0
    forced_stop_gib = 4.6
    forced_freeze_s = (forced_stop_gib * (1024.0 ** 3) * 8.0) / (single_thread_gbps * 1e9)

    return {
        "ram_gib": ram_gib,
        "link_gbps": link_gbps,
        "downtime_ms": downtime_ms,
        "round1_s": round(round1_s, 2),
        "stop_copy_mib": round(stop_copy_mib, 1),
        "stop_copy_gib": round(stop_copy_gib, 2),
        "scenarios": scenarios,
        "scenario_a_round4_mib": round(a_r4_mib, 1),
        "scenario_a_round4_downtime_ms": round(a_r4_downtime_ms, 1),
        "case2_redis": {
            "dirty_gbps": round(redis_dirty_gbps, 1),
            "single_thread_gbps": single_thread_gbps,
            "ratio_pct": round(redis_ratio_pct, 0),
            "forced_freeze_s": round(forced_freeze_s, 1),
        },
    }


def run_all():
    return {
        "model1_ept_2d_pagewalk": ept_2d_pagewalk_model(),
        "model2_apicv_vmexit": apicv_and_vmexit_model(),
        "model3_precopy_livemig": precopy_livemig_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_ept_2d_pagewalk"]
    wk = {(r["guest_levels"], r["host_ept_levels"]): r["nested_refs"] for r in m1["walks"]}
    assert wk[(4, 4)] == 24
    assert wk[(5, 5)] == 35
    assert wk[(4, 3)] == 19
    assert wk[(3, 3)] == 15
    assert wk[(2, 2)] == 8
    tlb = {r["page_kib"]: r for r in m1["vm_128gib_tlb"]}
    assert tlb[4]["pages"] == 33_554_432 and tlb[4]["leaf_pte_mib"] == 256.0 and tlb[4]["tlb_reach_mib"] == 6.0
    assert tlb[2048]["pages"] == 65_536 and tlb[2048]["leaf_pte_mib"] == 0.5 and tlb[2048]["tlb_reach_mib"] == 3072.0

    m2 = data["model2_apicv_vmexit"]
    assert m2["no_apicv_burn_ms_per_s"] == 400.0 and m2["no_apicv_core_pct"] == 40.0
    assert m2["perf_kvm_stat"]["pause_pct"] == 58.98
    assert m2["perf_kvm_stat"]["hlt_pct"] == 14.20
    assert m2["perf_kvm_stat"]["ept_violation_pct"] == 11.48

    m3 = data["model3_precopy_livemig"]
    assert m3["round1_s"] == 43.98
    assert m3["stop_copy_mib"] == 894.1 and m3["stop_copy_gib"] == 0.87
    sc = {r["dirty_gbps"]: r for r in m3["scenarios"]}
    assert sc[4.0]["dirty_link_ratio_pct"] == 16.0
    assert sc[4.0]["first_5_rounds_gib"] == [128.0, 20.48, 3.28, 0.52, 0.08]
    assert sc[4.0]["iters_to_stop_cap"] == 4
    assert m3["scenario_a_round4_mib"] == 536.9
    assert abs(m3["scenario_a_round4_downtime_ms"] - 180.1) < 0.2
    assert sc[20.0]["dirty_link_ratio_pct"] == 80.0
    assert sc[20.0]["first_5_rounds_gib"] == [128.0, 102.4, 81.92, 65.54, 52.43]
    assert sc[20.0]["iters_to_stop_cap"] == 24  # 23+ iterations
    assert sc[20.0]["cumulative_xfer_gib"] > 630.0 and sc[20.0]["retransmitted_gib"] > 508.0
    assert sc[28.0]["dirty_link_ratio_pct"] == 112.0 and sc[28.0]["converges"] is False
    assert m3["case2_redis"]["dirty_gbps"] == 18.5
    assert m3["case2_redis"]["ratio_pct"] == 197.0
    assert m3["case2_redis"]["forced_freeze_s"] == 4.2
    print("SELFTEST PASS: all 3 SYS-07 models verified.")


def print_text_report(data):
    m1 = data["model1_ept_2d_pagewalk"]
    print("=== MODEL 1: EPT/NPT 2D PAGE WALK & 128 GiB VM TLB ===")
    for r in m1["walks"]:
        print(
            f"  {r['label']}: {r['nested_refs']:2d} refs "
            f"(vs {r['native_refs']} native, {r['amplification_x']:.2f}x)"
        )
    for r in m1["vm_128gib_tlb"]:
        print(
            f"  128 GiB @ {r['page_kib']:4d} KiB: {r['pages']:,} pages, "
            f"PTE={r['leaf_pte_mib']:.2f} MiB, TLB reach={r['tlb_reach_mib']:.2f} MiB"
        )

    m2 = data["model2_apicv_vmexit"]
    print("\n=== MODEL 2: APICV INTERRUPT TAX & PERF KVM STAT ===")
    print(
        f"No APICv @ {m2['intr_per_s']:,} intr/s: {m2['no_apicv_burn_ms_per_s']:.1f} ms/s "
        f"({m2['no_apicv_core_pct']:.1f}% core) vs APICv {m2['apicv_exits_running_vcpu']} exits"
    )
    pk = m2["perf_kvm_stat"]
    print(
        f"perf kvm stat ({pk['total_samples']:,} samples): "
        f"PAUSE={pk['pause_pct']:.2f}%, HLT={pk['hlt_pct']:.2f}%, EPT_VIOLATION={pk['ept_violation_pct']:.2f}%"
    )

    m3 = data["model3_precopy_livemig"]
    print("\n=== MODEL 3: PRE-COPY LIVE MIGRATION CONVERGENCE ===")
    print(
        f"128 GiB @ 25 Gbps: round-1={m3['round1_s']:.2f} s, "
        f"300 ms stop-copy cap={m3['stop_copy_mib']:.1f} MiB ({m3['stop_copy_gib']:.2f} GiB)"
    )
    for s in m3["scenarios"]:
        print(
            f"  {s['label']} (r={s['dirty_link_ratio_pct']:.1f}%): "
            f"rounds 1..5={s['first_5_rounds_gib']} GiB, converges={s['converges']}, "
            f"iters={s['iters_to_stop_cap']}, cum={s['cumulative_xfer_gib']} GiB"
        )
    c2 = m3["case2_redis"]
    print(
        f"Case 2 Redis: dirty={c2['dirty_gbps']:.1f} Gbps / {c2['single_thread_gbps']:.1f} Gbps "
        f"({c2['ratio_pct']:.0f}%), forced 4.6 GiB stop-copy freeze={c2['forced_freeze_s']:.1f} s"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-07 quantitative models.")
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
