#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-14: Kubernetes Scheduler, Trimaran, NUMA/NRT & Gang Scheduling.

Models included (pure Python standard library):
  1. scheduler_sampling_affinity_model() -- Adaptive percentageOfNodesToScore = max(5, 50 - floor(N/125))
                                            across 500/1,000/2,500/5,000 nodes (46%/42%/30%/10%),
                                            plus 3,000-pod rollout duration at 5 pods/s (10.0 min) vs
                                            155 pods/s (19.4 s, 31x faster).
  2. trimaran_risk_balancing_model()     -- LoadVariationRiskBalancing S_risk = clip((1 - (mu+k*sigma)/2)*100)
                                            comparing steady node (mu=50%, sigma=2% -> 74.0) vs spiky
                                            node (mu=50%, sigma=30% -> 60.0), plus LeastAllocated vs MostAllocated.
  3. numa_nrt_and_gang_model()           -- Dual-socket NUMA split-resource blind-scheduling loop
                                            (Node0 4C+1GPU / Node1 20C+0GPU; Case 2 25-30 pods/s * 15 min
                                            = 22.5k-27k Failed pods > PodGC 12,500), and Gang deadlock
                                            (two 8-GPU jobs holding 4/8 each -> 0% effective throughput).

All parameters reconcile strictly with book/14-k8s-scheduler-numa.md.
"""

import argparse
import json
import sys


def scheduler_sampling_affinity_model():
    """Adaptive percentageOfNodesToScore sampling and PodAntiAffinity degradation."""
    rows = []
    for n in [500, 1000, 2500, 5000]:
        pct = max(5, 50 - (n // 125))
        sampled = max(100, int(n * pct / 100))
        rows.append({
            "nodes": n,
            "adaptive_pct": pct,
            "sampled_nodes": sampled,
        })

    manual_5pct_5000 = int(5000 * 5 / 100)  # 250

    # 3,000-pod scale-out at 5,000 nodes: 155 pods/s vs 5 pods/s
    pods_burst = 3_000
    rate_spread = 155.0
    rate_antiaffinity = 5.0
    time_spread_s = pods_burst / rate_spread
    time_antiaffinity_s = pods_burst / rate_antiaffinity

    return {
        "sampling_table": rows,
        "manual_5pct_at_5000_nodes": manual_5pct_5000,
        "scale_3000_pods": {
            "spread_pods_s": rate_spread,
            "antiaffinity_pods_s": rate_antiaffinity,
            "degradation_x": round(rate_spread / rate_antiaffinity, 1),
            "spread_time_s": round(time_spread_s, 1),
            "antiaffinity_time_min": round(time_antiaffinity_s / 60.0, 1),
        },
    }


def trimaran_risk_balancing_model():
    """Trimaran LoadVariationRiskBalancing and native Least/MostAllocated scores."""
    k = 1.0
    nodes = [
        ("稳态节点 (mu=50%, sigma=2%)", 50.0, 2.0),
        ("脉冲节点 (mu=50%, sigma=30%)", 50.0, 30.0),
    ]
    risk_rows = []
    for label, mu_pct, sigma_pct in nodes:
        r_n = (mu_pct + k * sigma_pct) / 100.0
        score = max(0.0, min(100.0, (1.0 - r_n / 2.0) * 100.0))
        risk_rows.append({
            "label": label,
            "mu_pct": mu_pct,
            "sigma_pct": sigma_pct,
            "risk_r": round(r_n, 2),
            "score": round(score, 1),
        })

    # Native static scoring comparison at 35% vs 85% requested
    static_rows = []
    for req_pct in [35.0, 85.0]:
        static_rows.append({
            "requested_pct": req_pct,
            "least_allocated_score": round(100.0 - req_pct, 1),
            "most_allocated_score": round(req_pct, 1),
        })

    return {
        "k": k,
        "risk_balancing": risk_rows,
        "score_advantage_steady": round(risk_rows[0]["score"] - risk_rows[1]["score"], 1),
        "static_scoring": static_rows,
    }


def numa_nrt_and_gang_model():
    """NUMA split-resource TopologyAffinityError storm and Gang scheduling deadlock."""
    # Section 3.3 NRT example: Node0 (4C, 1GPU) + Node1 (20C, 0GPU), Pod needs (8C, 1GPU)
    n0_cpu, n0_gpu = 4, 1
    n1_cpu, n1_gpu = 20, 0
    pod_cpu, pod_gpu = 8, 1
    flat_fit = (n0_cpu + n1_cpu >= pod_cpu) and (n0_gpu + n1_gpu >= pod_gpu)
    # TopologyHint bitmasks: bit0=Node0 (0b01), bit1=Node1 (0b10)
    cpu_mask = (0b01 if n0_cpu >= pod_cpu else 0) | (0b10 if n1_cpu >= pod_cpu else 0)
    gpu_mask = (0b01 if n0_gpu >= pod_gpu else 0) | (0b10 if n1_gpu >= pod_gpu else 0)
    single_numa_intersection = cpu_mask & gpu_mask

    # Case 2 storm: 25-30 pods/s for 15 min vs PodGC 12,500
    storm_min_pods = 25 * 15 * 60  # 22,500
    storm_max_pods = 30 * 15 * 60  # 27,000
    pod_gc_default = 12_500

    # Gang scheduling deadlock: 8 free GPUs, two 8-GPU jobs holding 4 each
    free_gpus = 8
    job_need = 8
    naive_held_each = free_gpus // 2
    naive_useful_pct = 0.0 if naive_held_each < job_need else 100.0
    gang_useful_pct = 100.0

    return {
        "nrt_example": {
            "aggregate_cpu": n0_cpu + n1_cpu,
            "aggregate_gpu": n0_gpu + n1_gpu,
            "flat_fit_passes": flat_fit,
            "cpu_hint_mask": f"{cpu_mask:02b}",
            "gpu_hint_mask": f"{gpu_mask:02b}",
            "single_numa_intersection": f"{single_numa_intersection:02b}",
            "admitted_single_numa": single_numa_intersection != 0,
        },
        "case2_storm": {
            "failed_pods_15m_min": storm_min_pods,
            "failed_pods_15m_max": storm_max_pods,
            "pod_gc_default_threshold": pod_gc_default,
            "exceeds_pod_gc": storm_min_pods > pod_gc_default,
        },
        "gang_deadlock": {
            "free_gpus": free_gpus,
            "job_min_member": job_need,
            "naive_held_per_job": naive_held_each,
            "naive_effective_output_pct": naive_useful_pct,
            "gang_effective_output_pct": gang_useful_pct,
        },
    }


def run_all():
    return {
        "model1_sampling_and_affinity": scheduler_sampling_affinity_model(),
        "model2_trimaran_risk": trimaran_risk_balancing_model(),
        "model3_numa_nrt_and_gang": numa_nrt_and_gang_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_sampling_and_affinity"]
    tb = {r["nodes"]: r for r in m1["sampling_table"]}
    assert tb[500]["adaptive_pct"] == 46 and tb[500]["sampled_nodes"] == 230
    assert tb[2500]["adaptive_pct"] == 30 and tb[2500]["sampled_nodes"] == 750
    assert tb[5000]["adaptive_pct"] == 10 and tb[5000]["sampled_nodes"] == 500
    assert m1["manual_5pct_at_5000_nodes"] == 250
    sc = m1["scale_3000_pods"]
    assert sc["degradation_x"] == 31.0
    assert sc["antiaffinity_time_min"] == 10.0 and sc["spread_time_s"] == 19.4

    m2 = data["model2_trimaran_risk"]
    assert m2["risk_balancing"][0]["score"] == 74.0
    assert m2["risk_balancing"][1]["score"] == 60.0
    assert m2["score_advantage_steady"] == 14.0

    m3 = data["model3_numa_nrt_and_gang"]
    nrt = m3["nrt_example"]
    assert nrt["flat_fit_passes"] is True
    assert nrt["cpu_hint_mask"] == "10" and nrt["gpu_hint_mask"] == "01"
    assert nrt["single_numa_intersection"] == "00" and nrt["admitted_single_numa"] is False
    assert m3["case2_storm"]["failed_pods_15m_min"] == 22_500
    assert m3["case2_storm"]["failed_pods_15m_max"] == 27_000
    assert m3["case2_storm"]["exceeds_pod_gc"] is True
    assert m3["gang_deadlock"]["naive_effective_output_pct"] == 0.0
    print("SELFTEST PASS: all 3 SYS-14 models verified.")


def print_text_report(data):
    m1 = data["model1_sampling_and_affinity"]
    print("=== MODEL 1: ADAPTIVE SAMPLING & PODANTIAFFINITY DEGRADATION ===")
    for r in m1["sampling_table"]:
        print(f"  N={r['nodes']:4d} nodes -> sample {r['adaptive_pct']:2d}% ({r['sampled_nodes']:3d} feasible nodes)")
    sc = m1["scale_3000_pods"]
    print(
        f"3,000-pod rollout @5,000 nodes: TopologySpread ({sc['spread_pods_s']:.0f}/s) = {sc['spread_time_s']:.1f} s "
        f"vs PodAntiAffinity ({sc['antiaffinity_pods_s']:.0f}/s) = {sc['antiaffinity_time_min']:.1f} min ({sc['degradation_x']:.1f}x slower)"
    )

    m2 = data["model2_trimaran_risk"]
    print("\n=== MODEL 2: TRIMARAN LOAD VARIATION RISK BALANCING ===")
    for r in m2["risk_balancing"]:
        print(f"  {r['label']}: R={r['risk_r']:.2f} -> score={r['score']:.1f}")
    print(f"Steady-node score advantage: +{m2['score_advantage_steady']:.1f} pts")

    m3 = data["model3_numa_nrt_and_gang"]
    print("\n=== MODEL 3: NUMA/NRT BITMASK & GANG DEADLOCK ===")
    nrt = m3["nrt_example"]
    print(
        f"Flat aggregate={nrt['aggregate_cpu']}C/{nrt['aggregate_gpu']}GPU (flat_fit={nrt['flat_fit_passes']}), "
        f"CPU mask={nrt['cpu_hint_mask']} & GPU mask={nrt['gpu_hint_mask']} = {nrt['single_numa_intersection']} "
        f"(admitted={nrt['admitted_single_numa']})"
    )
    st = m3["case2_storm"]
    print(f"Case 2 15-min storm: {st['failed_pods_15m_min']:,}-{st['failed_pods_15m_max']:,} Failed pods (PodGC={st['pod_gc_default_threshold']:,})")
    gd = m3["gang_deadlock"]
    print(f"Gang deadlock: two {gd['job_min_member']}-GPU jobs hold {gd['naive_held_per_job']} each -> {gd['naive_effective_output_pct']:.0f}% output")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-14 quantitative models.")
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
