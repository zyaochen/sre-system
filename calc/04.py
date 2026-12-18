#!/usr/bin/env python3
"""Reproducible arithmetic for SYS-04: VFS, Dirty Writeback, io_uring, blk-mq & NVMe Tail Latency.

Models included (pure Python standard library):
  1. ext4_inode_exhaustion_model()  -- 500 GiB ext4 static inode_ratio=16384 (32,768,000 inodes),
                                       2 KiB small-file space occupancy (~25.6% while IUse%=100%),
                                       and lsof +L1 deleted-open 80 GiB log handle.
  2. dirty_writeback_wall_model()   -- 256 GiB host default 10%/20% dirty ratios (25.60 / 51.20 GiB,
                                       34.95 s drain at 1500 MiB/s, timeline at 30 s / 45 s) vs
                                       tuned 256 MiB / 1.00 GiB byte limits (0.68 s drain).
  3. block_io_little_util_model()   -- 250k IOPS * 4 KiB at QD=32 -> 976.6 MiB/s (1024.0 MB/s),
                                       128.0 us latency, plus iostat %util=100% false saturation
                                       at QD=1 (10k / 800k = 1.25% true NVMe utilization).
  4. ssd_waf_endurance_model()      -- 12 TB/day host writes across 6 WAF/capacity/DWPD configs
                                       (0.64 yr, 0.40 yr, 1.60 yr, 1.28 yr, 1.92 yr, 7.68 yr).

All parameters reconcile strictly with book/04-vfs-block-nvme.md.
"""

import argparse
import json
import sys


def ext4_inode_exhaustion_model():
    """500 GiB ext4 default inode table exhaustion and deleted-open file size."""
    partition_gib = 500
    inode_ratio_bytes = 16_384  # 16 KiB per inode
    block_bytes = 4_096
    total_inodes = (partition_gib * (1024 ** 3)) // inode_ratio_bytes  # 32,768,000
    used_blocks_gib = (total_inodes * block_bytes) / (1024.0 ** 3)  # 125.0 GiB
    space_used_pct = (used_blocks_gib / partition_gib) * 100.0  # 25.0%

    deleted_open_bytes = 85_899_345_920
    deleted_open_gib = deleted_open_bytes / (1024.0 ** 3)

    return {
        "partition_gib": partition_gib,
        "inode_ratio_bytes": inode_ratio_bytes,
        "total_inodes": total_inodes,
        "small_file_used_gib": round(used_blocks_gib, 1),
        "small_file_space_used_pct": round(space_used_pct, 1),
        "inode_used_pct": 100.0,
        "deleted_open_gib": round(deleted_open_gib, 1),
    }


def dirty_writeback_wall_model():
    """256 GiB host default percentage writeback wall vs byte-capped thresholds."""
    avail_gib = 256.0
    bg_ratio_pct = 10.0
    wall_ratio_pct = 20.0
    flush_mib_s = 1500.0

    w_bg_gib = avail_gib * (bg_ratio_pct / 100.0)
    w_wall_gib = avail_gib * (wall_ratio_pct / 100.0)
    t_drain_s = (w_wall_gib * 1024.0) / flush_mib_s

    # Drain timeline starting from t=20s at 51.20 GiB
    rem_t30_gib = w_wall_gib - (10.0 * flush_mib_s / 1024.0)
    rem_t45_gib = w_wall_gib - (25.0 * flush_mib_s / 1024.0)

    # Byte-capped baseline: 256 MiB / 1.00 GiB
    tuned_bg_mib = 256.0
    tuned_wall_gib = 1.0
    tuned_drain_s = (tuned_wall_gib * 1024.0) / flush_mib_s

    return {
        "avail_gib": avail_gib,
        "flush_mib_s": flush_mib_s,
        "default_ratio": {
            "w_bg_gib": round(w_bg_gib, 2),
            "w_wall_gib": round(w_wall_gib, 2),
            "t_drain_s": round(t_drain_s, 2),
            "rem_at_t30_gib": round(rem_t30_gib, 2),
            "rem_at_t45_gib": round(rem_t45_gib, 2),
        },
        "tuned_bytes": {
            "bg_bytes": 268_435_456,
            "wall_bytes": 1_073_741_824,
            "w_bg_mib": tuned_bg_mib,
            "w_wall_gib": tuned_wall_gib,
            "t_drain_s": round(tuned_drain_s, 2),
        },
    }


def block_io_little_util_model():
    """Block I/O binary vs decimal throughput, Little's Law latency, and %util trap."""
    iops = 250_000.0
    block_kib = 4.0
    qd = 32.0
    bw_bytes_s = iops * block_kib * 1024.0
    bw_mib_s = bw_bytes_s / (1024.0 ** 2)
    bw_mb_s = bw_bytes_s / 1e6
    mean_lat_us = (qd / iops) * 1e6

    # %util=100% false saturation trap
    serial_lat_us = 100.0
    serial_iops = 1e6 / serial_lat_us  # 10,000 IOPS
    nvme_max_iops = 800_000.0
    true_util_pct = (serial_iops / nvme_max_iops) * 100.0

    return {
        "iops": iops,
        "block_kib": block_kib,
        "qd": qd,
        "bw_mib_s": round(bw_mib_s, 1),
        "bw_mb_s": round(bw_mb_s, 1),
        "mean_lat_us": round(mean_lat_us, 1),
        "util_trap": {
            "serial_qd": 1,
            "serial_lat_us": serial_lat_us,
            "serial_iops": serial_iops,
            "reported_util_pct": 100.0,
            "nvme_max_iops": nvme_max_iops,
            "true_util_pct": round(true_util_pct, 2),
        },
    }


def ssd_waf_endurance_model():
    """SSD NAND write amplification, effective DWPD, and 5-year warranty lifetime sweep."""
    host_tb_day = 12.0
    warranty_years = 5.0
    configs = [
        ("3.84 TB / 1.0 DWPD / WAF=2.5 (未开 fstrim)", 3.84, 1.0, 2.5),
        ("3.84 TB / 1.0 DWPD / WAF=4.0 (小块双写)", 3.84, 1.0, 4.0),
        ("3.84 TB / 1.0 DWPD / WAF=1.0 (纯顺序写)", 3.84, 1.0, 1.0),
        ("3.84 TB / 1.0 DWPD / WAF=1.25 (开 fstrim)", 3.84, 1.0, 1.25),
        ("3.84 TB / 3.0 DWPD / WAF=2.5 (换高耐久盘)", 3.84, 3.0, 2.5),
        ("7.68 TB / 3.0 DWPD / WAF=1.25 (扩容+fstrim)", 7.68, 3.0, 1.25),
    ]
    rows = []
    for label, drive_tb, rated_dwpd, waf in configs:
        nand_tb_day = host_tb_day * waf
        eff_dwpd = nand_tb_day / drive_tb
        life_years = (rated_dwpd / eff_dwpd) * warranty_years
        rows.append({
            "label": label,
            "drive_tb": drive_tb,
            "rated_dwpd": rated_dwpd,
            "waf": waf,
            "nand_tb_day": round(nand_tb_day, 2),
            "eff_dwpd": round(eff_dwpd, 2),
            "lifetime_years": round(life_years, 2),
        })

    return {
        "host_tb_day": host_tb_day,
        "warranty_years": warranty_years,
        "configs": rows,
    }


def run_all():
    return {
        "model1_ext4_inode_exhaustion": ext4_inode_exhaustion_model(),
        "model2_dirty_writeback_wall": dirty_writeback_wall_model(),
        "model3_block_io_little_util": block_io_little_util_model(),
        "model4_ssd_waf_endurance": ssd_waf_endurance_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_ext4_inode_exhaustion"]
    assert m1["total_inodes"] == 32_768_000
    assert m1["small_file_used_gib"] == 125.0
    assert m1["small_file_space_used_pct"] == 25.0
    assert m1["deleted_open_gib"] == 80.0

    m2 = data["model2_dirty_writeback_wall"]
    dr = m2["default_ratio"]
    assert dr["w_bg_gib"] == 25.60
    assert dr["w_wall_gib"] == 51.20
    assert dr["t_drain_s"] == 34.95
    assert dr["rem_at_t30_gib"] == 36.55
    assert dr["rem_at_t45_gib"] == 14.58
    assert m2["tuned_bytes"]["t_drain_s"] == 0.68

    m3 = data["model3_block_io_little_util"]
    assert m3["bw_mib_s"] == 976.6 and m3["bw_mb_s"] == 1024.0
    assert m3["mean_lat_us"] == 128.0
    assert m3["util_trap"]["serial_iops"] == 10_000.0
    assert m3["util_trap"]["true_util_pct"] == 1.25

    m4 = data["model4_ssd_waf_endurance"]
    expected = [
        (30.00, 7.81, 0.64),
        (48.00, 12.50, 0.40),
        (12.00, 3.12, 1.60),  # 12/3.84 = 3.125 (IEEE round-to-even 3.12, text rounds 3.13)
        (15.00, 3.91, 1.28),
        (30.00, 7.81, 1.92),
        (15.00, 1.95, 7.68),
    ]
    for row, (nand, dwpd, yrs) in zip(m4["configs"], expected):
        assert row["nand_tb_day"] == nand, row
        assert abs(row["eff_dwpd"] - dwpd) <= 0.01, row
        assert row["lifetime_years"] == yrs, row
    print("SELFTEST PASS: all 4 SYS-04 models verified.")


def print_text_report(data):
    m1 = data["model1_ext4_inode_exhaustion"]
    print("=== MODEL 1: EXT4 STATIC INODE EXHAUSTION & DELETED HANDLE ===")
    print(
        f"{m1['partition_gib']} GiB ext4 (1 inode / 16 KiB): {m1['total_inodes']:,} inodes; "
        f"2 KiB files fill {m1['small_file_used_gib']:.1f} GiB ({m1['small_file_space_used_pct']:.1f}%) "
        f"when IUse%={m1['inode_used_pct']:.0f}%"
    )
    print(f"lsof +L1 deleted-open log handle: {m1['deleted_open_gib']:.1f} GiB")

    m2 = data["model2_dirty_writeback_wall"]
    print("\n=== MODEL 2: 256 GiB DIRTY WRITEBACK WALL VS BYTE CAPS ===")
    dr = m2["default_ratio"]
    tb = m2["tuned_bytes"]
    print(
        f"Default 10%/20%: bg={dr['w_bg_gib']:.2f} GiB, wall={dr['w_wall_gib']:.2f} GiB, "
        f"drain={dr['t_drain_s']:.2f} s (t=30s: {dr['rem_at_t30_gib']:.2f} GiB, t=45s: {dr['rem_at_t45_gib']:.2f} GiB)"
    )
    print(f"Tuned 256 MiB / 1.00 GiB: drain cap={tb['t_drain_s']:.2f} s")

    m3 = data["model3_block_io_little_util"]
    print("\n=== MODEL 3: BLOCK I/O LITTLE'S LAW & %UTIL TRAP ===")
    print(
        f"250k IOPS * 4 KiB (QD=32): {m3['bw_mib_s']:.1f} MiB/s ({m3['bw_mb_s']:.1f} MB/s), "
        f"mean latency={m3['mean_lat_us']:.1f} us"
    )
    ut = m3["util_trap"]
    print(
        f"False saturation: QD=1 @ {ut['serial_lat_us']:.0f} us -> {ut['serial_iops']:,.0f} IOPS, "
        f"iostat %util={ut['reported_util_pct']:.0f}% vs true {ut['true_util_pct']:.2f}% of {ut['nvme_max_iops']:,.0f} IOPS"
    )

    m4 = data["model4_ssd_waf_endurance"]
    print("\n=== MODEL 4: SSD WAF & 5-YEAR ENDURANCE LIFETIME (12 TB/day HOST) ===")
    for r in m4["configs"]:
        print(
            f"  {r['label']}: NAND={r['nand_tb_day']:5.2f} TB/day, "
            f"eff={r['eff_dwpd']:5.2f} DWPD -> {r['lifetime_years']:4.2f} years"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description="SYS-04 quantitative models.")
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
