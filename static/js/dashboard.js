/* SupportNova Dashboard Live Controller (real SQLite APIs + Chart.js + AI Assistant) */

(function () {
  let overviewChart = null;
  let categoriesChart = null;
  let sentimentChart = null;
  let currentDays = 30;
  let currentFilter = "all";

  function getCatColors() {
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    return isDark ? ["#FFD45E", "#DCE2E8", "#8B95A1", "#545E6A"] : ["#FFD45E", "#252C34", "#69717A", "#D3D7DA"];
  }
  const SENTIMENT_COLORS = ["#2E8B57", "#B8BFC5", "#D64545"];

  function fmtNum(n) {
    return Number(n || 0).toLocaleString();
  }

  function renderSparkline(svgEl, values, strokeColor) {
    if (!svgEl || !values || !values.length) return;
    const w = 66, h = 26, pad = 4.5;
    const max = Math.max(...values, 1);
    const min = Math.min(...values, 0);
    const range = Math.max(1, max - min);
    const pts = values.map((v, i) => {
      const x = values.length === 1 ? w / 2 : (i / (values.length - 1)) * (w - pad * 2) + pad;
      const y = h - pad - ((v - min) / range) * (h - pad * 2);
      return [x, y];
    });
    const lineD = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
    const areaD = `${lineD} L${pts[pts.length - 1][0].toFixed(1)},${h - 1} L${pts[0][0].toFixed(1)},${h - 1} Z`;
    svgEl.innerHTML = `
      <path d="${areaD}" fill="${strokeColor}" fill-opacity="0.14"></path>
      <path d="${lineD}" fill="none" stroke="${strokeColor}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"></path>
      <circle cx="${pts[pts.length - 1][0].toFixed(1)}" cy="${pts[pts.length - 1][1].toFixed(1)}" r="2.3" fill="${strokeColor}"></circle>
    `;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function setKpiSkeletons(active) {
    const ids = ["kpiTotalVal", "kpiResolvedVal", "kpiPendingVal", "kpiUrgentVal"];
    ids.forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.classList.toggle("sn-skeleton", active);
      el.classList.toggle("sn-skel-num", active);
      if (active) el.textContent = "000";
    });
    ["kpiTotalTrend", "kpiResolvedTrend", "kpiPendingTrend", "kpiUrgentTrend"].forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.classList.toggle("sn-skeleton", active);
      el.classList.toggle("sn-skel-trend", active);
      if (active) el.textContent = "00%";
    });
  }

  function renderTableSkeletons(rows = 5) {
    const tbody = document.getElementById("recentTableBody");
    if (!tbody) return;
    tbody.innerHTML = Array.from({ length: rows }).map(() => `
      <tr>
        <td><span class="sn-skeleton sn-skel-row" style="width:58px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:76px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:110px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:54px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:46px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:62px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:60px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:52px;"></span></td>
        <td><span class="sn-skeleton sn-skel-row" style="width:48px;"></span></td>
      </tr>
    `).join("");
  }

  const prefersReducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const chartAnim = prefersReducedMotion ? false : { duration: 420, easing: "easeOutQuart" };

  function updateTrend(el, val, invertBad) {
    if (!el) return;
    const v = Number(val || 0);
    const up = v >= 0;
    const arrow = up ? "↑" : "↓";
    const absV = Math.abs(v);
    if (absV > 999) {
      el.textContent = `${arrow} >999%`;
      el.title = `Exact change vs prior period: ${arrow} ${absV}% (small prior baseline)`;
    } else {
      el.textContent = `${arrow} ${absV}%`;
      el.title = `Change vs prior period: ${arrow} ${absV}%`;
    }
    if (invertBad) {
      el.className = `sn-kpi-trend ${up ? "bad" : "good"}`;
    } else {
      el.className = `sn-kpi-trend ${up ? "good" : "bad"}`;
    }
  }

  async function loadDashboardMetrics(days) {
    currentDays = Number(days || 30);
    const topSelect = document.getElementById("globalDateRange");
    if (topSelect && String(topSelect.value) !== String(currentDays)) {
      topSelect.value = String(currentDays);
    }
    document.querySelectorAll("[data-overview-days]").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.overviewDays) === currentDays);
    });

    const isInitialLoad = !overviewChart;
    if (isInitialLoad) setKpiSkeletons(true);

    let data = null;
    try {
      const resp = await fetch(`/api/dashboard/metrics?days=${currentDays}`);
      if (!resp.ok) throw new Error("Metrics error");
      data = await resp.json();
    } catch (err) {
      if (isInitialLoad) setKpiSkeletons(false);
      return;
    }

    if (isInitialLoad) setKpiSkeletons(false);

    // Update KPI Cards
    const k = data.kpis;
    document.getElementById("kpiTotalVal").textContent = fmtNum(k.total.value);
    document.getElementById("kpiResolvedVal").textContent = fmtNum(k.resolved.value);
    document.getElementById("kpiPendingVal").textContent = fmtNum(k.pending.value);
    document.getElementById("kpiUrgentVal").textContent = fmtNum(k.urgent.value);

    updateTrend(document.getElementById("kpiTotalTrend"), k.total.trend, false);
    updateTrend(document.getElementById("kpiResolvedTrend"), k.resolved.trend, false);
    updateTrend(document.getElementById("kpiPendingTrend"), k.pending.trend, true);
    updateTrend(document.getElementById("kpiUrgentTrend"), k.urgent.trend, true);

    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    renderSparkline(document.getElementById("sparkTotal"), k.total.spark, isDark ? "#FFD45E" : "#252C34");
    renderSparkline(document.getElementById("sparkResolved"), k.resolved.spark, "#2E8B57");
    renderSparkline(document.getElementById("sparkPending"), k.pending.spark, "#D98A1A");
    renderSparkline(document.getElementById("sparkUrgent"), k.urgent.spark, "#D64545");

    // 1. Complaints Overview Line Chart (smooth in-place updates on 7D/30D/90D!)
    const CATEGORY_COLORS = getCatColors();
    const gridColor = isDark ? "rgba(255,255,255,0.08)" : "rgba(37,44,52,0.07)";
    const textColor = isDark ? "#9CA4AD" : "#69717A";

    const ovCanvas = document.getElementById("overviewChart");
    if (ovCanvas && window.Chart) {
      const ctx = ovCanvas.getContext("2d");
      const grad = ctx.createLinearGradient(0, 0, 0, 185);
      grad.addColorStop(0, "rgba(255, 212, 94, 0.42)");
      grad.addColorStop(1, "rgba(255, 212, 94, 0.02)");

      const vals = data.overview.values || [];
      const ptRadius = vals.map((_, i) => (i === vals.length - 1 ? 5 : 3));
      const ptBg = vals.map((_, i) => (i === vals.length - 1 ? "#FFD45E" : (isDark ? "#FFD45E" : "#252C34")));
      const ptBorder = vals.map((_, i) => (i === vals.length - 1 ? "#252C34" : "#FFFFFF"));

      if (overviewChart) {
        overviewChart.data.labels = data.overview.labels;
        overviewChart.data.datasets[0].data = vals;
        overviewChart.data.datasets[0].pointRadius = ptRadius;
        overviewChart.data.datasets[0].pointBackgroundColor = ptBg;
        overviewChart.data.datasets[0].pointBorderColor = ptBorder;
        overviewChart.update();
      } else {
        overviewChart = new Chart(ctx, {
          type: "line",
          data: {
            labels: data.overview.labels,
            datasets: [{
              label: "Complaints",
              data: vals,
              borderColor: isDark ? "#FFD45E" : "#252C34",
              borderWidth: 2,
              backgroundColor: grad,
              fill: true,
              tension: 0.36,
              pointRadius: ptRadius,
              pointHoverRadius: 6,
              pointBackgroundColor: ptBg,
              pointBorderColor: ptBorder,
              pointBorderWidth: 1.5,
            }],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: chartAnim,
            interaction: { mode: "index", intersect: false },
            plugins: {
              legend: { display: false },
              tooltip: {
                backgroundColor: "#252C34",
                titleColor: "#FFD45E",
                bodyColor: "#FFFFFF",
                padding: 9,
                cornerRadius: 8,
              },
            },
            scales: {
              x: { grid: { display: false }, ticks: { color: textColor, font: { size: 10.5 }, maxTicksLimit: 7 } },
              y: { beginAtZero: true, grid: { color: gridColor }, ticks: { color: textColor, font: { size: 10.5 }, precision: 0 } },
            },
          },
        });
      }
    }

    // 2. Complaint Categories Donut (clickable slices + smooth transitions!)
    const catItems = data.categories.items || [];
    document.getElementById("catCenterTotal").textContent = fmtNum(data.categories.total);
    const catLegend = document.getElementById("catLegendList");
    if (catLegend) {
      catLegend.innerHTML = catItems.length
        ? catItems.map((it, i) => `
          <a class="sn-legend-row" href="${it.key === 'Others' ? '/complaints' : `/complaints?category=${encodeURIComponent(it.key)}`}" title="${escapeHtml(it.label)} (${it.count})">
            <span class="sn-legend-name"><span class="sn-legend-dot" style="background:${CATEGORY_COLORS[i % CATEGORY_COLORS.length]}"></span>${escapeHtml(it.key)}</span>
            <span class="sn-legend-pct">${it.pct}%</span>
          </a>`).join("")
        : `<div class="sn-empty" style="padding:8px">No data in range</div>`;
    }
    const catCanvas = document.getElementById("categoriesChart");
    if (catCanvas && window.Chart) {
      if (categoriesChart) {
        categoriesChart.data.labels = catItems.map((i) => i.label);
        categoriesChart.data.datasets[0].data = catItems.map((i) => i.count);
        categoriesChart.data.datasets[0].backgroundColor = catItems.map((_, i) => CATEGORY_COLORS[i % CATEGORY_COLORS.length]);
        categoriesChart.$snItems = catItems;
        categoriesChart.update();
      } else {
        categoriesChart = new Chart(catCanvas.getContext("2d"), {
          type: "doughnut",
          data: {
            labels: catItems.map((i) => i.label),
            datasets: [{
              data: catItems.map((i) => i.count),
              backgroundColor: catItems.map((_, i) => CATEGORY_COLORS[i % CATEGORY_COLORS.length]),
              borderColor: isDark ? "#222830" : "#FFFFFF",
              borderWidth: 2,
              hoverOffset: 5,
            }],
          },
          options: {
            responsive: true,
            maintainAspectRatio: true,
            cutout: "66%",
            animation: chartAnim,
            onHover: (evt, elems) => {
              if (evt?.native?.target) evt.native.target.style.cursor = elems.length ? "pointer" : "default";
            },
            onClick: (_evt, elems) => {
              if (!elems.length) return;
              const items = categoriesChart.$snItems || [];
              const it = items[elems[0].index];
              if (!it) return;
              window.location.href = it.key === "Others" ? "/complaints" : `/complaints?category=${encodeURIComponent(it.key)}`;
            },
            plugins: {
              legend: { display: false },
              tooltip: {
                backgroundColor: "#252C34",
                callbacks: {
                  label: (ctx) => {
                    const items = categoriesChart.$snItems || catItems;
                    const it = items[ctx.dataIndex];
                    return it ? ` ${it.label}: ${it.count} (${it.pct}%) · Click to filter` : "";
                  },
                },
              },
            },
          },
        });
        categoriesChart.$snItems = catItems;
      }
    }

    // 3. Sentiment Analysis Donut (clickable slices + smooth transitions!)
    const sItems = data.sentiment.items || [];
    document.getElementById("sentCenterPct").textContent = `${data.sentiment.dominant_pct}%`;
    document.getElementById("sentCenterLabel").textContent = data.sentiment.dominant_label;
    const sentLegend = document.getElementById("sentLegendList");
    if (sentLegend) {
      sentLegend.innerHTML = sItems.map((it, i) => `
        <a class="sn-legend-row" href="/complaints?sentiment=${encodeURIComponent(it.label)}" title="${escapeHtml(it.label)}: ${it.count} (${it.pct}%)">
          <span class="sn-legend-name"><span class="sn-legend-dot" style="background:${SENTIMENT_COLORS[i]}"></span>${escapeHtml(it.label)}</span>
          <span class="sn-legend-pct">${it.pct}%</span>
        </a>`).join("");
    }
    const sentCanvas = document.getElementById("sentimentChart");
    if (sentCanvas && window.Chart) {
      if (sentimentChart) {
        sentimentChart.data.labels = sItems.map((i) => i.label);
        sentimentChart.data.datasets[0].data = sItems.map((i) => i.count);
        sentimentChart.$snItems = sItems;
        sentimentChart.update();
      } else {
        sentimentChart = new Chart(sentCanvas.getContext("2d"), {
          type: "doughnut",
          data: {
            labels: sItems.map((i) => i.label),
            datasets: [{
              data: sItems.map((i) => i.count),
              backgroundColor: SENTIMENT_COLORS,
              borderColor: isDark ? "#222830" : "#FFFFFF",
              borderWidth: 2,
              hoverOffset: 5,
            }],
          },
          options: {
            responsive: true,
            maintainAspectRatio: true,
            cutout: "68%",
            animation: chartAnim,
            onHover: (evt, elems) => {
              if (evt?.native?.target) evt.native.target.style.cursor = elems.length ? "pointer" : "default";
            },
            onClick: (_evt, elems) => {
              if (!elems.length) return;
              const items = sentimentChart.$snItems || [];
              const it = items[elems[0].index];
              if (!it) return;
              window.location.href = `/complaints?sentiment=${encodeURIComponent(it.label)}`;
            },
            plugins: {
              legend: { display: false },
              tooltip: {
                backgroundColor: "#252C34",
                callbacks: {
                  label: (ctx) => {
                    const items = sentimentChart.$snItems || sItems;
                    const it = items[ctx.dataIndex];
                    return it ? ` ${it.label}: ${it.count} (${it.pct}%) · Click to filter` : "";
                  },
                },
              },
            },
          },
        });
        sentimentChart.$snItems = sItems;
      }
    }
  }

  function statusClass(s) {
    return (s || "").toLowerCase().replace(/\s+/g, "-");
  }

  async function loadRecentComplaints() {
    const searchVal = (document.getElementById("tableSearch")?.value || "").trim();
    const deptVal = document.getElementById("tableDeptFilter")?.value || "";
    const tbody = document.getElementById("recentTableBody");
    if (!tbody) return;

    renderTableSkeletons(5);
    const qs = new URLSearchParams({
      quick_filter: currentFilter,
      search: searchVal,
      department: deptVal,
      limit: "6",
    });
    let data = null;
    try {
      const resp = await fetch(`/api/complaints/recent?${qs.toString()}`);
      if (!resp.ok) throw new Error("Load error");
      data = await resp.json();
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="9" class="sn-empty">Could not load complaints. Please refresh the page.</td></tr>`;
      return;
    }
    if (!data.items || !data.items.length) {
      tbody.innerHTML = `<tr><td colspan="9" class="sn-empty">No complaints match this filter.</td></tr>`;
      return;
    }

    tbody.innerHTML = data.items.map((c) => {
      const pClass = escapeHtml((c.priority || "p2").toLowerCase());
      const ageHtml = c.is_urgent_or_pending && c.age_label
        ? `<div class="sn-age-tag ${escapeHtml(c.sla_state)}" style="margin-left:0;font-size:10px;line-height:1.15;" title="${escapeHtml(c.sla_label)}">${escapeHtml(c.age_label)}</div>`
        : "";
      return `
        <tr>
          <td style="font-weight:700; white-space:nowrap;">${escapeHtml(c.complaint_id)}</td>
          <td style="white-space:nowrap;">${escapeHtml(c.customer_name)}</td>
          <td class="sn-col-desc" title="${escapeHtml(c.title)}">${escapeHtml(c.title)}</td>
          <td><span class="sn-cat-chip" style="padding:2px 7px;font-size:10.5px;">${escapeHtml(c.category)}</span></td>
          <td><span class="sn-prio" style="font-size:11px;gap:5px;"><span class="sn-prio-dot ${pClass}"></span>${escapeHtml(c.priority_label)}</span></td>
          <td><span class="sn-status ${statusClass(c.status)}" style="padding:2px 7px;font-size:10px;">${escapeHtml(c.status)}</span></td>
          <td style="white-space:nowrap;font-size:11px;">${escapeHtml(c.department)}</td>
          <td style="white-space:nowrap;font-size:10.5px;"><div>${escapeHtml((c.date || "").replace(", 2026", ""))}</div>${ageHtml}</td>
          <td>
            <a class="sn-view-btn" href="/complaints/${encodeURIComponent(c.complaint_id)}">
              <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
              View
            </a>
          </td>
        </tr>
      `;
    }).join("");
  }

  let lastAiAnswer = "";

  async function askAssistant(question) {
    const log = document.getElementById("aiLogBox");
    const actions = document.getElementById("aiLogActions");
    const input = document.getElementById("aiInput");
    const sendBtn = document.querySelector(".sn-ai-send");
    const q = (question || input?.value || "").trim();
    if (!q || !log) return;
    if (input) input.value = "";

    log.classList.add("has-msg");
    if (actions) actions.style.display = "flex";
    const loadingEl = document.createElement("div");
    loadingEl.style.cssText = "color:#A8B1BC;font-style:italic;margin-top:4px;";
    loadingEl.textContent = "Analyzing live complaint data…";
    log.appendChild(loadingEl);
    log.scrollTop = log.scrollHeight;
    if (sendBtn) sendBtn.disabled = true;

    try {
      const tok = document.querySelector('meta[name="csrf-token"]')?.content || "";
      const resp = await fetch("/api/assistant/query", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": tok },
        body: JSON.stringify({ question: q, csrf_token: tok }),
      });
      if (!resp.ok) throw new Error("Request failed");
      const data = await resp.json();
      lastAiAnswer = data.answer || "";
      const entry = document.createElement("div");
      entry.className = "sn-ai-entry";
      entry.style.cssText = "padding-bottom:6px;margin-bottom:6px;border-bottom:1px solid rgba(255,255,255,0.08);";
      const qDiv = document.createElement("div");
      qDiv.style.cssText = "color:#FFD45E;font-weight:700;margin-bottom:2px;";
      qDiv.textContent = `Q: ${q}`;
      const aDiv = document.createElement("div");
      aDiv.textContent = data.answer || "";
      entry.appendChild(qDiv);
      entry.appendChild(aDiv);
      if (data.links && data.links.length) {
        const lDiv = document.createElement("div");
        lDiv.style.marginTop = "4px";
        data.links.forEach((lk) => {
          const a = document.createElement("a");
          a.href = lk.url;
          a.textContent = lk.label;
          lDiv.appendChild(a);
        });
        entry.appendChild(lDiv);
      }
      loadingEl.remove();
      log.appendChild(entry);
      log.scrollTop = log.scrollHeight;
    } catch (err) {
      loadingEl.textContent = "Unable to reach assistant endpoint right now. Please try again.";
      loadingEl.style.color = "#F28B82";
    } finally {
      if (sendBtn) sendBtn.disabled = false;
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (!document.getElementById("overviewChart")) return;

    loadDashboardMetrics(30);
    loadRecentComplaints();

    // Overview 7D / 30D / 90D pills
    document.querySelectorAll("[data-overview-days]").forEach((btn) => {
      btn.addEventListener("click", () => loadDashboardMetrics(btn.dataset.overviewDays));
    });

    // Global date dropdown
    const globalRange = document.getElementById("globalDateRange");
    if (globalRange) {
      globalRange.addEventListener("change", () => loadDashboardMetrics(globalRange.value));
    }

    // Table quick filter pills
    document.querySelectorAll("[data-quick-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        currentFilter = btn.dataset.quickFilter;
        document.querySelectorAll("[data-quick-filter]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        loadRecentComplaints();
      });
    });

    // Inline search debounce
    let searchTimer = null;
    const tblSearch = document.getElementById("tableSearch");
    if (tblSearch) {
      tblSearch.addEventListener("input", () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(loadRecentComplaints, 220);
      });
    }

    // Department filter
    const deptSel = document.getElementById("tableDeptFilter");
    if (deptSel) {
      deptSel.addEventListener("change", loadRecentComplaints);
    }

    // AI Assistant suggested buttons + form
    document.querySelectorAll("[data-ai-question]").forEach((btn) => {
      btn.addEventListener("click", () => askAssistant(btn.dataset.aiQuestion));
    });
    const aiForm = document.getElementById("aiForm");
    if (aiForm) {
      aiForm.addEventListener("submit", (e) => {
        e.preventDefault();
        askAssistant();
      });
    }
    const aiClear = document.getElementById("aiClearBtn");
    if (aiClear) {
      aiClear.addEventListener("click", () => {
        const log = document.getElementById("aiLogBox");
        const actions = document.getElementById("aiLogActions");
        if (log) { log.innerHTML = ""; log.classList.remove("has-msg"); }
        if (actions) actions.style.display = "none";
        lastAiAnswer = "";
      });
    }
    const aiCopy = document.getElementById("aiCopyBtn");
    if (aiCopy) {
      aiCopy.addEventListener("click", async () => {
        if (!lastAiAnswer) return;
        try {
          await navigator.clipboard.writeText(lastAiAnswer);
          aiCopy.textContent = "Copied!";
          setTimeout(() => { aiCopy.textContent = "Copy reply"; }, 1600);
        } catch (e) {}
      });
    }
  });
})();
