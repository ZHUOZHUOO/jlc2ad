(() => {
  "use strict";

  const state = {
    theme: "dark",
    leftTab: "search",
    viewTab: "schematic",
    targetMode: "library",
    gridOn: true,
    pads3dOn: true,
    busy: false,
    search: {
      query: "",
      page: 1,
      pageSize: 20,
      totalCount: 0,
      sourceHost: "",
      items: [],
    },
    queue: [],           // array of normalized C-numbers
    knownMeta: {},       // cid -> { mpn, footprint, has3d, title }
    selectedCid: null,
    searchSeq: 0,
    previewSeq: 0,
    libpkgDetectSeq: 0,
    libpkgDebounceTimer: null,
    libpkg: {
      packages: [],
      selectedPath: null,
    },
    preview: null,
    loading2dCid: null,
    loading3dCid: null,
    error3d: null,
    progressHideTimer: null,
    activeSchUnit: 0,
    hiddenLayers: new Set(),
    panZoom: { x: 0, y: 0, scale: 1, dragging: false, startX: 0, startY: 0, baseX: 0, baseY: 0 },
  };

  const $ = (id) => document.getElementById(id);

  const ACTION_ZH = {
    added: "新增",
    overwritten: "覆盖",
    reused: "复用",
    skipped: "跳过",
    unavailable: "无3D",
  };
  const STATUS_ZH = { succeeded: "成功", skipped: "跳过", failed: "失败" };

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function escapeHtml(text) {
    return String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function setStatus(text) {
    $("status-line").textContent = text;
  }

  function appendLog(text, level = "info") {
    const out = $("log-output");
    const line = document.createElement("div");
    line.className = `log-line ${level}`;
    const now = new Date();
    const ts = `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}:${String(now.getSeconds()).padStart(2, "0")}`;
    line.textContent = `[${ts}] ${text}`;
    out.appendChild(line);
    out.scrollTop = out.scrollHeight;
  }

  function openDrawer(tab) {
    const drawer = $("bottom-drawer");
    const wasCollapsed = drawer.classList.contains("collapsed");
    drawer.classList.remove("collapsed");
    $("drawer-toggle-btn").textContent = "▾ 收起";
    if (tab) {
      document.querySelectorAll(".drawer-tab").forEach((b) => {
        b.classList.toggle("active", b.dataset.drawerTab === tab);
      });
      $("drawer-logs").classList.toggle("active", tab === "logs");
      $("drawer-inventory").classList.toggle("active", tab === "inventory");
    }
    if (wasCollapsed) {
      setTimeout(() => {
        if (state.viewTab === "model3d") viewer3d.resize();
      }, 180);
    }
  }

  function toggleDrawer() {
    const drawer = $("bottom-drawer");
    const collapsed = drawer.classList.toggle("collapsed");
    $("drawer-toggle-btn").textContent = collapsed ? "▴ 展开" : "▾ 收起";
    setTimeout(() => {
      if (state.viewTab === "model3d") viewer3d.resize();
    }, 180);
  }

  function setLeftTab(tab) {
    state.leftTab = tab;
    document.querySelectorAll("[data-left-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.leftTab === tab);
    });
    $("left-search").classList.toggle("active", tab === "search");
    $("left-queue").classList.toggle("active", tab === "queue");
  }

  function setTargetMode(mode) {
    state.targetMode = mode;
    document.querySelectorAll("[data-target-mode]").forEach((b) => {
      b.classList.toggle("active", b.dataset.targetMode === mode);
    });
    $("target-library-fields").classList.toggle("hidden", mode !== "library");
    $("target-directory-fields").classList.toggle("hidden", mode !== "directory");
    if (mode === "library") {
      scheduleLibPkgDetect(true);
    } else {
      if (state.libpkgDebounceTimer) {
        clearTimeout(state.libpkgDebounceTimer);
        state.libpkgDebounceTimer = null;
      }
      state.libpkgDetectSeq += 1;
      state.libpkg.packages = [];
      renderLibPkgCard();
    }
  }

  function baseName(filePath) {
    const raw = String(filePath || "").replace(/[\\/]+$/, "");
    if (!raw) return "";
    const idx = Math.max(raw.lastIndexOf("/"), raw.lastIndexOf("\\"));
    return idx >= 0 ? raw.slice(idx + 1) : raw;
  }

  function parentDirName(filePath) {
    const raw = String(filePath || "").replace(/[\\/]+$/, "");
    const idx = Math.max(raw.lastIndexOf("/"), raw.lastIndexOf("\\"));
    if (idx <= 0) return "";
    return baseName(raw.slice(0, idx));
  }

  function getSelectedLibPkg() {
    const pkgs = state.libpkg.packages;
    if (!pkgs.length) return null;
    if (state.libpkg.selectedPath) {
      const hit = pkgs.find((p) => p.libpkg_path === state.libpkg.selectedPath);
      if (hit) return hit;
    }
    return pkgs[0];
  }

  function renderLibPkgCard() {
    const card = $("libpkg-card");
    if (!card) return;
    const pkgs = state.libpkg.packages;
    if (state.targetMode !== "library" || !pkgs.length) {
      card.classList.add("hidden");
      card.classList.remove("is-stale");
      return;
    }

    const pkg = getSelectedLibPkg();
    if (!pkg) {
      card.classList.add("hidden");
      return;
    }
    state.libpkg.selectedPath = pkg.libpkg_path;
    card.classList.remove("hidden");

    const nameEl = $("libpkg-name");
    const selectEl = $("libpkg-select");
    if (pkgs.length === 1) {
      nameEl.classList.remove("hidden");
      selectEl.classList.add("hidden");
      nameEl.textContent = `${pkg.name}.LibPkg`;
      nameEl.title = pkg.libpkg_path || "";
    } else {
      nameEl.classList.add("hidden");
      selectEl.classList.remove("hidden");
      const nameCounts = {};
      for (const item of pkgs) {
        const key = String(item.name || "").toLowerCase();
        nameCounts[key] = (nameCounts[key] || 0) + 1;
      }
      selectEl.innerHTML = "";
      for (const item of pkgs) {
        const opt = document.createElement("option");
        opt.value = item.libpkg_path;
        const dup = nameCounts[String(item.name || "").toLowerCase()] > 1;
        const parent = dup ? parentDirName(item.libpkg_path) : "";
        opt.textContent = parent ? `${item.name}.LibPkg (${parent})` : `${item.name}.LibPkg`;
        opt.title = item.libpkg_path;
        selectEl.appendChild(opt);
      }
      selectEl.value = pkg.libpkg_path;
      selectEl.disabled = state.busy;
    }

    const badge = $("libpkg-status-badge");
    badge.classList.remove("ok", "stale", "unbuilt");
    const isUnbuilt = !pkg.output_exists;
    const isStale = Boolean(pkg.output_exists && pkg.is_stale);
    const needsBuild = isUnbuilt || isStale;
    if (isUnbuilt) {
      badge.classList.add("unbuilt");
      badge.dataset.state = "unbuilt";
      badge.textContent = "未编译";
    } else if (isStale) {
      badge.classList.add("stale");
      badge.dataset.state = "stale";
      badge.textContent = "需重新编译";
    } else {
      badge.classList.add("ok");
      badge.dataset.state = "fresh";
      badge.textContent = "已是最新";
    }
    card.classList.toggle("is-stale", needsBuild);

    const outEl = $("libpkg-output");
    const outName = baseName(pkg.output_intlib_path) || `${pkg.name}.IntLib`;
    outEl.textContent = `输出：${outName}`;
    outEl.title = pkg.output_intlib_path || "";

    const hintEl = $("libpkg-hint");
    const missing = Array.isArray(pkg.missing_documents) ? pkg.missing_documents : [];
    const relocated = Array.isArray(pkg.relocated_documents) ? pkg.relocated_documents : [];
    if (!missing.length && !relocated.length) {
      hintEl.classList.add("hidden");
      hintEl.classList.remove("has-missing");
      hintEl.textContent = "";
      hintEl.title = "";
    } else {
      const summaryParts = [];
      const tipLines = [];
      if (missing.length) {
        summaryParts.push(`缺失 ${missing.length} 个引用文档`);
        for (const doc of missing) {
          tipLines.push(`缺失: ${doc.raw_path || doc.resolved_path}`);
        }
      }
      if (relocated.length) {
        summaryParts.push(`${relocated.length} 个文档已按本地路径重定位`);
        for (const doc of relocated) {
          tipLines.push(`重定位: ${doc.raw_path} -> ${doc.resolved_path}`);
        }
      }
      hintEl.classList.remove("hidden");
      hintEl.classList.toggle("has-missing", missing.length > 0);
      hintEl.textContent = `提示：${summaryParts.join("；")}`;
      hintEl.title = tipLines.join("\n");
    }

    const compileBtn = $("run-compile-intlib-btn");
    compileBtn.textContent = isUnbuilt ? "编译集成库 (.IntLib)" : "重新编译集成库 (.IntLib)";
    compileBtn.classList.toggle("is-stale", needsBuild);
    compileBtn.disabled = state.busy;
  }

  function isIncompleteUncPath(raw) {
    const cleaned = String(raw || "").trim().replace(/^["']+|["']+$/g, "").trim();
    if (!/^(?:\\\\|\/\/)/.test(cleaned)) return false;
    const parts = cleaned.replace(/^[/\\]+/, "").split(/[/\\]+/).filter(Boolean);
    return parts.length < 2;
  }

  function scheduleLibPkgDetect(immediate = false) {
    if (state.libpkgDebounceTimer) {
      clearTimeout(state.libpkgDebounceTimer);
      state.libpkgDebounceTimer = null;
    }
    if (immediate) {
      runDetectLibPkg();
    } else {
      state.libpkgDebounceTimer = setTimeout(() => {
        state.libpkgDebounceTimer = null;
        runDetectLibPkg();
      }, 450);
    }
  }

  async function runDetectLibPkg() {
    const seq = ++state.libpkgDetectSeq;
    if (state.targetMode !== "library") {
      state.libpkg.packages = [];
      renderLibPkgCard();
      return;
    }
    const rawSch = ($("path-schlib").value || "").trim();
    const rawPcb = ($("path-pcblib").value || "").trim();
    const schlib = isIncompleteUncPath(rawSch) ? "" : rawSch;
    const pcblib = isIncompleteUncPath(rawPcb) ? "" : rawPcb;
    if (!schlib && !pcblib) {
      state.libpkg.packages = [];
      state.libpkg.selectedPath = null;
      renderLibPkgCard();
      return;
    }
    const bridge = api();
    if (!bridge || !bridge.detect_libpkg) {
      state.libpkg.packages = [];
      state.libpkg.selectedPath = null;
      renderLibPkgCard();
      return;
    }
    try {
      const resp = await bridge.detect_libpkg({
        mode: state.targetMode,
        schlib,
        pcblib,
      });
      if (seq !== state.libpkgDetectSeq || state.targetMode !== "library") return;
      if (!resp || !resp.ok || !Array.isArray(resp.packages)) {
        state.libpkg.packages = [];
        state.libpkg.selectedPath = null;
        renderLibPkgCard();
        return;
      }
      state.libpkg.packages = resp.packages;
      const keep = resp.packages.some((p) => p.libpkg_path === state.libpkg.selectedPath);
      state.libpkg.selectedPath = keep
        ? state.libpkg.selectedPath
        : (resp.packages[0] ? resp.packages[0].libpkg_path : null);
      renderLibPkgCard();
    } catch (_) {
      if (seq !== state.libpkgDetectSeq) return;
      state.libpkg.packages = [];
      state.libpkg.selectedPath = null;
      renderLibPkgCard();
    }
  }

  function syncQueueBadges() {
    const n = state.queue.length;
    $("top-queue-count").textContent = String(n);
    $("tab-queue-count").textContent = String(n);
    $("btn-queue-count").textContent = String(n);
    renderQueueList();
    renderSearchResults();
    updatePreviewQueueButton();
  }

  function triggerQueuePrefetch(cids) {
    const bridge = api();
    const embed3d = $("opt-embed-3d") ? $("opt-embed-3d").checked : true;
    if (bridge && bridge.preload_queue_parts && embed3d && cids && cids.length) {
      bridge.preload_queue_parts(cids, true).catch(() => {});
    }
  }

  function toggleQueue(cid) {
    const idx = state.queue.indexOf(cid);
    if (idx >= 0) {
      state.queue.splice(idx, 1);
      appendLog(`已从入库队列移除 ${cid}`, "dim");
    } else {
      state.queue.push(cid);
      appendLog(`已加入入库队列：${cid}`, "info");
      triggerQueuePrefetch([cid]);
    }
    syncQueueBadges();
  }

  function addManyToQueue(cids) {
    const newlyAdded = [];
    for (const cid of cids) {
      if (!state.queue.includes(cid)) {
        state.queue.push(cid);
        newlyAdded.push(cid);
      }
    }
    syncQueueBadges();
    if (newlyAdded.length) {
      triggerQueuePrefetch(newlyAdded);
    }
    return newlyAdded.length;
  }

  /* ================= Search ================= */
  async function runSearch(query, page = 1) {
    const trimmed = String(query || "").trim();
    if (!trimmed) return;
    const bridge = api();
    if (!bridge) return;

    const seq = ++state.searchSeq;
    setLeftTab("search");
    state.search.query = trimmed;
    state.search.page = page;
    $("search-input").value = trimmed;
    $("search-submit").disabled = true;
    $("page-prev").disabled = true;
    $("page-next").disabled = true;
    $("search-meta-text").textContent = `正在联网搜索 "${trimmed}"...`;
    $("search-host").textContent = "";
    setStatus(`正在搜索：${trimmed}`);

    try {
      const resp = await bridge.search_parts(trimmed, page, state.search.pageSize);
      if (seq !== state.searchSeq) return;
      if (!resp || !resp.ok) {
        throw new Error((resp && resp.error) || "联网搜索失败");
      }
      const data = resp.data;
      state.search.totalCount = data.total_count || 0;
      state.search.sourceHost = data.source_host || "";
      state.search.items = data.items || [];
      for (const item of state.search.items) {
        state.knownMeta[item.lcsc] = {
          mpn: item.manufacturer_part,
          footprint: item.footprint,
          has3d: item.has_3d,
          title: item.title,
        };
      }
      $("search-meta-text").textContent = `共 ${state.search.totalCount} 颗 · 本页 ${state.search.items.length} 颗`;
      $("search-host").textContent = state.search.sourceHost;
      renderSearchResults();
      setStatus(`搜索完成：找到 ${state.search.totalCount} 颗器件`);
      appendLog(`联网搜索 "${trimmed}" (第 ${page} 页)：命中 ${state.search.totalCount} 颗，本页返回 ${state.search.items.length} 颗`, "info");

      if (state.search.items.length === 1) {
        selectAndPreview(state.search.items[0].lcsc);
      }
    } catch (err) {
      if (seq !== state.searchSeq) return;
      $("search-meta-text").textContent = `搜索失败：${err.message}`;
      $("search-results").innerHTML = `<div class="empty-state"><div class="empty-title">联网搜索失败</div><div class="empty-desc">${escapeHtml(err.message)}</div></div>`;
      $("search-pagination").classList.add("hidden");
      setStatus("搜索失败");
      appendLog(`搜索 "${trimmed}" 失败：${err.message}`, "err");
      openDrawer("logs");
    } finally {
      if (seq === state.searchSeq) {
        $("search-submit").disabled = false;
      }
    }
  }

  function renderSearchResults() {
    const container = $("search-results");
    const items = state.search.items;
    if (!state.search.query) return;

    if (!items.length) {
      container.innerHTML = `<div class="empty-state"><div class="empty-title">未找到匹配的立创标准库器件</div><div class="empty-desc">尝试输入更简短的型号关键词或直接输入立创 C 编号。</div></div>`;
      $("search-pagination").classList.add("hidden");
      return;
    }

    container.innerHTML = "";
    for (const item of items) {
      const inQueue = state.queue.includes(item.lcsc);
      const card = document.createElement("div");
      card.className = "part-card" + (state.selectedCid === item.lcsc ? " selected" : "");
      card.dataset.cid = item.lcsc;

      const isBasic = /basic/i.test(item.part_class || "");
      const classLabel = isBasic ? "基础库" : item.part_class ? "扩展库" : "";

      card.innerHTML = `
        <div class="card-top">
          <div class="card-badges">
            <span class="cid-tag">${escapeHtml(item.lcsc)}</span>
            ${item.has_3d ? `<span class="tag tag-3d">3D</span>` : `<span class="tag">无3D</span>`}
            ${classLabel ? `<span class="tag ${isBasic ? "tag-basic" : ""}">${escapeHtml(classLabel)}</span>` : ""}
          </div>
          <button type="button" class="btn btn-secondary btn-xs ${inQueue ? "queue-btn-in" : ""}" data-toggle-queue="${escapeHtml(item.lcsc)}">
            ${inQueue ? "✓ 已在队列" : "+ 加入"}
          </button>
        </div>
        <div class="card-mpn" title="${escapeHtml(item.manufacturer_part)}">${escapeHtml(item.manufacturer_part)}</div>
        <div class="card-sub">
          <span class="card-fp" title="${escapeHtml(item.footprint)}">${escapeHtml(item.footprint || "—")}</span>
          <span>${escapeHtml(item.manufacturer || "")}</span>
        </div>
        ${item.description ? `<div class="card-desc" title="${escapeHtml(item.description)}">${escapeHtml(item.description)}</div>` : ""}
      `;

      card.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-toggle-queue]");
        if (btn) {
          ev.stopPropagation();
          toggleQueue(btn.dataset.toggleQueue);
          return;
        }
        selectAndPreview(item.lcsc);
      });
      container.appendChild(card);
    }

    const totalPages = Math.max(1, Math.ceil(state.search.totalCount / state.search.pageSize));
    const pag = $("search-pagination");
    if (totalPages > 1) {
      pag.classList.remove("hidden");
      $("page-info").textContent = `第 ${state.search.page} / ${totalPages} 页`;
      $("page-prev").disabled = state.search.page <= 1;
      $("page-next").disabled = state.search.page >= totalPages;
    } else {
      pag.classList.add("hidden");
    }
  }

  function renderQueueList() {
    const container = $("queue-list");
    if (!state.queue.length) {
      container.innerHTML = `
        <div class="empty-state compact">
          <div class="empty-title">队列为空</div>
          <div class="empty-desc">可在左侧搜索结果点击「+ 加入」，或直接在上方批量粘贴 C 编号。</div>
        </div>`;
      return;
    }
    container.innerHTML = "";
    for (const cid of state.queue) {
      const meta = state.knownMeta[cid] || {};
      const row = document.createElement("div");
      row.className = "queue-row" + (state.selectedCid === cid ? " selected" : "");
      row.innerHTML = `
        <div class="queue-row-info">
          <div><span class="cid-tag">${escapeHtml(cid)}</span> ${meta.mpn ? `<span>${escapeHtml(meta.mpn)}</span>` : ""}</div>
          ${meta.footprint ? `<div class="queue-row-meta mono">${escapeHtml(meta.footprint)}</div>` : ""}
        </div>
        <button type="button" class="icon-btn" title="移除" data-remove-cid="${escapeHtml(cid)}">×</button>
      `;
      row.addEventListener("click", (ev) => {
        const rm = ev.target.closest("[data-remove-cid]");
        if (rm) {
          ev.stopPropagation();
          toggleQueue(rm.dataset.removeCid);
          return;
        }
        selectAndPreview(cid);
      });
      container.appendChild(row);
    }
  }

  /* ================= Live Preview (Progressive 2D -> 3D) ================= */
  async function load3dPreview(cid, seq, forceRefresh = false) {
    const bridge = api();
    if (!bridge || !bridge.preview_part_3d) return;
    state.loading3dCid = cid;
    state.error3d = null;
    renderPreviewHeader();
    if (state.viewTab === "model3d") {
      renderCurrentViewTab();
    }

    try {
      const resp = await bridge.preview_part_3d(cid, forceRefresh);
      if (seq !== state.previewSeq || !state.preview || state.preview.lcsc !== cid) return;
      state.loading3dCid = null;
      if (!resp || !resp.ok) {
        throw new Error((resp && resp.error) || "3D 模型加载失败");
      }
      const data = resp.data || {};
      state.preview.model_3d = data.model_3d || null;
      state.preview.embedded_model_count = data.embedded_model_count || 0;
      const mergedWarnings = [...(state.preview.warnings || []), ...(data.warnings || [])];
      state.preview.warnings = [...new Set(mergedWarnings)];
      if (state.knownMeta[cid]) {
        state.knownMeta[cid].has3d = Boolean(state.preview.model_3d);
      }
      renderPreviewHeader();
      renderDiagnostics();
      if (state.viewTab === "model3d") {
        renderCurrentViewTab();
      }
      if (state.preview.model_3d) {
        setStatus(`已加载 ${cid} 原理图、封装与 3D 模型`);
      }
    } catch (err) {
      if (seq !== state.previewSeq || !state.preview || state.preview.lcsc !== cid) return;
      state.loading3dCid = null;
      state.error3d = err.message;
      renderPreviewHeader();
      if (state.viewTab === "model3d") {
        renderCurrentViewTab();
      }
      appendLog(`加载 ${cid} 3D 预览失败：${err.message}`, "warn");
    }
  }

  async function selectAndPreview(cid, forceRefresh = false) {
    const bridge = api();
    if (!bridge) return;
    state.selectedCid = cid;
    state.loading2dCid = cid;
    state.loading3dCid = null;
    state.error3d = null;
    renderSearchResults();
    renderQueueList();

    const seq = ++state.previewSeq;
    $("stage-empty").classList.add("hidden");
    $("stage-loading").classList.remove("hidden");
    $("loading-text").textContent = `正在拉取 ${cid} 的原理图与封装...`;
    setStatus(`正在加载预览：${cid}`);

    const include3d = $("opt-embed-3d").checked;
    const restyle = $("opt-restyle").checked;

    try {
      const resp = bridge.preview_part_2d
        ? await bridge.preview_part_2d(cid, restyle, include3d, forceRefresh)
        : await bridge.preview_part(cid, include3d, restyle, forceRefresh);
      if (seq !== state.previewSeq) return; // stale request superseded
      state.loading2dCid = null;
      if (!resp || !resp.ok) {
        throw new Error((resp && resp.error) || "加载预览失败");
      }
      state.preview = resp.data;
      state.activeSchUnit = 0;
      state.hiddenLayers.clear();
      if (state.preview.design_item_id) {
        state.knownMeta[cid] = {
          mpn: state.preview.design_item_id,
          footprint: state.preview.footprint_name,
          has3d: Boolean(state.preview.model_3d || state.preview.has_3d_model),
          title: state.preview.title,
        };
        renderQueueList();
      }
      $("stage-loading").classList.add("hidden");
      renderPreviewHeader();
      renderDiagnostics();
      renderCurrentViewTab();

      const need3d = Boolean(
        include3d &&
        bridge.preview_part_3d &&
        state.preview.has_3d_model &&
        !state.preview.model_3d
      );
      if (need3d) {
        setStatus(`已加载 ${cid} 原理图与封装，后台正在加载 3D 模型...`);
        // preview_part_2d already invalidated caches and started a fresh 3D preload on forceRefresh.
        load3dPreview(cid, seq, false);
      } else {
        setStatus(`已加载 ${cid} 预览`);
      }
    } catch (err) {
      if (seq !== state.previewSeq) return;
      state.loading2dCid = null;
      $("stage-loading").classList.add("hidden");
      state.preview = {
        lcsc: cid,
        convertible: false,
        error: err.message,
        blockers: [err.message],
        warnings: [],
        footprint_layers: [],
      };
      renderPreviewHeader();
      renderDiagnostics();
      renderCurrentViewTab();
      setStatus(`预览 ${cid} 失败`);
      appendLog(`预览 ${cid} 失败：${err.message}`, "err");
    }
  }

  function updatePreviewQueueButton() {
    const btn = $("pv-queue-toggle");
    if (!state.selectedCid) {
      btn.classList.add("hidden");
      return;
    }
    btn.classList.remove("hidden");
    const inQ = state.queue.includes(state.selectedCid);
    btn.textContent = inQ ? "✓ 已在队列" : "+ 加入队列";
    btn.classList.toggle("queue-btn-in", inQ);
  }

  function renderPreviewHeader() {
    const pv = state.preview;
    if (!pv) return;
    $("pv-lcsc").textContent = pv.lcsc;
    $("pv-mpn").textContent = pv.design_item_id || pv.title || pv.lcsc;

    const badge = $("pv-status-badge");
    badge.classList.remove("hidden", "ok", "blocked");
    if (pv.convertible) {
      badge.classList.add("ok");
      badge.textContent = "✓ 可无损转换";
    } else {
      badge.classList.add("blocked");
      badge.textContent = "✕ 存在阻断项";
    }

    $("pv-footprint").textContent = pv.footprint_name ? `封装: ${pv.footprint_name}` : "";
    $("pv-counts").textContent = pv.pin_count || pv.pad_count ? `${pv.pin_count} 引脚 / ${pv.pad_count} 焊盘` : "";
    const mfg = String(pv.manufacturer || "").trim();
    $("pv-mfg").textContent = /^(null|none|undefined)$/i.test(mfg) ? "" : mfg;

    const dsBtn = $("pv-datasheet-btn");
    if (pv.datasheet_url) {
      dsBtn.classList.remove("hidden");
      dsBtn.dataset.url = pv.datasheet_url;
    } else {
      dsBtn.classList.add("hidden");
      dsBtn.dataset.url = "";
    }
    $("pv-refresh-btn").classList.remove("hidden");
    updatePreviewQueueButton();

    const tag3d = $("pv-3d-tag");
    tag3d.classList.remove("hidden", "loading");
    if (state.loading3dCid === pv.lcsc) {
      tag3d.classList.add("loading");
      tag3d.textContent = "加载中…";
    } else if (pv.model_3d) {
      tag3d.textContent = "有 3D";
    } else if (pv.has_3d_model && !$("opt-embed-3d").checked) {
      tag3d.textContent = "未开启";
    } else if (state.error3d) {
      tag3d.textContent = "加载失败";
    } else {
      tag3d.textContent = "无 3D";
    }
  }

  function renderDiagnostics() {
    const pv = state.preview;
    const bar = $("pv-diagnostics");
    const list = $("diag-list");
    if (!pv || (!pv.blockers.length && !pv.warnings.length)) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    bar.classList.toggle("has-blockers", pv.blockers.length > 0);
    const parts = [];
    if (pv.blockers.length) parts.push(`${pv.blockers.length} 项阻断`);
    if (pv.warnings.length) parts.push(`${pv.warnings.length} 条提示`);
    $("diag-title").textContent = `预检信息：${parts.join("，")}`;

    list.innerHTML = "";
    for (const b of pv.blockers) {
      const li = document.createElement("li");
      li.className = "blocker";
      li.textContent = `[阻断] ${b}`;
      list.appendChild(li);
    }
    for (const w of pv.warnings) {
      const li = document.createElement("li");
      li.className = "warning";
      li.textContent = `[提示] ${w}`;
      list.appendChild(li);
    }
    list.classList.toggle("hidden", pv.blockers.length === 0);
    $("diag-toggle").textContent = list.classList.contains("hidden") ? "展开详情" : "收起详情";
  }

  function setViewTab(tab) {
    state.viewTab = tab;
    document.querySelectorAll("[data-view-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.viewTab === tab);
    });
    const is3d = tab === "model3d";
    $("controls-2d").classList.toggle("hidden", is3d);
    $("controls-3d").classList.toggle("hidden", !is3d);
    renderCurrentViewTab();
  }

  function parseSafeSvg(svgText) {
    const doc = new DOMParser().parseFromString(svgText, "image/svg+xml");
    const svg = doc.querySelector("svg");
    if (!svg || doc.querySelector("parsererror")) return null;
    svg.querySelectorAll("script, foreignObject").forEach((node) => node.remove());
    return document.importNode(svg, true);
  }

  function renderLayerBar(layers) {
    const bar = $("layer-bar");
    const pills = $("layer-pills");
    const barLabel = bar.querySelector(".layer-bar-label");
    const barActions = bar.querySelector(".layer-bar-actions");

    if (state.viewTab === "schematic" && state.preview && (state.preview.part_count || 1) > 1) {
      const partSvgs = state.preview.schematic_part_svgs || [];
      if (partSvgs.length > 1) {
        bar.classList.remove("hidden");
        barLabel.textContent = "符号单元";
        barActions.classList.add("hidden");
        pills.innerHTML = "";
        partSvgs.forEach((_, idx) => {
          const pill = document.createElement("button");
          pill.type = "button";
          const letter = String.fromCharCode(65 + idx);
          pill.className = "layer-pill" + (state.activeSchUnit === idx ? "" : " off");
          pill.textContent = `Part ${letter}`;
          pill.addEventListener("click", () => {
            state.activeSchUnit = idx;
            renderCurrentViewTab();
          });
          pills.appendChild(pill);
        });
        return;
      }
    }

    if (state.viewTab !== "footprint" || !layers || !layers.length) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    barLabel.textContent = "图层";
    barActions.classList.remove("hidden");
    pills.innerHTML = "";
    for (const layer of layers) {
      const pill = document.createElement("button");
      pill.type = "button";
      const hidden = state.hiddenLayers.has(layer.id);
      pill.className = "layer-pill" + (hidden ? " off" : "");
      pill.dataset.layerId = layer.id;
      pill.innerHTML = `<span class="layer-dot" style="background:${escapeHtml(layer.color)}"></span><span>${escapeHtml(layer.display_name)}</span><span class="mono muted">(${layer.primitive_count})</span>`;
      pill.addEventListener("click", () => {
        if (state.hiddenLayers.has(layer.id)) {
          state.hiddenLayers.delete(layer.id);
        } else {
          state.hiddenLayers.add(layer.id);
        }
        applyLayerVisibility();
        renderLayerBar(layers);
      });
      pills.appendChild(pill);
    }
  }

  function applyLayerVisibility() {
    const svg = $("svg-transform").querySelector("svg");
    if (!svg) return;
    svg.querySelectorAll("g[id^='layer-']").forEach((g) => {
      g.style.display = state.hiddenLayers.has(g.id) ? "none" : "";
    });
  }

  function renderCurrentViewTab() {
    const stage = $("viewport-stage");
    stage.classList.remove("mode-schematic", "mode-footprint", "mode-model3d");
    stage.classList.add(`mode-${state.viewTab}`);
    stage.classList.toggle("stage-grid", state.gridOn);

    const pv = state.preview;
    if (state.loading2dCid) {
      $("stage-empty").classList.add("hidden");
      $("stage-svg-layer").classList.add("hidden");
      $("stage-3d-layer").classList.add("hidden");
      $("layer-bar").classList.add("hidden");
      $("stage-loading").classList.remove("hidden");
      return;
    }
    if (!pv) {
      $("stage-empty").classList.remove("hidden");
      $("stage-svg-layer").classList.add("hidden");
      $("stage-3d-layer").classList.add("hidden");
      $("layer-bar").classList.add("hidden");
      return;
    }

    if (state.viewTab === "model3d") {
      $("layer-bar").classList.add("hidden");
      $("stage-svg-layer").classList.add("hidden");
      if (state.loading3dCid === pv.lcsc) {
        $("stage-3d-layer").classList.add("hidden");
        $("stage-empty").classList.add("hidden");
        $("stage-loading").classList.remove("hidden");
        $("loading-text").textContent = `正在加载 ${pv.lcsc} 的 3D 模型...`;
        return;
      }
      $("stage-loading").classList.add("hidden");
      if (!pv.model_3d) {
        $("stage-3d-layer").classList.add("hidden");
        $("stage-empty").classList.remove("hidden");
        if (state.error3d) {
          $("stage-empty").querySelector(".placeholder-title").textContent = "3D 模型加载失败";
          $("stage-empty").querySelector(".placeholder-desc").textContent = state.error3d;
        } else {
          $("stage-empty").querySelector(".placeholder-title").textContent = "该器件无可用 3D 模型";
          $("stage-empty").querySelector(".placeholder-desc").textContent =
            $("opt-embed-3d").checked
              ? "立创官方标准库暂未提供此器件的 3D 模型，原理图与封装仍可正常导入。"
              : "当前未勾选「嵌入 3D 模型」，勾选后将自动加载 3D 预览。";
        }
        return;
      }
      $("stage-empty").classList.add("hidden");
      $("stage-3d-layer").classList.remove("hidden");
      viewer3d.setModel(pv.model_3d);
      return;
    }

    if (state.loading3dCid === pv.lcsc) {
      // Never block 2D Schematic/Footprint tabs while 3D loads in background.
      $("stage-loading").classList.add("hidden");
    }

    $("stage-3d-layer").classList.add("hidden");
    let svgText = pv.footprint_svg;
    if (state.viewTab === "schematic") {
      const partSvgs = pv.schematic_part_svgs || [];
      svgText = partSvgs.length ? (partSvgs[state.activeSchUnit] || partSvgs[0]) : pv.schematic_svg;
    }
    renderLayerBar(pv.footprint_layers);

    if (!svgText) {
      $("stage-svg-layer").classList.add("hidden");
      $("stage-empty").classList.remove("hidden");
      $("stage-empty").querySelector(".placeholder-title").textContent = pv.error ? "预览加载失败" : "暂无可显示的矢量预览";
      $("stage-empty").querySelector(".placeholder-desc").textContent = pv.error || "请检查下方阻断项或点击刷新重试。";
      return;
    }

    const svgEl = parseSafeSvg(svgText);
    if (!svgEl) {
      $("stage-svg-layer").classList.add("hidden");
      $("stage-empty").classList.remove("hidden");
      return;
    }

    // Ensure explicit intrinsic dimensions from viewBox so zoom-to-fit is deterministic.
    const vb = (svgEl.getAttribute("viewBox") || "").trim().split(/[\s,]+/).map(Number);
    if (vb.length === 4 && vb[2] > 0 && vb[3] > 0) {
      svgEl.setAttribute("width", String(vb[2]));
      svgEl.setAttribute("height", String(vb[3]));
    }

    const wrap = $("svg-transform");
    wrap.innerHTML = "";
    wrap.appendChild(svgEl);
    $("stage-empty").classList.add("hidden");
    $("stage-svg-layer").classList.remove("hidden");

    if (state.viewTab === "footprint") {
      applyLayerVisibility();
    }
    fitSvgToStage();
  }

  /* ================= 2D Pan & Zoom ================= */
  function applySvgTransform() {
    const pz = state.panZoom;
    $("svg-transform").style.transform = `translate(${pz.x}px, ${pz.y}px) scale(${pz.scale})`;
    $("zoom-readout").textContent = `${Math.round(pz.scale * 100)}%`;
  }

  function fitSvgToStage() {
    const stage = $("stage-svg-layer");
    const svg = $("svg-transform").querySelector("svg");
    if (!svg || !stage.clientWidth || !stage.clientHeight) return;
    const vb = (svg.getAttribute("viewBox") || "").trim().split(/[\s,]+/).map(Number);
    const w = vb.length === 4 && vb[2] > 0 ? vb[2] : parseFloat(svg.getAttribute("width")) || 200;
    const h = vb.length === 4 && vb[3] > 0 ? vb[3] : parseFloat(svg.getAttribute("height")) || 200;
    const pad = 42;
    const scale = Math.min((stage.clientWidth - pad * 2) / w, (stage.clientHeight - pad * 2) / h);
    state.panZoom.scale = Math.max(0.05, Math.min(scale, 160));
    state.panZoom.x = (stage.clientWidth - w * state.panZoom.scale) / 2;
    state.panZoom.y = (stage.clientHeight - h * state.panZoom.scale) / 2;
    applySvgTransform();
  }

  function zoomSvgAt(factor, cx, cy) {
    const pz = state.panZoom;
    const next = Math.max(0.05, Math.min(pz.scale * factor, 300));
    const ratio = next / pz.scale;
    pz.x = cx - (cx - pz.x) * ratio;
    pz.y = cy - (cy - pz.y) * ratio;
    pz.scale = next;
    applySvgTransform();
  }

  /* ================= Interactive 3D Viewer (WebGL + 2D Fallback) ================= */
  const viewer3d = (() => {
    let canvas, gl, progMesh, progLine;
    let meshBuf = null, normBuf = null, colorBuf = null, triVertCount = 0;
    let gridBuf = null, gridVertCount = 0;
    let padBuf = null, padVertCount = 0;
    let silkBuf = null, silkVertCount = 0;
    let model = null;
    let center = [0, 0, 0];
    let radius = 5;
    let yaw = -0.62;
    let pitch = 0.56;
    let zoom = 1.0;
    let dragging = false;
    let lastX = 0, lastY = 0;
    let useWebGL = false;

    const VS_MESH = `
      attribute vec3 aPos;
      attribute vec3 aNorm;
      attribute vec3 aColor;
      uniform mat4 uMvp;
      uniform mat3 uNormMat;
      varying vec3 vNorm;
      varying vec3 vColor;
      void main() {
        gl_Position = uMvp * vec4(aPos, 1.0);
        vNorm = normalize(uNormMat * aNorm);
        vColor = aColor;
      }`;
    const FS_MESH = `
      precision mediump float;
      varying vec3 vNorm;
      varying vec3 vColor;
      void main() {
        vec3 n = normalize(vNorm);
        if (!gl_FrontFacing) n = -n;
        float l1 = max(dot(n, normalize(vec3(0.45, 0.55, 0.85))), 0.0);
        float l2 = max(dot(n, normalize(vec3(-0.6, -0.35, 0.45))), 0.0);
        float rim = pow(1.0 - abs(n.z), 2.0) * 0.14;
        vec3 base = max(vColor, vec3(0.18, 0.20, 0.24));
        vec3 col = base * (0.36 + 0.56 * l1 + 0.24 * l2) + vec3(rim);
        gl_FragColor = vec4(min(col, vec3(1.0)), 1.0);
      }`;
    const VS_LINE = `
      attribute vec3 aPos;
      uniform mat4 uMvp;
      void main() { gl_Position = uMvp * vec4(aPos, 1.0); }`;
    const FS_LINE = `
      precision mediump float;
      uniform vec4 uColor;
      void main() { gl_FragColor = uColor; }`;

    function compile(type, src) {
      const s = gl.createShader(type);
      gl.shaderSource(s, src);
      gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) return null;
      return s;
    }

    function link(vsSrc, fsSrc, attribs = []) {
      const vs = compile(gl.VERTEX_SHADER, vsSrc);
      const fs = compile(gl.FRAGMENT_SHADER, fsSrc);
      if (!vs || !fs) return null;
      const p = gl.createProgram();
      gl.attachShader(p, vs);
      gl.attachShader(p, fs);
      attribs.forEach((name, idx) => gl.bindAttribLocation(p, idx, name));
      gl.linkProgram(p);
      return gl.getProgramParameter(p, gl.LINK_STATUS) ? p : null;
    }

    function init() {
      canvas = $("canvas-3d");
      gl = canvas.getContext("webgl", { antialias: true, alpha: true });
      if (gl) {
        progMesh = link(VS_MESH, FS_MESH, ["aPos", "aNorm", "aColor"]);
        progLine = link(VS_LINE, FS_LINE, ["aPos"]);
        useWebGL = Boolean(progMesh && progLine);
        if (!useWebGL) {
          // A canvas bound to a WebGL context cannot return a 2D context; replace it before fallback.
          const fresh = canvas.cloneNode(false);
          canvas.replaceWith(fresh);
          canvas = fresh;
          gl = null;
        }
      }

      const stage = $("stage-3d-layer");
      stage.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        dragging = true;
        lastX = e.clientX;
        lastY = e.clientY;
        stage.classList.add("dragging");
      });
      window.addEventListener("mousemove", (e) => {
        if (!dragging) return;
        yaw -= (e.clientX - lastX) * 0.01;
        pitch = Math.max(-Math.PI / 2 + 0.02, Math.min(Math.PI / 2 - 0.02, pitch + (e.clientY - lastY) * 0.01));
        lastX = e.clientX;
        lastY = e.clientY;
        render();
      });
      window.addEventListener("mouseup", () => {
        dragging = false;
        stage.classList.remove("dragging");
      });
      stage.addEventListener("wheel", (e) => {
        e.preventDefault();
        zoom = Math.max(0.25, Math.min(8.0, zoom * (e.deltaY < 0 ? 1.12 : 0.89)));
        render();
      }, { passive: false });
      stage.addEventListener("dblclick", () => setPreset("iso"));
    }

    function setPreset(name) {
      zoom = 1.0;
      if (name === "top") { yaw = 0; pitch = Math.PI / 2 - 0.001; }
      else if (name === "front") { yaw = 0; pitch = 0.02; }
      else if (name === "side") { yaw = Math.PI / 2; pitch = 0.02; }
      else { yaw = -0.62; pitch = 0.56; }
      render();
    }

    function setModel(data) {
      if (model === data) {
        resize();
        return;
      }
      model = data;
      const b = data.bounds_mm;
      center = [(b[0] + b[3]) / 2, (b[1] + b[4]) / 2, (b[2] + b[5]) / 2];
      const dx = b[3] - b[0], dy = b[4] - b[1], dz = b[5] - b[2];
      radius = Math.max(0.5, Math.hypot(dx, dy, dz) / 2);

      $("hud-3d").textContent =
        `${dx.toFixed(2)} × ${dy.toFixed(2)} × ${dz.toFixed(2)} mm · ${data.triangle_count} 三角面` +
        (data.decimated ? "（简化预览）" : "");

      if (useWebGL) {
        uploadBuffers(data);
      }
      setPreset("iso");
      resize();
    }

    function uploadBuffers(data) {
      const verts = data.vertices;
      const tris = data.triangles;
      const mats = data.materials || [];
      const triMats = data.triangle_materials || [];
      const hasMats = mats.length > 0 && triMats.length === Math.floor(tris.length / 3);
      const nTris = Math.floor(tris.length / 3);
      const posArr = new Float32Array(nTris * 9);
      const normArr = new Float32Array(nTris * 9);
      const colorArr = new Float32Array(nTris * 9);

      for (let t = 0; t < nTris; t++) {
        const i0 = tris[t * 3] * 3;
        const i1 = tris[t * 3 + 1] * 3;
        const i2 = tris[t * 3 + 2] * 3;
        const x0 = verts[i0] - center[0], y0 = verts[i0 + 1] - center[1], z0 = verts[i0 + 2] - center[2];
        const x1 = verts[i1] - center[0], y1 = verts[i1 + 1] - center[1], z1 = verts[i1 + 2] - center[2];
        const x2 = verts[i2] - center[0], y2 = verts[i2 + 1] - center[1], z2 = verts[i2 + 2] - center[2];

        const ux = x1 - x0, uy = y1 - y0, uz = z1 - z0;
        const vx = x2 - x0, vy = y2 - y0, vz = z2 - z0;
        let nx = uy * vz - uz * vy;
        let ny = uz * vx - ux * vz;
        let nz = ux * vy - uy * vx;
        const len = Math.hypot(nx, ny, nz) || 1;
        nx /= len; ny /= len; nz /= len;

        let cr = 0.46, cg = 0.66, cb = 0.84;
        if (hasMats) {
          const mi = triMats[t];
          if (mi >= 0 && mi < mats.length) {
            cr = mats[mi][0]; cg = mats[mi][1]; cb = mats[mi][2];
          }
        }

        const base = t * 9;
        posArr[base] = x0; posArr[base + 1] = y0; posArr[base + 2] = z0;
        posArr[base + 3] = x1; posArr[base + 4] = y1; posArr[base + 5] = z1;
        posArr[base + 6] = x2; posArr[base + 7] = y2; posArr[base + 8] = z2;
        for (let k = 0; k < 3; k++) {
          normArr[base + k * 3] = nx;
          normArr[base + k * 3 + 1] = ny;
          normArr[base + k * 3 + 2] = nz;
          colorArr[base + k * 3] = cr;
          colorArr[base + k * 3 + 1] = cg;
          colorArr[base + k * 3 + 2] = cb;
        }
      }
      triVertCount = nTris * 3;
      if (!meshBuf) meshBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, meshBuf);
      gl.bufferData(gl.ARRAY_BUFFER, posArr, gl.STATIC_DRAW);

      if (!normBuf) normBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, normBuf);
      gl.bufferData(gl.ARRAY_BUFFER, normArr, gl.STATIC_DRAW);

      if (!colorBuf) colorBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, colorBuf);
      gl.bufferData(gl.ARRAY_BUFFER, colorArr, gl.STATIC_DRAW);

      // Z=0 reference grid
      const span = Math.ceil(radius * 1.6);
      const step = span > 15 ? 5 : span > 5 ? 2 : 1;
      const gLines = [];
      const z0 = -center[2];
      for (let v = -span; v <= span; v += step) {
        gLines.push(v, -span, z0, v, span, z0);
        gLines.push(-span, v, z0, span, v, z0);
      }
      gridVertCount = gLines.length / 3;
      if (!gridBuf) gridBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, gridBuf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(gLines), gl.STATIC_DRAW);

      // Copper pad outlines at Z=0
      const pLines = [];
      for (const pad of data.pad_outlines_mm || []) {
        const pts = pad.corners_mm || [];
        for (let i = 0; i < pts.length; i++) {
          const a = pts[i], b = pts[(i + 1) % pts.length];
          pLines.push(a[0] - center[0], a[1] - center[1], z0 + 0.015);
          pLines.push(b[0] - center[0], b[1] - center[1], z0 + 0.015);
        }
      }
      padVertCount = pLines.length / 3;
      if (!padBuf) padBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, padBuf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(pLines), gl.STATIC_DRAW);

      // Silkscreen (Top/Bottom Overlay) lines at Z=0
      const rawSilk = data.silkscreen_lines_mm || [];
      const sLines = [];
      for (let i = 0; i + 3 < rawSilk.length; i += 4) {
        sLines.push(
          rawSilk[i] - center[0], rawSilk[i + 1] - center[1], z0 + 0.018,
          rawSilk[i + 2] - center[0], rawSilk[i + 3] - center[1], z0 + 0.018,
        );
      }
      silkVertCount = sLines.length / 3;
      if (!silkBuf) silkBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, silkBuf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(sLines), gl.STATIC_DRAW);
    }

    function resize() {
      if (!canvas) return;
      const stage = $("stage-3d-layer");
      const dpr = window.devicePixelRatio || 1;
      const w = Math.max(1, stage.clientWidth);
      const h = Math.max(1, stage.clientHeight);
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
      if (useWebGL) gl.viewport(0, 0, canvas.width, canvas.height);
      render();
    }

    function buildMatrices(aspect) {
      const cy = Math.cos(yaw), sy = Math.sin(yaw);
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      // Right-handed Z-up camera orbit:
      // View basis: right=(cy, sy, 0), up=(-sy*sp, cy*sp, cp), fwd=(-sy*cp, cy*cp, -sp)
      const rx = cy, ry = sy, rz = 0;
      const ux = -sy * sp, uy = cy * sp, uz = cp;
      const fx = -sy * cp, fy = cy * cp, fz = -sp;

      const half = (radius * 1.55) / zoom;
      const sx = 1 / (half * aspect);
      const syScale = 1 / half;
      const sz = 1 / (radius * 6);

      // Column-major 4x4 orthographic MVP
      const mvp = new Float32Array([
        rx * sx, ux * syScale, fx * sz, 0,
        ry * sx, uy * syScale, fy * sz, 0,
        rz * sx, uz * syScale, fz * sz, 0,
        0,       0,            0,       1,
      ]);
      const normMat = new Float32Array([
        rx, ux, -fx,
        ry, uy, -fy,
        rz, uz, -fz,
      ]);
      return { mvp, normMat };
    }

    function render() {
      if (!model || !canvas || !canvas.width || !canvas.height) return;
      if (!useWebGL) {
        renderFallback2D();
        return;
      }
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.enable(gl.DEPTH_TEST);
      gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);

      const { mvp, normMat } = buildMatrices(canvas.width / canvas.height);

      // 1) Reference Grid
      gl.useProgram(progLine);
      const uLineMvp = gl.getUniformLocation(progLine, "uMvp");
      const uLineCol = gl.getUniformLocation(progLine, "uColor");
      const aLinePos = 0;
      gl.uniformMatrix4fv(uLineMvp, false, mvp);

      if (gridVertCount > 0) {
        gl.enable(gl.BLEND);
        gl.enableVertexAttribArray(aLinePos);
        gl.bindBuffer(gl.ARRAY_BUFFER, gridBuf);
        gl.vertexAttribPointer(aLinePos, 3, gl.FLOAT, false, 0, 0);
        gl.uniform4f(uLineCol, 0.45, 0.55, 0.72, 0.22);
        gl.drawArrays(gl.LINES, 0, gridVertCount);
        gl.disableVertexAttribArray(aLinePos);
        gl.disable(gl.BLEND);
      }

      // 2) Shaded 3D Mesh
      if (triVertCount > 0) {
        gl.disable(gl.BLEND);
        gl.useProgram(progMesh);
        gl.uniformMatrix4fv(gl.getUniformLocation(progMesh, "uMvp"), false, mvp);
        gl.uniformMatrix3fv(gl.getUniformLocation(progMesh, "uNormMat"), false, normMat);
        const aPos = 0, aNorm = 1, aColor = 2;
        gl.enableVertexAttribArray(aPos);
        gl.bindBuffer(gl.ARRAY_BUFFER, meshBuf);
        gl.vertexAttribPointer(aPos, 3, gl.FLOAT, false, 0, 0);
        gl.enableVertexAttribArray(aNorm);
        gl.bindBuffer(gl.ARRAY_BUFFER, normBuf);
        gl.vertexAttribPointer(aNorm, 3, gl.FLOAT, false, 0, 0);
        gl.enableVertexAttribArray(aColor);
        gl.bindBuffer(gl.ARRAY_BUFFER, colorBuf);
        gl.vertexAttribPointer(aColor, 3, gl.FLOAT, false, 0, 0);
        gl.drawArrays(gl.TRIANGLES, 0, triVertCount);
        gl.disableVertexAttribArray(aColor);
        gl.disableVertexAttribArray(aNorm);
        gl.disableVertexAttribArray(aPos);
      }

      // 3) Footprint Overlay: Copper Pad Outlines + Silkscreen (always visible overlay)
      if (state.pads3dOn && (padVertCount > 0 || silkVertCount > 0)) {
        gl.disable(gl.DEPTH_TEST);
        gl.enable(gl.BLEND);
        gl.useProgram(progLine);
        gl.uniformMatrix4fv(uLineMvp, false, mvp);
        gl.enableVertexAttribArray(aLinePos);
        if (padVertCount > 0) {
          gl.bindBuffer(gl.ARRAY_BUFFER, padBuf);
          gl.vertexAttribPointer(aLinePos, 3, gl.FLOAT, false, 0, 0);
          gl.uniform4f(uLineCol, 0.98, 0.68, 0.2, 0.92);
          gl.drawArrays(gl.LINES, 0, padVertCount);
        }
        if (silkVertCount > 0) {
          gl.bindBuffer(gl.ARRAY_BUFFER, silkBuf);
          gl.vertexAttribPointer(aLinePos, 3, gl.FLOAT, false, 0, 0);
          gl.uniform4f(uLineCol, 0.99, 0.91, 0.30, 0.92);
          gl.drawArrays(gl.LINES, 0, silkVertCount);
        }
        gl.disableVertexAttribArray(aLinePos);
        gl.disable(gl.BLEND);
        gl.enable(gl.DEPTH_TEST);
      }
    }

    function renderFallback2D() {
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      const w = canvas.width, h = canvas.height;
      ctx.clearRect(0, 0, w, h);
      const cy = Math.cos(yaw), sy = Math.sin(yaw);
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      const scale = (Math.min(w, h) * 0.34 * zoom) / radius;
      const project = (x, y, z) => {
        const px = x - center[0], py = y - center[1], pz = z - center[2];
        const rx = cy * px + sy * py;
        const ry = -sy * sp * px + cy * sp * py + cp * pz;
        return [w / 2 + rx * scale, h / 2 - ry * scale];
      };
      ctx.strokeStyle = "rgba(110, 168, 214, 0.6)";
      ctx.lineWidth = 1;
      const verts = model.vertices, tris = model.triangles;
      const stride = Math.max(1, Math.floor(tris.length / 3 / 4000));
      ctx.beginPath();
      for (let t = 0; t < Math.floor(tris.length / 3); t += stride) {
        const i0 = tris[t * 3] * 3, i1 = tris[t * 3 + 1] * 3, i2 = tris[t * 3 + 2] * 3;
        const p0 = project(verts[i0], verts[i0 + 1], verts[i0 + 2]);
        const p1 = project(verts[i1], verts[i1 + 1], verts[i1 + 2]);
        const p2 = project(verts[i2], verts[i2 + 1], verts[i2 + 2]);
        ctx.moveTo(p0[0], p0[1]); ctx.lineTo(p1[0], p1[1]); ctx.lineTo(p2[0], p2[1]); ctx.closePath();
      }
      ctx.stroke();

      if (state.pads3dOn) {
        ctx.strokeStyle = "rgba(250, 173, 51, 0.92)";
        ctx.beginPath();
        for (const pad of model.pad_outlines_mm || []) {
          const pts = pad.corners_mm || [];
          for (let i = 0; i < pts.length; i++) {
            const a = pts[i], b = pts[(i + 1) % pts.length];
            const pa = project(a[0], a[1], 0.015), pb = project(b[0], b[1], 0.015);
            ctx.moveTo(pa[0], pa[1]); ctx.lineTo(pb[0], pb[1]);
          }
        }
        ctx.stroke();

        const rawSilk = model.silkscreen_lines_mm || [];
        if (rawSilk.length >= 4) {
          ctx.strokeStyle = "rgba(252, 232, 77, 0.92)";
          ctx.beginPath();
          for (let i = 0; i + 3 < rawSilk.length; i += 4) {
            const pa = project(rawSilk[i], rawSilk[i + 1], 0.018);
            const pb = project(rawSilk[i + 2], rawSilk[i + 3], 0.018);
            ctx.moveTo(pa[0], pa[1]); ctx.lineTo(pb[0], pb[1]);
          }
          ctx.stroke();
        }
      }
    }

    return { init, setModel, setPreset, resize, render };
  })();

  /* ================= Import / Inspect / List Jobs ================= */
  function collectTargetOptions() {
    return {
      part_ids: [...state.queue],
      mode: state.targetMode,
      schlib_path: $("path-schlib").value.trim(),
      pcblib_path: $("path-pcblib").value.trim(),
      out_dir: $("path-outdir").value.trim(),
      per_part: $("opt-per-part").checked,
      step_dir: $("path-stepdir").value.trim(),
      on_conflict: $("opt-conflict").value,
      embed_3d: $("opt-embed-3d").checked,
      require_3d: $("opt-require-3d").checked,
      backup: $("opt-backup").checked,
      allow_duplicate_fields: $("opt-allow-dup-fields").checked,
      restyle: $("opt-restyle").checked,
    };
  }

  function setBusy(flag) {
    state.busy = flag;
    $("run-import-btn").disabled = flag;
    $("run-inspect-btn").disabled = flag;
    $("run-list-btn").disabled = flag;
    const compileBtn = $("run-compile-intlib-btn");
    if (compileBtn) compileBtn.disabled = flag;
    const pkgSel = $("libpkg-select");
    if (pkgSel) pkgSel.disabled = flag;
  }

  async function pollJob(jobId, total, onEvent, onDone, onError = null) {
    const bridge = api();
    let cursor = 0;
    if (state.progressHideTimer) {
      clearTimeout(state.progressHideTimer);
      state.progressHideTimer = null;
    }
    $("job-progress-wrap").classList.remove("hidden");
    $("job-progress-fill").style.width = "0%";
    $("job-progress-text").textContent = `0 / ${total}`;

    const step = async () => {
      try {
        const resp = await bridge.get_job_status(jobId, cursor);
        if (!resp || !resp.ok) throw new Error((resp && resp.error) || "查询任务失败");
        const job = resp.data;
        cursor = job.cursor;
        for (const ev of job.events) onEvent(ev);
        const pct = job.total ? Math.round((job.completed / job.total) * 100) : 100;
        $("job-progress-fill").style.width = `${pct}%`;
        $("job-progress-text").textContent = `${job.completed} / ${job.total}`;

        if (job.status === "running") {
          setTimeout(step, 120);
          return;
        }
        setBusy(false);
        state.progressHideTimer = setTimeout(() => {
          $("job-progress-wrap").classList.add("hidden");
          state.progressHideTimer = null;
        }, 900);
        if (job.status === "error") {
          if (typeof onError === "function") {
            onError(job.error);
          } else {
            appendLog(`操作异常：${job.error}`, "err");
            setStatus(`操作失败：${job.error}`);
          }
        } else {
          onDone(job.result);
        }
      } catch (err) {
        setBusy(false);
        if (state.progressHideTimer) {
          clearTimeout(state.progressHideTimer);
          state.progressHideTimer = null;
        }
        $("job-progress-wrap").classList.add("hidden");
        appendLog(`任务轮询失败：${err.message}`, "err");
        setStatus("任务异常");
      }
    };
    setTimeout(step, 100);
  }

  async function runImportJob() {
    const bridge = api();
    if (!bridge || state.busy) return;
    const opts = collectTargetOptions();
    if (!opts.part_ids.length) {
      appendLog("请先向入库队列添加至少一个 C 编号。", "warn");
      setLeftTab("queue");
      openDrawer("logs");
      return;
    }
    setBusy(true);
    openDrawer("logs");
    appendLog(`开始导入/导出 ${opts.part_ids.length} 颗器件...`, "info");
    setStatus(`正在处理 ${opts.part_ids.length} 颗器件...`);

    let resp;
    try {
      resp = await bridge.start_import(opts);
    } catch (err) {
      setBusy(false);
      const msg = (err && err.message) || String(err) || "未知错误";
      appendLog(`无法启动导入：${msg}`, "err");
      setStatus("导入启动失败");
      return;
    }
    if (!resp || !resp.ok) {
      setBusy(false);
      appendLog(`无法启动导入：${(resp && resp.error) || "未知错误"}`, "err");
      setStatus("参数校验失败");
      return;
    }

    pollJob(
      resp.data.job_id,
      resp.data.total,
      (outcome) => {
        const acts = [
          outcome.symbol_action ? `符号:${ACTION_ZH[outcome.symbol_action] || outcome.symbol_action}` : "",
          outcome.footprint_action ? `封装:${ACTION_ZH[outcome.footprint_action] || outcome.footprint_action}` : "",
          outcome.step_action ? `STEP:${ACTION_ZH[outcome.step_action] || outcome.step_action}` : "",
        ].filter(Boolean).join(" / ");
        const lvl = outcome.status === "failed" ? "err" : outcome.status === "skipped" ? "warn" : "ok";
        appendLog(`${outcome.lcsc}  [${STATUS_ZH[outcome.status] || outcome.status}] ${acts}${outcome.error ? ` — ${outcome.error}` : ""}`, lvl);
        for (const b of outcome.blockers || []) appendLog(`  阻断: ${b}`, "err");
        let padExtCount = 0;
        for (const warning of outcome.warnings || []) {
          if (/^Pad\s+[^:]+:\s+extended source fields present/i.test(warning)) {
            padExtCount += 1;
          } else {
            appendLog(`  提示：${warning}`, "warn");
          }
        }
        if (padExtCount > 0) {
          appendLog(`  提示：${padExtCount} 个焊盘包含扩展属性，阻焊/钢网扩展将使用 Altium 默认规则`, "warn");
        }
      },
      (summary) => {
        const text = `完成：${summary.succeeded_count} 成功，${summary.skipped_count} 跳过，${summary.failed_count} 失败`;
        appendLog(text, summary.failed_count ? "warn" : "ok");
        setStatus(text);
        if (state.targetMode === "library") {
          scheduleLibPkgDetect(true);
        }
      }
    );
  }

  async function runCompileIntlibJob() {
    const bridge = api();
    const pkg = getSelectedLibPkg();
    if (!bridge || !bridge.start_compile_intlib || state.busy || !pkg) return;

    setBusy(true);
    openDrawer("logs");
    setStatus(`正在编译集成库：${pkg.name}.LibPkg...`);

    let resp;
    try {
      resp = await bridge.start_compile_intlib({
        libpkg_path: pkg.libpkg_path,
        backup: $("opt-backup").checked,
        allow_duplicate_fields: $("opt-allow-dup-fields").checked,
        altium_reload: $("opt-altium-reload").checked,
      });
    } catch (err) {
      setBusy(false);
      const msg = (err && err.message) || String(err) || "未知错误";
      appendLog(`无法启动集成库编译：${msg}`, "err");
      setStatus("集成库编译启动失败");
      return;
    }
    if (!resp || !resp.ok) {
      setBusy(false);
      appendLog(`无法启动集成库编译：${(resp && resp.error) || "未知错误"}`, "err");
      setStatus("集成库编译启动失败");
      return;
    }

    let sawErrEvent = false;
    pollJob(
      resp.data.job_id,
      resp.data.total || 1,
      (ev) => {
        if (ev && ev.message) {
          const level = ev.level || "info";
          if (level === "err") sawErrEvent = true;
          appendLog(ev.message, level);
        }
      },
      (res) => {
        const outName = res && res.intlib_path ? baseName(res.intlib_path) : `${pkg.name}.IntLib`;
        const compCount = res ? res.component_count : 0;
        const fpCount = res ? res.linked_footprint_count : 0;
        const secs = res && typeof res.elapsed_seconds === "number" ? res.elapsed_seconds.toFixed(2) : "0.00";
        const completion = res?.compile_backend === "altium" ? "AD 热重编并刷新完成" : "集成库编译完成";
        setStatus(`${completion}：${outName}（${compCount} 器件 / ${fpCount} 封装，${secs}s）`);
        scheduleLibPkgDetect(true);
      },
      (errMsg) => {
        if (!sawErrEvent) {
          appendLog(`集成库编译失败：${errMsg}`, "err");
        }
        setStatus(`集成库编译失败：${errMsg}`);
        scheduleLibPkgDetect(true);
      }
    );
  }

  async function runInspectJob() {
    const bridge = api();
    if (!bridge || state.busy) return;
    const opts = collectTargetOptions();
    if (!opts.part_ids.length) {
      appendLog("入库队列为空，请先添加器件。", "warn");
      setLeftTab("queue");
      openDrawer("logs");
      return;
    }
    setBusy(true);
    openDrawer("logs");
    appendLog(`开始预检队列（共 ${opts.part_ids.length} 颗，只读不写文件）...`, "info");
    setStatus("正在预检队列...");

    let resp;
    try {
      resp = await bridge.start_inspect(opts);
    } catch (err) {
      setBusy(false);
      const msg = (err && err.message) || String(err) || "未知错误";
      appendLog(`无法启动预检：${msg}`, "err");
      setStatus("预检启动失败");
      return;
    }
    if (!resp || !resp.ok) {
      setBusy(false);
      appendLog(`无法启动预检：${(resp && resp.error) || "未知错误"}`, "err");
      setStatus("预检启动失败");
      return;
    }
    pollJob(
      resp.data.job_id,
      resp.data.total,
      (res) => {
        if (res.convertible) {
          appendLog(
            `${res.lcsc}  ✓ ${res.design_item_id} | ${res.footprint_name} | ${res.pin_count}引脚/${res.pad_count}焊盘 | 3D ${res.embedded_model_count}/${res.available_model_count}`,
            "ok"
          );
        } else {
          appendLog(`${res.lcsc}  ✕ ${res.error || "转换受阻"}`, "err");
          for (const b of res.blockers || []) appendLog(`  阻断: ${b}`, "err");
        }
      },
      (results) => {
        const okCount = results.filter((r) => r.convertible).length;
        const text = `预检完成：${okCount} / ${results.length} 颗可无损转换`;
        appendLog(text, okCount === results.length ? "ok" : "warn");
        setStatus(text);
      }
    );
  }

  async function runListLibraries() {
    const bridge = api();
    if (!bridge || state.busy) return;
    setBusy(true);
    setStatus("正在读取目标库...");
    try {
      const resp = await bridge.list_targets(collectTargetOptions());
      if (!resp || !resp.ok) throw new Error((resp && resp.error) || "读取失败");
      const inventories = resp.data || [];
      const out = $("inventory-output");
      out.innerHTML = "";
      let totalSymbols = 0;
      let totalFootprints = 0;

      for (const inv of inventories) {
        totalSymbols += inv.symbol_count || 0;
        totalFootprints += inv.footprint_count || 0;
        for (const warning of inv.warnings || []) appendLog(`  提示：${warning}`, "warn");
        const header = document.createElement("div");
        header.style.marginBottom = "6px";
        const src = [inv.schlib_path, inv.pcblib_path].filter(Boolean).join("  |  ");
        header.innerHTML = `<strong>${escapeHtml(src)}</strong> <span class="muted">（${inv.symbol_count} 符号 · ${inv.footprint_count} 封装 · ${inv.embedded_model_count} 嵌入 3D）</span>`;
        out.appendChild(header);

        if (inv.symbols && inv.symbols.length) {
          const table = document.createElement("table");
          table.className = "inv-table";
          table.innerHTML = `<thead><tr><th>LCSC / Key</th><th>型号</th><th>Comment</th><th>引脚</th><th>关联封装</th></tr></thead><tbody></tbody>`;
          const tb = table.querySelector("tbody");
          for (const sym of inv.symbols) {
            const tr = document.createElement("tr");
            tr.innerHTML = `<td class="mono">${escapeHtml(sym.lcsc || sym.storage_key)}</td><td>${escapeHtml(sym.name)}</td><td>${escapeHtml(sym.comment)}</td><td class="mono">${sym.pin_count}</td><td class="mono">${escapeHtml((sym.footprints || []).join(", "))}</td>`;
            tb.appendChild(tr);
          }
          out.appendChild(table);
        }

        if (inv.footprints && inv.footprints.length) {
          const table = document.createElement("table");
          table.className = "inv-table";
          table.innerHTML = `<thead><tr><th>封装名</th><th>焊盘数</th><th>3D Body 数</th></tr></thead><tbody></tbody>`;
          const tb = table.querySelector("tbody");
          for (const fp of inv.footprints) {
            const tr = document.createElement("tr");
            tr.innerHTML = `<td class="mono">${escapeHtml(fp.name)}</td><td class="mono">${fp.pad_count}</td><td class="mono">${fp.body_count}</td>`;
            tb.appendChild(tr);
          }
          out.appendChild(table);
        }
      }
      const badge = $("inv-badge");
      badge.classList.remove("hidden");
      badge.textContent = String(totalSymbols || totalFootprints);
      openDrawer("inventory");
      setStatus(`目标库读取完成（共 ${inventories.length} 组库）`);
    } catch (err) {
      appendLog(`读取目标库失败：${err.message}`, "err");
      setStatus("读取目标库失败");
      openDrawer("logs");
    } finally {
      setBusy(false);
    }
  }

  /* ================= Event Wiring ================= */
  function bindEvents() {
    $("search-form").addEventListener("submit", (e) => {
      e.preventDefault();
      runSearch($("search-input").value, 1);
    });
    $("search-clear").addEventListener("click", () => {
      $("search-input").value = "";
      $("search-input").focus();
    });
    $("page-prev").addEventListener("click", () => {
      if (state.search.page > 1) runSearch(state.search.query, state.search.page - 1);
    });
    $("page-next").addEventListener("click", () => {
      runSearch(state.search.query, state.search.page + 1);
    });
    document.querySelectorAll("[data-quick-query]").forEach((btn) => {
      btn.addEventListener("click", () => runSearch(btn.dataset.quickQuery, 1));
    });

    document.querySelectorAll("[data-left-tab]").forEach((btn) => {
      btn.addEventListener("click", () => setLeftTab(btn.dataset.leftTab));
    });
    $("top-queue-btn").addEventListener("click", () => setLeftTab("queue"));

    $("theme-toggle").addEventListener("click", () => {
      state.theme = state.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = state.theme;
      $("theme-toggle").textContent = state.theme === "dark" ? "☾ 深色" : "☀ 浅色";
    });

    $("batch-add-btn").addEventListener("click", async () => {
      const bridge = api();
      const raw = $("batch-input").value;
      if (!raw.trim() || !bridge) return;
      try {
        const resp = await bridge.parse_parts(raw);
        if (!resp || !resp.ok) {
          const msg = (resp && resp.error) || "格式无效";
          appendLog(`编号解析失败：${msg}`, "err");
          setStatus(`编号解析失败：${msg}`);
          openDrawer("logs");
          return;
        }
        const added = addManyToQueue(resp.data);
        $("batch-input").value = "";
        appendLog(`批量解析 ${resp.data.length} 个编号，新增 ${added} 颗进入队列`, "ok");
        if (resp.data.length && !state.selectedCid) {
          selectAndPreview(resp.data[0]);
        }
      } catch (err) {
        const msg = (err && err.message) || String(err) || "未知错误";
        appendLog(`编号解析失败：${msg}`, "err");
        setStatus(`编号解析失败：${msg}`);
        openDrawer("logs");
      }
    });

    $("batch-file-btn").addEventListener("click", async () => {
      const bridge = api();
      if (!bridge) {
        const msg = "桌面窗口桥接未就绪，无法打开文件选择框";
        appendLog(msg, "err");
        setStatus(msg);
        openDrawer("logs");
        return;
      }
      try {
        const resp = await bridge.pick_file("parts_file", "", false);
        if (!resp || !resp.ok) {
          const msg = (resp && resp.error) || "未知错误";
          appendLog(`读取清单失败：${msg}`, "err");
          setStatus(`读取清单失败：${msg}`);
          openDrawer("logs");
          return;
        }
        if (resp.data && resp.data.parts) {
          const added = addManyToQueue(resp.data.parts);
          appendLog(`从 ${resp.data.path} 导入 ${resp.data.parts.length} 个编号（新增 ${added} 颗）`, "ok");
          setLeftTab("queue");
        }
      } catch (err) {
        const msg = (err && err.message) || String(err) || "未知错误";
        appendLog(`读取清单失败：${msg}`, "err");
        setStatus(`读取清单失败：${msg}`);
        openDrawer("logs");
      }
    });

    $("queue-clear-btn").addEventListener("click", () => {
      state.queue = [];
      syncQueueBadges();
      appendLog("已清空入库队列", "dim");
    });

    document.querySelectorAll("[data-view-tab]").forEach((btn) => {
      btn.addEventListener("click", () => setViewTab(btn.dataset.viewTab));
    });

    $("pv-queue-toggle").addEventListener("click", () => {
      if (state.selectedCid) toggleQueue(state.selectedCid);
    });
    $("pv-refresh-btn").addEventListener("click", () => {
      if (state.selectedCid) selectAndPreview(state.selectedCid, true);
    });
    $("pv-datasheet-btn").addEventListener("click", async () => {
      const url = $("pv-datasheet-btn").dataset.url;
      const bridge = api();
      if (!url || !bridge) return;
      try {
        const resp = await bridge.open_external_url(url);
        if (!resp || !resp.ok) {
          const msg = (resp && resp.error) || "无法打开链接";
          appendLog(`打开数据手册失败：${msg}`, "err");
          setStatus(`打开数据手册失败：${msg}`);
          openDrawer("logs");
        }
      } catch (err) {
        const msg = (err && err.message) || String(err) || "未知错误";
        appendLog(`打开数据手册失败：${msg}`, "err");
        setStatus(`打开数据手册失败：${msg}`);
        openDrawer("logs");
      }
    });
    $("diag-toggle").addEventListener("click", () => {
      const list = $("diag-list");
      const hidden = list.classList.toggle("hidden");
      $("diag-toggle").textContent = hidden ? "展开详情" : "收起详情";
    });

    // 2D SVG zoom/pan
    const svgStage = $("stage-svg-layer");
    svgStage.addEventListener("wheel", (e) => {
      e.preventDefault();
      const rect = svgStage.getBoundingClientRect();
      zoomSvgAt(e.deltaY < 0 ? 1.15 : 0.87, e.clientX - rect.left, e.clientY - rect.top);
    }, { passive: false });
    svgStage.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      state.panZoom.dragging = true;
      state.panZoom.startX = e.clientX;
      state.panZoom.startY = e.clientY;
      state.panZoom.baseX = state.panZoom.x;
      state.panZoom.baseY = state.panZoom.y;
      svgStage.classList.add("dragging");
    });
    window.addEventListener("mousemove", (e) => {
      if (!state.panZoom.dragging) return;
      state.panZoom.x = state.panZoom.baseX + (e.clientX - state.panZoom.startX);
      state.panZoom.y = state.panZoom.baseY + (e.clientY - state.panZoom.startY);
      applySvgTransform();
    });
    window.addEventListener("mouseup", () => {
      state.panZoom.dragging = false;
      svgStage.classList.remove("dragging");
    });
    svgStage.addEventListener("dblclick", fitSvgToStage);
    $("zoom-in-btn").addEventListener("click", () => {
      zoomSvgAt(1.25, svgStage.clientWidth / 2, svgStage.clientHeight / 2);
    });
    $("zoom-out-btn").addEventListener("click", () => {
      zoomSvgAt(0.8, svgStage.clientWidth / 2, svgStage.clientHeight / 2);
    });
    $("zoom-fit-btn").addEventListener("click", fitSvgToStage);
    $("grid-toggle-btn").addEventListener("click", () => {
      state.gridOn = !state.gridOn;
      $("grid-toggle-btn").classList.toggle("active-toggle", state.gridOn);
      $("viewport-stage").classList.toggle("stage-grid", state.gridOn);
    });

    // Layer bulk toggles
    $("layers-all-btn").addEventListener("click", () => {
      state.hiddenLayers.clear();
      applyLayerVisibility();
      if (state.preview) renderLayerBar(state.preview.footprint_layers);
    });
    $("layers-common-btn").addEventListener("click", () => {
      if (!state.preview) return;
      const keep = new Set(["copper", "silkscreen", "drill"]);
      state.hiddenLayers.clear();
      for (const layer of state.preview.footprint_layers || []) {
        if (!keep.has(layer.role)) state.hiddenLayers.add(layer.id);
      }
      applyLayerVisibility();
      renderLayerBar(state.preview.footprint_layers);
    });

    // 3D controls
    document.querySelectorAll("[data-3d-preset]").forEach((btn) => {
      btn.addEventListener("click", () => viewer3d.setPreset(btn.dataset["3dPreset"]));
    });
    $("pads-3d-toggle").addEventListener("click", () => {
      state.pads3dOn = !state.pads3dOn;
      $("pads-3d-toggle").classList.toggle("active-toggle", state.pads3dOn);
      viewer3d.render();
    });

    // Right panel target mode & file pickers
    document.querySelectorAll("[data-target-mode]").forEach((btn) => {
      btn.addEventListener("click", () => setTargetMode(btn.dataset.targetMode));
    });
    for (const inputId of ["path-schlib", "path-pcblib"]) {
      $(inputId).addEventListener("input", () => scheduleLibPkgDetect(false));
      $(inputId).addEventListener("change", () => scheduleLibPkgDetect(true));
    }
    $("libpkg-select").addEventListener("change", () => {
      state.libpkg.selectedPath = $("libpkg-select").value || null;
      renderLibPkgCard();
    });
    $("run-compile-intlib-btn").addEventListener("click", runCompileIntlibJob);
    document.querySelectorAll("[data-pick]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const bridge = api();
        if (!bridge) {
          const msg = "桌面窗口桥接未就绪，无法打开文件选择框";
          appendLog(msg, "err");
          setStatus(msg);
          openDrawer("logs");
          return;
        }
        const kind = btn.dataset.pick;
        const targetId = btn.dataset.target || (kind === "schlib" ? "path-schlib" : "path-pcblib");
        const input = $(targetId);
        if (!input) {
          const msg = `未找到目标输入框：${targetId}`;
          appendLog(msg, "err");
          setStatus("打开文件选择框失败");
          openDrawer("logs");
          return;
        }
        const createNew = btn.dataset.new === "true";
        try {
          const resp = await bridge.pick_file(kind, input.value, createNew);
          if (!resp || !resp.ok) {
            const msg = (resp && resp.error) || "未知错误";
            appendLog(`选择路径失败：${msg}`, "err");
            setStatus(`选择路径失败：${msg}`);
            openDrawer("logs");
            return;
          }
          if (resp.data) {
            input.value = resp.data;
            input.dispatchEvent(new Event("change", { bubbles: true }));
          }
        } catch (err) {
          const msg = (err && err.message) || String(err) || "未知错误";
          appendLog(`选择路径失败：${msg}`, "err");
          setStatus(`选择路径失败：${msg}`);
          openDrawer("logs");
        }
      });
    });

    $("run-import-btn").addEventListener("click", runImportJob);
    $("run-inspect-btn").addEventListener("click", runInspectJob);
    $("run-list-btn").addEventListener("click", runListLibraries);

    $("opt-embed-3d").addEventListener("change", () => {
      if (
        $("opt-embed-3d").checked &&
        state.preview &&
        state.preview.has_3d_model &&
        !state.preview.model_3d &&
        state.loading3dCid !== state.preview.lcsc
      ) {
        load3dPreview(state.preview.lcsc, state.previewSeq, false);
      } else if (state.preview) {
        renderPreviewHeader();
      }
    });
    $("opt-restyle").addEventListener("change", () => {
      if (state.selectedCid) {
        selectAndPreview(state.selectedCid, false);
      }
    });

    // Bottom drawer
    document.querySelectorAll(".drawer-tab").forEach((btn) => {
      btn.addEventListener("click", () => openDrawer(btn.dataset.drawerTab));
    });
    $("drawer-toggle-btn").addEventListener("click", toggleDrawer);
    $("clear-logs-btn").addEventListener("click", () => {
      $("log-output").innerHTML = "";
    });

    window.addEventListener("resize", () => {
      if (state.viewTab === "model3d") viewer3d.resize();
    });
  }

  async function initApp() {
    if (window.__jlc2adInitStarted) return;
    window.__jlc2adInitStarted = true;
    bindEvents();
    viewer3d.init();
    const bridge = api();
    if (bridge) {
      try {
        const info = await bridge.get_app_info();
        if (info && info.ok) {
          $("app-version").textContent = `v${info.data.version}`;
        }
      } catch (_) {}
    }
    appendLog("工作台已就绪：支持联网搜索立创器件、在线预览原理图/分层封装/3D 模型并直接入库。", "dim");
    window.__jlc2adReady = true;
  }

  if (window.pywebview && window.pywebview.api) {
    initApp();
  } else {
    window.addEventListener("pywebviewready", initApp, { once: true });
    // Also mark ready if opened without pywebview for static inspection
    document.addEventListener("DOMContentLoaded", () => {
      setTimeout(() => {
        if (!window.__jlc2adReady) initApp();
      }, 300);
    });
  }
})();
