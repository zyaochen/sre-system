#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-23: Fleet-Wide OS & Major Kernel Upgrades.

Models included (pure Python standard library):
  1. fleet_rollout_velocity_model()   -- 10,000 hosts across 4 AZs (2,500/AZ); phased canary
                                         waves (1 -> 10 -> 100 -> 500 -> 1,000 = 1,611 hosts,
                                         5.0 days soak) + steady-state rollout of remaining
                                         8,389 hosts under PDB (5% = 125/AZ) and AZ headroom
                                         (8% = 200/AZ) caps. Compares cold BIOS/POST reboot
                                         (330 s, range 240-420 s; 600 s offline) vs kexec
                                         (25 s, range 15-35 s; 295 s offline) vs stateful
                                         storage/DB pool (1,800 s drain+catchup) under an
                                         8.0 h/day maintenance window.
  2. kvm_live_migration_model()       -- Pre-copy dirty-page convergence T_mig = M / (B - R)
                                         for a 128 GiB VM over B = 2.0 GiB/s migration link
                                         across R_dirty = 0.2 / 0.8 / 1.5 / 1.8 / 2.2 GiB/s,
                                         300 ms stop-and-copy bound (0.60 GiB), 40% auto-
                                         converge throttle recovery (188.2 s), and single-
                                         round pre-copy + post-copy switchover (64.0 s).
  3. ab_rollback_blast_radius_model() -- In-place pkg upgrade + manual/PXE rescue (45 min) vs
                                         grub-reboot/bootctl + BMC watchdog (540 s = 9.0 min,
                                         kernel-only) vs A/B immutable rootfs + boot counting
                                         + BMC watchdog (540 s = 9.0 min, 0% userspace drift);
                                         unstratified 1,000-host batch (200 vulnerable NIC-fw
                                         hosts = 8.0% of an AZ) vs SKU-stratified canary +
                                         2% halt gate (bounded to 1-2 hosts, 100x reduction).
  4. canary_soak_detection_model()    -- Two-sample z-test power (alpha=0.01, power=0.90,
                                         sigma=3.0 ms, +1.5 ms = +7.5% P99 shift -> n=105/arm;
                                         n=10 only catches >= +4.84 ms = +24.2%, n=100 catches
                                         >= +1.53 ms = +7.7%) and Poisson rare-Oops detection
                                         (lambda=0.002/host-h -> 4.7% at 24 h, 38.1% at 240 h,
                                         99.2% at 2,400 h; E_95 = 1,498 host-hours).

All parameters reconcile strictly with book/23-fleet-kernel-os-upgrades.md.
"""

import argparse
import json
import math
import sys


def fleet_rollout_velocity_model():
    """10,000-host fleet upgrade velocity under PDB, AZ headroom, reboot mode, and soak gates."""
    fleet_hosts = 10_000
    num_az = 4
    hosts_per_az = fleet_hosts // num_az  # 2,500

    az_headroom_pct = 8.0
    az_headroom_hosts = int(hosts_per_az * az_headroom_pct / 100.0)  # 200
    pdb_max_unavail_pct = 5.0
    pdb_cap_per_az = int(hosts_per_az * pdb_max_unavail_pct / 100.0)  # 125
    effective_cap_per_az = min(az_headroom_hosts, pdb_cap_per_az)  # 125

    # Staged canary waves: 1 -> 10 -> 100 (1% fleet) -> 500 (5% fleet) -> 1,000 (10% fleet)
    canary_waves = [
        {"wave": "Wave 0 (单机探针)", "hosts": 1, "az_scope": "单 AZ", "soak_h": 24.0},
        {"wave": "Wave 1 (10 台 SKU 采样)", "hosts": 10, "az_scope": "单 AZ", "soak_h": 24.0},
        {"wave": "Wave 2 (100 台 / 全网 1%)", "hosts": 100, "az_scope": "4 AZ×25", "soak_h": 24.0},
        {"wave": "Wave 3 (500 台 / 全网 5%)", "hosts": 500, "az_scope": "4 AZ×125", "soak_h": 24.0},
        {"wave": "Wave 4 (1,000 台 / 全网 10%)", "hosts": 1_000, "az_scope": "4 AZ×250(分两批)", "soak_h": 24.0},
    ]
    canary_hosts = sum(w["hosts"] for w in canary_waves)  # 1,611
    canary_soak_h = sum(w["soak_h"] for w in canary_waves)  # 120.0 h
    canary_soak_days = canary_soak_h / 24.0  # 5.0 days
    remaining_hosts = fleet_hosts - canary_hosts  # 8,389

    # Single-host maintenance breakdown (seconds)
    drain_stateless_s = 180.0
    drain_stateful_s = 1_800.0  # 30 min drain + replica catch-up
    ready_warmup_s = 90.0
    cold_post_min_s, cold_post_max_s, cold_post_mid_s = 240.0, 420.0, 330.0
    kexec_min_s, kexec_max_s, kexec_mid_s = 15.0, 35.0, 25.0
    batch_verify_s = 900.0  # 15 min inter-batch health check
    daily_window_h = 8.0

    node_cold_s = drain_stateless_s + cold_post_mid_s + ready_warmup_s  # 600 s
    node_kexec_s = drain_stateless_s + kexec_mid_s + ready_warmup_s  # 295 s
    reboot_speedup_x = cold_post_mid_s / kexec_mid_s  # 13.2x
    reboot_reduction_pct = ((cold_post_mid_s - kexec_mid_s) / cold_post_mid_s) * 100.0  # 92.4%
    node_cycle_reduction_pct = ((node_cold_s - node_kexec_s) / node_cold_s) * 100.0  # 50.8%

    policies = [
        ("无状态池 · 冷重启 · 单 AZ 1% (25台/批)", 25, node_cold_s),
        ("无状态池 · 冷重启 · 单 AZ 5% PDB上限 (125台/批)", 125, node_cold_s),
        ("无状态池 · kexec · 单 AZ 5% PDB上限 (125台/批)", 125, node_kexec_s),
        ("无状态池 · kexec · 4 AZ 并行 5% (500台/批)", 500, node_kexec_s),
        ("有状态存储池 · 冷重启 · 单 AZ 1% (25台/批)", 25, drain_stateful_s + cold_post_mid_s + ready_warmup_s),
        ("有状态存储池 · kexec · 单 AZ 1% (25台/批)", 25, drain_stateful_s + kexec_mid_s + ready_warmup_s),
    ]
    scenarios = []
    for label, batch_size, node_s in policies:
        batches = math.ceil(remaining_hosts / batch_size)
        batch_s = node_s + batch_verify_s
        exec_h = (batches * batch_s) / 3600.0
        exec_days = exec_h / daily_window_h
        total_calendar_days = canary_soak_days + exec_days
        scenarios.append({
            "label": label,
            "batch_size": batch_size,
            "node_offline_s": node_s,
            "batch_cycle_s": batch_s,
            "steady_batches": batches,
            "steady_exec_h": round(exec_h, 1),
            "steady_exec_days": round(exec_days, 1),
            "total_calendar_days": round(total_calendar_days, 1),
        })

    return {
        "fleet_hosts": fleet_hosts,
        "num_az": num_az,
        "hosts_per_az": hosts_per_az,
        "az_headroom_hosts": az_headroom_hosts,
        "pdb_cap_per_az": pdb_cap_per_az,
        "effective_cap_per_az": effective_cap_per_az,
        "canary_waves": canary_waves,
        "canary_hosts": canary_hosts,
        "remaining_hosts": remaining_hosts,
        "canary_soak_h": canary_soak_h,
        "canary_soak_days": canary_soak_days,
        "cold_post_range_s": [cold_post_min_s, cold_post_max_s],
        "cold_post_mid_s": cold_post_mid_s,
        "kexec_range_s": [kexec_min_s, kexec_max_s],
        "kexec_mid_s": kexec_mid_s,
        "node_cold_offline_s": node_cold_s,
        "node_kexec_offline_s": node_kexec_s,
        "reboot_speedup_x": round(reboot_speedup_x, 1),
        "reboot_reduction_pct": round(reboot_reduction_pct, 1),
        "node_cycle_reduction_pct": round(node_cycle_reduction_pct, 1),
        "daily_window_h": daily_window_h,
        "batch_verify_s": batch_verify_s,
        "scenarios": scenarios,
    }


def kvm_live_migration_model():
    """Pre-copy live migration dirty-page convergence T_mig = Mem / (BW - R_dirty)."""
    vm_mem_gib = 128.0
    bw_net_gib_s = 2.0  # usable 2.0 GiB/s (~17.2 Gbps on dedicated 25 GbE link)
    downtime_max_s = 0.30
    stop_and_copy_gib = bw_net_gib_s * downtime_max_s  # 0.60 GiB (614.4 MiB)

    workloads = [
        ("轻载 Web / 无状态 VM", 0.2),
        ("常规微服务 VM", 0.8),
        ("高频写入缓存 VM", 1.5),
        ("重度 OLTP 数据库 VM", 1.8),
        ("超阈值内存计算 VM", 2.2),
    ]
    rows = []
    for label, r_dirty in workloads:
        net_rate = bw_net_gib_s - r_dirty
        converges = net_rate > 0.0
        t_mig_s = (vm_mem_gib / net_rate) if converges else None
        rows.append({
            "label": label,
            "dirty_rate_gib_s": r_dirty,
            "net_convergence_gib_s": round(net_rate, 2),
            "converges": converges,
            "t_mig_s": round(t_mig_s, 1) if converges else None,
        })

    # Mitigation 1: Auto-converge throttling (40% vCPU throttle on 2.2 GiB/s -> 1.32 GiB/s)
    throttle_pct = 40.0
    r_dirty_throttled = 2.2 * (1.0 - throttle_pct / 100.0)  # 1.32 GiB/s
    t_mig_throttled_s = vm_mem_gib / (bw_net_gib_s - r_dirty_throttled)  # 188.2 s

    # Mitigation 2: Single pre-copy pass + post-copy switchover
    t_single_precopy_s = vm_mem_gib / bw_net_gib_s  # 64.0 s

    return {
        "vm_mem_gib": vm_mem_gib,
        "bw_net_gib_s": bw_net_gib_s,
        "downtime_max_s": downtime_max_s,
        "stop_and_copy_gib": round(stop_and_copy_gib, 2),
        "stop_and_copy_mib": round(stop_and_copy_gib * 1024.0, 1),
        "workloads": rows,
        "autoconverge_throttle_pct": throttle_pct,
        "autoconverge_dirty_gib_s": round(r_dirty_throttled, 2),
        "autoconverge_t_mig_s": round(t_mig_throttled_s, 1),
        "postcopy_prepass_s": round(t_single_precopy_s, 1),
    }


def ab_rollback_blast_radius_model():
    """Rollback RTO comparison and SKU-stratified canary blast-radius reduction."""
    bmc_boot_watchdog_s = 180.0
    cold_post_s = 330.0
    old_os_ready_s = 30.0
    auto_fallback_rto_s = bmc_boot_watchdog_s + cold_post_s + old_os_ready_s  # 540 s = 9.0 min
    manual_pxe_rto_s = 2_700.0  # 45 min

    # Hardware SKU ABI regression scenario: 2,000 of 10,000 hosts (20%) share vulnerable NIC fw
    fleet_hosts = 10_000
    hosts_per_az = 2_500
    vuln_sku_share = 0.20
    unstratified_batch = 1_000  # Wave 4 hits vulnerable SKU for the first time
    unstratified_vuln_in_batch = int(unstratified_batch * vuln_sku_share)  # 200 hosts
    # Case 1: probabilistic boot failure (p = 0.20 on vulnerable SKU)
    unstratified_prob_fail = int(unstratified_vuln_in_batch * 0.20)  # 40 hosts
    # Case 2: deterministic ABI boot crash (p = 1.00 on vulnerable SKU)
    unstratified_det_fail = unstratified_vuln_in_batch  # 200 hosts
    unstratified_det_az_pct = (unstratified_det_fail / hosts_per_az) * 100.0  # 8.0% of 1 AZ

    # SKU-stratified Wave 1 (10 hosts covering each hardware SKU) + halt gate (<= 2 hosts)
    stratified_max_fail = 2
    stratified_fleet_pct = (stratified_max_fail / fleet_hosts) * 100.0  # 0.02%
    blast_radius_reduction_x = unstratified_det_fail / stratified_max_fail  # 100.0x

    return {
        "bmc_boot_watchdog_s": bmc_boot_watchdog_s,
        "cold_post_s": cold_post_s,
        "old_os_ready_s": old_os_ready_s,
        "auto_fallback_rto_s": auto_fallback_rto_s,
        "auto_fallback_rto_min": round(auto_fallback_rto_s / 60.0, 1),
        "manual_pxe_rto_s": manual_pxe_rto_s,
        "manual_pxe_rto_min": round(manual_pxe_rto_s / 60.0, 1),
        "rto_speedup_x": round(manual_pxe_rto_s / auto_fallback_rto_s, 1),
        "unstratified_batch": unstratified_batch,
        "unstratified_prob_fail": unstratified_prob_fail,
        "unstratified_det_fail": unstratified_det_fail,
        "unstratified_det_az_pct": round(unstratified_det_az_pct, 1),
        "stratified_max_fail": stratified_max_fail,
        "stratified_fleet_pct": round(stratified_fleet_pct, 2),
        "blast_radius_reduction_x": round(blast_radius_reduction_x, 1),
    }


def canary_soak_detection_model():
    """Two-sample z-test statistical power and Poisson rare-Oops detection across canary waves."""
    # Continuous telemetry: P99 RPC latency (ms)
    mu0_ms = 20.0
    sigma_ms = 3.0
    delta_target_ms = 1.5  # +7.5% silent regression
    delta_target_pct = (delta_target_ms / mu0_ms) * 100.0
    z_alpha = 2.3263  # one-sided alpha = 0.01
    z_beta = 1.2816   # power = 0.90 (beta = 0.10)

    n_required_per_arm = math.ceil(2.0 * (((z_alpha + z_beta) * sigma_ms) / delta_target_ms) ** 2)

    mde_rows = []
    for n in [10, 25, 100, n_required_per_arm]:
        mde_ms = (z_alpha + z_beta) * sigma_ms * math.sqrt(2.0 / n)
        mde_pct = (mde_ms / mu0_ms) * 100.0
        mde_rows.append({
            "hosts_per_arm": n,
            "mde_ms": round(mde_ms, 2),
            "mde_pct": round(mde_pct, 1),
        })

    # Rare kernel Oops / panic Poisson exposure model
    lambda_per_host_h = 0.002  # 1 Oops per 500 host-hours -> 20/h across 10,000 hosts
    fleet_crashes_per_h = 10_000 * lambda_per_host_h  # 20.0/h
    fleet_crashes_per_day = fleet_crashes_per_h * 24.0  # 480.0/day
    exposure_95_host_h = math.ceil(-math.log(0.05) / lambda_per_host_h)  # 1,498 host-hours

    soak_rows = []
    for label, hosts, soak_h in [
        ("Wave 0 (1 台 × 24 h)", 1, 24.0),
        ("Wave 1 (10 台 × 24 h)", 10, 24.0),
        ("Wave 2 (100 台 × 24 h)", 100, 24.0),
        ("Wave 3 (500 台 × 24 h)", 500, 24.0),
    ]:
        exposure = hosts * soak_h
        p_detect = (1.0 - math.exp(-lambda_per_host_h * exposure)) * 100.0
        soak_rows.append({
            "label": label,
            "hosts": hosts,
            "soak_h": soak_h,
            "exposure_host_h": exposure,
            "p_detect_pct": round(p_detect, 2),
        })

    return {
        "mu0_ms": mu0_ms,
        "sigma_ms": sigma_ms,
        "delta_target_ms": delta_target_ms,
        "delta_target_pct": round(delta_target_pct, 1),
        "alpha": 0.01,
        "power": 0.90,
        "n_required_per_arm": n_required_per_arm,
        "mde_sweep": mde_rows,
        "lambda_per_host_h": lambda_per_host_h,
        "fleet_crashes_per_h": fleet_crashes_per_h,
        "fleet_crashes_per_day": fleet_crashes_per_day,
        "exposure_95_host_h": exposure_95_host_h,
        "soak_detection": soak_rows,
    }


def run_all():
    return {
        "model1_fleet_rollout_velocity": fleet_rollout_velocity_model(),
        "model2_kvm_live_migration": kvm_live_migration_model(),
        "model3_ab_rollback_blast_radius": ab_rollback_blast_radius_model(),
        "model4_canary_soak_detection": canary_soak_detection_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_fleet_rollout_velocity"]
    assert m1["fleet_hosts"] == 10_000 and m1["hosts_per_az"] == 2_500
    assert m1["effective_cap_per_az"] == 125
    assert m1["canary_hosts"] == 1_611 and m1["remaining_hosts"] == 8_389
    assert m1["canary_soak_days"] == 5.0
    assert m1["node_cold_offline_s"] == 600.0 and m1["node_kexec_offline_s"] == 295.0
    assert m1["reboot_speedup_x"] == 13.2 and m1["reboot_reduction_pct"] == 92.4
    assert m1["node_cycle_reduction_pct"] == 50.8
    sc = {s["label"]: s for s in m1["scenarios"]}
    assert sc["无状态池 · 冷重启 · 单 AZ 1% (25台/批)"]["total_calendar_days"] == 22.5
    assert sc["无状态池 · 冷重启 · 单 AZ 5% PDB上限 (125台/批)"]["total_calendar_days"] == 8.5
    assert sc["无状态池 · kexec · 单 AZ 5% PDB上限 (125台/批)"]["total_calendar_days"] == 7.8
    assert sc["无状态池 · kexec · 4 AZ 并行 5% (500台/批)"]["total_calendar_days"] == 5.7
    assert sc["有状态存储池 · 冷重启 · 单 AZ 1% (25台/批)"]["total_calendar_days"] == 41.4
    assert sc["有状态存储池 · kexec · 单 AZ 1% (25台/批)"]["total_calendar_days"] == 37.8

    m2 = data["model2_kvm_live_migration"]
    assert m2["stop_and_copy_gib"] == 0.60 and m2["stop_and_copy_mib"] == 614.4
    wl = {w["dirty_rate_gib_s"]: w for w in m2["workloads"]}
    assert wl[0.2]["t_mig_s"] == 71.1
    assert wl[0.8]["t_mig_s"] == 106.7
    assert wl[1.5]["t_mig_s"] == 256.0
    assert wl[1.8]["t_mig_s"] == 640.0
    assert wl[2.2]["converges"] is False and wl[2.2]["t_mig_s"] is None
    assert m2["autoconverge_dirty_gib_s"] == 1.32 and m2["autoconverge_t_mig_s"] == 188.2
    assert m2["postcopy_prepass_s"] == 64.0

    m3 = data["model3_ab_rollback_blast_radius"]
    assert m3["auto_fallback_rto_s"] == 540.0 and m3["auto_fallback_rto_min"] == 9.0
    assert m3["manual_pxe_rto_min"] == 45.0 and m3["rto_speedup_x"] == 5.0
    assert m3["unstratified_prob_fail"] == 40 and m3["unstratified_det_fail"] == 200
    assert m3["unstratified_det_az_pct"] == 8.0 and m3["blast_radius_reduction_x"] == 100.0

    m4 = data["model4_canary_soak_detection"]
    assert m4["n_required_per_arm"] == 105
    mde = {r["hosts_per_arm"]: r for r in m4["mde_sweep"]}
    assert mde[10]["mde_ms"] == 4.84 and mde[10]["mde_pct"] == 24.2
    assert mde[100]["mde_ms"] == 1.53 and mde[100]["mde_pct"] == 7.7
    assert m4["exposure_95_host_h"] == 1_498
    sk = {r["hosts"]: r for r in m4["soak_detection"]}
    assert sk[1]["p_detect_pct"] == 4.69
    assert sk[10]["p_detect_pct"] == 38.12
    assert sk[100]["p_detect_pct"] == 99.18
    assert sk[500]["p_detect_pct"] == 100.0

    print("SELFTEST PASS: all 4 SYS-23 models verified.")


def print_text_report(data):
    m1 = data["model1_fleet_rollout_velocity"]
    print("=== MODEL 1: 10,000-HOST FLEET ROLLOUT VELOCITY VS DISRUPTION BUDGET ===")
    print(
        f"Fleet={m1['fleet_hosts']} hosts ({m1['num_az']} AZ x {m1['hosts_per_az']}), "
        f"AZ cap=min(headroom {m1['az_headroom_hosts']}, PDB {m1['pdb_cap_per_az']})={m1['effective_cap_per_az']}/AZ"
    )
    print(
        f"Canary={m1['canary_hosts']} hosts ({m1['canary_soak_days']:.1f} d soak), "
        f"Remaining={m1['remaining_hosts']} hosts | "
        f"Cold POST {m1['cold_post_mid_s']:.0f} s -> kexec {m1['kexec_mid_s']:.0f} s "
        f"({m1['reboot_speedup_x']:.1f}x faster, -{m1['reboot_reduction_pct']:.1f}%)"
    )
    for s in m1["scenarios"]:
        print(
            f"  {s['label']}: {s['steady_batches']} batches x {s['batch_cycle_s']:.0f} s "
            f"= {s['steady_exec_h']:.1f} h ({s['steady_exec_days']:.1f} d @ 8h/d) "
            f"-> total {s['total_calendar_days']:.1f} d"
        )

    m2 = data["model2_kvm_live_migration"]
    print("\n=== MODEL 2: KVM LIVE MIGRATION DIRTY-PAGE CONVERGENCE ===")
    print(
        f"Mem={m2['vm_mem_gib']:.0f} GiB, BW={m2['bw_net_gib_s']:.1f} GiB/s, "
        f"stop-and-copy <= {m2['stop_and_copy_gib']:.2f} GiB ({m2['stop_and_copy_mib']:.1f} MiB) @ {m2['downtime_max_s']*1000:.0f} ms"
    )
    for w in m2["workloads"]:
        t_str = f"{w['t_mig_s']:.1f} s" if w["converges"] else "NON-CONVERGENT (inf)"
        print(f"  {w['label']}: R_dirty={w['dirty_rate_gib_s']:.1f} GiB/s -> {t_str}")
    print(
        f"Auto-converge (-{m2['autoconverge_throttle_pct']:.0f}% vCPU -> {m2['autoconverge_dirty_gib_s']:.2f} GiB/s): "
        f"{m2['autoconverge_t_mig_s']:.1f} s | Post-copy pre-pass: {m2['postcopy_prepass_s']:.1f} s"
    )

    m3 = data["model3_ab_rollback_blast_radius"]
    print("\n=== MODEL 3: A/B ROLLBACK RTO & SKU-STRATIFIED BLAST RADIUS ===")
    print(
        f"Auto fallback RTO={m3['auto_fallback_rto_s']:.0f} s ({m3['auto_fallback_rto_min']:.1f} min) "
        f"vs Manual/PXE={m3['manual_pxe_rto_min']:.1f} min ({m3['rto_speedup_x']:.1f}x faster)"
    )
    print(
        f"Unstratified 1,000-host batch: {m3['unstratified_prob_fail']} (p=0.2) to "
        f"{m3['unstratified_det_fail']} (p=1.0, {m3['unstratified_det_az_pct']:.1f}% of AZ) vs "
        f"SKU-stratified <= {m3['stratified_max_fail']} hosts ({m3['stratified_fleet_pct']:.2f}% fleet, "
        f"{m3['blast_radius_reduction_x']:.0f}x reduction)"
    )

    m4 = data["model4_canary_soak_detection"]
    print("\n=== MODEL 4: CANARY SOAK STATISTICAL POWER & RARE OOPS DETECTION ===")
    print(
        f"P99 +{m4['delta_target_ms']:.1f} ms (+{m4['delta_target_pct']:.1f}%) @ alpha={m4['alpha']}, "
        f"power={m4['power']}: need n={m4['n_required_per_arm']} hosts/arm"
    )
    for r in m4["mde_sweep"]:
        print(f"  n={r['hosts_per_arm']:3d}/arm -> MDE = +{r['mde_ms']:.2f} ms (+{r['mde_pct']:.1f}%)")
    print(
        f"Rare Oops lambda={m4['lambda_per_host_h']}/host-h ({m4['fleet_crashes_per_h']:.0f}/h fleet, "
        f"{m4['fleet_crashes_per_day']:.0f}/d): E_95={m4['exposure_95_host_h']} host-hours"
    )
    for s in m4["soak_detection"]:
        print(f"  {s['label']}: {s['exposure_host_h']:.0f} host-h -> P(detect)={s['p_detect_pct']:.2f}%")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-23 quantitative models.")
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
