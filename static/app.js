(() => {
  const POLL_INTERVAL_MS = 3000;

  const state = {
    logs: [],
    shipments: [],
    mailboxes: [],
    activeView: "logs",
    statusFilter: "ALL",
    activeFlags: new Set(),
    searchQuery: "",
    autoRefresh: true,
    pollTimer: null,
    activeSoNumber: null,
    activeLogId: null,
  };

  const els = {
    autoRefreshToggle: document.getElementById("auto-refresh-toggle"),
    liveBadge: document.getElementById("live-badge"),
    liveDot: document.getElementById("live-dot"),
    liveLabel: document.getElementById("live-label"),
    refreshBtn: document.getElementById("refresh-btn"),
    burstBtn: document.getElementById("burst-btn"),
    mailboxesCount: document.getElementById("mailboxes-count"),
    mailboxesList: document.getElementById("mailboxes-list"),
    kpiTotal: document.getElementById("kpi-total"),
    kpiSuccess: document.getElementById("kpi-success"),
    kpiReview: document.getElementById("kpi-review"),
    kpiFailed: document.getElementById("kpi-failed"),
    searchInput: document.getElementById("search-input"),
    statusPills: document.querySelectorAll(".status-pill"),
    flagPills: document.querySelectorAll(".flag-pill"),
    viewTabs: document.querySelectorAll(".view-tab"),
    logsSection: document.getElementById("logs-section"),
    shipmentsSection: document.getElementById("shipments-section"),
    shipmentsTabCount: document.getElementById("shipments-tab-count"),
    shipmentsTbody: document.getElementById("shipments-tbody"),
    shipmentsMeta: document.getElementById("shipments-meta"),
    tbody: document.getElementById("logs-tbody"),
    tableMeta: document.getElementById("table-meta"),
    drawerBackdrop: document.getElementById("order-drawer-backdrop"),
    drawer: document.getElementById("order-drawer"),
    drawerTitle: document.getElementById("drawer-so-title"),
    drawerSubtitle: document.getElementById("drawer-subtitle"),
    drawerStatusBadge: document.getElementById("drawer-status-badge"),
    drawerBody: document.getElementById("drawer-body"),
    drawerCloseBtn: document.getElementById("drawer-close-btn"),
    toastContainer: document.getElementById("toast-container"),
  };

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatTimestamp(isoString) {
    if (!isoString) return "—";
    const normalized = isoString.endsWith("Z") || isoString.includes("+") ? isoString : `${isoString}Z`;
    const dt = new Date(normalized);
    if (Number.isNaN(dt.getTime())) return escapeHtml(isoString);
    return dt.toLocaleString(undefined, {
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function formatRelativeTime(isoString) {
    if (!isoString) return "Never";
    const normalized = isoString.endsWith("Z") || isoString.includes("+") ? isoString : `${isoString}Z`;
    const dt = new Date(normalized);
    if (Number.isNaN(dt.getTime())) return "—";
    const diffSec = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 1000));
    if (diffSec < 10) return "Just now";
    if (diffSec < 60) return `${diffSec}s ago`;
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin}m ago`;
    const diffHr = Math.floor(diffMin / 60);
    return `${diffHr}h ago`;
  }

  function formatCurrency(value) {
    const num = Number(value);
    if (Number.isNaN(num)) return "$0.00";
    return `$${num.toFixed(2)}`;
  }

  function showToast(message, variant = "info") {
    const colors = {
      info: "bg-slate-900 text-white border-slate-800",
      success: "bg-emerald-700 text-white border-emerald-600",
      warning: "bg-amber-600 text-white border-amber-500",
      error: "bg-rose-700 text-white border-rose-600",
    };
    const toast = document.createElement("div");
    toast.className = `rounded-lg border px-4 py-3 text-xs font-medium shadow-lg transition-opacity duration-200 ${colors[variant] || colors.info}`;
    toast.textContent = message;
    els.toastContainer.appendChild(toast);
    setTimeout(() => {
      toast.classList.add("opacity-0");
      setTimeout(() => toast.remove(), 220);
    }, 4500);
  }

  function getLogFlags(log) {
    const flags = Array.isArray(log.exception_flags) ? [...log.exception_flags] : [];
    if (log.contains_rx && !flags.includes("RX")) {
      flags.push("RX");
    }
    return flags;
  }

  function renderFlagBadge(flag) {
    if (flag === "HIGH/RUSH") {
      return `<span class="inline-flex items-center gap-1 rounded-full bg-rose-100 px-2 py-0.5 text-[11px] font-bold text-rose-800 ring-1 ring-inset ring-rose-600/30"><span class="h-1.5 w-1.5 rounded-full bg-rose-600 animate-pulse"></span>HIGH/RUSH</span>`;
    }
    if (flag === "RX") {
      return `<span class="inline-flex items-center rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-800 ring-1 ring-inset ring-amber-600/30">RX</span>`;
    }
    if (flag === "OBSOLETE") {
      return `<span class="inline-flex items-center rounded-full bg-red-900 px-2 py-0.5 text-[11px] font-semibold text-white">OBSOLETE</span>`;
    }
    if (flag === "999") {
      return `<span class="inline-flex items-center rounded-full bg-purple-100 px-2 py-0.5 text-[11px] font-semibold text-purple-800 ring-1 ring-inset ring-purple-600/30">999</span>`;
    }
    if (flag === "SUPPLEMENTAL") {
      return `<span class="inline-flex items-center rounded-full bg-sky-100 px-2 py-0.5 text-[11px] font-semibold text-sky-800 ring-1 ring-inset ring-sky-600/30">SUPPLEMENTAL</span>`;
    }
    if (flag === "SUPERSEDED") {
      return `<span class="inline-flex items-center rounded-full bg-indigo-100 px-2 py-0.5 text-[11px] font-semibold text-indigo-800 ring-1 ring-inset ring-indigo-600/30">SUPERSEDED</span>`;
    }
    return `<span class="inline-flex items-center rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-700">${escapeHtml(flag)}</span>`;
  }

  function renderFlagsList(flags) {
    if (!flags || flags.length === 0) {
      return `<span class="text-slate-400">-</span>`;
    }
    return `<div class="flex flex-wrap gap-1">${flags.map(renderFlagBadge).join("")}</div>`;
  }

  function renderCategoryBadge(category) {
    if (category === "JUNK") {
      return `<span class="inline-flex items-center rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600">JUNK</span>`;
    }
    if (category === "CUSTOMER_CARE") {
      return `<span class="inline-flex items-center rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-semibold text-indigo-700 ring-1 ring-inset ring-indigo-600/20">CUSTOMER_CARE</span>`;
    }
    return `<span class="inline-flex items-center rounded-md bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 ring-1 ring-inset ring-emerald-600/20">PROCESS</span>`;
  }

  function effectiveCategory(log) {
    if (log.processing_status === "IGNORED_JUNK") return "IGNORED_JUNK";
    if (log.email_category === "CUSTOMER_CARE") return "CUSTOMER_CARE";
    if (log.processing_status === "FAILED_VALIDATION") return "FAILED_VALIDATION";
    if (log.processing_status === "MANUAL_REVIEW" || log.order_status === "ON_HOLD_RX") {
      return "MANUAL_REVIEW";
    }
    return "SUCCESS";
  }

  function renderStatusBadge(log) {
    if (log.order_status === "ON_HOLD_RX") {
      return `<span class="inline-flex items-center rounded-full bg-amber-50 px-2.5 py-0.5 text-xs font-semibold text-amber-800 ring-1 ring-inset ring-amber-600/20">ON_HOLD_RX</span>`;
    }
    if (log.processing_status === "IGNORED_JUNK") {
      return `<span class="inline-flex items-center rounded-full bg-slate-100 px-2.5 py-0.5 text-xs font-semibold text-slate-600 ring-1 ring-inset ring-slate-400/30">IGNORED_JUNK</span>`;
    }
    if (log.processing_status === "MANUAL_REVIEW") {
      return `<span class="inline-flex items-center rounded-full bg-amber-50 px-2.5 py-0.5 text-xs font-semibold text-amber-800 ring-1 ring-inset ring-amber-600/20">MANUAL_REVIEW</span>`;
    }
    if (log.processing_status === "FAILED_VALIDATION") {
      return `<span class="inline-flex items-center rounded-full bg-rose-50 px-2.5 py-0.5 text-xs font-semibold text-rose-700 ring-1 ring-inset ring-rose-600/20">FAILED_VALIDATION</span>`;
    }
    return `<span class="inline-flex items-center rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-semibold text-emerald-700 ring-1 ring-inset ring-emerald-600/20">SUCCESS</span>`;
  }

  function renderOrderStatusBadge(status) {
    if (status === "ON_HOLD_RX") {
      return `<span class="inline-flex items-center rounded-full bg-amber-50 px-2.5 py-0.5 text-xs font-semibold text-amber-800 ring-1 ring-inset ring-amber-600/20">${escapeHtml(status)}</span>`;
    }
    if (status === "SHIPPED") {
      return `<span class="inline-flex items-center rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-semibold text-emerald-700 ring-1 ring-inset ring-emerald-600/20">${escapeHtml(status)}</span>`;
    }
    if (status === "REJECTED") {
      return `<span class="inline-flex items-center rounded-full bg-rose-50 px-2.5 py-0.5 text-xs font-semibold text-rose-700 ring-1 ring-inset ring-rose-600/20">${escapeHtml(status)}</span>`;
    }
    return `<span class="inline-flex items-center rounded-full bg-slate-100 px-2.5 py-0.5 text-xs font-semibold text-slate-700 ring-1 ring-inset ring-slate-500/20">${escapeHtml(status)}</span>`;
  }

  function updateKPIs() {
    let successCount = 0;
    let reviewCount = 0;
    let failedCount = 0;

    for (const log of state.logs) {
      if (log.processing_status === "FAILED_VALIDATION") {
        failedCount += 1;
      } else if (log.processing_status === "MANUAL_REVIEW" || log.order_status === "ON_HOLD_RX") {
        reviewCount += 1;
      } else if (log.processing_status === "SUCCESS") {
        successCount += 1;
      }
    }

    els.kpiTotal.textContent = String(state.logs.length);
    els.kpiSuccess.textContent = String(successCount);
    els.kpiReview.textContent = String(reviewCount);
    els.kpiFailed.textContent = String(failedCount);
  }

  function getFilteredLogs() {
    const q = state.searchQuery.trim().toLowerCase();
    return state.logs.filter((log) => {
      if (state.statusFilter !== "ALL") {
        if (state.statusFilter === "CUSTOMER_CARE") {
          if (log.email_category !== "CUSTOMER_CARE") return false;
        } else if (state.statusFilter === "IGNORED_JUNK") {
          if (log.processing_status !== "IGNORED_JUNK" && log.email_category !== "JUNK") return false;
        } else if (effectiveCategory(log) !== state.statusFilter) {
          return false;
        }
      }

      if (state.activeFlags.size > 0) {
        const logFlags = getLogFlags(log);
        const matchesAny = Array.from(state.activeFlags).some((f) => logFlags.includes(f));
        if (!matchesAny) return false;
      }

      if (q) {
        const haystack = [
          log.po_number || "",
          log.invoice_number || "",
          log.source_attachment || "",
          log.so_number || "",
          log.bill_to_customer_no || "",
          log.ship_to_customer_no || "",
          log.customer_no !== null && log.customer_no !== undefined ? String(log.customer_no) : "",
          log.email_id || "",
        ]
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(q)) return false;
      }
      return true;
    });
  }

  function renderTable() {
    const rows = getFilteredLogs();
    els.tableMeta.textContent = `Showing ${rows.length} of ${state.logs.length} log entries`;

    if (rows.length === 0) {
      els.tbody.innerHTML = `
        <tr>
          <td colspan="12" class="px-4 py-10 text-center text-sm text-slate-500">
            No matching business order logs found. Click <strong>Run Burst Test</strong> or adjust your filters.
          </td>
        </tr>`;
      return;
    }

    els.tbody.innerHTML = rows
      .map((log) => {
        const poDisplay = log.po_number || log.invoice_number;
        const linkedPeers = Array.isArray(log.same_po_as_attachments) ? log.same_po_as_attachments : [];
        const sourceCell = log.source_attachment
          ? `<div class="flex flex-col gap-0.5">
               <span class="text-xs font-medium text-slate-800">${escapeHtml(log.source_attachment)}</span>
               ${
                 linkedPeers.length > 0
                   ? `<span title="Linked PO also in: ${escapeHtml(linkedPeers.join(", "))}" class="inline-flex w-fit items-center rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700 ring-1 ring-inset ring-indigo-600/20">Linked PO (${linkedPeers.length})</span>`
                   : ""
               }
             </div>`
          : `<span class="text-slate-400">—</span>`;

        const soCell = log.so_number
          ? `<button type="button" data-action="view-so" data-so="${escapeHtml(log.so_number)}" data-log-id="${log.log_id}" class="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-xs font-semibold text-slate-800 hover:bg-slate-200 ring-1 ring-inset ring-slate-300 transition">${escapeHtml(log.so_number)}</button>`
          : `<span class="text-slate-400">—</span>`;

        const billTo = log.bill_to_customer_no || (log.customer_no !== null && log.customer_no !== undefined ? String(log.customer_no) : null);
        const shipTo = log.ship_to_customer_no || (log.customer_no !== null && log.customer_no !== undefined ? String(log.customer_no) : null);
        const flags = getLogFlags(log);

        const primaryActions = [];
        if (log.processing_status === "MANUAL_REVIEW" || log.order_status === "ON_HOLD_RX") {
          if (log.so_number) {
            primaryActions.push(`<button type="button" data-action="review-so" data-so="${escapeHtml(log.so_number)}" data-log-id="${log.log_id}" class="inline-flex items-center rounded-lg bg-amber-500 px-2.5 py-1 text-xs font-semibold text-white shadow-sm hover:bg-amber-600 transition">Review / Approve</button>`);
          } else {
            primaryActions.push(`<button type="button" data-action="review-log" data-log-id="${log.log_id}" class="inline-flex items-center rounded-lg bg-amber-500 px-2.5 py-1 text-xs font-semibold text-white shadow-sm hover:bg-amber-600 transition">Review / Approve</button>`);
          }
        } else if (log.processing_status === "SUCCESS" && log.so_number) {
          primaryActions.push(`<button type="button" data-action="view-so" data-so="${escapeHtml(log.so_number)}" data-log-id="${log.log_id}" class="inline-flex items-center rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 transition">View SO</button>`);
        }

        primaryActions.push(
          `<button type="button" data-action="retry-log" data-log-id="${log.log_id}" title="Retry transaction" class="inline-flex items-center rounded-lg border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-100 transition">Retry</button>`
        );
        primaryActions.push(
          `<button type="button" data-action="delete-log" data-log-id="${log.log_id}" title="Delete audit log row (keeps shipments)" class="inline-flex items-center rounded-lg border border-rose-200 bg-white px-2 py-1 text-xs font-medium text-rose-700 hover:bg-rose-50 transition">Delete</button>`
        );
        const actionCell = `<div class="inline-flex items-center justify-end gap-1.5">${primaryActions.join("")}</div>`;

        return `
          <tr class="hover:bg-slate-50/80 transition-colors">
            <td class="px-3.5 py-3 whitespace-nowrap text-xs text-slate-500">${formatTimestamp(log.created_at)}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs font-mono text-slate-700 max-w-[130px] truncate" title="${escapeHtml(log.email_id)}">${escapeHtml(log.email_id)}</td>
            <td class="px-3.5 py-3 whitespace-nowrap">${renderCategoryBadge(log.email_category || "PROCESS")}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs font-semibold text-slate-900">${poDisplay ? escapeHtml(poDisplay) : '<span class="text-slate-400">—</span>'}</td>
            <td class="px-3.5 py-3 whitespace-nowrap">${sourceCell}</td>
            <td class="px-3.5 py-3 whitespace-nowrap">${soCell}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs text-slate-700">${billTo ? escapeHtml(billTo) : '<span class="text-slate-400">—</span>'}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs text-slate-700">${shipTo ? escapeHtml(shipTo) : '<span class="text-slate-400">—</span>'}</td>
            <td class="px-3.5 py-3">${renderFlagsList(flags)}</td>
            <td class="px-3.5 py-3 whitespace-nowrap">${renderStatusBadge(log)}</td>
            <td class="px-3.5 py-3 text-xs text-slate-600 max-w-md">${escapeHtml(log.comments || "—")}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-right">${actionCell}</td>
          </tr>`;
      })
      .join("");
  }

  function getFilteredShipments() {
    const q = state.searchQuery.trim().toLowerCase();
    return state.shipments.filter((shp) => {
      if (state.activeFlags.size > 0) {
        const shpFlags = Array.isArray(shp.exception_flags) ? shp.exception_flags : [];
        if (!Array.from(state.activeFlags).some((f) => shpFlags.includes(f))) return false;
      }
      if (q) {
        const haystack = [
          shp.shipment_id || "",
          shp.so_number || "",
          shp.po_number || "",
          shp.invoice_number || "",
          shp.customer_name || "",
          shp.customer_no !== null && shp.customer_no !== undefined ? String(shp.customer_no) : "",
          shp.warehouse_code || "",
          shp.shipping_address || "",
        ]
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(q)) return false;
      }
      return true;
    });
  }

  function renderShipmentsTable() {
    els.shipmentsTabCount.textContent = String(state.shipments.length);
    const rows = getFilteredShipments();
    els.shipmentsMeta.textContent = `Showing ${rows.length} of ${state.shipments.length} shipments`;

    if (rows.length === 0) {
      els.shipmentsTbody.innerHTML = `
        <tr>
          <td colspan="10" class="px-4 py-10 text-center text-sm text-slate-500">
            No shipments found. Approve pending orders or run a burst test to generate shipments.
          </td>
        </tr>`;
      return;
    }

    els.shipmentsTbody.innerHTML = rows
      .map((shp) => {
        const statusBadge =
          shp.shipment_status === "SHIPPED"
            ? `<span class="inline-flex items-center rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-semibold text-emerald-700 ring-1 ring-inset ring-emerald-600/20">SHIPPED</span>`
            : `<span class="inline-flex items-center rounded-full bg-amber-50 px-2.5 py-0.5 text-xs font-semibold text-amber-800 ring-1 ring-inset ring-amber-600/20">${escapeHtml(shp.shipment_status)}</span>`;

        const customerDisplay = shp.customer_no
          ? `<div class="text-xs font-medium text-slate-900">${escapeHtml(shp.customer_no)}${shp.customer_name ? ` — ${escapeHtml(shp.customer_name)}` : ""}</div>`
          : `<span class="text-slate-400">—</span>`;

        return `
          <tr class="hover:bg-slate-50/80 transition-colors">
            <td class="px-3.5 py-3 whitespace-nowrap text-xs text-slate-500">${formatTimestamp(shp.created_at)}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs font-mono font-semibold text-slate-900">${escapeHtml(shp.shipment_id)}</td>
            <td class="px-3.5 py-3 whitespace-nowrap">
              <button type="button" data-action="view-so" data-so="${escapeHtml(shp.so_number)}" class="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-xs font-semibold text-slate-800 hover:bg-slate-200 ring-1 ring-inset ring-slate-300 transition">${escapeHtml(shp.so_number)}</button>
            </td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs font-semibold text-slate-900">${escapeHtml(shp.po_number || shp.invoice_number || "—")}</td>
            <td class="px-3.5 py-3 max-w-[200px] truncate" title="${escapeHtml(shp.customer_name || "")}">${customerDisplay}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs font-mono text-slate-700">${escapeHtml(shp.warehouse_code)}</td>
            <td class="px-3.5 py-3">${renderFlagsList(shp.exception_flags || [])}</td>
            <td class="px-3.5 py-3 whitespace-nowrap">${statusBadge}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-xs font-semibold text-slate-900">${shp.total_amount !== null && shp.total_amount !== undefined ? formatCurrency(shp.total_amount) : "—"}</td>
            <td class="px-3.5 py-3 whitespace-nowrap text-right">
              <button type="button" data-action="view-so" data-so="${escapeHtml(shp.so_number)}" class="inline-flex items-center rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 transition">View SO</button>
            </td>
          </tr>`;
      })
      .join("");
  }

  async function fetchLogs() {
    try {
      const resp = await fetch("/api/logs?limit=200");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.logs = await resp.json();
      updateKPIs();
      renderTable();
    } catch (err) {
      els.tableMeta.textContent = `Error loading logs: ${err.message}`;
    }
  }

  async function fetchShipments() {
    try {
      const resp = await fetch("/api/shipments/orders?limit=200");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.shipments = await resp.json();
      renderShipmentsTable();
    } catch (err) {
      els.shipmentsMeta.textContent = `Error loading shipments: ${err.message}`;
    }
  }

  function extractFuzzyCandidateMatches(comments) {
    if (!comments) return [];
    const results = [];
    const sections = comments.match(/(Bill-To|Ship-To|Customer)\s+fuzzy match\s*\(([0-9.]+)\)\s*->\s*Top 3:\s*([^|]+)/gi) || [];
    for (const sec of sections) {
      const m = sec.match(/(Bill-To|Ship-To|Customer)\s+fuzzy match\s*\(([0-9.]+)\)\s*->\s*Top 3:\s*(.+)/i);
      if (!m) continue;
      const party = m[1];
      const bestScore = m[2];
      const items = m[3].split(";").map((s) => s.trim()).filter(Boolean);
      results.push({ party, bestScore, items });
    }
    return results;
  }

  function renderFlaggedItemsBreakdown(flaggedMap) {
    if (!flaggedMap || Object.keys(flaggedMap).length === 0) return "";
    const rows = Object.entries(flaggedMap)
      .map(
        ([flag, skus]) => `
        <div class="flex items-center justify-between gap-3 py-1.5 border-b border-slate-100 last:border-b-0">
          <div>${renderFlagBadge(flag)}</div>
          <div class="text-xs font-mono text-slate-700">${escapeHtml((skus || []).join(", "))}</div>
        </div>`
      )
      .join("");
    return `
      <div class="rounded-xl border border-slate-200 p-4 bg-white">
        <h4 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-2">Flagged Items Breakdown</h4>
        ${rows}
      </div>`;
  }

  function renderFuzzySuggestionsBlock(comments, matchConfidence) {
    const groups = extractFuzzyCandidateMatches(comments);
    if (groups.length === 0) return "";
    const blocks = groups
      .map(
        (g) => `
        <div class="rounded-lg border border-amber-200 bg-white p-3 space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="text-xs font-semibold text-amber-900">${escapeHtml(g.party)} Fuzzy Match Candidates</span>
            <span class="text-[11px] font-medium text-amber-700">Best confidence: ${escapeHtml(g.bestScore)}</span>
          </div>
          <ul class="space-y-1 text-xs text-slate-700">
            ${g.items.map((item) => `<li class="font-mono text-[11px] bg-amber-50/70 px-2 py-1 rounded">${escapeHtml(item)}</li>`).join("")}
          </ul>
        </div>`
      )
      .join("");
    return `
      <div class="rounded-xl border border-amber-300 bg-amber-50/70 p-4 space-y-2.5">
        <div class="flex items-center justify-between">
          <h4 class="text-xs font-semibold uppercase tracking-wider text-amber-900">Top-3 Customer Match Suggestions</h4>
          ${matchConfidence !== null && matchConfidence !== undefined ? `<span class="text-xs font-semibold text-amber-800">Lowest Score: ${Number(matchConfidence).toFixed(2)}</span>` : ""}
        </div>
        ${blocks}
      </div>`;
  }

  function openLogReviewDrawer(logId) {
    const log = state.logs.find((l) => String(l.log_id) === String(logId));
    if (!log) return;

    state.activeSoNumber = null;
    state.activeLogId = log.log_id;
    const poLabel = log.po_number || log.invoice_number || `Log #${log.log_id}`;
    els.drawerTitle.textContent = `Manual Review — ${poLabel}`;
    els.drawerSubtitle.textContent = `Email ${log.email_id} • ${formatTimestamp(log.created_at)}`;
    els.drawerStatusBadge.innerHTML = renderStatusBadge(log);
    els.drawerStatusBadge.className = "inline-flex";

    const flags = getLogFlags(log);
    const linked = Array.isArray(log.same_po_as_attachments) ? log.same_po_as_attachments : [];

    els.drawerBody.innerHTML = `
      <div class="rounded-xl border border-amber-300 bg-amber-50 p-4 space-y-3">
        <div class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
          <div>
            <p class="text-xs font-semibold uppercase tracking-wide text-amber-800">Operator Review Required</p>
            <p class="text-xs text-amber-700 mt-0.5">${escapeHtml(log.comments || "Verify customer match or exception items before releasing.")}</p>
          </div>
          <button id="drawer-resolve-btn" type="button" class="shrink-0 rounded-lg bg-amber-600 px-3.5 py-2 text-xs font-semibold text-white shadow-sm hover:bg-amber-700 transition">
            Approve &amp; Move to Shipment
          </button>
        </div>
        ${
          !log.so_number && log.pending_order_payload && Array.isArray(log.pending_order_payload.items) && log.pending_order_payload.items.length > 0
            ? `<div class="pt-2 border-t border-amber-200/80 flex flex-col sm:flex-row sm:items-center gap-2">
                 <label for="drawer-customer-input" class="text-xs font-medium text-amber-900">Customer No (required if fuzzy match held):</label>
                 <input id="drawer-customer-input" type="number" value="${log.customer_no ? escapeHtml(log.customer_no) : ""}" placeholder="e.g. 200145" class="w-40 rounded-lg border border-amber-300 bg-white px-2.5 py-1 text-xs text-slate-900 focus:border-amber-600 focus:outline-none" />
                 <span class="text-[11px] text-amber-700">OBSOLETE items are automatically excluded from shipment.</span>
               </div>`
            : ""
        }
      </div>

      <div class="grid grid-cols-2 sm:grid-cols-3 gap-3">
        <div class="rounded-lg border border-slate-200 p-3">
          <p class="text-[11px] uppercase tracking-wider text-slate-500">Category</p>
          <div class="mt-1">${renderCategoryBadge(log.email_category || "PROCESS")}</div>
        </div>
        <div class="rounded-lg border border-slate-200 p-3">
          <p class="text-[11px] uppercase tracking-wider text-slate-500">Source File</p>
          <p class="text-xs font-semibold text-slate-900 mt-1 break-all">${escapeHtml(log.source_attachment || "—")}</p>
        </div>
        <div class="rounded-lg border border-slate-200 p-3">
          <p class="text-[11px] uppercase tracking-wider text-slate-500">Flags</p>
          <div class="mt-1">${renderFlagsList(flags)}</div>
        </div>
      </div>

      ${
        linked.length > 0
          ? `<div class="rounded-lg border border-indigo-200 bg-indigo-50/60 p-3 text-xs text-indigo-800"><span class="font-semibold">Linked Attachments (Same PO ${escapeHtml(poLabel)}):</span> ${escapeHtml(linked.join(", "))}</div>`
          : ""
      }

      ${renderFuzzySuggestionsBlock(log.comments, log.match_confidence)}
      ${renderFlaggedItemsBreakdown(log.flagged_items_map)}
    `;

    els.drawerBackdrop.classList.remove("hidden");
    els.drawer.classList.remove("translate-x-full");
    els.drawer.setAttribute("aria-hidden", "false");

    const resolveBtn = document.getElementById("drawer-resolve-btn");
    if (resolveBtn) {
      resolveBtn.addEventListener("click", async () => {
        const custInput = document.getElementById("drawer-customer-input");
        const overrideCust = custInput && custInput.value ? Number(custInput.value) : null;
        const ok = await resolveManualLog(log.log_id, overrideCust);
        if (ok) closeOrderDrawer();
      });
    }
  }

  async function openOrderDrawer(soNumber, logId = null) {
    state.activeSoNumber = soNumber;
    state.activeLogId = logId;
    els.drawerTitle.textContent = `Sales Order ${soNumber}`;
    els.drawerSubtitle.textContent = "Loading order header, lines, and shipment...";
    els.drawerStatusBadge.className = "hidden";
    els.drawerBody.innerHTML = `<div class="py-12 text-center text-sm text-slate-500">Loading order details...</div>`;

    els.drawerBackdrop.classList.remove("hidden");
    els.drawer.classList.remove("translate-x-full");
    els.drawer.setAttribute("aria-hidden", "false");

    try {
      const resp = await fetch(`/api/orders/${encodeURIComponent(soNumber)}`);
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        throw new Error(errBody.detail || `HTTP ${resp.status}`);
      }
      const order = await resp.json();
      const matchingLog =
        state.logs.find((l) => l.so_number === soNumber) ||
        (logId ? state.logs.find((l) => String(l.log_id) === String(logId)) : null);
      renderOrderDrawer(order, matchingLog);
    } catch (err) {
      els.drawerBody.innerHTML = `
        <div class="rounded-lg border border-rose-200 bg-rose-50 p-4 text-sm text-rose-700">
          Failed to load order ${escapeHtml(soNumber)}: ${escapeHtml(err.message)}
        </div>`;
    }
  }

  function renderOrderDrawer(order, matchingLog = null) {
    els.drawerTitle.textContent = order.so_number;
    els.drawerSubtitle.textContent = `PO ${order.po_number || order.invoice_number} • Placed ${formatTimestamp(order.order_date)}`;
    els.drawerStatusBadge.innerHTML = renderOrderStatusBadge(order.status);
    els.drawerStatusBadge.className = "inline-flex";

    const customer = order.customer;
    const shipment = (order.shipments && order.shipments[0]) || null;
    const flags = Array.isArray(order.exception_flags) ? order.exception_flags : [];

    const rxBanner =
      order.status === "ON_HOLD_RX"
        ? `
          <div class="rounded-xl border border-amber-300 bg-amber-50 p-4 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
            <div>
              <p class="text-xs font-semibold uppercase tracking-wide text-amber-800">RX Regulatory Hold</p>
              <p class="text-xs text-amber-700 mt-0.5">This order contains (RX) items and is currently held in ${shipment ? escapeHtml(shipment.shipment_status) : "RESERVED"} status.</p>
            </div>
            <button id="drawer-approve-btn" type="button" class="shrink-0 rounded-lg bg-amber-600 px-3.5 py-2 text-xs font-semibold text-white shadow-sm hover:bg-amber-700 transition">
              Approve &amp; Release Shipment
            </button>
          </div>`
        : "";

    const customerBlock = customer
      ? `
        <div class="rounded-xl border border-slate-200 p-4 bg-slate-50/60">
          <h4 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-2.5">Customer Master Info</h4>
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
            <div><span class="text-slate-500">Customer #:</span> <span class="font-semibold text-slate-900">${escapeHtml(customer.customer_no)}</span></div>
            <div><span class="text-slate-500">Name:</span> <span class="font-semibold text-slate-900">${escapeHtml(customer.customer_name)}</span></div>
            <div><span class="text-slate-500">Bill-To #:</span> <span class="font-semibold text-slate-800">${escapeHtml(order.bill_to_customer_no || customer.customer_no)}</span></div>
            <div><span class="text-slate-500">Ship-To #:</span> <span class="font-semibold text-slate-800">${escapeHtml(order.ship_to_customer_no || customer.customer_no)}</span></div>
            <div><span class="text-slate-500">Email:</span> <span class="text-slate-700">${escapeHtml(customer.customer_email || "—")}</span></div>
            <div><span class="text-slate-500">Phone:</span> <span class="text-slate-700">${escapeHtml(customer.customer_phone || "—")}</span></div>
            <div class="sm:col-span-2"><span class="text-slate-500">Address:</span> <span class="text-slate-700">${escapeHtml([customer.street_address, customer.city, customer.state, customer.zip_code, customer.country].filter(Boolean).join(", "))}</span></div>
          </div>
        </div>`
      : "";

    const shipmentBlock = shipment
      ? `
        <div class="rounded-xl border border-slate-200 p-4 bg-white">
          <div class="flex items-center justify-between mb-2.5">
            <h4 class="text-xs font-semibold uppercase tracking-wider text-slate-500">Warehouse &amp; Shipment</h4>
            <span class="inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-semibold ${
              shipment.shipment_status === "SHIPPED"
                ? "bg-emerald-50 text-emerald-700 ring-1 ring-inset ring-emerald-600/20"
                : "bg-amber-50 text-amber-800 ring-1 ring-inset ring-amber-600/20"
            }">${escapeHtml(shipment.shipment_status)}</span>
          </div>
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
            <div><span class="text-slate-500">Shipment ID:</span> <span class="font-mono font-semibold text-slate-900">${escapeHtml(shipment.shipment_id)}</span></div>
            <div><span class="text-slate-500">Warehouse Code:</span> <span class="font-semibold text-slate-900">${escapeHtml(shipment.warehouse_code)}</span></div>
            <div class="sm:col-span-2"><span class="text-slate-500">Shipping Address:</span> <span class="text-slate-700">${escapeHtml(shipment.shipping_address)}</span></div>
          </div>
        </div>`
      : `
        <div class="rounded-xl border border-dashed border-slate-300 p-4 text-xs text-slate-500">
          No shipment record created yet for this sales order.
        </div>`;

    const linesRows = (order.lines || [])
      .map(
        (line) => `
        <tr>
          <td class="px-3 py-2.5 text-xs text-slate-500">${line.line_number}</td>
          <td class="px-3 py-2.5 text-xs font-mono font-medium text-slate-900">${line.item_id}</td>
          <td class="px-3 py-2.5 text-xs text-slate-700">${escapeHtml(line.item_description || "—")}</td>
          <td class="px-3 py-2.5 text-xs font-semibold text-slate-900 text-right">${line.quantity}</td>
          <td class="px-3 py-2.5 text-xs text-slate-600 text-right">${formatCurrency(line.line_total)}</td>
          <td class="px-3 py-2.5 text-xs">
            <span class="inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-medium ${
              line.fulfillment_type === "DIRECT_DELIVERY"
                ? "bg-indigo-50 text-indigo-700 ring-1 ring-inset ring-indigo-600/20"
                : "bg-slate-100 text-slate-700 ring-1 ring-inset ring-slate-500/20"
            }">${escapeHtml(line.fulfillment_type)}</span>
          </td>
        </tr>`
      )
      .join("");

    els.drawerBody.innerHTML = `
      ${rxBanner}
      <div class="grid grid-cols-3 gap-3">
        <div class="rounded-lg border border-slate-200 p-3">
          <p class="text-[11px] uppercase tracking-wider text-slate-500">Total Amount</p>
          <p class="text-base font-bold text-slate-900 mt-1">${formatCurrency(order.total_amount)}</p>
        </div>
        <div class="rounded-lg border border-slate-200 p-3">
          <p class="text-[11px] uppercase tracking-wider text-slate-500">Source File</p>
          <p class="text-xs font-semibold text-slate-900 mt-1.5 break-all">${escapeHtml(order.source_attachment || "—")}</p>
        </div>
        <div class="rounded-lg border border-slate-200 p-3">
          <p class="text-[11px] uppercase tracking-wider text-slate-500">Flags</p>
          <div class="mt-1.5">${renderFlagsList(flags)}</div>
        </div>
      </div>

      ${matchingLog ? renderFuzzySuggestionsBlock(matchingLog.comments, matchingLog.match_confidence) : ""}
      ${renderFlaggedItemsBreakdown(order.flagged_items_map)}
      ${customerBlock}
      ${shipmentBlock}

      <div class="rounded-xl border border-slate-200 overflow-hidden">
        <div class="px-4 py-2.5 bg-slate-50 border-b border-slate-200">
          <h4 class="text-xs font-semibold uppercase tracking-wider text-slate-500">Order Line Items</h4>
        </div>
        <div class="overflow-x-auto">
          <table class="min-w-full divide-y divide-slate-200 text-left">
            <thead class="bg-slate-50/50">
              <tr>
                <th class="px-3 py-2 text-[11px] font-semibold text-slate-500">#</th>
                <th class="px-3 py-2 text-[11px] font-semibold text-slate-500">Item ID</th>
                <th class="px-3 py-2 text-[11px] font-semibold text-slate-500">Description</th>
                <th class="px-3 py-2 text-[11px] font-semibold text-slate-500 text-right">Qty</th>
                <th class="px-3 py-2 text-[11px] font-semibold text-slate-500 text-right">Line Total</th>
                <th class="px-3 py-2 text-[11px] font-semibold text-slate-500">Fulfillment</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100 bg-white">
              ${linesRows}
            </tbody>
          </table>
        </div>
      </div>

      ${
        order.comments
          ? `<div class="rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs text-slate-600"><span class="font-semibold text-slate-700">Comments:</span> ${escapeHtml(order.comments)}</div>`
          : ""
      }
    `;

    const approveBtn = document.getElementById("drawer-approve-btn");
    if (approveBtn) {
      approveBtn.addEventListener("click", () => approveOrderShipment(order.so_number));
    }
  }

  function closeOrderDrawer() {
    state.activeSoNumber = null;
    state.activeLogId = null;
    els.drawer.classList.add("translate-x-full");
    els.drawer.setAttribute("aria-hidden", "true");
    els.drawerBackdrop.classList.add("hidden");
  }

  async function approveOrderShipment(soNumber) {
    try {
      const resp = await fetch(`/api/shipments/${encodeURIComponent(soNumber)}/approve`, {
        method: "POST",
      });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`);
      showToast(`${soNumber} approved and shipment ${body.shipment_id} released (${body.shipment_status}).`, "success");
      await refreshAll();
      if (state.activeSoNumber === soNumber) {
        await openOrderDrawer(soNumber, state.activeLogId);
      }
    } catch (err) {
      showToast(`Approval failed: ${err.message}`, "error");
    }
  }

  async function resolveManualLog(logId, overrideCustomerNo = null) {
    try {
      const resp = await fetch(`/api/logs/${logId}/resolve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ customer_no: overrideCustomerNo || null }),
      });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`);
      showToast(
        body.so_number
          ? `Log #${logId} approved and moved to ${body.so_number} / shipments.`
          : `Log #${logId} marked as reviewed and resolved.`,
        "success"
      );
      await refreshAll();
      return true;
    } catch (err) {
      showToast(`Failed to approve log #${logId}: ${err.message}`, "error");
      return false;
    }
  }

  async function retryLogTransaction(logId) {
    try {
      const resp = await fetch(`/api/logs/${logId}/retry`, { method: "POST" });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`);
      showToast(body.detail || `Retry triggered for log #${logId}.`, "info");
      await refreshAll();
      if (body.mode === "redis") {
        setTimeout(refreshAll, 1500);
      }
    } catch (err) {
      showToast(`Retry failed for log #${logId}: ${err.message}`, "error");
    }
  }

  async function deleteLogTransaction(logId) {
    if (!window.confirm(`Delete log #${logId} from the dashboard? Existing shipments and sales orders will NOT be affected.`)) {
      return;
    }
    try {
      const resp = await fetch(`/api/logs/${logId}`, { method: "DELETE" });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`);
      showToast(`Deleted log #${logId} (shipments preserved).`, "info");
      await refreshAll();
    } catch (err) {
      showToast(`Delete failed for log #${logId}: ${err.message}`, "error");
    }
  }

  async function runBurstTest() {
    els.burstBtn.disabled = true;
    const origText = els.burstBtn.querySelector("span").textContent;
    els.burstBtn.querySelector("span").textContent = "Dispatching...";
    try {
      const resp = await fetch("/api/test/burst", { method: "POST" });
      const body = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`);
      showToast(`Burst test dispatched ${body.published_count} invoices to Redis Pub-Sub.`, "success");
      setTimeout(fetchLogs, 600);
      setTimeout(fetchLogs, 2000);
    } catch (err) {
      showToast(`Burst test error: ${err.message}`, "error");
    } finally {
      els.burstBtn.disabled = false;
      els.burstBtn.querySelector("span").textContent = origText;
    }
  }

  function renderMailboxes() {
    els.mailboxesCount.textContent = String(state.mailboxes.length);
    if (state.mailboxes.length === 0) {
      els.mailboxesList.innerHTML = `<span class="text-xs text-slate-500">No Gmail mailboxes connected yet — click <strong>Connect Gmail</strong> to enable live inbox polling.</span>`;
      return;
    }

    els.mailboxesList.innerHTML = state.mailboxes
      .map((mb) => {
        const badge = mb.is_active
          ? `<span class="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 ring-1 ring-inset ring-emerald-600/20">
               <span class="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse"></span>
               Live Polling
             </span>`
          : `<span class="inline-flex items-center rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-600 ring-1 ring-inset ring-slate-500/20">Paused</span>`;

        const toggleLabel = mb.is_active ? "Pause" : "Resume";
        return `
          <div class="inline-flex flex-wrap items-center gap-2 rounded-lg border border-slate-200 bg-slate-50/80 px-3 py-1.5">
            <span class="font-medium text-slate-800">${escapeHtml(mb.email_address)}</span>
            ${badge}
            <span class="text-[11px] text-slate-500">Last polled: ${escapeHtml(formatRelativeTime(mb.last_polled_at))}</span>
            <button type="button" data-mailbox-action="toggle" data-mailbox-id="${mb.mailbox_id}" class="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100 transition">${toggleLabel}</button>
            <button type="button" data-mailbox-action="delete" data-mailbox-id="${mb.mailbox_id}" class="rounded border border-rose-200 bg-white px-2 py-0.5 text-[11px] font-medium text-rose-700 hover:bg-rose-50 transition">Disconnect</button>
          </div>`;
      })
      .join("");
  }

  async function fetchMailboxes() {
    try {
      const resp = await fetch("/api/mailboxes");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.mailboxes = await resp.json();
      renderMailboxes();
    } catch (err) {
      els.mailboxesList.textContent = `Unable to load mailboxes (${err.message})`;
    }
  }

  async function toggleMailbox(mailboxId) {
    try {
      const resp = await fetch(`/api/mailboxes/${mailboxId}/toggle`, { method: "POST" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const updated = await resp.json();
      showToast(
        `${updated.email_address} polling ${updated.is_active ? "resumed" : "paused"}.`,
        "info"
      );
      await fetchMailboxes();
    } catch (err) {
      showToast(`Mailbox toggle failed: ${err.message}`, "error");
    }
  }

  async function deleteMailbox(mailboxId) {
    try {
      const resp = await fetch(`/api/mailboxes/${mailboxId}`, { method: "DELETE" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      showToast("Gmail mailbox disconnected.", "info");
      await fetchMailboxes();
    } catch (err) {
      showToast(`Disconnect failed: ${err.message}`, "error");
    }
  }

  function refreshAll() {
    return Promise.all([fetchLogs(), fetchShipments(), fetchMailboxes()]);
  }

  function syncPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.autoRefresh) {
      state.pollTimer = setInterval(refreshAll, POLL_INTERVAL_MS);
      els.liveBadge.className =
        "inline-flex items-center gap-1.5 rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-700 ring-1 ring-inset ring-emerald-600/20";
      els.liveDot.className = "h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse";
      els.liveLabel.textContent = "Live (3s)";
    } else {
      els.liveBadge.className =
        "inline-flex items-center gap-1.5 rounded-full bg-slate-100 px-2.5 py-0.5 text-xs font-medium text-slate-600 ring-1 ring-inset ring-slate-500/20";
      els.liveDot.className = "h-1.5 w-1.5 rounded-full bg-slate-400";
      els.liveLabel.textContent = "Paused";
    }
  }

  function syncFlagPillStyles() {
    const baseClasses = {
      ALL: "flag-pill px-2.5 py-1 rounded-md text-xs font-medium bg-slate-100 text-slate-700 hover:bg-slate-200 transition",
      "HIGH/RUSH": "flag-pill px-2.5 py-1 rounded-md text-xs font-medium bg-rose-50 text-rose-700 ring-1 ring-inset ring-rose-600/20 hover:bg-rose-100 transition",
      RX: "flag-pill px-2.5 py-1 rounded-md text-xs font-medium bg-amber-50 text-amber-800 ring-1 ring-inset ring-amber-600/20 hover:bg-amber-100 transition",
      OBSOLETE: "flag-pill px-2.5 py-1 rounded-md text-xs font-medium bg-red-100 text-red-900 ring-1 ring-inset ring-red-700/20 hover:bg-red-200 transition",
      "999": "flag-pill px-2.5 py-1 rounded-md text-xs font-medium bg-purple-50 text-purple-700 ring-1 ring-inset ring-purple-600/20 hover:bg-purple-100 transition",
      SUPPLEMENTAL: "flag-pill px-2.5 py-1 rounded-md text-xs font-medium bg-sky-50 text-sky-700 ring-1 ring-inset ring-sky-600/20 hover:bg-sky-100 transition",
      SUPERSEDED: "flag-pill px-2.5 py-1 rounded-md text-xs font-medium bg-indigo-50 text-indigo-700 ring-1 ring-inset ring-indigo-600/20 hover:bg-indigo-100 transition",
    };

    els.flagPills.forEach((btn) => {
      const f = btn.dataset.flag;
      if (f === "ALL") {
        btn.className =
          state.activeFlags.size === 0
            ? "flag-pill px-2.5 py-1 rounded-md text-xs font-semibold bg-slate-800 text-white transition"
            : baseClasses.ALL;
      } else if (state.activeFlags.has(f)) {
        btn.className =
          "flag-pill px-2.5 py-1 rounded-md text-xs font-semibold bg-slate-900 text-white ring-2 ring-slate-900/20 transition";
      } else {
        btn.className = baseClasses[f] || baseClasses.ALL;
      }
    });
  }

  // Event Listeners
  els.autoRefreshToggle.addEventListener("change", (e) => {
    state.autoRefresh = e.target.checked;
    syncPolling();
  });

  els.refreshBtn.addEventListener("click", refreshAll);
  els.burstBtn.addEventListener("click", runBurstTest);

  els.mailboxesList.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-mailbox-action]");
    if (!btn) return;
    const id = btn.dataset.mailboxId;
    if (btn.dataset.mailboxAction === "toggle") toggleMailbox(id);
    else if (btn.dataset.mailboxAction === "delete") deleteMailbox(id);
  });

  function setActiveView(viewName) {
    state.activeView = viewName === "shipments" ? "shipments" : "logs";
    els.viewTabs.forEach((t) => {
      const active = t.dataset.view === state.activeView;
      t.className = active
        ? "view-tab px-4 py-1.5 rounded-lg text-xs font-semibold bg-white text-slate-900 shadow-sm transition inline-flex items-center gap-1.5"
        : "view-tab px-4 py-1.5 rounded-lg text-xs font-medium text-slate-600 hover:text-slate-900 transition inline-flex items-center gap-1.5";
    });
    if (state.activeView === "logs") {
      els.logsSection.classList.remove("hidden");
      els.shipmentsSection.classList.add("hidden");
    } else {
      els.logsSection.classList.add("hidden");
      els.shipmentsSection.classList.remove("hidden");
      fetchShipments();
    }
  }

  els.viewTabs.forEach((tab) => {
    tab.addEventListener("click", () => setActiveView(tab.dataset.view));
  });

  els.searchInput.addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    renderTable();
    renderShipmentsTable();
  });

  els.statusPills.forEach((pill) => {
    pill.addEventListener("click", () => {
      state.statusFilter = pill.dataset.status;
      els.statusPills.forEach((btn) => {
        const active = btn.dataset.status === state.statusFilter;
        btn.className = active
          ? "status-pill px-3 py-1.5 rounded-lg text-xs font-semibold bg-slate-900 text-white transition"
          : "status-pill px-3 py-1.5 rounded-lg text-xs font-medium bg-slate-100 text-slate-700 hover:bg-slate-200 transition";
      });
      renderTable();
    });
  });

  els.flagPills.forEach((pill) => {
    pill.addEventListener("click", () => {
      const f = pill.dataset.flag;
      if (f === "ALL") {
        state.activeFlags.clear();
      } else if (state.activeFlags.has(f)) {
        state.activeFlags.delete(f);
      } else {
        state.activeFlags.add(f);
      }
      syncFlagPillStyles();
      renderTable();
      renderShipmentsTable();
    });
  });

  els.tbody.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;
    if (action === "view-so" || action === "review-so") {
      openOrderDrawer(btn.dataset.so, btn.dataset.logId);
    } else if (action === "review-log") {
      openLogReviewDrawer(btn.dataset.logId);
    } else if (action === "retry-log") {
      retryLogTransaction(btn.dataset.logId);
    } else if (action === "delete-log") {
      deleteLogTransaction(btn.dataset.logId);
    }
  });

  els.shipmentsTbody.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action='view-so']");
    if (!btn) return;
    openOrderDrawer(btn.dataset.so);
  });

  els.drawerCloseBtn.addEventListener("click", closeOrderDrawer);
  els.drawerBackdrop.addEventListener("click", closeOrderDrawer);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !els.drawerBackdrop.classList.contains("hidden")) {
      closeOrderDrawer();
    }
  });

  // Check OAuth callback redirect banner (?connected=true&email=...)
  const urlParams = new URLSearchParams(window.location.search);
  if (urlParams.get("connected") === "true") {
    const connectedEmail = urlParams.get("email") || "Gmail mailbox";
    showToast(`Connected ${connectedEmail} for live background polling.`, "success");
    window.history.replaceState({}, document.title, window.location.pathname);
  } else if (urlParams.get("gmail_error")) {
    showToast(`Gmail connection failed: ${urlParams.get("gmail_error")}`, "error");
    window.history.replaceState({}, document.title, window.location.pathname);
  }

  // Initial boot
  syncPolling();
  syncFlagPillStyles();
  refreshAll();
})();
