#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-15: Kubelet QoS, WorkingSet, Eviction & Container OOM.

Models included (pure Python standard library):
  1. allocatable_workingset_model() -- 128.0 GiB node Allocatable = 128 - 4 - 1 - 4 = 119.0 GiB
                                       (127,775,277,056 B in kubepods.slice/memory.max), plus
                                       WorkingSet = 118 - 14 = 104.0 GiB, available = 24.0 GiB,
                                       margin = +20.0 GiB above 4.0 GiB eviction-hard.
  2. qos_weight_oom_adj_model()     -- OCI quadratic cpu.weight (shares 2 -> 1, 1024 -> 100,
                                       262144 -> 10000) vs KEP-2254 linear (1024 -> 39, 2.5%
                                       share), and Burstable oom_score_adj collapse on 512 GiB
                                       (500 GiB MemTotal) node (4 GiB -> 992, badness 1008 > 1000).
  3. eviction_and_probe_model()     -- 10 s eviction poll vs 80 ms OOM spike (125x), Exit Code
                                       128 + 9 = 137, active_file WorkingSet penalty on 128 GiB
                                       node (+40.0 GiB, 38.5% of 104.0 GiB WS), and Case 3
                                       livenessProbe 15 s + 30 s = 45 s first kill -> 93 s.

All parameters reconcile strictly with book/15-kubelet-qos-eviction.md.
"""

import argparse
import json
import math
import sys


def allocatable_workingset_model():
    """Node Allocatable capacity equation and Kubelet WorkingSet eviction margin."""
    cap_gib = 128.0
    kube_res_gib = 4.0
    sys_res_gib = 1.0
    evict_hard_gib = 4.0
    total_reserved_gib = kube_res_gib + sys_res_gib + evict_hard_gib  # 9.0 GiB
    allocatable_gib = cap_gib - total_reserved_gib  # 119.0 GiB
    allocatable_bytes = int(allocatable_gib * (1024 ** 3))  # 127,775,277,056

    # WorkingSet example (Section 3.2)
    usage_gib = 118.0
    anon_slab_gib = 64.0
    active_file_gib = 40.0
    inactive_file_gib = 14.0
    working_set_gib = usage_gib - inactive_file_gib  # 104.0 GiB
    available_gib = cap_gib - working_set_gib  # 24.0 GiB
    margin_gib = available_gib - evict_hard_gib  # +20.0 GiB

    return {
        "capacity_gib": cap_gib,
        "total_reserved_gib": total_reserved_gib,
        "allocatable_gib": allocatable_gib,
        "allocatable_bytes": allocatable_bytes,
        "workingset_example": {
            "usage_gib": usage_gib,
            "anon_slab_gib": anon_slab_gib,
            "active_file_gib": active_file_gib,
            "inactive_file_gib": inactive_file_gib,
            "working_set_gib": working_set_gib,
            "available_gib": available_gib,
            "evict_hard_gib": evict_hard_gib,
            "margin_gib": margin_gib,
        },
    }


def qos_weight_oom_adj_model():
    """cgroups v2 cpu.weight mapping and 512 GiB node Burstable oom_score_adj collapse."""
    def oci_quadratic_weight(shares):
        l2 = math.log2(shares)
        return math.ceil(10.0 ** ((l2 * l2 + 125.0 * l2) / 612.0 - 7.0 / 34.0))

    def linear_weight(shares):
        return 1 + ((shares - 2) * 9999) // 262142

    weight_rows = []
    for label, shares in [("BestEffort (2)", 2), ("1 Core (1024)", 1024), ("256 Cores (262144)", 262144)]:
        weight_rows.append({
            "label": label,
            "cpu_shares": shares,
            "oci_quadratic_weight": oci_quadratic_weight(shares),
            "kubelet_linear_weight": linear_weight(shares),
        })

    # 100 BestEffort (shared slice weight=1) vs 1-core Guaranteed (linear 39 / quadratic 100)
    be_share_vs_linear_pct = (1.0 / (1.0 + 39.0)) * 100.0  # 2.5%
    be_share_vs_quad_pct = (1.0 / (1.0 + 100.0)) * 100.0  # 0.99%

    # Burstable oom_score_adj on 500 GiB usable MemTotal (512 GiB node)
    mem_total_gib = 500.0

    def burstable_adj(req_gib, total_gib):
        raw = 1000 - math.floor((1000.0 * req_gib) / total_gib)
        return min(max(3, raw), 999)

    oom_rows = []
    for label, req_gib in [
        ("边缘批处理 Burstable (512 MiB)", 0.5),
        ("核心交易微服务 Burstable (4 GiB)", 4.0),
        ("重型中间件 Burstable (32 GiB)", 32.0),
        ("分布式缓存 Burstable (128 GiB)", 128.0),
        ("半机独享 Burstable (250 GiB)", 250.0),
    ]:
        oom_rows.append({
            "label": label,
            "request_gib": req_gib,
            "share_pct": round((req_gib / mem_total_gib) * 100.0, 2),
            "oom_score_adj": burstable_adj(req_gib, mem_total_gib),
        })

    adj_4g_on_512 = burstable_adj(4.0, 512.0)  # 993

    # OOM inversion: 4 GiB core service using 8 GiB RSS vs 512 MiB batch using 512 MiB RSS
    core_eff_badness = burstable_adj(4.0, mem_total_gib) + math.floor(1000.0 * 8.0 / mem_total_gib)  # 992 + 16 = 1008
    batch_eff_badness = burstable_adj(0.5, mem_total_gib) + math.floor(1000.0 * 0.5 / mem_total_gib)  # 999 + 1 = 1000

    return {
        "cpu_weights": weight_rows,
        "besteffort_share_vs_1c_linear_pct": round(be_share_vs_linear_pct, 2),
        "besteffort_share_vs_1c_quad_pct": round(be_share_vs_quad_pct, 2),
        "mem_total_gib": mem_total_gib,
        "burstable_oom_adj": oom_rows,
        "adj_4gib_ideal_512gib": adj_4g_on_512,
        "oom_inversion": {
            "core_4g_at_8g_rss_score": core_eff_badness,
            "batch_512m_at_512m_rss_score": batch_eff_badness,
            "core_killed_before_batch": core_eff_badness > batch_eff_badness,
        },
    }


def eviction_and_probe_model():
    """Eviction poll blindspot, Exit Code 137, active_file WorkingSet penalty & Case 3 probe cascade."""
    poll_s = 10.0
    spike_ms = 80.0
    poll_to_spike_ratio = (poll_s * 1000.0) / spike_ms

    sigkill_exit_code = 128 + 9

    # Section 3.2 & Case 1 (k8s#43916): 128 GiB node WorkingSet includes 40.0 GiB active_file
    node_cap_gib = 128.0
    node_usage_gib = 118.0
    node_anon_slab_gib = 64.0
    node_active_file_gib = 40.0
    node_inactive_file_gib = 14.0
    node_ws_gib = node_usage_gib - node_inactive_file_gib  # 104.0 GiB
    node_avail_with_active_file_gib = node_cap_gib - node_ws_gib  # 24.0 GiB
    node_avail_without_active_file_gib = node_cap_gib - node_anon_slab_gib  # 64.0 GiB
    active_file_share_of_ws_pct = (node_active_file_gib / node_ws_gib) * 100.0

    # Case 3: livenessProbe period=5s * failureThreshold=3 = 15 s -> +30 s grace = 45 s
    c3_probe_trigger_s = 5 * 3
    c3_first_sigkill_s = c3_probe_trigger_s + 30
    c3_full_collapse_s = 93

    return {
        "eviction_poll_s": poll_s,
        "oom_spike_ms": spike_ms,
        "poll_to_spike_x": round(poll_to_spike_ratio, 1),
        "sigkill_exit_code": sigkill_exit_code,
        "active_file_ws_impact": {
            "node_capacity_gib": node_cap_gib,
            "working_set_gib": node_ws_gib,
            "active_file_gib": node_active_file_gib,
            "active_file_share_of_ws_pct": round(active_file_share_of_ws_pct, 1),
            "available_with_active_file_gib": node_avail_with_active_file_gib,
            "available_without_active_file_gib": node_avail_without_active_file_gib,
        },
        "case3_probe_trigger_s": c3_probe_trigger_s,
        "case3_first_sigkill_s": c3_first_sigkill_s,
        "case3_full_collapse_s": c3_full_collapse_s,
    }


def run_all():
    return {
        "model1_allocatable_workingset": allocatable_workingset_model(),
        "model2_qos_weight_oom_adj": qos_weight_oom_adj_model(),
        "model3_eviction_and_probe": eviction_and_probe_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_allocatable_workingset"]
    assert m1["total_reserved_gib"] == 9.0
    assert m1["allocatable_gib"] == 119.0
    assert m1["allocatable_bytes"] == 127_775_277_056
    ws = m1["workingset_example"]
    assert ws["working_set_gib"] == 104.0 and ws["available_gib"] == 24.0 and ws["margin_gib"] == 20.0
    assert ws["anon_slab_gib"] + ws["active_file_gib"] == ws["working_set_gib"]

    m2 = data["model2_qos_weight_oom_adj"]
    wt = {r["cpu_shares"]: r for r in m2["cpu_weights"]}
    assert wt[2]["oci_quadratic_weight"] == 1
    assert wt[1024]["oci_quadratic_weight"] == 100 and wt[1024]["kubelet_linear_weight"] == 39
    assert wt[262144]["oci_quadratic_weight"] == 10000
    assert m2["besteffort_share_vs_1c_linear_pct"] == 2.5
    assert m2["besteffort_share_vs_1c_quad_pct"] < 1.0
    oa = {r["request_gib"]: r["oom_score_adj"] for r in m2["burstable_oom_adj"]}
    assert oa[0.5] == 999 and oa[4.0] == 992 and oa[32.0] == 936 and oa[128.0] == 744 and oa[250.0] == 500
    assert m2["adj_4gib_ideal_512gib"] == 993
    inv = m2["oom_inversion"]
    assert inv["core_4g_at_8g_rss_score"] == 1008 and inv["batch_512m_at_512m_rss_score"] == 1000
    assert inv["core_killed_before_batch"] is True

    m3 = data["model3_eviction_and_probe"]
    assert m3["poll_to_spike_x"] == 125.0 and m3["sigkill_exit_code"] == 137
    af = m3["active_file_ws_impact"]
    assert af["working_set_gib"] == 104.0 and af["active_file_gib"] == 40.0
    assert af["active_file_share_of_ws_pct"] == 38.5
    assert af["available_with_active_file_gib"] == 24.0
    assert af["available_without_active_file_gib"] == 64.0
    assert m3["case3_probe_trigger_s"] == 15 and m3["case3_first_sigkill_s"] == 45
    print("SELFTEST PASS: all 3 SYS-15 models verified.")


def print_text_report(data):
    m1 = data["model1_allocatable_workingset"]
    print("=== MODEL 1: NODE ALLOCATABLE & WORKINGSET ===")
    print(
        f"128 GiB - {m1['total_reserved_gib']:.1f} GiB reserved = {m1['allocatable_gib']:.1f} GiB "
        f"(memory.max={m1['allocatable_bytes']})"
    )
    ws = m1["workingset_example"]
    print(
        f"Usage={ws['usage_gib']:.1f} - inactive_file={ws['inactive_file_gib']:.1f} "
        f"-> WorkingSet={ws['working_set_gib']:.1f} GiB, avail={ws['available_gib']:.1f} GiB, "
        f"margin=+{ws['margin_gib']:.1f} GiB"
    )

    m2 = data["model2_qos_weight_oom_adj"]
    print("\n=== MODEL 2: QOS CPU.WEIGHT & 512 GiB OOM_SCORE_ADJ COLLAPSE ===")
    for r in m2["cpu_weights"]:
        print(f"  {r['label']:20s}: OCI quadratic={r['oci_quadratic_weight']:5d}, linear={r['kubelet_linear_weight']:5d}")
    print(f"100 BestEffort share vs 1-core Guaranteed: {m2['besteffort_share_vs_1c_linear_pct']:.2f}% (linear) / {m2['besteffort_share_vs_1c_quad_pct']:.2f}% (quad)")
    for r in m2["burstable_oom_adj"]:
        print(f"  {r['label']:32s} ({r['share_pct']:5.2f}%): oom_score_adj={r['oom_score_adj']}")
    inv = m2["oom_inversion"]
    print(
        f"OOM inversion: 4G core @8G RSS={inv['core_4g_at_8g_rss_score']} > "
        f"512M batch @512M RSS={inv['batch_512m_at_512m_rss_score']} -> core killed first={inv['core_killed_before_batch']}"
    )

    m3 = data["model3_eviction_and_probe"]
    af = m3["active_file_ws_impact"]
    print("\n=== MODEL 3: EVICTION POLL BLINDSPOT & EXIT 137 CASCADE ===")
    print(
        f"10 s poll vs 80 ms spike ({m3['poll_to_spike_x']:.0f}x) | Exit Code={m3['sigkill_exit_code']} | "
        f"128 GiB active_file={af['active_file_gib']:.1f} GiB ({af['active_file_share_of_ws_pct']:.1f}% of {af['working_set_gib']:.1f} GiB WS, "
        f"avail {af['available_with_active_file_gib']:.1f} vs {af['available_without_active_file_gib']:.1f} GiB) | "
        f"Case 3 probe={m3['case3_probe_trigger_s']}s -> SIGKILL={m3['case3_first_sigkill_s']}s -> collapse={m3['case3_full_collapse_s']}s"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-15 quantitative models.")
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
