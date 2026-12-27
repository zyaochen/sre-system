#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-24: Fleet-Wide Precision Time Sync & Time Ops.

Models included (pure Python standard library):
  1. oscillator_drift_holdover_model() -- Free-running drift across 1 h and 24 h for
                                          server XO (20/50/100 ppm), TCXO (2.0 ppm),
                                          OCXO (0.05 ppm / 50 ppb), CSAC (1 ppb), and
                                          Rubidium MAC (0.01 ppb -> 0.864 us / 24 h);
                                          holdover time for 100 us PTP SLA and relative
                                          drift breach time for distributed leases.
  2. ntp_slew_asymmetry_model()        -- Slew convergence time T = offset / (rate * 1e-6)
                                          comparing adjtime/ntpd (500 ppm), safe prod
                                          chrony (1,000 ppm), Linux chrony default
                                          (83,333.333 ppm -> 12.0 s/s), and Linux kernel
                                          cap (100,000 ppm -> 10.0 s/s); route asymmetry
                                          bias epsilon = (d_fwd - d_rev)/2 <= RTT/2; and
                                          NTP multi-source falseticker quorum sizing.
  3. ptp_error_budget_model()          -- End-to-end synchronization error budget comparing
                                          SW NTP (450.10 us), Cloud Virtual PHC / ENA
                                          (15.00 us), NIC PTP over non-PTP switches
                                          (45.39 us), and full HW PTP BC/TC + NIC PHC +
                                          phc2sys (0.57 us = 570 ns; PHC-only 320 ns),
                                          plus TrueTime-style 2*epsilon commit-wait cost.
  4. leap_smear_split_brain_model()    -- Positive 1 s leap second handling comparing
                                          instant step (-1,000 ms), 24 h centered linear
                                          smear (-11.574 ppm), 12 h linear (-23.148 ppm),
                                          24 h centered cosine smear (peak -18.181 ppm),
                                          and mixed-fleet relative skew (500.0 ms peak
                                          divergence across smeared vs unsmeared pools).

All parameters reconcile strictly with book/24-fleet-time-sync-ptp-chrony-dst.md.
"""

import argparse
import json
import math
import sys


def oscillator_drift_holdover_model():
    """Oscillator free-running drift (1 h / 24 h), 100 us holdover, and lease breach time."""
    oscillators = [
        ("老化/高温主板 XO", 100.0),
        ("常规服务器主板 XO", 50.0),
        ("优质常温主板 XO", 20.0),
        ("温补晶振 TCXO", 2.0),
        ("机房恒温晶振 OCXO (50 ppb)", 0.05),
        ("芯片级原子钟 CSAC (1 ppb)", 0.001),
        ("微型铷原子钟 MAC (0.01 ppb)", 0.00001),
    ]
    rows = []
    for label, ppm in oscillators:
        rate = ppm * 1e-6
        drift_1h_us = rate * 3600.0 * 1e6
        drift_24h_us = rate * 86400.0 * 1e6
        holdover_100us_s = 100e-6 / rate
        holdover_1us_s = 1e-6 / rate
        rows.append({
            "label": label,
            "ppm": ppm,
            "drift_1h_us": round(drift_1h_us, 3),
            "drift_1h_ms": round(drift_1h_us / 1000.0, 6),
            "drift_24h_us": round(drift_24h_us, 3),
            "drift_24h_ms": round(drift_24h_us / 1000.0, 6),
            "holdover_100us_s": round(holdover_100us_s, 1),
            "holdover_100us_h": round(holdover_100us_s / 3600.0, 2),
            "holdover_1us_h": round(holdover_1us_s / 3600.0, 2),
        })

    # Worst-case opposite-sign relative drift between two isolated 50 ppm hosts (100 ppm relative)
    rel_ppm = 100.0
    rel_rate = rel_ppm * 1e-6
    lease_budgets = []
    for label, budget_ms in [
        ("分布式事务不确定性上限 (10 ms)", 10.0),
        ("短租约安全保护带 (500 ms)", 500.0),
        ("共识选主/租约容限 (5,000 ms)", 5000.0),
    ]:
        t_breach_s = (budget_ms / 1000.0) / rel_rate
        lease_budgets.append({
            "label": label,
            "budget_ms": budget_ms,
            "t_breach_s": round(t_breach_s, 1),
            "t_breach_min": round(t_breach_s / 60.0, 2),
            "t_breach_h": round(t_breach_s / 3600.0, 2),
        })

    return {
        "oscillators": rows,
        "opposite_xo_rel_ppm": rel_ppm,
        "lease_breach_scenarios": lease_budgets,
    }


def ntp_slew_asymmetry_model():
    """Chrony/NTP slew convergence, asymmetric route error bound, and source quorum."""
    slew_modes = [
        ("传统 adjtime / ntpd (500 ppm)", 500.0),
        ("生产保守限速 chrony (1,000 ppm)", 1000.0),
        ("Linux chrony 默认值 (83,333.333 ppm)", 1000000.0 / 12.0),
        ("Linux 内核调频硬上限 (100,000 ppm)", 100000.0),
    ]
    offsets_ms = [100.0, 500.0, 1000.0]
    slew_rows = []
    for label, ppm in slew_modes:
        rate = ppm * 1e-6
        times = {}
        for off in offsets_ms:
            sec = (off / 1000.0) / rate
            times[f"{int(off)}ms_s"] = round(sec, 2)
        slew_rows.append({
            "label": label,
            "slew_ppm": round(ppm, 3),
            "slew_pct": round(ppm / 10000.0, 3),
            "times": times,
        })

    asymmetry_cases = []
    for label, d_fwd_ms, d_rev_ms in [
        ("同机房对称链路", 0.20, 0.20),
        ("同机房单向排队抖动", 0.20, 1.20),
        ("跨 AZ 非对称 ECMP", 1.00, 3.00),
        ("跨地域公网非对称路由", 15.0, 45.0),
    ]:
        rtt_ms = d_fwd_ms + d_rev_ms
        bias_ms = (d_fwd_ms - d_rev_ms) / 2.0
        max_bound_ms = rtt_ms / 2.0
        asymmetry_cases.append({
            "label": label,
            "d_fwd_ms": d_fwd_ms,
            "d_rev_ms": d_rev_ms,
            "rtt_ms": round(rtt_ms, 2),
            "bias_ms": round(bias_ms, 2),
            "abs_bias_ms": round(abs(bias_ms), 2),
            "worst_bound_ms": round(max_bound_ms, 2),
        })

    # Quorum sizing under Marzullo / NTP selection (tolerate f falsetickers + m offline)
    quorum_rows = [
        {"sources": 1, "falsetickers_tolerated": 0, "offline_plus_1_false": False, "verdict": "单点盲信，漂移无法察觉"},
        {"sources": 2, "falsetickers_tolerated": 0, "offline_plus_1_false": False, "verdict": "分歧即脑裂，无法裁决真伪"},
        {"sources": 3, "falsetickers_tolerated": 1, "offline_plus_1_false": False, "verdict": "全在线可踢 1 错源；若 1 台维护则退化为 2 台脑裂"},
        {"sources": 4, "falsetickers_tolerated": 1, "offline_plus_1_false": True, "verdict": "推荐底线：1 台离线时仍剩 3 台可踢 1 错源"},
        {"sources": 5, "falsetickers_tolerated": 2, "offline_plus_1_false": True, "verdict": "高可用标准：配合 minsources 3 容忍双异常"},
    ]

    return {
        "slew_modes": slew_rows,
        "asymmetry_cases": asymmetry_cases,
        "quorum_sizing": quorum_rows,
    }


def ptp_error_budget_model():
    """End-to-end error budget decomposition (us) and TrueTime 2*epsilon commit-wait."""
    architectures = [
        {
            "label": "机房软件 NTP (4 跳普通交换机)",
            "gm_us": 0.05,
            "switch_queue_us": 250.0,
            "cable_asym_us": 0.05,
            "nic_ts_us": 120.0,
            "os_servo_us": 80.0,
        },
        {
            "label": "网卡硬件 PTP + 普通非 PTP 交换机 (4 跳)",
            "gm_us": 0.05,
            "switch_queue_us": 45.0,
            "cable_asym_us": 0.05,
            "nic_ts_us": 0.04,
            "os_servo_us": 0.25,
        },
        {
            "label": "公有云虚拟 PHC (ENA /dev/ptp0)",
            "gm_us": 1.0,
            "switch_queue_us": 0.0,
            "cable_asym_us": 0.0,
            "nic_ts_us": 8.0,
            "os_servo_us": 6.0,
        },
        {
            "label": "全链路硬件 PTP (GM + 4 跳 BC/TC + PHC + phc2sys)",
            "gm_us": 0.03,
            "switch_queue_us": 0.20,
            "cable_asym_us": 0.05,
            "nic_ts_us": 0.04,
            "os_servo_us": 0.25,
        },
    ]

    rows = []
    for a in architectures:
        worst_sum_us = (
            a["gm_us"]
            + a["switch_queue_us"]
            + a["cable_asym_us"]
            + a["nic_ts_us"]
            + a["os_servo_us"]
        )
        rss_us = math.sqrt(
            a["gm_us"] ** 2
            + a["switch_queue_us"] ** 2
            + a["cable_asym_us"] ** 2
            + a["nic_ts_us"] ** 2
            + a["os_servo_us"] ** 2
        )
        phc_only_us = worst_sum_us - a["os_servo_us"]
        commit_wait_2eps_us = 2.0 * worst_sum_us
        rows.append({
            **a,
            "worst_bound_us": round(worst_sum_us, 2),
            "rss_us": round(rss_us, 2),
            "phc_only_us": round(phc_only_us, 2),
            "commit_wait_2eps_us": round(commit_wait_2eps_us, 2),
        })

    ntp_bound = rows[0]["worst_bound_us"]
    nonptp_sw_bound = rows[1]["worst_bound_us"]
    vphc_bound = rows[2]["worst_bound_us"]
    full_ptp_bound = rows[3]["worst_bound_us"]

    return {
        "architectures": rows,
        "full_ptp_vs_ntp_gain_x": round(ntp_bound / full_ptp_bound, 1),
        "full_ptp_vs_nonptp_sw_gain_x": round(nonptp_sw_bound / full_ptp_bound, 1),
        "vphc_vs_ntp_gain_x": round(ntp_bound / vphc_bound, 1),
    }


def leap_smear_split_brain_model():
    """Positive +1 s leap second smear frequency shift and mixed-fleet divergence."""
    leap_s = 1.0
    w_24h_s = 86400.0
    w_12h_s = 43200.0

    lin_24h_ppm = (leap_s / w_24h_s) * 1e6  # 11.574 ppm
    lin_12h_ppm = (leap_s / w_12h_s) * 1e6  # 23.148 ppm
    # Centered cosine smear s(t) = 0.5*(1 - cos(pi*(t + W/2)/W)), max slope at t=0 is pi/(2*W)
    cos_24h_peak_ppm = (math.pi / (2.0 * w_24h_s)) * 1e6  # 18.181 ppm
    cos_vs_lin_ratio = math.pi / 2.0  # 1.571x

    policies = [
        {
            "label": "UTC 硬回拨 (step / system)",
            "window_h": 0.0,
            "peak_freq_ppm": 0.0,
            "peak_utc_offset_ms": 0.0,
            "midnight_step_ms": -1000.0,
        },
        {
            "label": "24 h 居中线性 Smear (Google / AWS)",
            "window_h": 24.0,
            "peak_freq_ppm": round(lin_24h_ppm, 3),
            "peak_utc_offset_ms": 500.0,
            "midnight_step_ms": 0.0,
        },
        {
            "label": "24 h 居中余弦 Smear",
            "window_h": 24.0,
            "peak_freq_ppm": round(cos_24h_peak_ppm, 3),
            "peak_utc_offset_ms": 500.0,
            "midnight_step_ms": 0.0,
        },
        {
            "label": "12 h 居中线性 Smear",
            "window_h": 12.0,
            "peak_freq_ppm": round(lin_12h_ppm, 3),
            "peak_utc_offset_ms": 500.0,
            "midnight_step_ms": 0.0,
        },
        {
            "label": "午夜后 12 h 拖尾 Smear (trailing)",
            "window_h": 12.0,
            "peak_freq_ppm": round(lin_12h_ppm, 3),
            "peak_utc_offset_ms": 1000.0,
            "midnight_step_ms": 0.0,
        },
    ]

    # Sample timeline around midnight UTC (hours from T=0: -12, -6, -3, 0-, 0+, +3, +6, +12)
    timeline = []
    for h_label, h, after_midnight in [
        ("-12 h", -12.0, False),
        ("-6 h", -6.0, False),
        ("-3 h", -3.0, False),
        ("00:00-", 0.0, False),
        ("00:00+", 0.0, True),
        ("+3 h", 3.0, True),
        ("+6 h", 6.0, True),
        ("+12 h", 12.0, True),
    ]:
        t_s = h * 3600.0
        # 24 h centered linear smear relative to true UTC:
        # before midnight: -1000 * (t + 12h)/24h; after midnight UTC jumps back 1s so smear is ahead by +1000 - 1000*(t+12h)/24h
        frac = (t_s + w_24h_s / 2.0) / w_24h_s
        lin24_vs_utc_ms = (-1000.0 * frac) if not after_midnight else (1000.0 * (1.0 - frac))
        # 24 h centered cosine smear relative to true UTC:
        cos_frac = 0.5 * (1.0 - math.cos(math.pi * frac))
        cos24_vs_utc_ms = (-1000.0 * cos_frac) if not after_midnight else (1000.0 * (1.0 - cos_frac))
        # Post-midnight 12 h trailing smear relative to true UTC:
        if not after_midnight:
            trail12_vs_utc_ms = 0.0
        else:
            trail12_vs_utc_ms = max(0.0, 1000.0 * (1.0 - t_s / w_12h_s))
        # Mixed-fleet relative divergence between 24 h centered linear and UTC step (step = 0 ms)
        mixed_lin_vs_step_ms = abs(lin24_vs_utc_ms)
        mixed_lin_vs_trail12_ms = abs(lin24_vs_utc_ms - trail12_vs_utc_ms)
        timeline.append({
            "time": h_label,
            "lin24_vs_utc_ms": round(lin24_vs_utc_ms, 1),
            "cos24_vs_utc_ms": round(cos24_vs_utc_ms, 1),
            "trail12_vs_utc_ms": round(trail12_vs_utc_ms, 1),
            "mixed_lin_vs_step_ms": round(mixed_lin_vs_step_ms, 1),
            "mixed_lin_vs_trail12_ms": round(mixed_lin_vs_trail12_ms, 1),
        })

    return {
        "leap_s": leap_s,
        "lin_24h_ppm": round(lin_24h_ppm, 3),
        "lin_12h_ppm": round(lin_12h_ppm, 3),
        "cos_24h_peak_ppm": round(cos_24h_peak_ppm, 3),
        "cos_vs_lin_ratio": round(cos_vs_lin_ratio, 3),
        "max_mixed_lin_vs_step_ms": 500.0,
        "max_mixed_trail_vs_step_ms": 1000.0,
        "policies": policies,
        "timeline": timeline,
    }


def run_all():
    return {
        "model1_oscillator_drift_holdover": oscillator_drift_holdover_model(),
        "model2_ntp_slew_asymmetry": ntp_slew_asymmetry_model(),
        "model3_ptp_error_budget": ptp_error_budget_model(),
        "model4_leap_smear_split_brain": leap_smear_split_brain_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_oscillator_drift_holdover"]
    osc = {o["ppm"]: o for o in m1["oscillators"]}
    assert osc[50.0]["drift_1h_ms"] == 180.0 and osc[50.0]["drift_24h_ms"] == 4320.0
    assert osc[100.0]["drift_1h_ms"] == 360.0 and osc[100.0]["drift_24h_ms"] == 8640.0
    assert osc[20.0]["drift_1h_ms"] == 72.0 and osc[20.0]["drift_24h_ms"] == 1728.0
    assert osc[2.0]["drift_24h_ms"] == 172.8
    assert osc[0.05]["drift_24h_us"] == 4320.0 and osc[0.05]["holdover_100us_s"] == 2000.0
    assert osc[0.001]["drift_24h_us"] == 86.4 and osc[0.001]["holdover_100us_h"] == 27.78
    assert osc[0.00001]["drift_24h_us"] == 0.864 and osc[0.00001]["holdover_1us_h"] == 27.78
    lb = {r["budget_ms"]: r for r in m1["lease_breach_scenarios"]}
    assert lb[10.0]["t_breach_s"] == 100.0
    assert lb[500.0]["t_breach_s"] == 5000.0 and lb[500.0]["t_breach_h"] == 1.39
    assert lb[5000.0]["t_breach_h"] == 13.89

    m2 = data["model2_ntp_slew_asymmetry"]
    sm = {r["slew_ppm"]: r for r in m2["slew_modes"]}
    assert sm[500.0]["times"]["1000ms_s"] == 2000.0
    assert sm[1000.0]["times"]["1000ms_s"] == 1000.0
    assert sm[83333.333]["times"]["1000ms_s"] == 12.0
    assert sm[100000.0]["times"]["1000ms_s"] == 10.0
    ac = {r["label"]: r for r in m2["asymmetry_cases"]}
    assert ac["同机房单向排队抖动"]["abs_bias_ms"] == 0.5 and ac["同机房单向排队抖动"]["worst_bound_ms"] == 0.7
    assert ac["跨 AZ 非对称 ECMP"]["abs_bias_ms"] == 1.0 and ac["跨 AZ 非对称 ECMP"]["worst_bound_ms"] == 2.0
    assert ac["跨地域公网非对称路由"]["abs_bias_ms"] == 15.0 and ac["跨地域公网非对称路由"]["worst_bound_ms"] == 30.0

    m3 = data["model3_ptp_error_budget"]
    ar = {r["label"]: r for r in m3["architectures"]}
    assert ar["机房软件 NTP (4 跳普通交换机)"]["worst_bound_us"] == 450.1
    assert ar["网卡硬件 PTP + 普通非 PTP 交换机 (4 跳)"]["worst_bound_us"] == 45.39
    assert ar["公有云虚拟 PHC (ENA /dev/ptp0)"]["worst_bound_us"] == 15.0
    assert ar["全链路硬件 PTP (GM + 4 跳 BC/TC + PHC + phc2sys)"]["worst_bound_us"] == 0.57
    assert ar["全链路硬件 PTP (GM + 4 跳 BC/TC + PHC + phc2sys)"]["phc_only_us"] == 0.32
    assert m3["full_ptp_vs_ntp_gain_x"] == 789.6
    assert m3["full_ptp_vs_nonptp_sw_gain_x"] == 79.6
    assert m3["vphc_vs_ntp_gain_x"] == 30.0

    m4 = data["model4_leap_smear_split_brain"]
    assert m4["lin_24h_ppm"] == 11.574
    assert m4["lin_12h_ppm"] == 23.148
    assert m4["cos_24h_peak_ppm"] == 18.181
    assert m4["cos_vs_lin_ratio"] == 1.571
    tl = {r["time"]: r for r in m4["timeline"]}
    assert tl["00:00-"]["lin24_vs_utc_ms"] == -500.0 and tl["00:00+"]["lin24_vs_utc_ms"] == 500.0
    assert tl["00:00+"]["trail12_vs_utc_ms"] == 1000.0
    assert tl["00:00+"]["mixed_lin_vs_step_ms"] == 500.0

    print("SELFTEST PASS: all 4 SYS-24 models verified.")


def print_text_report(data):
    m1 = data["model1_oscillator_drift_holdover"]
    print("=== MODEL 1: OSCILLATOR DRIFT, HOLDOVER & LEASE BREACH ===")
    for o in m1["oscillators"]:
        print(
            f"  {o['label']} ({o['ppm']} ppm): 1h={o['drift_1h_us']:.3f} us "
            f"({o['drift_1h_ms']:.4f} ms), 24h={o['drift_24h_us']:.3f} us "
            f"({o['drift_24h_ms']:.4f} ms), 100us-holdover={o['holdover_100us_s']:.1f} s "
            f"({o['holdover_100us_h']:.2f} h)"
        )
    print(f"Opposite-sign XO relative drift ({m1['opposite_xo_rel_ppm']:.0f} ppm):")
    for r in m1["lease_breach_scenarios"]:
        print(
            f"  {r['label']}: breach in {r['t_breach_s']:.1f} s "
            f"({r['t_breach_min']:.2f} min / {r['t_breach_h']:.2f} h)"
        )

    m2 = data["model2_ntp_slew_asymmetry"]
    print("\n=== MODEL 2: NTP/CHRONY SLEW CONVERGENCE & ROUTE ASYMMETRY ===")
    for s in m2["slew_modes"]:
        t = s["times"]
        print(
            f"  {s['label']}: 100ms->{t['100ms_s']:.2f} s, "
            f"500ms->{t['500ms_s']:.2f} s, 1000ms->{t['1000ms_s']:.2f} s"
        )
    print("Route asymmetry systematic offset (epsilon = (d_fwd - d_rev)/2 <= RTT/2):")
    for a in m2["asymmetry_cases"]:
        print(
            f"  {a['label']}: fwd={a['d_fwd_ms']} ms, rev={a['d_rev_ms']} ms, "
            f"RTT={a['rtt_ms']} ms -> bias={a['bias_ms']:+.2f} ms (bound +/-{a['worst_bound_ms']:.2f} ms)"
        )

    m3 = data["model3_ptp_error_budget"]
    print("\n=== MODEL 3: END-TO-END SYNC ERROR BUDGET & 2*EPSILON COMMIT WAIT ===")
    for a in m3["architectures"]:
        print(
            f"  {a['label']}: worst={a['worst_bound_us']:.2f} us (RSS={a['rss_us']:.2f} us, "
            f"PHC-only={a['phc_only_us']:.2f} us), 2*eps={a['commit_wait_2eps_us']:.2f} us"
        )
    print(
        f"Tightening gain: Full PTP vs SW NTP = {m3['full_ptp_vs_ntp_gain_x']}x | "
        f"Full PTP vs non-PTP switch = {m3['full_ptp_vs_nonptp_sw_gain_x']}x | "
        f"vPHC vs SW NTP = {m3['vphc_vs_ntp_gain_x']}x"
    )

    m4 = data["model4_leap_smear_split_brain"]
    print("\n=== MODEL 4: LEAP SECOND SMEARING & MIXED-FLEET SPLIT BRAIN ===")
    print(
        f"24h linear={m4['lin_24h_ppm']} ppm, 12h linear={m4['lin_12h_ppm']} ppm, "
        f"24h cosine peak={m4['cos_24h_peak_ppm']} ppm ({m4['cos_vs_lin_ratio']}x linear)"
    )
    for row in m4["timeline"]:
        print(
            f"  T={row['time']:>6s}: lin24={row['lin24_vs_utc_ms']:+6.1f} ms, "
            f"cos24={row['cos24_vs_utc_ms']:+6.1f} ms, trail12={row['trail12_vs_utc_ms']:+6.1f} ms, "
            f"|lin24-step|={row['mixed_lin_vs_step_ms']:5.1f} ms"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-24 quantitative models.")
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
