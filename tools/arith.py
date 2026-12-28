#!/usr/bin/env python3
"""Recompute the system engineering arithmetic used in the book (SYS-22 lists every formula).

  python3 tools/arith.py pipeline 3.2 1.25              # 3.2 GHz, IPC 1.25 -> cycle ns, CPI, GIPS
  python3 tools/arith.py amdahl 0.95 64                 # 95% parallel on 64 cores -> speedup & cap
  python3 tools/arith.py usl 32 0.02 0.0005             # N=32, contention=0.02, coherency=0.0005
  python3 tools/arith.py little 20000 15                # 20k req/s * 15 ms -> concurrency 300
  python3 tools/arith.py mm1 50 85                      # 50 us service at 85% util -> 333.3 us sojourn
  python3 tools/arith.py cfs 200 100 16                 # 200ms quota / 100ms period across 16 threads
  python3 tools/arith.py pagetable 512 4 1536           # 512 GiB RSS, 4 KiB page, 1536 TLB entries
  python3 tools/arith.py dirty 256 10 20 1500           # 256 GiB avail, 10%/20% dirty ratios, 1500 MiB/s
  python3 tools/arith.py iops 250000 4 32               # 250k IOPS, 4 KiB block, QD=32 -> MiB/s & lat
  python3 tools/arith.py waf 12 2.5 3.84 1.0            # 12 TB/day host write, WAF 2.5, 3.84 TB SSD, 1 DWPD
  python3 tools/arith.py pcie 5 16                      # PCIe Gen5 x16 -> 63.015 GB/s unidirectional
  python3 tools/arith.py numa 80 140 50                 # 80ns local, 140ns remote, 50% remote -> 110ns
  python3 tools/arith.py ept 4 4                        # 4-level guest + 4-level EPT -> 24 mem walks
  python3 tools/arith.py livemig 128 4 25 300           # 128 GiB VM, 4 Gbps dirty, 25 Gbps link, 300ms pause
  python3 tools/arith.py overlay 40 2.5                 # 40 lower layers * 2.5 us cold stat -> 100 us
  python3 tools/arith.py evict 128 118 14 4             # 128G total, 118G used, 14G inactive_file, 4G hard
  python3 tools/arith.py raid0 8 7.0 1.2                # 8 NVMe * 7 GB/s, 1.2% AFR -> 56 GB/s & 9.21% AFR
  python3 tools/arith.py pinned 8 512 8                 # 8 GPUs * 8 workers * 512 MiB -> 32 GiB locked RAM
  python3 tools/arith.py ckpt 70 16 25                  # 70B params * 16 B/param at 25 GB/s -> 44.8 s
  python3 tools/arith.py mtbf 1024 43800 2              # 1024 nodes, 5-yr (43800h) node MTBF, 2 min ckpt
  python3 tools/arith.py rollout 8389 125 295 900 8 5   # 8389 hosts, 125/batch, 295s offline, 900s verify, 8h/d, 5d canary
  python3 tools/arith.py soak 0.002 100 24              # lambda=0.002/host-h, 100 hosts * 24h -> 99.18% detect
  python3 tools/arith.py drift 50 24 500                # 50 ppm XO over 24h -> 4320 ms, 500 ms budget breach
  python3 tools/arith.py slew 1000 500                  # 1000 ms offset at 500 ppm slew -> 2000 s (33.3 min)
  python3 tools/arith.py smear 1 24                     # 1 s leap second over 24h linear smear -> 11.574 ppm
  python3 tools/arith.py run 24                         # run calc/24.py --selftest (or `run all`)

Standard library only.
"""

import math
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PCIE_SPECS = {
    3: (8.0, 128.0 / 130.0),
    4: (16.0, 128.0 / 130.0),
    5: (32.0, 128.0 / 130.0),
    6: (64.0, 242.0 / 256.0),
}


def pipeline_stats(ghz, ipc):
    """Return (cycle_ns, cpi, gips) for a single core at `ghz` and `ipc`."""
    if ghz <= 0 or ipc <= 0:
        raise ValueError("ghz and ipc must be positive")
    return 1.0 / ghz, 1.0 / ipc, ghz * ipc


def amdahl_speedup(parallel_frac, workers):
    """Amdahl's Law speedup S(N) = 1 / ((1 - p) + p / N) and ceiling 1 / (1 - p)."""
    p, n = float(parallel_frac), float(workers)
    if not (0.0 <= p < 1.0) or n < 1.0:
        raise ValueError("parallel_frac in [0, 1) and workers >= 1 required")
    speedup = 1.0 / ((1.0 - p) + p / n)
    ceiling = 1.0 / (1.0 - p)
    return speedup, ceiling


def usl_capacity(workers, sigma, kappa):
    """Gunther's Universal Scalability Law relative capacity C(N) and peak worker count N_max."""
    n = float(workers)
    if n < 1.0 or sigma < 0.0 or kappa < 0.0:
        raise ValueError("workers >= 1 and sigma, kappa >= 0 required")
    cap = n / (1.0 + sigma * (n - 1.0) + kappa * n * (n - 1.0))
    n_max = (
        math.floor(math.sqrt((1.0 - sigma) / kappa))
        if kappa > 0 and sigma < 1.0
        else None
    )
    return cap, n_max


def little_concurrency(rate_per_s, latency_ms):
    """Little's Law L = lambda * W."""
    if rate_per_s < 0 or latency_ms < 0:
        raise ValueError("rate and latency must be non-negative")
    return rate_per_s * (latency_ms / 1000.0)


def mm1_times(service_us, util_pct):
    """Return (queue_wait_us, sojourn_us) for an M/M/1 queue."""
    rho = util_pct / 100.0
    if service_us < 0 or not (0.0 <= rho < 1.0):
        raise ValueError("service_us >= 0 and utilization in [0, 100) required")
    sojourn = service_us / (1.0 - rho)
    return sojourn - service_us, sojourn


def cfs_throttle(quota_ms, period_ms, active_threads):
    """Return (effective_cores, burn_window_ms, stall_ms) when `active_threads` run concurrently."""
    if quota_ms <= 0 or period_ms <= 0 or active_threads < 1:
        raise ValueError(
            "quota_ms > 0, period_ms > 0, and active_threads >= 1 required"
        )
    eff_cores = quota_ms / period_ms
    burn_ms = min(period_ms, quota_ms / active_threads)
    stall_ms = max(0.0, period_ms - burn_ms)
    return eff_cores, burn_ms, stall_ms


def pagetable_footprint(rss_gib, page_kib=4, tlb_entries=1536):
    """Leaf PTE footprint (MiB, assuming 8-byte PTE per page) and TLB reach (MiB)."""
    if rss_gib <= 0 or page_kib <= 0 or tlb_entries < 0:
        raise ValueError("rss_gib > 0, page_kib > 0, tlb_entries >= 0 required")
    pages = (rss_gib * 1024.0 * 1024.0) / page_kib
    pte_mib = (pages * 8.0) / (1024.0 * 1024.0)
    tlb_mib = (tlb_entries * page_kib) / 1024.0
    return pages, pte_mib, tlb_mib


def dirty_thresholds(avail_gib, bg_ratio_pct, dirty_ratio_pct, flush_mib_s):
    """Page Cache background wakeup (GiB), sync throttle wall (GiB), and full drain seconds."""
    if (
        avail_gib <= 0
        or not (0 < bg_ratio_pct <= dirty_ratio_pct <= 100)
        or flush_mib_s <= 0
    ):
        raise ValueError("invalid dirty ratio or bandwidth parameters")
    bg_gib = avail_gib * (bg_ratio_pct / 100.0)
    wall_gib = avail_gib * (dirty_ratio_pct / 100.0)
    drain_s = (wall_gib * 1024.0) / flush_mib_s
    return bg_gib, wall_gib, drain_s


def block_io_stats(iops, block_kib, qd=1):
    """Return (bw_mib_s, bw_mb_s, avg_lat_us) from IOPS, block size (KiB), and queue depth."""
    if iops <= 0 or block_kib <= 0 or qd <= 0:
        raise ValueError("iops, block_kib, and qd must be positive")
    bw_bytes_s = iops * block_kib * 1024.0
    bw_mib_s = bw_bytes_s / (1024.0**2)
    bw_mb_s = bw_bytes_s / 1e6
    avg_lat_us = (qd / iops) * 1e6
    return bw_mib_s, bw_mb_s, avg_lat_us


def ssd_waf_lifetime(host_tb_day, waf, drive_tb, rated_dwpd):
    """NAND daily writes (TB/day), effective DWPD, and expected endurance lifetime (years)."""
    if host_tb_day <= 0 or waf < 1.0 or drive_tb <= 0 or rated_dwpd <= 0:
        raise ValueError(
            "host_tb_day > 0, waf >= 1, drive_tb > 0, rated_dwpd > 0 required"
        )
    nand_tb_day = host_tb_day * waf
    eff_dwpd = nand_tb_day / drive_tb
    years = (rated_dwpd / eff_dwpd) * 5.0
    return nand_tb_day, eff_dwpd, years


def pcie_bandwidth_gb_s(gen, lanes):
    """Return (unidirectional_gb_s, bidirectional_gb_s) in decimal GB/s (10^9 B/s)."""
    g, ln = int(gen), int(lanes)
    if g not in PCIE_SPECS or ln not in (1, 2, 4, 8, 16, 32):
        raise ValueError("gen in {3,4,5,6} and lanes in {1,2,4,8,16,32} required")
    gt_s, eff = PCIE_SPECS[g]
    uni = (gt_s * eff * ln) / 8.0
    return uni, 2.0 * uni


def numa_effective_ns(local_ns, remote_ns, remote_pct):
    """Effective memory access latency (ns) and slowdown factor vs 100% local."""
    r = remote_pct / 100.0
    if (
        local_ns <= 0
        or remote_ns < local_ns
        or not (0.0 <= r <= 100.0 and 0.0 <= r <= 1.0)
    ):
        raise ValueError(
            "0 < local_ns <= remote_ns and remote_pct in [0, 100] required"
        )
    eff = (1.0 - r) * local_ns + r * remote_ns
    return eff, eff / local_ns


def ept_walk_refs(guest_levels=4, host_ept_levels=4):
    """Worst-case memory accesses on nested TLB miss: G * H + G + H vs G native."""
    g, h = int(guest_levels), int(host_ept_levels)
    if g < 2 or h < 2:
        raise ValueError("page table levels must be >= 2")
    return g * h + g + h, g


def live_migration_stats(ram_gib, dirty_gbps, link_gbps, target_downtime_ms=300.0):
    """Return (round1_s, dirty_ratio, max_stop_copy_mib) for pre-copy live migration."""
    if ram_gib <= 0 or dirty_gbps < 0 or link_gbps <= 0 or target_downtime_ms <= 0:
        raise ValueError("invalid live migration parameters")
    round1_s = (ram_gib * (1024.0**3) * 8.0) / (link_gbps * 1e9)
    ratio = dirty_gbps / link_gbps
    stop_copy_bytes = (link_gbps * 1e9 / 8.0) * (target_downtime_ms / 1000.0)
    return round1_s, ratio, stop_copy_bytes / (1024.0**2)


def overlay_cold_lookup_us(lower_layers, stat_us=2.5):
    """Worst-case cold negative lookup across `lower_layers` before dcache populate."""
    layers = int(lower_layers)
    if layers < 1 or stat_us <= 0:
        raise ValueError("lower_layers >= 1 and stat_us > 0 required")
    return layers * stat_us


def kubelet_eviction_margin(total_gib, used_gib, inactive_file_gib, hard_threshold_gib):
    """Compute Kubelet WorkingSet, memory.available, and margin above eviction threshold (GiB)."""
    if (
        total_gib <= 0
        or used_gib < 0
        or inactive_file_gib < 0
        or inactive_file_gib > used_gib
    ):
        raise ValueError("invalid node memory values")
    working_set = used_gib - inactive_file_gib
    available = total_gib - working_set
    margin = available - hard_threshold_gib
    return working_set, available, margin


def raid0_reliability(drives, single_bw_gb_s, annual_afr_pct):
    """Aggregate RAID0 bandwidth (GB/s) and array annual failure probability."""
    n = int(drives)
    p = annual_afr_pct / 100.0
    if n < 1 or single_bw_gb_s <= 0 or not (0.0 <= p < 1.0):
        raise ValueError("drives >= 1, single_bw > 0, and AFR in [0, 100) required")
    agg_bw = n * single_bw_gb_s
    array_afr = 1.0 - ((1.0 - p) ** n)
    return agg_bw, array_afr


def pinned_ram_gib(workers_per_gpu, buf_mib_per_worker, gpus):
    """Total host mlocked/pinned memory (GiB) reserved by DataLoader workers across GPUs."""
    if workers_per_gpu < 0 or buf_mib_per_worker < 0 or gpus < 1:
        raise ValueError("non-negative workers/buffers and gpus >= 1 required")
    total_mib = workers_per_gpu * buf_mib_per_worker * gpus
    return total_mib / 1024.0


def checkpoint_io(params_billions, bytes_per_param, storage_bw_gb_s):
    """Total training state size (decimal GB & binary GiB) and write time (seconds)."""
    if params_billions <= 0 or bytes_per_param <= 0 or storage_bw_gb_s <= 0:
        raise ValueError("positive checkpoint parameters required")
    total_bytes = params_billions * 1e9 * bytes_per_param
    write_s = total_bytes / (storage_bw_gb_s * 1e9)
    return total_bytes / 1e9, total_bytes / (1024.0**3), write_s


def cluster_mtbf_daly(nodes, node_mtbf_hours, ckpt_cost_min=2.0):
    """Return (cluster_mtbf_hours, optimal_ckpt_interval_min) via Young-Daly formula."""
    n = int(nodes)
    if n < 1 or node_mtbf_hours <= 0 or ckpt_cost_min <= 0:
        raise ValueError("nodes >= 1, node_mtbf_hours > 0, ckpt_cost_min > 0 required")
    cluster_h = node_mtbf_hours / n
    opt_min = math.sqrt(2.0 * ckpt_cost_min * (cluster_h * 60.0))
    return cluster_h, opt_min


def fleet_rollout_days(
    remaining_hosts,
    batch_size,
    node_offline_s,
    verify_s=900.0,
    window_h=8.0,
    canary_days=5.0,
):
    """Return (batches, steady_exec_h, total_calendar_days) for staged fleet OS upgrades."""
    rem, bs = int(remaining_hosts), int(batch_size)
    if (
        rem < 1
        or bs < 1
        or node_offline_s <= 0
        or verify_s < 0
        or window_h <= 0
        or canary_days < 0
    ):
        raise ValueError("invalid fleet rollout parameters")
    batches = math.ceil(rem / bs)
    exec_h = (batches * (node_offline_s + verify_s)) / 3600.0
    total_days = canary_days + (exec_h / window_h)
    return batches, exec_h, total_days


def canary_soak_detect(lambda_per_host_h, hosts, soak_h):
    """Return (exposure_host_h, detect_prob, exposure_95_host_h) for Poisson rare-event soak."""
    n = int(hosts)
    if lambda_per_host_h <= 0 or n < 1 or soak_h <= 0:
        raise ValueError("lambda > 0, hosts >= 1, and soak_h > 0 required")
    exposure = n * soak_h
    p_detect = 1.0 - math.exp(-lambda_per_host_h * exposure)
    e95 = math.ceil(-math.log(0.05) / lambda_per_host_h)
    return exposure, p_detect, e95


def clock_drift_stats(ppm, hours, budget_ms=None):
    """Return (drift_ms, drift_us, breach_s) for an oscillator drifting at `ppm` over `hours`."""
    if ppm <= 0 or hours < 0 or (budget_ms is not None and budget_ms <= 0):
        raise ValueError("ppm > 0, hours >= 0, and optional budget_ms > 0 required")
    rate = ppm * 1e-6
    drift_s = rate * (hours * 3600.0)
    breach_s = ((budget_ms / 1000.0) / rate) if budget_ms is not None else None
    return drift_s * 1000.0, drift_s * 1e6, breach_s


def clock_slew_seconds(offset_ms, slew_ppm):
    """Return (seconds, minutes) required to slew `offset_ms` at `slew_ppm`."""
    if offset_ms < 0 or slew_ppm <= 0:
        raise ValueError("offset_ms >= 0 and slew_ppm > 0 required")
    sec = (offset_ms / 1000.0) / (slew_ppm * 1e-6)
    return sec, sec / 60.0


def leap_smear_stats(leap_s, window_h):
    """Return (linear_ppm, cosine_peak_ppm, centered_peak_utc_ms) for a leap second smear."""
    if leap_s <= 0 or window_h <= 0:
        raise ValueError("leap_s > 0 and window_h > 0 required")
    w_s = window_h * 3600.0
    lin_ppm = (leap_s / w_s) * 1e6
    cos_ppm = (leap_s * math.pi / (2.0 * w_s)) * 1e6
    peak_ms = (leap_s * 1000.0) / 2.0
    return lin_ppm, cos_ppm, peak_ms


def run(cmd, a):
    f = [float(x) for x in a]
    if cmd == "pipeline":
        cyc, cpi, gips = pipeline_stats(f[0], f[1])
        return f"cycle {cyc:.4f} ns, CPI {cpi:.2f}, throughput {gips:.2f} GIPS"
    if cmd == "amdahl":
        sp, cap = amdahl_speedup(f[0], f[1])
        return f"speedup {sp:.2f}x (theoretical ceiling {cap:.2f}x)"
    if cmd == "usl":
        cap, nmax = usl_capacity(f[0], f[1], f[2])
        peak = f", retrograde peak N_max={nmax}" if nmax is not None else ""
        return f"USL capacity {cap:.2f}x{peak}"
    if cmd == "little":
        return f"in-flight concurrency {little_concurrency(f[0], f[1]):.1f}"
    if cmd == "mm1":
        wq, sj = mm1_times(f[0], f[1])
        return f"queue wait {wq:.1f} us, mean sojourn {sj:.1f} us"
    if cmd == "cfs":
        cores, burn, stall = cfs_throttle(f[0], f[1], f[2])
        return f"effective {cores:.2f} cores, burn {burn:.2f} ms, throttle stall {stall:.2f} ms"
    if cmd == "pagetable":
        pk = f[1] if len(f) > 1 else 4.0
        tlb = f[2] if len(f) > 2 else 1536.0
        pages, pte_mib, tlb_mib = pagetable_footprint(f[0], pk, tlb)
        return f"pages {pages:,.0f}, leaf PTE {pte_mib:.2f} MiB, TLB reach {tlb_mib:.2f} MiB"
    if cmd == "dirty":
        bg, wall, drain = dirty_thresholds(f[0], f[1], f[2], f[3])
        return f"bg wakeup {bg:.2f} GiB, sync wall {wall:.2f} GiB, drain {drain:.2f} s"
    if cmd == "iops":
        qd = f[2] if len(f) > 2 else 1.0
        mib, mb, lat = block_io_stats(f[0], f[1], qd)
        return f"throughput {mib:.1f} MiB/s ({mb:.1f} MB/s), mean latency {lat:.1f} us"
    if cmd == "waf":
        nand, dwpd, yrs = ssd_waf_lifetime(f[0], f[1], f[2], f[3])
        return f"NAND {nand:.2f} TB/day, effective {dwpd:.2f} DWPD, lifetime {yrs:.2f} years"
    if cmd == "pcie":
        uni, bi = pcie_bandwidth_gb_s(int(f[0]), int(f[1]))
        return f"unidirectional {uni:.3f} GB/s, bidirectional {bi:.3f} GB/s"
    if cmd == "numa":
        eff, slow = numa_effective_ns(f[0], f[1], f[2])
        return f"effective latency {eff:.1f} ns ({slow:.2f}x vs local)"
    if cmd == "ept":
        g = int(f[0]) if len(f) > 0 else 4
        h = int(f[1]) if len(f) > 1 else 4
        nested, native = ept_walk_refs(g, h)
        return f"nested 2D page walk {nested} refs (vs {native} native)"
    if cmd == "livemig":
        dt = f[3] if len(f) > 3 else 300.0
        r1, ratio, stop_mib = live_migration_stats(f[0], f[1], f[2], dt)
        return f"round-1 {r1:.1f} s, dirty/link ratio {ratio:.1%}, stop-copy cap {stop_mib:.1f} MiB"
    if cmd == "overlay":
        st = f[1] if len(f) > 1 else 2.5
        return f"cold lookup {overlay_cold_lookup_us(int(f[0]), st):.1f} us"
    if cmd == "evict":
        ws, avail, margin = kubelet_eviction_margin(f[0], f[1], f[2], f[3])
        return f"WorkingSet {ws:.1f} GiB, available {avail:.1f} GiB, margin {margin:+.1f} GiB"
    if cmd == "raid0":
        bw, afr = raid0_reliability(int(f[0]), f[1], f[2])
        return f"aggregate {bw:.1f} GB/s, array annual failure {afr:.2%}"
    if cmd == "pinned":
        return f"host locked (pinned) RAM {pinned_ram_gib(f[0], f[1], f[2]):.2f} GiB"
    if cmd == "ckpt":
        gb, gib, sec = checkpoint_io(f[0], f[1], f[2])
        return f"state {gb:.1f} GB ({gib:.1f} GiB), write stall {sec:.2f} s"
    if cmd == "mtbf":
        cmin = f[2] if len(f) > 2 else 2.0
        ch, opt = cluster_mtbf_daly(int(f[0]), f[1], cmin)
        return f"cluster MTBF {ch:.2f} h, Young-Daly optimal ckpt every {opt:.1f} min"
    if cmd == "rollout":
        ver = f[3] if len(f) > 3 else 900.0
        win = f[4] if len(f) > 4 else 8.0
        can = f[5] if len(f) > 5 else 5.0
        batches, exec_h, days = fleet_rollout_days(
            int(f[0]), int(f[1]), f[2], ver, win, can
        )
        return (
            f"{batches} batches, steady exec {exec_h:.1f} h, "
            f"total {days:.1f} calendar days"
        )
    if cmd == "soak":
        exp, prob, e95 = canary_soak_detect(f[0], int(f[1]), f[2])
        return f"exposure {exp:.0f} host-h, P(detect) {prob:.2%}, E_95 {e95} host-h"
    if cmd == "drift":
        bms = f[2] if len(f) > 2 else None
        dms, dus, bsec = clock_drift_stats(f[0], f[1], bms)
        extra = (
            f", breach {bms:.0f} ms in {bsec:.1f} s ({bsec / 3600.0:.2f} h)"
            if bsec
            else ""
        )
        return f"drift {dms:.3f} ms ({dus:.1f} us){extra}"
    if cmd == "slew":
        sec, mins = clock_slew_seconds(f[0], f[1])
        return f"slew duration {sec:.2f} s ({mins:.2f} min)"
    if cmd == "smear":
        lin, cos_p, peak_ms = leap_smear_stats(f[0], f[1])
        return (
            f"linear {lin:.3f} ppm, cosine peak {cos_p:.3f} ppm, "
            f"centered peak offset +/-{peak_ms:.1f} ms vs UTC"
        )
    raise KeyError(cmd)


def run_chapter_script(target="all"):
    """Run one or all chapter calc/NN.py scripts under <repo>/calc/ with --selftest."""
    calc_dir = ROOT / "calc"
    scripts = (
        sorted(calc_dir.glob("[0-9][0-9].py"))
        if target == "all"
        else [calc_dir / f"{int(target):02d}.py"]
    )
    if not scripts:
        raise ValueError("no chapter calc scripts found")
    for p in scripts:
        if not p.is_file():
            raise ValueError(f"not found: {p}")
        subprocess.run([sys.executable, str(p), "--selftest"], check=True)
    return f"ran {len(scripts)} chapter calc script(s) OK"


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    if argv[0] == "run":
        target = argv[1] if len(argv) > 1 else "all"
        try:
            print(run_chapter_script(target))
        except (ValueError, subprocess.CalledProcessError) as e:
            print(f"run failed: {e}")
            return 2
        return 0
    try:
        print(run(argv[0], argv[1:]))
    except KeyError:
        print(f"unknown command {argv[0]!r}\n{__doc__}")
        return 2
    except (IndexError, ValueError, ZeroDivisionError) as e:
        print(f"bad arguments for {argv[0]}: {e}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
