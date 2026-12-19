"""Unit tests for tools/arith.py: python3 -m unittest discover -s tools"""

import unittest

import arith


class ArithTest(unittest.TestCase):
    def test_pipeline_and_scaling_laws(self):
        cyc, cpi, gips = arith.pipeline_stats(3.2, 1.25)
        self.assertAlmostEqual(cyc, 0.3125)
        self.assertAlmostEqual(cpi, 0.8)
        self.assertAlmostEqual(gips, 4.0)

        sp, cap = arith.amdahl_speedup(0.95, 64)
        self.assertAlmostEqual(cap, 20.0)
        self.assertAlmostEqual(sp, 15.4216867, places=5)

        u_cap, n_max = arith.usl_capacity(32, 0.02, 0.0005)
        self.assertEqual(n_max, 44)
        self.assertAlmostEqual(u_cap, 15.1228733, places=5)

    def test_queueing_and_cfs_throttle(self):
        self.assertAlmostEqual(arith.little_concurrency(20000, 15), 300.0)
        wq, sj = arith.mm1_times(50, 85)
        self.assertAlmostEqual(sj, 333.3333333, places=4)
        self.assertAlmostEqual(wq, 283.3333333, places=4)

        cores, burn, stall = arith.cfs_throttle(200, 100, 16)
        self.assertAlmostEqual(cores, 2.0)
        self.assertAlmostEqual(burn, 12.5)
        self.assertAlmostEqual(stall, 87.5)

    def test_memory_pagetable_and_dirty_pages(self):
        pages4k, pte4k, tlb4k = arith.pagetable_footprint(512, 4, 1536)
        self.assertEqual(pages4k, 134_217_728)
        self.assertAlmostEqual(pte4k, 1024.0)
        self.assertAlmostEqual(tlb4k, 6.0)

        _, pte2m, tlb2m = arith.pagetable_footprint(512, 2048, 1536)
        self.assertAlmostEqual(pte2m, 2.0)
        self.assertAlmostEqual(tlb2m, 3072.0)

        bg, wall, drain = arith.dirty_thresholds(256, 10, 20, 1500)
        self.assertAlmostEqual(bg, 25.6)
        self.assertAlmostEqual(wall, 51.2)
        self.assertAlmostEqual(drain, 34.9525333, places=4)

    def test_storage_iops_waf_overlay_and_raid0(self):
        mib, mb, lat = arith.block_io_stats(250000, 4, 32)
        self.assertAlmostEqual(mib, 976.5625)
        self.assertAlmostEqual(mb, 1024.0)
        self.assertAlmostEqual(lat, 128.0)

        nand, dwpd, yrs = arith.ssd_waf_lifetime(12, 2.5, 3.84, 1.0)
        self.assertAlmostEqual(nand, 30.0)
        self.assertAlmostEqual(dwpd, 7.8125)
        self.assertAlmostEqual(yrs, 0.64)

        self.assertAlmostEqual(arith.overlay_cold_lookup_us(40, 2.5), 100.0)
        bw, afr = arith.raid0_reliability(8, 7.0, 1.2)
        self.assertAlmostEqual(bw, 56.0)
        self.assertAlmostEqual(afr, 0.0920633, places=6)

    def test_pcie_numa_ept_and_livemig(self):
        uni5, bi5 = arith.pcie_bandwidth_gb_s(5, 16)
        self.assertAlmostEqual(uni5, 63.0153846, places=5)
        self.assertAlmostEqual(bi5, 126.0307692, places=5)

        uni6, _ = arith.pcie_bandwidth_gb_s(6, 16)
        self.assertAlmostEqual(uni6, 121.0)

        eff_ns, slow = arith.numa_effective_ns(80, 140, 50)
        self.assertAlmostEqual(eff_ns, 110.0)
        self.assertAlmostEqual(slow, 1.375)

        self.assertEqual(arith.ept_walk_refs(4, 4), (24, 4))
        self.assertEqual(arith.ept_walk_refs(5, 5), (35, 5))

        r1, ratio, stop_mib = arith.live_migration_stats(128, 4, 25, 300)
        self.assertAlmostEqual(r1, 43.9804651, places=4)
        self.assertAlmostEqual(ratio, 0.16)
        self.assertAlmostEqual(stop_mib, 894.0696716, places=4)

    def test_kubelet_eviction_and_ai_node_math(self):
        ws, avail, margin = arith.kubelet_eviction_margin(128, 118, 14, 4)
        self.assertAlmostEqual(ws, 104.0)
        self.assertAlmostEqual(avail, 24.0)
        self.assertAlmostEqual(margin, 20.0)

        self.assertAlmostEqual(arith.pinned_ram_gib(8, 512, 8), 32.0)

        gb, gib, sec = arith.checkpoint_io(70, 16, 25)
        self.assertAlmostEqual(gb, 1120.0)
        self.assertAlmostEqual(gib, 1043.0812836, places=4)
        self.assertAlmostEqual(sec, 44.8)

        ch, opt = arith.cluster_mtbf_daly(1024, 43800, 2.0)
        self.assertAlmostEqual(ch, 42.7734375)
        self.assertAlmostEqual(opt, 101.319421, places=5)

    def test_cli_dispatch_and_error_handling(self):
        self.assertEqual(arith.main(["pcie", "5", "16"]), 0)
        self.assertEqual(arith.main(["--help"]), 0)
        self.assertEqual(arith.main(["nonexistent"]), 2)
        self.assertEqual(arith.main(["mm1", "50", "105"]), 2)
        self.assertEqual(arith.main(["run", "23"]), 0)


if __name__ == "__main__":
    unittest.main()
