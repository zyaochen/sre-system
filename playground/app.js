/* ==========================================================================
   SRE-System 手绘交互游乐场 · Modules
   8 个模块：伪共享 USL / 缓存延迟阶梯 / 直接回收水位 / CFS 限流 / PSI /
   块设备 Little 定律 / NUMA 跨跳 / 系统剧场。
   数字口径取自 calc/01,03,04,06,11 与正文。
   ========================================================================== */
(function () {
  "use strict";

  const PG = window.PG;
  const { appState, awardBadge } = PG;
  const {
    $, esc, f1, toneVar, mkRng, hashSeed,
    sketchLine, sketchArrow, sketchRect, sketchCircle, sketchZigzag, sketchSpeechBubble,
    svgText, measureApprox, formatTs, wrapSvg,
    renderStatusCard, renderExplainer,
    setCaption, setPlaybackUI, stopPlayback,
  } = PG;

  /* =========================================================================
     TAB 0: 伪共享与 USL 拐点（calc/01 usl_false_sharing_model）
     Amdahl sigma=0.02 kappa=0 vs USL sigma=0.02 kappa=0.0005
     ========================================================================= */

  const tabFalseShare = {
    sigmaPct: 2, kappaX100k: 5, // kappa = kappaX100k/100000
    sigma() { return this.sigmaPct / 100; },
    kappa() { return this.kappaX100k / 100000; },
    nMax() { return Math.floor(Math.sqrt((1 - this.sigma()) / this.kappa())); },
    amdahl(n) { return n / (1 + this.sigma() * (n - 1)); },
    usl(n) { return n / (1 + this.sigma() * (n - 1) + this.kappa() * n * (n - 1)); },
    render() {
      const W = 780, H = 440;
      const cores = [1, 2, 4, 8, 16, 24, 32, 44, 64, 96, 128];
      const nMax = this.nMax();
      const maxY = Math.max(...cores.map((c) => this.amdahl(c)));
      const x0 = 70, x1 = W - 40, yBot = 360, yTop = 60;
      const xOf = (c) => x0 + (c / 128) * (x1 - x0);
      const yOf = (v) => yBot - (v / maxY) * (yBot - yTop);
      let svg = "";

      svg += sketchLine(x0, yBot, x1, yBot, { seed: "fs-ax", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x1, yBot + 20, "核数 →", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });
      svg += sketchLine(x0, yBot, x0, yTop, { seed: "fs-ay", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x0 - 8, yTop - 4, "加速比", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });

      const drawCurve = (fn, tone, seedP) => {
        for (let i = 1; i < cores.length; i++) {
          const a = cores[i - 1], b = cores[i];
          svg += sketchLine(xOf(a), yOf(fn(a)), xOf(b), yOf(fn(b)), { seed: `${seedP}-${i}`, stroke: tone, width: 3, single: true });
        }
        cores.forEach((c) => {
          svg += sketchCircle(xOf(c), yOf(fn(c)), 4, { seed: `${seedP}-d-${c}`, fill: tone, stroke: "var(--ink)", width: 1.4 });
        });
      };
      drawCurve((c) => this.amdahl(c), "var(--slate-stroke)", "fs-a");
      drawCurve((c) => this.usl(c), "var(--purple-stroke)", "fs-u");

      // n_max marker (dashed vertical, not zigzag: hard rule 8)
      const nmx = xOf(nMax);
      svg += sketchLine(nmx, yTop, nmx, yBot, { seed: "fs-nm", stroke: "var(--red-stroke)", width: 2, dashed: "6 4", single: true });
      svg += sketchCircle(nmx, yOf(this.usl(nMax)), 7, { seed: "fs-nm-c", fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2.4 });
      svg += svgText(nmx + 8, yTop + 16, `峰值 ${nMax} 核`, { anchor: "start", size: 10.5, mono: true, weight: 700, fill: "var(--red-stroke)" });

      svg += svgText(xOf(96), yOf(this.amdahl(96)) - 12, "Amdahl（无伪共享）", { size: 10.5, mono: true, fill: "var(--slate-stroke)" });
      svg += svgText(xOf(80), yOf(this.usl(80)) + 26, "USL（含一致性开销 κ）", { size: 10.5, mono: true, weight: 700, fill: "var(--purple-stroke)" });

      const gap = this.amdahl(64) - this.usl(64);
      svg += sketchRect(70, 392, W - 140, 42, { seed: "fs-card", fill: "var(--purple-fill)", stroke: "var(--purple-stroke)", width: 2, shadow: true });
      svg += svgText(W / 2, 417, `σ=${this.sigmaPct}% · κ=${(this.kappa() * 1000).toFixed(1)}×10⁻³：64 核处 USL 比 Amdahl 少 ${gap.toFixed(1)}×，峰值出现在 ${nMax} 核附近`, { size: 12, weight: 700, fill: "var(--purple-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `伪共享把串行比例 σ=${this.sigmaPct}% 之外再加上一致性回滚 κ。加速比不是单调递增的——过了 ${nMax} 核，加核反而减速。把 κ 拖大看峰值怎么向左移。`,
        nMax < 32
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "伪共享：Amdahl 之外还有 USL 的 κ 项";
      $("stage-subtitle").textContent = "拖 σ 与 κ，看缓存行无效化如何让多核扩展从减速变成倒退";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:var(--purple-stroke)">峰值 ${nMax} 核</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        nMax < 32 ? "warn" : "ok",
        "多核扩展",
        `峰值 ${nMax} 核`,
        [
          { label: "串行 σ", val: `${this.sigmaPct}%`, cls: "blue" },
          { label: "一致性 κ", val: `${(this.kappa() * 1000).toFixed(1)}×10⁻³`, cls: "amber" },
          { label: "64 核 Amdahl", val: `${this.amdahl(64).toFixed(1)}×`, cls: "slate" },
          { label: "64 核 USL", val: `${this.usl(64).toFixed(1)}×`, cls: "purple" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>扩展模型参数</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>串行比例 σ = <strong>${this.sigmaPct}%</strong>（锁/串行段）</span></div>
          <input class="ctrl-slider" type="range" min="0.5" max="10" step="0.5" value="${this.sigmaPct}" data-f="sigmaPct" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>一致性 κ = <strong>${(this.kappa() * 1000).toFixed(1)}×10⁻³</strong>（伪共享/回滚）</span></div>
          <input class="ctrl-slider" type="range" min="0" max="30" step="1" value="${this.kappaX100k}" data-f="kappaX100k" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么加速比过了某个核数会倒退？",
        `<p>Amdahl 只算串行段：1/(σ + (1-σ)/N)。Universal Scalability Law 多了一项 κ·N(N-1)，刻画「多核竞争同一份数据时的一致性回滚」。伪共享（false sharing）就是 κ 的物理来源——多个核往同一条 64B 缓存行的不同字段写，MESI 无效化风暴让核越多越慢。</p>
         <ul>
           <li><strong>本案</strong>：64 worker 各自一个 8B 计数器，挤在同一条缓存行。pad 到 64B（alignas(64)）后 QPS 从 0.88M 回到 3.45M（×3.9），代价只是 3.5 KiB 内存。</li>
           <li><strong>诊断</strong>：<code>perf c2c</code> 报 HIT/Miss-on-same-line、IPM 的 topline 的 Memory_Bound 异常偏高、FalseSharing 计数。</li>
           <li><strong>应对</strong>：缓存行对齐、per-cpu 计数、拆分锁、避免热点共享写——本质都是把 κ 压回 0。</li>
         </ul>`,
        "../01-cpu-cache-hw/",
        "SYS-01 CPU 缓存与硬件并发"
      );

      $("controls-panel").querySelectorAll("[data-f]").forEach((el) => {
        el.oninput = () => { this[el.dataset.f] = Number(el.value); this.render(); };
      });
      if (nMax < 20) awardBadge("false_share_peak");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.sigmaPct = 2; this.kappaX100k = 5; this.render(); },
  };

  /* =========================================================================
     TAB 1: 缓存延迟阶梯（calc/01 cache_and_cstate_model）
     ========================================================================= */

  const LAT_STEPS = [
    { name: "寄存器", ns: 0.3, tone: "green" },
    { name: "L1d", ns: 1.2, tone: "green" },
    { name: "L2", ns: 4.5, tone: "teal" },
    { name: "L3", ns: 42, tone: "blue" },
    { name: "本地 DRAM", ns: 80, tone: "purple" },
    { name: "远端 DRAM", ns: 140, tone: "amber" },
    { name: "NVMe SSD", ns: 15000, tone: "red" },
    { name: "网络存储", ns: 250000, tone: "red" },
  ];

  const tabLatency = {
    zoom: "log", sel: 3,
    render() {
      const W = 780, H = 440;
      let svg = "";
      const steps = LAT_STEPS;
      const x0 = 96, x1 = W - 40, yBot = 360, yTop = 64;
      const bw = (x1 - x0) / steps.length / 1.5;
      const maxLog = Math.log10(steps[steps.length - 1].ns);
      const yOf = (ns) => yBot - (Math.log10(ns + 1) / maxLog) * (yBot - yTop);

      svg += sketchLine(x0, yBot, x1, yBot, { seed: "lt-ax", stroke: "var(--ink)", width: 2, single: true });
      svg += sketchLine(x0, yBot, x0, yTop, { seed: "lt-ay", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x0 - 10, yTop - 4, "ns（对数）", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });

      steps.forEach((s, i) => {
        const x = x0 + i * ((x1 - x0) / steps.length) + 6;
        const active = i === this.sel;
        svg += sketchRect(x, yOf(s.ns), bw, yBot - yOf(s.ns), {
          seed: `lt-b-${i}`,
          fill: active ? toneVar(s.tone, "fill") : "var(--paper-card)",
          stroke: toneVar(s.tone, "stroke"),
          width: active ? 3 : 2,
        });
        svg += svgText(x + bw / 2, yOf(s.ns) - 8, s.ns >= 1000 ? `${(s.ns / 1000).toFixed(1)}µs` : `${s.ns}ns`, {
          size: 10, mono: true, weight: 700, fill: toneVar(s.tone, "text"),
        });
        svg += svgText(x + bw / 2, yBot + 16, s.name, { size: 10, fill: active ? "var(--ink)" : "var(--ink-muted)" });
        svg += `<g class="svg-clickable" data-lt="${i}"><rect x="${x - 4}" y="${yTop}" width="${bw + 8}" height="${yBot - yTop}" fill="transparent"/></g>`;
      });

      // ratio annotations from selected
      const base = steps[this.sel];
      svg += sketchRect(70, 392, W - 140, 42, { seed: "lt-card", fill: toneVar(base.tone, "fill"), stroke: toneVar(base.tone, "stroke"), width: 2, shadow: true });
      const slowestVsL1 = (steps[steps.length - 1].ns / steps[1].ns).toFixed(0);
      svg += svgText(W / 2, 417, `${base.name} ≈ ${base.ns >= 1000 ? (base.ns / 1000).toFixed(1) + "µs" : base.ns + "ns"}：从 L1d 一次命中到网络存储，相差 ${slowestVsL1} 倍`, { size: 12, weight: 700, fill: toneVar(base.tone, "text") });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `选中「${base.name}」≈${base.ns >= 1000 ? (base.ns / 1000).toFixed(1) + "µs" : base.ns + "ns"}。点别的层看倍数跳跃——优化的本质是「尽量让工作落在更上层」。`,
        base.ns >= 15000
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "缓存延迟阶梯：每一级都是数量级跳跃";
      $("stage-subtitle").textContent = "点任意一层看它与上下层的相对代价（对数坐标）";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${toneVar(base.tone, "stroke")}">${base.name}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        "ok", "延迟阶梯", `${base.name}`,
        [
          { label: "选中层", val: base.name, cls: base.tone },
          { label: "绝对延迟", val: base.ns >= 1000 ? `${(base.ns / 1000).toFixed(1)}µs` : `${base.ns}ns`, cls: "" },
          { label: "vs L1d", val: `×${(base.ns / steps[1].ns).toFixed(0)}`, cls: base.ns > 100 ? "red" : "green" },
          { label: "远端 DRAM 惩罚", val: `×${(140 / 80).toFixed(2)}`, cls: "amber" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>层级解读</span></div>
        <div class="ctrl-group"><div class="ctrl-label">
          <span>L1/L2 是每核私有；L3 共享；DRAM 有 NUMA 远端惩罚；NVMe 已经把 µs 推到万级；网络存储再上一个数量级。</span>
        </div></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>点击图上任意柱子切换选中层</span></div></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么「算法是对的」却跑不快？",
        `<p>计算瓶颈常常不是指令数，而是数据的「驻留层级」。同样的循环，工作集落在 L3 里和落到远端 DRAM，差 3–6 倍；落在 NVMe 上就是另一个世界。</p>
         <ul>
           <li><strong>循序访问</strong>：预取器把顺序读变成近似免费；随机访问把预取变成浪费，直接掉到 DRAM 时延。</li>
           <li><strong>数据结构</strong>：cache-friendly 的紧凑数组 vs 指针跳跃的链表/哈希，是 L1 与 DRAM 的区别。</li>
           <li><strong>远端 DRAM</strong>：NUMA 节点间访问多付 75%（80→140ns），这是后面 NUMA 模块的入口。</li>
         </ul>`,
        "../01-cpu-cache-hw/",
        "SYS-01 CPU 缓存与硬件并发"
      );

      $("stage-host").querySelectorAll("[data-lt]").forEach((g) => { g.onclick = () => { this.sel = Number(g.dataset.lt); this.render(); }; });
    },
    next() { this.sel = (this.sel + 1) % LAT_STEPS.length; this.render(); },
    prev() { this.sel = (this.sel - 1 + LAT_STEPS.length) % LAT_STEPS.length; this.render(); },
    seek(i) { this.sel = i % LAT_STEPS.length; this.render(); },
    reset() { stopPlayback(); this.sel = 3; this.render(); },
  };

  /* =========================================================================
     TAB 2: 直接回收与水位线（calc/03 watermark_buffer_model）
     ========================================================================= */

  const tabReclaim = {
    sf: 10, // watermark_scale_factor
    inGbps: 25,
    gapMib() {
      const min = 256, managed = 262144;
      return Math.max(min / 4, managed * (this.sf / 10000));
    },
    breachMs() { return (this.gapMib() * (1024 ** 2)) / (this.inGbps / 8 * 1e9) * 1000; },
    render() {
      const W = 780, H = 440;
      const gap = this.gapMib(), breach = this.breachMs();
      let svg = "";

      const x0 = 96, x1 = W - 40, yBot = 340, yTop = 70;
      const wmin = 256;
      const wlow = wmin + gap;
      const whigh = wmin + 2 * gap;
      const ymax = whigh * 1.25;
      const yOf = (v) => yBot - (v / ymax) * (yBot - yTop);

      svg += sketchRect(x0, yTop, x1 - x0, yBot - yTop, { seed: "rc-bg", fill: "var(--paper-card)", stroke: "var(--ink-muted)", width: 1.4 });
      const marks = [
        { v: wmin, label: `WMARK_MIN ${wmin} MiB`, tone: "red", note: "直接回收开始" },
        { v: wlow, label: `WMARK_LOW ${(wlow).toFixed(0)} MiB`, tone: "amber", note: "kswapd 唤醒" },
        { v: whigh, label: `WMARK_HIGH ${(whigh).toFixed(0)} MiB`, tone: "green", note: "kswapd 收工" },
      ];
      marks.forEach((m, i) => {
        const y = yOf(m.v);
        svg += sketchLine(x0, y, x1, y, { seed: `rc-l-${i}`, stroke: toneVar(m.tone, "stroke"), width: 2.4, dashed: m.v === wmin ? "6 4" : undefined, single: true });
        svg += svgText(x1 - 8, y - 8, m.label, { anchor: "end", size: 11, mono: true, weight: 700, fill: toneVar(m.tone, "text") });
        svg += svgText(x0 + 8, y - 8, m.note, { anchor: "start", size: 10, fill: toneVar(m.tone, "text") });
      });
      // gap bracket
      svg += sketchLine(x0 + 40, yOf(wmin), x0 + 40, yOf(whigh), { seed: "rc-gap", stroke: "var(--blue-stroke)", width: 2.4, single: true });
      svg += svgText(x0 + 48, (yOf(wmin) + yOf(whigh)) / 2, `可调余地 ${(gap * 2 / 1024).toFixed(2)} GiB`, { anchor: "start", size: 10.5, mono: true, weight: 700, fill: "var(--blue-stroke)" });

      svg += sketchRect(70, 372, W - 140, 62, { seed: "rc-card", fill: breach < 300 ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(94, 398, `scale_factor=${this.sf}（${(this.sf / 100).toFixed(1)}%）：LOW↔HIGH 缓冲 ${(gap * 2 / 1024).toFixed(2)} GiB`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 422, breach < 300 ? `25 Gbps 灌入下 ${breach.toFixed(0)} ms 就破 MIN 触发直接回收——延迟毛刺的元凶` : `25 Gbps 下 ${breach.toFixed(0)} ms 才破 MIN，kswapd 有时间后台回收`, { anchor: "start", size: 11.5, weight: 700, fill: breach < 300 ? "var(--red-text)" : "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        breach < 300
          ? `默认 scale_factor=${this.sf} 在大内存机上缓冲太小：${(gap * 2 / 1024).toFixed(2)} GiB 的「LOW→HIGH」窗口，${this.inGbps} Gbps 网卡 ${breach.toFixed(0)}ms 就灌满，应用直接被拖进直接回收。拖大 scale_factor 看缓冲怎么变厚。`
          : `缓冲 ${(gap * 2 / 1024).toFixed(2)} GiB，${this.inGbps} Gbps 下要 ${breach.toFixed(0)}ms 才到底——kswapd 能在后台慢慢回收，不再阻塞应用。`,
        breach < 300
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "直接回收：水位线之间的缓冲决定延迟毛刺";
      $("stage-subtitle").textContent = "拖 scale_factor 与入网带宽，看 LOW→HIGH 缓冲什么时候被 burst 击穿";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${breach < 300 ? "var(--red-stroke)" : "var(--green-stroke)"}">${breach.toFixed(0)} ms</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        breach < 300 ? "violated" : "ok",
        "回收缓冲",
        breach < 300 ? "直接回收风险" : "kswapd 跟得上",
        [
          { label: "scale_factor", val: `${this.sf}`, cls: "blue" },
          { label: "LOW→HIGH 缓冲", val: `${(gap * 2 / 1024).toFixed(2)} GiB`, cls: "amber" },
          { label: "入网带宽", val: `${this.inGbps} Gbps`, cls: "" },
          { label: "破 MIN 时间", val: `${breach.toFixed(0)} ms`, cls: breach < 300 ? "red" : "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>水位参数</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>watermark_scale_factor = <strong>${this.sf}</strong>（0.1% 步进）</span></div>
          <input class="ctrl-slider" type="range" min="10" max="200" step="5" value="${this.sf}" data-r="sf" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>入网带宽 = <strong>${this.inGbps}</strong> Gbps</span></div>
          <input class="ctrl-slider" type="range" min="1" max="100" step="1" value="${this.inGbps}" data-r="inGbps" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么大内存机器反而更容易毛刺？",
        `<p>内核把空闲内存分成三层水位：LOW 唤醒 kswapd 后台回收，HIGH 让它收工，MIN 是底线——一旦自由跌破 MIN，分配内存的应用线程自己被拖去做「直接回收」，同步、慢、出毛刺。LOW↔HIGH 之间的缓冲是 kswapd 的时间预算。</p>
         <ul>
           <li><strong>问题</strong>：缓冲默认按 managed 内存的 0.1% 算。256 GiB 机器上只有 ~0.5 GiB，25 Gbps 网卡 160ms 就灌满，应用被拖进直接回收。</li>
           <li><strong>调参</strong>：<code>vm.watermark_scale_factor</code> 调大（如 150→1.5%）把缓冲加厚到一个 burst 灌不满；代价是少几百 MB 可用内存。</li>
           <li><strong>不是</strong>：这不是 swapiness 问题，也跟 cgroup OOM 无关——是它上次「来不及回收」。</li>
         </ul>`,
        "../03-virtual-memory-oom/",
        "SYS-03 虚拟内存、回收与 OOM"
      );

      $("controls-panel").querySelectorAll("[data-r]").forEach((el) => {
        el.oninput = () => { this[el.dataset.r] = Number(el.value); this.render(); };
      });
      if (breach < 150) awardBadge("reclaim_breach");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.sf = 10; this.inGbps = 25; this.render(); },
  };

  /* =========================================================================
     TAB 3: CFS 限流停顿（calc/11 cfs_bandwidth_throttle_model）
     ========================================================================= */

  const tabCfs = {
    quotaMs: 200, periodMs: 100, threads: 16, burstMs: 0,
    effCores() { return this.quotaMs / this.periodMs; },
    burnMs(n) { return Math.min(this.periodMs, (this.quotaMs + this.burstMs) / n); },
    stallMs(n) { return Math.max(0, this.periodMs - this.burnMs(n)); },
    render() {
      const W = 780, H = 440;
      const threads = [1, 2, 4, 8, 16, 32];
      let svg = "";

      const x0 = 80, x1 = W - 40, yBot = 340, yTop = 64;
      const bw = (x1 - x0) / threads.length / 1.6;
      svg += sketchLine(x0, yBot, x1, yBot, { seed: "cf-ax", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x1, yBot + 20, "活跃线程数 →", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });

      threads.forEach((n, i) => {
        const x = x0 + i * ((x1 - x0) / threads.length) + 8;
        const burn = this.burnMs(n), stall = this.stallMs(n);
        const bh = (burn / this.periodMs) * (yBot - yTop);
        const sh = (stall / this.periodMs) * (yBot - yTop);
        svg += sketchRect(x, yBot - bh, bw, bh, { seed: `cf-b-${i}`, fill: "var(--green-fill)", stroke: "var(--green-stroke)", width: 2 });
        if (sh > 1) svg += sketchRect(x, yBot - bh - sh, bw, sh, { seed: `cf-s-${i}`, fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2 });
        svg += svgText(x + bw / 2, yBot - bh - sh - 8, `${n}T`, { size: 10, mono: true, weight: 700, fill: "var(--ink)" });
        if (stall > 0) svg += svgText(x + bw / 2, yBot - bh - sh / 2, `${stall.toFixed(0)}ms`, { size: 9, mono: true, fill: "var(--red-text)" });
      });

      const selBurn = this.burnMs(this.threads), selStall = this.stallMs(this.threads);
      svg += sketchRect(70, 372, W - 140, 62, { seed: "cf-card", fill: selStall > 50 ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(94, 398, `quota=${this.quotaMs}ms/period=${this.periodMs}ms = ${this.effCores()} 核${this.burstMs ? ` · burst=${this.burstMs}ms` : ""}`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 422, `${this.threads} 活跃线程分完整周期配额：跑 ${selBurn.toFixed(1)}ms、停 ${selStall.toFixed(1)}ms${selStall > 0 ? `——每周期 stall $${(selStall).toFixed(0)}ms` : "——不超"}`, { anchor: "start", size: 11.5, weight: 700, fill: selStall > 0 ? "var(--red-text)" : "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        selStall > 0
          ? `${this.threads} 个线程抢 ${this.effCores()} 核的配额：每 ${this.periodMs}ms 周期只够烧 ${selBurn.toFixed(0)}ms，剩下 ${selStall.toFixed(0)}ms 全组被冻结。这就是「CPU 没用满但延迟很高」的 cgroup throttling。拖 burst 看首周期多借预算怎么缓解。`
          : `${this.threads} ≤ ${this.effCores()} 核：线程数不超过配额核数，每个周期内配额用不完，没有 throttling。把线程数拖上去看停顿怎么出现。`,
        selStall > 0
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "CFS 限流：CPU 没用满也能 stall";
      $("stage-subtitle").textContent = "调 quota/period 与线程数，看周期性「烧完配额整组冻结」怎么打出延迟毛刺";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${selStall > 0 ? "var(--red-stroke)" : "var(--green-stroke)"}">${selStall > 0 ? `stall ${selStall.toFixed(0)}ms` : "no stall"}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        selStall > 50 ? "violated" : selStall > 0 ? "warn" : "ok",
        "CPU 配额",
        selStall > 0 ? `周期 stall ${selStall.toFixed(0)}ms` : "不 stall",
        [
          { label: "quota/period", val: `${this.quotaMs}/${this.periodMs}ms`, cls: "blue" },
          { label: "有效核数", val: `${this.effCores()}`, cls: "amber" },
          { label: "burst", val: `${this.burstMs}ms`, cls: "" },
          { label: `${this.threads}T 停顿`, val: `${selStall.toFixed(0)} ms`, cls: selStall > 0 ? "red" : "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>CFS 带宽控制</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>cpu.max quota = <strong>${this.quotaMs}</strong> ms / ${this.periodMs} ms</span></div>
          <input class="ctrl-slider" type="range" min="100" max="400" step="50" value="${this.quotaMs}" data-cf="quotaMs" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>活跃线程 = <strong>${this.threads}</strong></span></div>
          <input class="ctrl-slider" type="range" min="1" max="32" step="1" value="${this.threads}" data-cf="threads" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>cpu.max.burst = <strong>${this.burstMs}</strong> ms（5.14+）</span></div>
          <input class="ctrl-slider" type="range" min="0" max="200" step="10" value="${this.burstMs}" data-cf="burstMs" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么 CPU 只用 30% 延迟却很高？",
        `<p>cgroup 的 <code>cpu.max = quota/period</code> 给容器一个周期内的总 CPU 预算。N 个线程在一周期前 1/N 就把 quota 烧完，剩下的时间<strong>整组被冻结</strong>，直到下一周期——这就是 throttling，表现在 <code>cpu.stat nr_throttled</code> 与 P99 毛刺，而平均 CPU 远没满。</p>
         <ul>
           <li><strong>Indeed 2019</strong>：Linux 4.18 修复 quota 计算的 bug，worst-case 延迟从 >2000ms 降到 30ms（×67）。</li>
           <li><strong>cpu.max.burst（5.14+）</strong>：允许首周期借预算吸收尖峰，把「每周期都顶到」改成「偶发尖峰扛住」。</li>
           <li><strong>根本解</strong>：别给 latency-sensitive 服务用过小 quota；区分 request vs limit，K8s 里 <code>limits.cpu</code> 往往是延迟杀手。</li>
         </ul>`,
        "../11-cgroups-v2-psi/",
        "SYS-11 cgroups v2 与 PSI"
      );

      $("controls-panel").querySelectorAll("[data-cf]").forEach((el) => {
        el.oninput = () => { this[el.dataset.cf] = Number(el.value); this.render(); };
      });
      if (this.stallMs(16) > 80) awardBadge("cfs_throttle");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.quotaMs = 200; this.periodMs = 100; this.threads = 16; this.burstMs = 0; this.render(); },
  };

  /* =========================================================================
     TAB 4: PSI 卡顿探针（calc/11 io_weight_and_psi_model psi block）
     ========================================================================= */

  const tabPsi = {
    someAvg: 18, fullAvg: 6.8, oomdTrig: 60, sustain: 30,
    tripped() { return this.fullAvg >= this.oomdTrig; },
    render() {
      const W = 780, H = 440;
      let svg = "";
      const x0 = 96, x1 = W - 40, yBot = 340, yTop = 64;
      const yOf = (v) => yBot - (v / 100) * (yBot - yTop);

      svg += sketchLine(x0, yBot, x1, yBot, { seed: "ps-ax", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x1, yBot + 20, "时间 →", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });
      svg += sketchLine(x0, yBot, x0, yTop, { seed: "ps-ay", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x0 - 8, yTop - 4, "stall %", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });

      // oomd threshold
      const ty = yOf(this.oomdTrig);
      svg += sketchLine(x0, ty, x1, ty, { seed: "ps-th", stroke: "var(--red-stroke)", width: 2, dashed: "6 4", single: true });
      svg += svgText(x1 - 8, ty - 8, `oomd 触发 full≈${this.oomdTrig}%`, { anchor: "end", size: 10.5, mono: true, weight: 700, fill: "var(--red-stroke)" });

      // full / some bars
      const cx = (x0 + x1) / 2;
      const bw2 = 90;
      const bars = [
        { label: "memory.pressure some", v: this.someAvg, tone: "amber", x: cx - bw2 - 30 },
        { label: "memory.pressure full", v: this.fullAvg, tone: "red", x: cx + 30 },
      ];
      bars.forEach((b, i) => {
        svg += sketchRect(b.x, yOf(b.v), bw2, yBot - yOf(b.v), { seed: `ps-b-${i}`, fill: toneVar(b.tone, "fill"), stroke: toneVar(b.tone, "stroke"), width: 2 });
        svg += svgText(b.x + bw2 / 2, yOf(b.v) - 8, `${b.v}%`, { size: 11, mono: true, weight: 700, fill: toneVar(b.tone, "text") });
        svg += svgText(b.x + bw2 / 2, yBot + 18, b.label, { size: 10, fill: "var(--ink-muted)" });
      });

      svg += sketchRect(70, 372, W - 140, 62, { seed: "ps-card", fill: this.tripped() ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(94, 398, `some=${this.someAvg}%、full=${this.fullAvg}%、oomd阈值=${this.oomdTrig}% 持续 ${this.sustain}s`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 422, this.tripped() ? "full 已破阈值：oomd 会在持续 30s 后挑 victim 杀——比内核 OOM 早、且可预期" : "full 未破阈值：some 说明有任务在等内存、但还没到「全员停转」，先观察不必杀", { anchor: "start", size: 11.5, weight: 700, fill: this.tripped() ? "var(--red-text)" : "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        this.tripped()
          ? `full=${this.fullAvg}% 已破 oomd 的 ${this.oomdTrig}% 线：所有任务都在等内存回收，系统在 stall，oomd 会提前杀 victim 避免内核 OOM 的雪崩式回收。`
          : `some=${this.someAvg}% 表示部分任务在等内存，full=${this.fullAvg}% 表示全员卡在回收——some 是预警、full 是行动线。把 full 拖过 ${this.oomdTrig}% 看 oomd 提前介入。`,
        this.tripped()
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "PSI：把「卡」变成可观测的百分比";
      $("stage-subtitle").textContent = "some = 部分任务在等资源，full = 全员停转；oomd 用 full 提前挑 victim";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${this.tripped() ? "var(--red-stroke)" : "var(--green-stroke)"}">${this.tripped() ? "oomd 介入" : "正常"}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        this.tripped() ? "violated" : "ok",
        "内存压力",
        this.tripped() ? "oomd 触发" : "可承受",
        [
          { label: "some(部分)", val: `${this.someAvg}%`, cls: "amber" },
          { label: "full(全员)", val: `${this.fullAvg}%`, cls: "red" },
          { label: "oomd 阈值", val: `${this.oomdTrig}%`, cls: "blue" },
          { label: "TMO some 目标", val: "0.1%", cls: "slate" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>压力信号</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>some（部分 stall）= <strong>${this.someAvg}%</strong></span></div>
          <input class="ctrl-slider" type="range" min="0" max="90" step="1" value="${this.someAvg}" data-ps="someAvg" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>full（全员 stall）= <strong>${this.fullAvg}%</strong></span></div>
          <input class="ctrl-slider" type="range" min="0" max="90" step="0.5" value="${this.fullAvg}" data-ps="fullAvg" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>oomd 触发线 = <strong>${this.oomdTrig}%</strong> 持续 ${this.sustain}s</span></div>
          <input class="ctrl-slider" type="range" min="30" max="90" step="5" value="${this.oomdTrig}" data-ps="oomdTrig" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "PSI 比 load / free 强在哪？",
        `<p>load 和 free 告诉你「过去发生了什么」，PSI（Pressure Stall Information）告诉你「任务此刻被卡多少」：some=至少一个任务在等资源，full=所有任务都被卡（通常是直接回收）。它把「隐约感觉卡」变成可告警的百分比。</p>
         <ul>
           <li><strong>some vs full</strong>：能并发的系统 some 高不一定坏（有人等、有人还在跑），full 高才是全员停转。</li>
           <li><strong>oomd（Facebook/Meta）</strong>：盯 cgroup 的 memory.pressure full，超阈值且持续就提前、可控地挑 victim——避免内核 OOM 触发雪崩式的全量扫描回收。</li>
           <li><strong>TMO（Meta）</strong>：反过来用 some 当「回收到什么程度就够」的目标，挂在 swap 冷页换出上，省 DRAM 不牺牲延迟。</li>
         </ul>`,
        "../11-cgroups-v2-psi/",
        "SYS-11 cgroups v2 与 PSI"
      );

      $("controls-panel").querySelectorAll("[data-ps]").forEach((el) => {
        el.oninput = () => { this[el.dataset.ps] = Number(el.value); this.render(); };
      });
      if (this.tripped()) awardBadge("psi_oomd");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.someAvg = 18; this.fullAvg = 6.8; this.oomdTrig = 60; this.sustain = 30; this.render(); },
  };

  /* =========================================================================
     TAB 5: 块设备 Little 定律 + %util 陷阱（calc/04 block_io_little_util_model）
     ========================================================================= */

  const tabBlockIo = {
    iopsK: 250, blockKiB: 4, qd: 32,
    mibS() { return (this.iopsK * 1000 * this.blockKiB * 1024) / (1024 ** 2); },
    latUs() { return (this.qd / (this.iopsK * 1000)) * 1e6; },
    render() {
      const W = 780, H = 440;
      const mib = this.mibS(), lat = this.latUs();
      const liops = 10000, nvmeMax = 800000, trueUtil = (liops / nvmeMax) * 100;
      let svg = "";

      const lanes = [
        { icon: "🔢", label: "IOPS × 块大小", val: `${this.iopsK}K × ${this.blockKiB} KiB`, res: `${mib.toFixed(0)} MiB/s`, tone: "blue" },
        { icon: "⏱", label: "Little: QD/IOPS", val: `QD=${this.qd}`, res: `${lat.toFixed(1)} µs`, tone: "amber" },
        { icon: "🪤", label: "%util 陷阱", val: "串行 QD=1", res: `真利用 ${trueUtil.toFixed(1)}%`, tone: "red" },
      ];
      lanes.forEach((l, i) => {
        const y = 90 + i * 96;
        svg += sketchRect(70, y, W - 140, 76, { seed: `bi-${i}`, fill: toneVar(l.tone, "fill"), stroke: toneVar(l.tone, "stroke"), width: 2, shadow: i === 2 });
        svg += svgText(96, y + 26, l.icon, { size: 20 });
        svg += svgText(140, y + 26, l.label, { anchor: "start", size: 13, weight: 700, fill: "var(--ink)" });
        svg += svgText(140, y + 52, l.val, { anchor: "start", size: 10.5, mono: true, fill: "var(--ink-muted)" });
        svg += svgText(W - 100, y + 44, l.res, { anchor: "end", size: 15, mono: true, weight: 700, fill: toneVar(l.tone, "text") });
        if (l.icon === "🪤") svg += sketchZigzag(W - 330, y + 38, W - 250, y + 38, { stroke: "var(--red-stroke)", width: 2.2 });
      });

      svg += sketchRect(70, 388, W - 140, 44, { seed: "bi-card", fill: "var(--blue-fill)", stroke: "var(--blue-stroke)", width: 2, shadow: true });
      svg += svgText(W / 2, 414, `${this.iopsK}K IOPS × ${this.blockKiB}KiB = ${mib.toFixed(0)} MiB/s · QD=${this.qd} → ${lat.toFixed(0)}µs · iostat %util=100 时真利用仅 ${trueUtil.toFixed(1)}%`, { size: 12, weight: 700, fill: "var(--blue-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `三个常被看错的数：吞吐是「IOPS×块大小」的乘法；延迟用 Little 定律 L=QD/IOPS；%util=100 只代表「队列一直非空」，串行 QD=1 的 10K IOPS 在 800K 上限的 NVMe 上真实利用率才 ${trueUtil.toFixed(1)}%。把 IOPS 拖上去看三者怎么联动。`,
        trueUtil < 5
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "块设备三笔账：吞吐、延迟、%util";
      $("stage-subtitle").textContent = "IOPS×块大小=吞吐，QD/IOPS=延迟，%util 是「队列非空」不是「快满了」";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:var(--blue-stroke)">${mib.toFixed(0)} MiB/s</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        "ok", "块设备口径", `${mib.toFixed(0)} MiB/s`,
        [
          { label: "IOPS × 块", val: `${this.iopsK}K × ${this.blockKiB}KiB`, cls: "blue" },
          { label: "吞吐", val: `${mib.toFixed(0)} MiB/s (${(mib * 1024 ** 2 / 1e6).toFixed(0)} MB/s)`, cls: "blue" },
          { label: "平均延迟", val: `${lat.toFixed(1)} µs`, cls: "amber" },
          { label: "真利用率(QD1)", val: `${trueUtil.toFixed(1)}%`, cls: "red" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>工作负载</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>IOPS = <strong>${this.iopsK}K</strong></span></div>
          <input class="ctrl-slider" type="range" min="10" max="800" step="10" value="${this.iopsK}" data-bi="iopsK" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>块大小 = <strong>${this.blockKiB}</strong> KiB</span></div>
          <input class="ctrl-slider" type="range" min="4" max="512" step="4" value="${this.blockKiB}" data-bi="blockKiB" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>队列深度 QD = <strong>${this.qd}</strong></span></div>
          <input class="ctrl-slider" type="range" min="1" max="128" step="1" value="${this.qd}" data-bi="qd" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么 iostat 说「100% 忙」却仍有大把余量？",
        `<p>块设备的 <code>%util</code> 定义为「采样期内 I/O 队列非空的时间占比」。只要始终有一个请求在飞，就是 100%——哪怕设备能并行吞 128 个。它衡量「有没有活干」，不衡量「离上限多远」。</p>
         <ul>
           <li><strong>吞吐</strong>：250K IOPS × 4KiB = 976.6 MiB/s（二进制）= 1024 MB/s（十进制）。厂商用十进制、系统报二进制，差 5% 的「口径笑话」。</li>
           <li><strong>延迟</strong>：Little 定律 L=QD/IOPS。QD=32、IOPS=250K → 128µs 平均延迟。要降延迟要么减 QD（限并发），要么提 IOPS。</li>
           <li><strong>排障</strong>：用 <code>await</code>+<code>r_await/w_await</code>、<code>aqu-sz</code>（队列深度）看真实压力，别只盯 %util。</li>
         </ul>`,
        "../04-vfs-block-nvme/",
        "SYS-04 VFS、块设备与 NVMe"
      );

      $("controls-panel").querySelectorAll("[data-bi]").forEach((el) => {
        el.oninput = () => { this[el.dataset.bi] = Number(el.value); this.render(); };
      });
      if (trueUtil < 2) awardBadge("block_util_trap");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.iopsK = 250; this.blockKiB = 4; this.qd = 32; this.render(); },
  };

  /* =========================================================================
     TAB 6: NUMA 跨跳代价（calc/06 numa_cross_hop_model）
     ========================================================================= */

  const tabNuma = {
    remotePct: 50, hops: 1, // 1 hop=140ns, 2 hop=200ns
    remoteNs() { return this.hops === 1 ? 140 : 200; },
    effNs() { const r = this.remotePct / 100; return (1 - r) * 80 + r * this.remoteNs(); },
    render() {
      const W = 780, H = 440;
      const eff = this.effNs();
      let svg = "";

      // socket diagram
      const sockYs = 110;
      svg += sketchRect(90, sockYs, 250, 150, { seed: "nm-s0", fill: "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(215, sockYs + 26, "插槽 0（本地）", { size: 13, weight: 700, fill: "var(--ink)" });
      svg += svgText(215, sockYs + 52, "DRAM ≈ 80 ns", { size: 11, mono: true, fill: "var(--green-text)" });
      svg += svgText(215, sockYs + 76, `本地占比 ${100 - this.remotePct}%`, { size: 10.5, mono: true, fill: "var(--ink-muted)" });

      svg += sketchRect(440, sockYs, 250, 150, { seed: "nm-s1", fill: "var(--red-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(565, sockYs + 26, this.hops === 1 ? "插槽 1（1 跳）" : "插槽 3（2 跳）", { size: 13, weight: 700, fill: "var(--ink)" });
      svg += svgText(565, sockYs + 52, `DRAM ≈ ${this.remoteNs()} ns`, { size: 11, mono: true, fill: "var(--red-text)" });
      svg += svgText(565, sockYs + 76, `远端占比 ${this.remotePct}%`, { size: 10.5, mono: true, fill: "var(--ink-muted)" });

      svg += sketchArrow(340, sockYs + 75, 440, sockYs + 75, { seed: "nm-link", stroke: "var(--red-stroke)", width: 2.4, double: this.hops === 2 });
      svg += svgText(390, sockYs + 62, this.hops === 1 ? "UPI 1 跳" : "UPI 2 跳", { size: 10.5, mono: true, weight: 700, fill: "var(--red-stroke)" });

      // effective latency bar
      const x0 = 96, x1 = W - 40;
      const yB = 320;
      const wEff = ((eff - 80) / (200 - 80)) * (x1 - x0 - 120);
      svg += sketchRect(x0, yB, 100 + wEff, 36, { seed: "nm-eff", fill: this.remotePct > 40 ? "var(--red-fill)" : "var(--amber-fill)", stroke: "var(--ink)", width: 2 });
      svg += svgText(x0 + 10, yB + 24, `有效延迟 ${eff.toFixed(0)} ns（×${(eff / 80).toFixed(2)}）`, { anchor: "start", size: 12.5, mono: true, weight: 700, fill: "var(--ink)" });

      svg += sketchRect(70, 372, W - 140, 62, { seed: "nm-card", fill: this.remotePct > 40 ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(94, 398, `${this.hops} 跳、远端占 ${this.remotePct}%：有效延迟 ${eff.toFixed(0)} ns 是本地的 ×${(eff / 80).toFixed(2)}`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 422, this.remotePct > 40 ? `跨跳访问占比过高——内存/线程没绑定，First-Touch 或 interleave 没配对` : `远端控制在低位，延迟接近本地——绑定或 First-Touch 起了作用`, { anchor: "start", size: 11.5, weight: 700, fill: this.remotePct > 40 ? "var(--red-text)" : "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `有效延迟 = 本地80ns × 本地占比 + 远端${this.remoteNs()}ns × 远端占比 = ${eff.toFixed(0)}ns。First-Touch 策略下「线程在哪核、内存就该在哪个插槽」；numastat 显示 node0 占 92.8% 的进程是典型的绑错。把远端占比拖高看有效延迟怎么滑动。`,
        this.remotePct > 40
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "NUMA 跨跳：内存不是平的";
      $("stage-subtitle").textContent = "每多一跳跨插槽访问多付 60–75%；线程与内存的亲和性决定有效延迟";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${this.remotePct > 40 ? "var(--red-stroke)" : "var(--green-stroke)"}">×${(eff / 80).toFixed(2)}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        this.remotePct > 40 ? "warn" : "ok",
        "NUMA 亲和",
        `有效 ${eff.toFixed(0)}ns`,
        [
          { label: "本地延迟", val: "80 ns", cls: "green" },
          { label: "远端延迟", val: `${this.remoteNs()} ns (${this.hops}跳)`, cls: "red" },
          { label: "远端占比", val: `${this.remotePct}%`, cls: "amber" },
          { label: "有效延迟", val: `${eff.toFixed(0)} ns`, cls: this.remotePct > 40 ? "red" : "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>拓扑与分布</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>远端访问占比 = <strong>${this.remotePct}%</strong></span></div>
          <input class="ctrl-slider" type="range" min="0" max="100" step="5" value="${this.remotePct}" data-n="remotePct" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>远端距离</span></div>
          <div class="seg-control">
            <button class="seg-btn ${this.hops === 1 ? "active amber-active" : ""}" data-n-h="1" type="button">1 跳 140ns</button>
            <button class="seg-btn ${this.hops === 2 ? "active red-active" : ""}" data-n-h="2" type="button">2 跳 200ns</button>
          </div>
        </div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "NUMA 绑错会怎样？",
        `<p>多插槽机器里，内存物理上分在各插槽的内存控制器后面。CPU 访问「本插槽」的内存走本地控制器（~80ns），访问「对端插槽」的内存要走 UPI 总线（1 跳 140ns、2 跳 200ns）。内存不是平的。</p>
         <ul>
           <li><strong>First-Touch</strong>：页在第一次触碰它的 CPU 所在插槽上分配。线程跑在核 0 但内存先被核 1 的初始化线程 touch，此后所有访问都是跨跳。</li>
           <li><strong>诊断</strong>：<code>numastat -p</code>、<code>numa_hit/numa_miss</code>、进程 RSS 在 node0/node1 的分布失衡（本案 mysqld node0 占 92.8% 却跑在跨端线程上）。</li>
           <li><strong>应对</strong>：<code>numactl --cpunodebind --membind</code>、K8s Topology Manager static policy、关键服务绑核+绑内存+关 interleave。</li>
         </ul>`,
        "../06-numa-pcie-iommu/",
        "SYS-06 NUMA、PCIe 与 IOMMU"
      );

      $("controls-panel").querySelectorAll("[data-n]").forEach((el) => {
        el.oninput = () => { this[el.dataset.n] = Number(el.value); this.render(); };
      });
      $("controls-panel").querySelectorAll("[data-n-h]").forEach((b) => {
        b.onclick = () => { this.hops = Number(b.dataset.nH); this.render(); };
      });
      if (eff / 80 > 1.6) awardBadge("numa_miss");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.remotePct = 50; this.hops = 1; this.render(); },
  };

  /* =========================================================================
     TAB 7: 系统时间剧场
     ========================================================================= */

  const tabTheater = {
    sel: 2,
    items: [
      { icon: "🌀", name: "伪共享 USL", tab: 0, tone: "purple", line: "多核扩展有 κ 拐点" },
      { icon: "🪜", name: "缓存阶梯", tab: 1, tone: "blue", line: "每级数量级跳跃" },
      { icon: "🌊", name: "直接回收水位", tab: 2, tone: "amber", line: "缓冲决定毛刺" },
      { icon: "⛔", name: "CFS 限流停顿", tab: 3, tone: "red", line: "CPU 不满也能 stall" },
      { icon: "📡", name: "PSI 探针", tab: 4, tone: "green", line: "some/full 量化卡顿" },
      { icon: "💽", name: "块设备 %util", tab: 5, tone: "teal", line: "100% 非空≠满" },
      { icon: "🔗", name: "NUMA 跨跳", tab: 6, tone: "purple", line: "内存不是平的" },
    ],
    render() {
      const W = 780, H = 460;
      let svg = "";
      const x0 = 80, x1 = W - 60, y = 130;
      svg += sketchLine(x0, y, x1, y, { seed: "st-ax", stroke: "var(--ink)", width: 2.4, single: true });
      svg += sketchArrow(x1 - 20, y, x1, y, { seed: "st-ax-a", stroke: "var(--ink)", width: 2, single: true });
      this.items.forEach((it, i) => {
        const x = x0 + (i / (this.items.length - 1)) * (x1 - x0);
        const up = i % 2 === 0;
        const yy = up ? y - 40 : y + 40;
        const active = i === this.sel;
        svg += sketchLine(x, y, x, yy + (up ? 10 : -10), { seed: `st-t-${i}`, stroke: active ? toneVar(it.tone, "stroke") : "var(--paper-border)", width: active ? 2.6 : 1.6 });
        svg += sketchCircle(x, yy, active ? 17 : 12, { seed: `st-c-${i}`, fill: active ? toneVar(it.tone, "fill") : "var(--paper-card)", stroke: toneVar(it.tone, "stroke"), width: active ? 2.6 : 2, shadow: active });
        svg += svgText(x, yy + 3, it.icon, { size: active ? 14 : 11 });
        svg += `<g class="svg-clickable" data-st="${i}"><circle cx="${x}" cy="${yy}" r="22" fill="transparent"/></g>`;
        svg += svgText(x, yy + (up ? -24 : 24), it.name, { size: 10.5, weight: 700, fill: active ? toneVar(it.tone, "text") : "var(--ink-muted)" });
      });
      const m = this.items[this.sel];
      svg += sketchRect(80, 230, W - 160, 140, { seed: "st-card", fill: toneVar(m.tone, "fill"), stroke: toneVar(m.tone, "stroke"), width: 2.4, shadow: true });
      svg += svgText(W / 2, 268, `${m.icon} ${m.name}`, { size: 20, hand: true, weight: 800, fill: toneVar(m.tone, "text") });
      svg += svgText(W / 2, 300, m.line, { size: 13, fill: "var(--ink)" });
      svg += svgText(W / 2, 332, "点上方里程碑切换，或下方按钮直达对应实验", { size: 11.5, mono: true, fill: toneVar(m.tone, "stroke") });
      svg += `<g><rect x="${W / 2 - 190}" y="${H - 42}" width="380" height="30" rx="8" fill="var(--paper-card)" stroke="${toneVar(m.tone, "stroke")}" stroke-width="2"/>`;
      svg += svgText(W / 2, H - 22, "七个系统课题：从缓存行到 cgroup 配额", { size: 12, weight: 700, fill: "var(--ink)" });
      svg += `</g>`;

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(`选中「${m.name}」：${m.line}。`, "系统的问题不在「资源够不够用」，而在「资源背后的默认行为」。");
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "SRE-System 时间剧场：资源背后的默认行为";
      $("stage-subtitle").textContent = "从缓存行到 cgroup 配额，每个实验揭开一个被默认假设藏起来的内核行为";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${toneVar(m.tone, "stroke")}">${m.name}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard("ok", "系统主线", "7 个实验",
        [
          { label: "当前选中", val: m.name, cls: m.tone },
          { label: "主线", val: m.line, cls: "" },
          { label: "直达实验", val: `Tab ${m.tab + 1}`, cls: "blue" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>进入实验</span></div>
        <div class="ctrl-group"><div class="btn-row">
          <button class="action-btn" data-st-go="${m.tab}" type="button">打开「${esc(m.name)}」实验 →</button>
        </div></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>点上方任一里程碑圆点切换选中</span></div></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么按「默认行为」来排？",
        `<p>系统面试只考资源容量，线上事故却几乎全藏在「被默认开启或默认假设成立」的内核行为里：缓存行的伪共享、水位线之间的直接回收、CFS 配额烧完的周期冻结、PSI 才看得出的卡顿、%util 的「非空」语义、NUMA 的跨跳。SRE-System 这门课就是把这些默认摆到明面上。</p>
         <ul>
           <li><strong>CPU/缓存</strong>：伪共享 USL 拐点 + 缓存延迟阶梯是基础；</li>
           <li><strong>内存/调度</strong>：直接回收水位、CFS 限流、PSI 决定延迟毛刺；</li>
           <li><strong>设备/拓扑</strong>：块设备三口径与 NUMA 亲和决定吞吐与一致性延迟。</li>
         </ul>`,
        "../README/",
        "SRE-System 全书地图"
      );

      $("stage-host").querySelectorAll("[data-st]").forEach((g) => { g.onclick = () => { this.sel = Number(g.dataset.st); this.render(); }; });
      $("controls-panel").querySelectorAll("[data-st-go]").forEach((b) => { b.onclick = () => { PG.switchTab(Number(b.dataset.stGo)); }; });
      awardBadge("system_map");
    },
    next() { this.sel = (this.sel + 1) % this.items.length; this.render(); },
    prev() { this.sel = (this.sel - 1 + this.items.length) % this.items.length; this.render(); },
    seek(i) { this.sel = i % this.items.length; this.render(); },
    reset() { stopPlayback(); this.sel = 2; this.render(); },
  };

  /* -- Badges & boot ----------------------------------------------------------- */


  /* =========================================================================
     TAB 09: 前沿新章交互实验台（数字口径 100% 取自对应章节 calc/NN.py 实跑）
     ========================================================================= */
  const FRONTIER_SCENARIOS = [
  {
    "id": "sys23",
    "chapter": "SYS-23",
    "href": "../23-fleet-kernel-os-upgrades/",
    "name": "万台宿主机升级周期：冷重启 vs kexec（calc/23.py）",
    "xLabel": "单批并发宿主机数（台/批）",
    "yLabel": "全机群总工期（天，含 5 天金丝雀）",
    "xMin": 25,
    "xMax": 500,
    "xStep": 25,
    "xDefault": 125,
    "critX": 125,
    "critNote": "单 AZ 5% PDB 上限",
    "riskName": "冷重启 POST 330s (天)",
    "safeName": "kexec 25s (天)",
    "xs": [
      25,
      50,
      100,
      125,
      250,
      500
    ],
    "riskYs": [
      22.5,
      13.8,
      9.4,
      8.5,
      6.8,
      5.9
    ],
    "safeYs": [
      18.9,
      12.0,
      8.5,
      7.8,
      6.4,
      5.7
    ],
    "unit": "天",
    "blurb": "10,000 台（4 AZ×2500）：kexec 将重启由 330s 压至 25s（-92.4%），4 AZ 并行 5% PDB 仅需 5.7 天。"
  }
];

  function interpSeries(xs, ys, x) {
    if (x <= xs[0]) return ys[0];
    if (x >= xs[xs.length - 1]) return ys[ys.length - 1];
    for (let i = 0; i < xs.length - 1; i++) {
      if (x >= xs[i] && x <= xs[i + 1]) {
        const t = (x - xs[i]) / (xs[i + 1] - xs[i]);
        return ys[i] + t * (ys[i + 1] - ys[i]);
      }
    }
    return ys[ys.length - 1];
  }

  const tabFrontier = {
    scenIdx: 0,
    x: FRONTIER_SCENARIOS[0].xDefault,
    render() {
      const s = FRONTIER_SCENARIOS[this.scenIdx % FRONTIER_SCENARIOS.length];
      if (this.x < s.xMin || this.x > s.xMax) this.x = s.xDefault;
      const W = 780, H = 430;
      const x0 = 74, x1 = W - 46, y0 = 64, y1 = 286;
      const allYs = [...s.riskYs, ...s.safeYs];
      const minY = Math.min(0, ...allYs);
      const maxY = Math.max(...allYs) * 1.12 || 1;
      const px = (xv) => x0 + ((xv - s.xMin) / (s.xMax - s.xMin)) * (x1 - x0);
      const py = (yv) => y1 - ((yv - minY) / (maxY - minY)) * (y1 - y0);

      let svg = "";
      svg += svgText(W / 2, 24, `${s.chapter} · ${s.name}`, { size: 13.5, weight: 800, fill: "var(--ink)" });
      svg += sketchLine(x0, y1, x1, y1, { seed: `fr-ax-${s.id}`, stroke: "var(--ink)", width: 2, single: true });
      svg += sketchLine(x0, y1, x0, y0, { seed: `fr-ay-${s.id}`, stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x0 - 10, y0 - 6, s.yLabel, { size: 10, mono: true, fill: "var(--ink-muted)", anchor: "end" });
      svg += svgText((x0 + x1) / 2, y1 + 24, s.xLabel, { size: 10.5, mono: true, fill: "var(--ink-muted)" });

      // 临界参考虚线（不用 sketchZigzag，用标准虚线 + 圆点）
      const cx = px(s.critX);
      svg += sketchLine(cx, y1, cx, y0, { seed: `fr-cr-${s.id}`, stroke: "var(--amber-stroke)", width: 1.8, dashed: "6 4", single: true });
      svg += svgText(Math.min(x1 - 54, Math.max(x0 + 54, cx)), y0 + 10, s.critNote, { size: 10, mono: true, weight: 700, fill: "var(--amber-text)" });

      // 风险曲线（红）与稳态/治理曲线（绿）
      for (let i = 0; i < s.xs.length - 1; i++) {
        svg += sketchLine(px(s.xs[i]), py(s.riskYs[i]), px(s.xs[i + 1]), py(s.riskYs[i + 1]), { seed: `fr-r-${s.id}-${i}`, stroke: "var(--red-stroke)", width: 2.8 });
        svg += sketchLine(px(s.xs[i]), py(s.safeYs[i]), px(s.xs[i + 1]), py(s.safeYs[i + 1]), { seed: `fr-g-${s.id}-${i}`, stroke: "var(--green-stroke)", width: 2.4, dashed: "6 4" });
      }
      const curRisk = interpSeries(s.xs, s.riskYs, this.x);
      const curSafe = interpSeries(s.xs, s.safeYs, this.x);
      const curPx = px(this.x);
      svg += sketchLine(curPx, y1, curPx, y0, { seed: `fr-cur-${s.id}`, stroke: "var(--blue-stroke)", width: 2, dashed: "4 4", single: true });
      svg += sketchCircle(curPx, py(curRisk), 7, { seed: `fr-pr-${s.id}`, fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2.4, shadow: true });
      svg += sketchCircle(curPx, py(curSafe), 6, { seed: `fr-pg-${s.id}`, fill: "var(--green-fill)", stroke: "var(--green-stroke)", width: 2.2 });

      // 图例 + 底栏判词
      svg += sketchLine(x0 + 10, y1 + 48, x0 + 38, y1 + 48, { seed: `fr-lr-${s.id}`, stroke: "var(--red-stroke)", width: 2.8, single: true });
      svg += svgText(x0 + 46, y1 + 52, `${s.riskName}: ${curRisk.toFixed(2)}${s.unit}`, { size: 10.5, mono: true, fill: "var(--red-text)", anchor: "start" });
      svg += sketchLine(W / 2 + 10, y1 + 48, W / 2 + 38, y1 + 48, { seed: `fr-lg-${s.id}`, stroke: "var(--green-stroke)", width: 2.4, dashed: "5 3", single: true });
      svg += svgText(W / 2 + 46, y1 + 52, `${s.safeName}: ${curSafe.toFixed(2)}${s.unit}`, { size: 10.5, mono: true, fill: "var(--green-text)", anchor: "start" });

      const crossed = this.x >= s.critX;
      svg += sketchRect(x0, y1 + 72, x1 - x0, 44, {
        seed: `fr-box-${s.id}`,
        fill: crossed ? "var(--red-fill)" : "var(--green-fill)",
        stroke: crossed ? "var(--red-stroke)" : "var(--green-stroke)",
        width: 1.8, shadow: true, rx: 8,
      });
      svg += svgText((x0 + x1) / 2, y1 + 98, crossed ? `⚠ 参数 ${this.x} 已跨过临界区（${s.critNote}）· 对比红/绿曲线落差` : `✓ 参数 ${this.x} 尚处安全区 · 继续向右拖动可触发临界拐点`, {
        size: 11.5, weight: 800, fill: crossed ? "var(--red-text)" : "var(--green-text)",
      });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(s.blurb, crossed);
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = `${s.chapter} · ${s.name}`;
      $("stage-subtitle").textContent = "前沿补篇可拖参数实验室 · 红线无治理 vs 绿线护栏口径（全部源自 calc/ 实算）";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${crossed ? "var(--red-stroke)" : "var(--green-stroke)"}">${s.chapter}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        crossed ? "violated" : "ok",
        crossed ? "已跨临界拐点" : "处于稳态安全区",
        `${s.chapter} · x=${this.x}`,
        [
          { label: s.riskName, val: `${curRisk.toFixed(2)}${s.unit}`, cls: "red" },
          { label: s.safeName, val: `${curSafe.toFixed(2)}${s.unit}`, cls: "green" },
          { label: "临界阈值", val: s.critNote, cls: "blue" },
        ]
      );
      if (crossed) awardBadge("frontier_lab");

      const scenButtons = FRONTIER_SCENARIOS.length > 1
        ? `<div class="ctrl-group"><div class="ctrl-label"><span>切换前沿新章场景</span></div><div class="seg-control">${FRONTIER_SCENARIOS.map((sc, i) => `<button class="seg-btn ${i === this.scenIdx ? "active" : ""}" data-fr-sc="${i}" type="button">${esc(sc.chapter)}</button>`).join("")}</div></div>`
        : "";
      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>前沿新章参数调节</span></div>
        ${scenButtons}
        <div class="ctrl-group">
          <div class="ctrl-label"><span>${esc(s.xLabel)} = <strong>${this.x}</strong></span></div>
          <input type="range" id="fr-slider" min="${s.xMin}" max="${s.xMax}" step="${s.xStep}" value="${this.x}" style="width:100%" />
        </div>
      `;
      $("controls-panel").querySelectorAll("[data-fr-sc]").forEach((b) => {
        b.onclick = () => {
          this.scenIdx = Number(b.dataset.frSc);
          this.x = FRONTIER_SCENARIOS[this.scenIdx].xDefault;
          this.render();
        };
      });
      const sl = $("fr-slider");
      if (sl) sl.oninput = () => { this.x = Number(sl.value); this.render(); };

      $("explainer-panel").innerHTML = renderExplainer(
        `${s.chapter} 为什么必须用定量曲线卡红线？`,
        `<p>${esc(s.blurb)}</p>`,
        s.href,
        `阅读 ${s.chapter} 完整正文章节`
      );
    },
    next() { stopPlayback(); },
    prev() { stopPlayback(); },
    seek() {},
    reset() {
      const s = FRONTIER_SCENARIOS[this.scenIdx % FRONTIER_SCENARIOS.length];
      this.x = s.xDefault;
      this.render();
    },
  };

  const BADGES = {
    false_share_peak: { icon: "🌀", name: "找到 USL 拐点", desc: "把伪共享 κ 调到让加速比峰值小于 20 核" },
    reclaim_breach: { icon: "🌊", name: "缓冲见底", desc: "让 25 Gbps 入网在 150ms 内击穿水位缓冲" },
    cfs_throttle: { icon: "⛔", name: "周期冻结", desc: "让 16 线程在单周期 stall 超 80ms" },
    psi_oomd: { icon: "📡", name: "提前杀 victim", desc: "把 PSI full 推过 oomd 阈值" },
    block_util_trap: { icon: "💽", name: "%util 真相", desc: "看出 %util=100 的真利用率不足 2%" },
    numa_miss: { icon: "🔗", name: "跨跳惩罚", desc: "让 NUMA 有效延迟超本地 1.6 倍" },
    cache_climb: { icon: "🪜", name: "爬缓存阶梯", desc: "看遍缓存延迟阶梯的所有层级" },
    system_map: { icon: "🗺", name: "系统地图", desc: "打开系统时间剧场看全书结构" },
    frontier_lab: { icon: "🐧", name: "机群升级通关", desc: "在 SYS-23 实验台对比冷重启与 kexec 升级周期" },
  };

  const TABS = [tabFalseShare, tabLatency, tabReclaim, tabCfs, tabPsi, tabBlockIo, tabNuma, tabTheater, tabFrontier];

  const TAB_STATE_FIELDS = {
    0: ["sigmaPct", "kappaX100k"],
    1: ["sel"],
    2: ["sf", "inGbps"],
    3: ["quotaMs", "periodMs", "threads", "burstMs"],
    4: ["someAvg", "fullAvg", "oomdTrig", "sustain"],
    5: ["iopsK", "blockKiB", "qd"],
    6: ["remotePct", "hops"],
    7: ["sel"],
    8: ["scenIdx", "x"],
  };

  PG.boot({
    book: { slug: "sre-system", title: "SRE-System", siteTitle: "SRE-System", home: "../" },
    tabs: TABS,
    badges: BADGES,
    stateFields: TAB_STATE_FIELDS,
  });
})();
