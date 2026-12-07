(function () {
    "use strict";

    const state = {
        accessToken: sessionStorage.getItem("ocs_access_token") || "",
        toastTimer: null,
        testImages: [],
        allLogs: [],
        logSearch: "",
        logFilter: "all",
        logPage: 1,
        logPageSize: 20,
        expandedLogKey: null,
    };

    const $ = (selector) => document.querySelector(selector);

    function notify(message, isError) {
        const toast = $("#toast");
        toast.textContent = message;
        toast.classList.toggle("error", Boolean(isError));
        toast.classList.add("show");
        clearTimeout(state.toastTimer);
        state.toastTimer = setTimeout(() => toast.classList.remove("show"), 3200);
    }

    async function api(path, options) {
        const requestOptions = options || {};
        const headers = new Headers(requestOptions.headers || {});
        if (requestOptions.body && !headers.has("Content-Type")) {
            headers.set("Content-Type", "application/json");
        }
        if (state.accessToken) headers.set("X-Access-Token", state.accessToken);
        const response = await fetch(path, { ...requestOptions, headers });
        const contentType = response.headers.get("content-type") || "";
        const data = contentType.includes("application/json") ? await response.json() : await response.text();
        if (!response.ok) throw new Error(data.message || data.msg || `请求失败 (${response.status})`);
        return data;
    }

    function formatUptime(seconds) {
        const value = Math.max(0, Number(seconds) || 0);
        const days = Math.floor(value / 86400);
        const hours = Math.floor((value % 86400) / 3600);
        const minutes = Math.floor((value % 3600) / 60);
        if (days) return `${days}天 ${hours}小时`;
        if (hours) return `${hours}小时 ${minutes}分`;
        return `${minutes}分钟`;
    }

    function setValue(id, value) { const element = $(`#${id}`); if (element) element.value = value ?? ""; }

    async function loadConfig() {
        const config = await api("/api/config");
        setValue("port", config.port);
        setValue("openai-api-base", config.openai_api_base);
        setValue("openai-model", config.openai_model);
        setValue("vision-model", config.vision_model || "");
        setValue("max-tokens", config.max_tokens);
        setValue("temperature", config.temperature);
        $("#enable-cache").checked = Boolean(config.enable_cache);
        $("#api-key-state").textContent = config.api_key_configured ? `已配置 ${config.api_key_masked}` : "尚未配置";
        $("#bank-path").textContent = config.question_bank_path || "启动后自动创建 JSON 文件";
    }

    function renderStatus(status) {
        const online = status.status === "ok";
        $("#status-pill").classList.toggle("offline", !online);
        $("#status-label").textContent = online ? "运行中" : "异常";
        $("#metric-status").textContent = online ? "在线" : "异常";
        $("#metric-port").textContent = `端口 ${status.port || "--"}`;
        $("#metric-uptime").textContent = formatUptime(status.uptime);
        $("#metric-bank").textContent = status.question_bank_size ?? "--";
        $("#metric-requests").textContent = status.counters ? status.counters.requests : "--";
        const requests = status.counters ? status.counters.requests : 0;
        const hits = status.counters ? status.counters.local_hits : 0;
        $("#metric-hit-rate").textContent = `本地命中 ${requests ? Math.round(hits * 100 / requests) : 0}%`;
        $("#upstream-status").textContent = status.api_key_configured ? "已配置" : "待配置";
        $("#upstream-status").classList.toggle("ready", Boolean(status.api_key_configured));
        $("#status-model").textContent = status.model || "--";
        const visionLabel = status.vision_model
            ? status.vision_model
            : (status.model ? `${status.model}（复用主模型）` : "--");
        const visionEl = $("#status-vision-model");
        if (visionEl) visionEl.textContent = visionLabel;
        $("#status-cache").textContent = status.cache_enabled ? `${status.cache_size} 项` : "未启用";
        $("#status-upstream-requests").textContent = status.counters ? status.counters.upstream_requests : "--";
    }

    async function loadStatus() {
        try { renderStatus(await api("/api/status")); }
        catch (error) {
            $("#status-pill").classList.add("offline");
            $("#status-label").textContent = "连接失败";
            notify(error.message, true);
        }
    }

    async function loadOcsConfig() {
        try {
            const config = await api("/api/ocs-config?include_token=1");
            $("#ocs-config").textContent = JSON.stringify(config, null, 2);
            const hint = $("#ocs-config-hint");
            if (hint) {
                const hasToken = Boolean(config[0]?.headers?.["X-Access-Token"]);
                hint.textContent = hasToken
                    ? "点击右侧「复制配置」，直接粘贴到 OCS「通用 → 全局设置 → 题库配置」即可使用（已启用 POST + GM_xmlhttpRequest 与图片/公式多模态协议，并自动附带访问令牌，请勿外泄）。"
                    : "点击右侧「复制配置」，直接粘贴到 OCS「通用 → 全局设置 → 题库配置」即可使用（已启用 POST + GM_xmlhttpRequest 与图片/公式多模态协议，URL 自动适配当前服务地址）。";
            }
        } catch (error) { $("#ocs-config").textContent = error.message; }
    }

    const QUESTION_TYPE_LABELS = {
        single: "单选题",
        multiple: "多选题",
        judgement: "判断题",
        completion: "填空题",
    };

    function escapeHtml(str) {
        const div = document.createElement("div");
        div.textContent = str ?? "";
        return div.innerHTML;
    }

    function formatQuestionType(type) {
        if (!type || type === "-") return "";
        return QUESTION_TYPE_LABELS[type] || type;
    }

    function formatDuration(ms) {
        if (ms === undefined || ms === null || Number.isNaN(Number(ms))) return { text: "—", cls: "dur-none" };
        const value = Number(ms);
        const seconds = value / 1000;
        const text = seconds < 1 ? `耗时 ${seconds.toFixed(2)}s` : (seconds < 60 ? `耗时 ${seconds.toFixed(1)}s` : `耗时 ${Math.floor(seconds / 60)}m ${(seconds % 60).toFixed(0)}s`);
        if (seconds < 3) return { text, cls: "dur-fast" };
        if (seconds < 10) return { text, cls: "dur-medium" };
        return { text, cls: "dur-slow" };
    }

    function statusMeta(entry) {
        const cat = entry.category || "";
        const level = (entry.level || "").toUpperCase();
        if (cat === "hit") return { label: "命中", cls: "status-hit" };
        if (cat === "upstream") return { label: "完成", cls: "status-upstream" };
        if (cat === "error" || level === "ERROR") return { label: "失败", cls: "status-error" };
        if (level === "WARNING") return { label: "警告", cls: "status-warning" };
        if (cat === "config") return { label: "配置", cls: "status-config" };
        return { label: "系统", cls: "status-system" };
    }

    function sourceMeta(entry) {
        const detail = entry.detail || {};
        const cat = entry.category || "";
        const src = detail.source || (cat === "config" ? "配置" : cat === "error" ? "异常" : "系统");
        let cls = "src-system";
        if (src === "本地题库") cls = "src-local";
        else if (src === "内存缓存") cls = "src-cache";
        else if (src === "多模态") cls = "src-multimodal";
        else if (src === "上游模型") cls = "src-upstream";
        else if (cat === "error") cls = "src-error";
        else if (cat === "config") cls = "src-config";

        const subParts = [];
        const typeLabel = formatQuestionType(detail.type);
        if (typeLabel) subParts.push(typeLabel);
        if (detail.images) subParts.push(`${detail.images} 张图`);
        if (detail.bank_size !== undefined) subParts.push(`题库 ${detail.bank_size} 条`);
        return { label: src, cls, sub: subParts.join(" · ") };
    }

    function logRowKey(entry, index) {
        const detail = entry.detail || {};
        return `${entry.timestamp || entry.time || ""}|${entry.category || ""}|${detail.question || entry.message || ""}|${index}`;
    }

    function filterLogs(entries) {
        const keyword = state.logSearch.trim().toLowerCase();
        const mode = state.logFilter;
        return entries.filter((entry) => {
            const detail = entry.detail || {};
            const cat = entry.category || "";
            if (mode === "qa" && !["hit", "upstream", "error"].includes(cat)) return false;
            if (mode === "upstream" && cat !== "upstream") return false;
            if (mode === "multimodal" && !detail.images) return false;
            if (mode === "hit" && cat !== "hit") return false;
            if (mode === "error" && cat !== "error" && (entry.level || "").toUpperCase() !== "ERROR") return false;
            if (mode === "system" && !["system", "config"].includes(cat)) return false;
            if (keyword) {
                const haystack = [
                    entry.message,
                    entry.timestamp,
                    entry.time,
                    detail.source,
                    detail.model,
                    detail.question,
                    detail.answer,
                    detail.options,
                    detail.type,
                ].filter(Boolean).join(" ").toLowerCase();
                if (!haystack.includes(keyword)) return false;
            }
            return true;
        });
    }

    function updateLogSummary(entries) {
        let hits = 0;
        let upstream = 0;
        let promptTokens = 0;
        let completionTokens = 0;
        let durationSum = 0;
        let durationCount = 0;
        for (const entry of entries) {
            const detail = entry.detail || {};
            if (entry.category === "hit") hits += 1;
            if (entry.category === "upstream") upstream += 1;
            if (detail.prompt_tokens) promptTokens += Number(detail.prompt_tokens) || 0;
            if (detail.completion_tokens) completionTokens += Number(detail.completion_tokens) || 0;
            if (detail.duration_ms !== undefined && detail.duration_ms !== null) {
                durationSum += Number(detail.duration_ms) || 0;
                durationCount += 1;
            }
        }
        const setTxt = (id, txt) => { const el = $(`#${id}`); if (el) el.textContent = txt; };
        setTxt("log-stat-total", String(entries.length));
        setTxt("log-stat-hits", String(hits));
        setTxt("log-stat-upstream", String(upstream));
        setTxt("log-stat-tokens", `${promptTokens.toLocaleString()} / ${completionTokens.toLocaleString()}`);
        setTxt("log-stat-latency", durationCount ? `${(durationSum / durationCount / 1000).toFixed(2)}s` : "--");
    }

    function renderLogRow(entry, index) {
        const detail = entry.detail || {};
        const key = logRowKey(entry, index);
        const expanded = state.expandedLogKey === key;
        const st = statusMeta(entry);
        const src = sourceMeta(entry);
        const dur = formatDuration(detail.duration_ms);
        const timestamp = entry.timestamp || entry.time || "--";
        const modelHtml = detail.model
            ? `<span class="log-model-pill">${detail.images ? "◎" : "✦"} ${escapeHtml(detail.model)}</span>`
            : `<span class="log-muted">—</span>`;
        const questionText = detail.question || entry.message || "-";
        const resultText = detail.answer || (detail.question ? entry.message : "—");
        const isErrorRow = entry.category === "error" || (entry.level || "").toUpperCase() === "ERROR";
        const tokenHtml = (detail.prompt_tokens !== undefined || detail.completion_tokens !== undefined)
            ? `<div class="log-token-main">${escapeHtml(String(detail.prompt_tokens ?? 0))} / ${escapeHtml(String(detail.completion_tokens ?? 0))}</div><div class="log-sub">输入 / 输出</div>`
            : `<span class="log-muted">—</span>`;
        const durCls = isErrorRow && detail.duration_ms !== undefined ? "dur-slow" : dur.cls;

        let html = `<tr class="log-entry${expanded ? " expanded" : ""}" data-log-key="${escapeHtml(key)}">
            <td class="col-time">
                <div class="log-ts">${escapeHtml(timestamp)}</div>
                <span class="log-status-tag ${st.cls}">${st.label}</span>
            </td>
            <td class="col-source">
                <div class="log-source-label ${src.cls}">${escapeHtml(src.label)}</div>
                ${src.sub ? `<div class="log-sub">${escapeHtml(src.sub)}</div>` : ""}
            </td>
            <td class="col-model">${modelHtml}</td>
            <td class="col-question"><div class="log-clamp" title="${escapeHtml(questionText)}">${escapeHtml(questionText)}</div></td>
            <td class="col-result"><div class="log-clamp ${isErrorRow ? "log-result-error" : "log-result-ok"}" title="${escapeHtml(resultText)}">${escapeHtml(resultText)}</div></td>
            <td class="col-token">${tokenHtml}</td>
            <td class="col-duration"><span class="log-duration ${durCls}">${escapeHtml(dur.text)}</span></td>
        </tr>`;

        if (expanded) {
            const extraItems = [];
            if (detail.question) extraItems.push(`<div class="log-expand-block"><span>题目</span><p>${escapeHtml(detail.question)}</p></div>`);
            if (detail.options) extraItems.push(`<div class="log-expand-block"><span>选项</span><p>${escapeHtml(detail.options)}</p></div>`);
            if (detail.answer) extraItems.push(`<div class="log-expand-block"><span>${isErrorRow ? "错误详情" : "答案"}</span><p class="${isErrorRow ? "log-result-error" : ""}">${escapeHtml(detail.answer)}</p></div>`);
            if (!detail.question && entry.message) extraItems.push(`<div class="log-expand-block"><span>事件说明</span><p>${escapeHtml(entry.message)}</p></div>`);
            html += `<tr class="log-expand-row"><td colspan="7"><div class="log-expand-card">${extraItems.join("")}</div></td></tr>`;
        }
        return html;
    }

    function renderLogTable() {
        const container = $("#log-container");
        const filtered = filterLogs(state.allLogs);
        updateLogSummary(filtered);

        const total = filtered.length;
        const totalPages = Math.max(1, Math.ceil(total / state.logPageSize));
        if (state.logPage > totalPages) state.logPage = totalPages;
        if (state.logPage < 1) state.logPage = 1;

        const start = (state.logPage - 1) * state.logPageSize;
        const pageItems = filtered.slice(start, start + state.logPageSize);

        $("#log-count").textContent = `${state.allLogs.length} 条`;
        const pageTotalEl = $("#log-page-total");
        if (pageTotalEl) pageTotalEl.textContent = `总计: ${total} 条`;
        const pageIndEl = $("#log-page-indicator");
        if (pageIndEl) pageIndEl.textContent = `${state.logPage} / ${totalPages}`;
        const prevBtn = $("#log-prev-page");
        const nextBtn = $("#log-next-page");
        if (prevBtn) prevBtn.disabled = state.logPage <= 1;
        if (nextBtn) nextBtn.disabled = state.logPage >= totalPages;

        if (pageItems.length === 0) {
            const emptyText = state.allLogs.length ? "当前筛选条件下暂无匹配日志" : "暂无运行日志";
            container.innerHTML = `<div class="log-empty">${emptyText}</div>`;
            return;
        }

        const rowsHtml = pageItems.map((entry, idx) => renderLogRow(entry, start + idx)).join("");
        container.innerHTML = `<table class="log-table">
            <thead>
                <tr>
                    <th class="col-time">时间</th>
                    <th class="col-source">来源</th>
                    <th class="col-model">模型</th>
                    <th class="col-question">题目 / 事件</th>
                    <th class="col-result">结果 / 答案</th>
                    <th class="col-token">Token</th>
                    <th class="col-duration">耗时</th>
                </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
        </table>`;
    }

    function renderLogs(data) {
        state.allLogs = data.logs || [];
        renderLogTable();
    }

    async function loadLogs() {
        try { renderLogs(await api("/api/logs?limit=300")); }
        catch (error) { $("#log-container").innerHTML = `<div class="log-empty">日志连接不可用: ${escapeHtml(error.message)}</div>`; }
    }

    async function clearLogs() {
        try { notify((await api("/api/logs/clear", { method: "POST" })).message); await loadLogs(); }
        catch (error) { notify(error.message, true); }
    }

    async function saveConfig(event) {
        event.preventDefault();
        const payload = {
            port: Number($("#port").value),
            openai_api_base: $("#openai-api-base").value.trim(),
            openai_model: $("#openai-model").value.trim(),
            vision_model: ($("#vision-model")?.value || "").trim(),
            max_tokens: Number($("#max-tokens").value),
            temperature: Number($("#temperature").value),
            enable_cache: $("#enable-cache").checked,
        };
        const key = $("#openai-api-key").value.trim();
        const accessToken = $("#access-token").value.trim();
        if (key) payload.openai_api_key = key;
        if (accessToken) payload.access_token = accessToken;
        try {
            const result = await api("/api/config", { method: "PUT", body: JSON.stringify(payload) });
            if (accessToken) {
                state.accessToken = accessToken;
                sessionStorage.setItem("ocs_access_token", accessToken);
            }
            $("#openai-api-key").value = "";
            $("#access-token").value = "";
            $("#api-key-state").textContent = result.config.api_key_configured ? `已配置 ${result.config.api_key_masked}` : "尚未配置";
            notify(result.message);
            if (result.restart_required) {
                notify(`端口已保存为 ${result.config.port}，请关闭并重新启动应用`, false);
            } else {
                await Promise.all([loadStatus(), loadOcsConfig()]);
            }
        } catch (error) { notify(error.message, true); }
    }

    async function copyOcs() {
        const text = $("#ocs-config").textContent;
        const button = $("#copy-ocs");
        let copied = false;
        try {
            if (navigator.clipboard && window.isSecureContext) {
                await navigator.clipboard.writeText(text);
                copied = true;
            }
        } catch (_) {
            copied = false;
        }
        if (!copied) {
            const area = document.createElement("textarea");
            area.value = text;
            area.setAttribute("readonly", "");
            area.style.position = "fixed";
            area.style.opacity = "0";
            document.body.appendChild(area);
            area.select();
            try {
                copied = document.execCommand("copy");
            } catch (_) {
                copied = false;
            }
            document.body.removeChild(area);
        }
        if (copied) {
            notify("OCS 配置已复制，可直接粘贴到 OCS 题库配置");
            if (button) {
                const originText = button.textContent;
                button.textContent = "已复制 ✓";
                setTimeout(() => { button.textContent = originText; }, 1800);
            }
        } else {
            notify("复制失败，请手动选择代码块复制", true);
        }
    }

    async function importBank(event) {
        const file = event.target.files[0];
        if (!file) return;
        try {
            const result = await api("/api/question-bank/import", { method: "POST", body: await file.text() });
            notify(`已导入 ${result.imported} 道题目，跳过 ${result.skipped} 条`);
            await loadStatus();
        } catch (error) { notify(error.message, true); }
        event.target.value = "";
    }

    async function clearCache() {
        try { notify((await api("/api/cache/clear", { method: "POST" })).message); await loadStatus(); }
        catch (error) { notify(error.message, true); }
    }

    async function clearBank() {
        if (!window.confirm("确定清空本地题库吗？此操作不可撤销。")) return;
        try { notify((await api("/api/question-bank/clear", { method: "POST" })).message); await loadStatus(); }
        catch (error) { notify(error.message, true); }
    }

    function renderTestImages() {
        const container = $("#test-image-list");
        if (!container) return;
        if (!state.testImages.length) {
            container.hidden = true;
            container.innerHTML = "";
            return;
        }
        container.hidden = false;
        container.innerHTML = state.testImages.map((src, idx) => (
            `<div class="test-image-chip">`
            + `<img src="${src}" alt="图片${idx + 1}">`
            + `<span>[图片${idx + 1}]</span>`
            + `<button type="button" class="test-image-remove" data-index="${idx}" aria-label="移除图片${idx + 1}">×</button>`
            + `</div>`
        )).join("");
    }

    function readImageFile(file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(String(reader.result || ""));
            reader.onerror = () => reject(new Error("读取图片失败"));
            reader.readAsDataURL(file);
        });
    }

    async function appendTestImageFiles(files) {
        const imageFiles = Array.from(files || []).filter((f) => f && f.type && f.type.startsWith("image/"));
        if (!imageFiles.length) return;
        for (const file of imageFiles) {
            if (state.testImages.length >= 8) {
                notify("单次测试最多添加 8 张图片", true);
                break;
            }
            if (file.size > 3 * 1024 * 1024) {
                notify(`图片 ${file.name || ""} 超过 3MB，请压缩后重试`, true);
                continue;
            }
            try {
                const dataUrl = await readImageFile(file);
                if (dataUrl.startsWith("data:image/")) {
                    state.testImages.push(dataUrl);
                }
            } catch (error) {
                notify(error.message, true);
            }
        }
        renderTestImages();
    }

    async function testQuestion(event) {
        event.preventDefault();
        const result = $("#test-result");
        const question = $("#test-question").value.trim();
        if (!question && state.testImages.length === 0) {
            notify("请输入题目文本或添加至少一张题目图片", true);
            return;
        }
        result.textContent = state.testImages.length ? `多模态识别中（${state.testImages.length} 张图片）...` : "请求中...";
        try {
            const payload = { title: question };
            if (state.testImages.length) {
                payload.images = state.testImages.slice();
                if (!question) {
                    payload.suggestion_title = state.testImages.map((_, i) => `[图片${i + 1}]`).join(" ");
                }
            }
            const data = await api("/api/search", { method: "POST", body: JSON.stringify(payload) });
            result.textContent = JSON.stringify(data, null, 2);
            await Promise.all([loadStatus(), loadLogs()]);
        } catch (error) { result.textContent = error.message; }
    }

    function navigateTo(pageName) {
        document.querySelectorAll(".page").forEach((p) => p.classList.remove("active"));
        document.querySelectorAll(".nav-item").forEach((n) => n.classList.remove("active"));
        const target = document.querySelector(`.page[data-page="${pageName}"]`);
        const link = document.querySelector(`.nav-item[href="#${pageName}"]`);
        if (target) target.classList.add("active");
        if (link) link.classList.add("active");
        window.location.hash = pageName;
    }

    document.addEventListener("DOMContentLoaded", async () => {
        document.querySelectorAll(".nav-item").forEach((item) => {
            item.addEventListener("click", (e) => {
                e.preventDefault();
                const page = item.getAttribute("href").replace("#", "");
                navigateTo(page);
            });
        });
        const initPage = window.location.hash.replace("#", "") || "overview";
        navigateTo(initPage);

        $("#settings-form").addEventListener("submit", saveConfig);
        $("#refresh-button").addEventListener("click", () => { loadStatus(); loadOcsConfig(); });
        $("#clear-logs").addEventListener("click", clearLogs);
        $("#log-search")?.addEventListener("input", (e) => {
            state.logSearch = e.target.value;
            state.logPage = 1;
            renderLogTable();
        });
        $("#log-filter-type")?.addEventListener("change", (e) => {
            state.logFilter = e.target.value;
            state.logPage = 1;
            renderLogTable();
        });
        $("#log-reset")?.addEventListener("click", () => {
            state.logSearch = "";
            state.logFilter = "all";
            state.logPage = 1;
            state.expandedLogKey = null;
            if ($("#log-search")) $("#log-search").value = "";
            if ($("#log-filter-type")) $("#log-filter-type").value = "all";
            renderLogTable();
        });
        $("#log-page-size")?.addEventListener("change", (e) => {
            state.logPageSize = Number(e.target.value) || 20;
            state.logPage = 1;
            renderLogTable();
        });
        $("#log-prev-page")?.addEventListener("click", () => {
            if (state.logPage > 1) { state.logPage -= 1; renderLogTable(); }
        });
        $("#log-next-page")?.addEventListener("click", () => {
            state.logPage += 1;
            renderLogTable();
        });
        $("#log-container")?.addEventListener("click", (e) => {
            const row = e.target.closest("tr.log-entry");
            if (!row) return;
            const key = row.dataset.logKey;
            state.expandedLogKey = state.expandedLogKey === key ? null : key;
            renderLogTable();
        });
        $("#copy-ocs").addEventListener("click", copyOcs);
        $("#bank-file").addEventListener("change", importBank);
        $("#export-bank").addEventListener("click", () => { window.location.href = "/api/question-bank/export"; });
        $("#clear-cache").addEventListener("click", clearCache);
        $("#clear-bank").addEventListener("click", clearBank);
        $("#test-form").addEventListener("submit", testQuestion);
        const testImageInput = $("#test-image-input");
        if (testImageInput) {
            testImageInput.addEventListener("change", async (e) => {
                await appendTestImageFiles(e.target.files);
                e.target.value = "";
            });
        }
        const testImageList = $("#test-image-list");
        if (testImageList) {
            testImageList.addEventListener("click", (e) => {
                const btn = e.target.closest(".test-image-remove");
                if (!btn) return;
                const idx = Number(btn.dataset.index);
                if (!Number.isNaN(idx)) {
                    state.testImages.splice(idx, 1);
                    renderTestImages();
                }
            });
        }
        $("#test-form").addEventListener("paste", async (e) => {
            const items = Array.from(e.clipboardData?.items || []);
            const files = items.filter((item) => item.type.startsWith("image/")).map((item) => item.getAsFile()).filter(Boolean);
            if (files.length) {
                e.preventDefault();
                await appendTestImageFiles(files);
                notify(`已粘贴 ${files.length} 张图片`);
            }
        });
        try { await loadConfig(); } catch (error) { notify(error.message, true); }
        await Promise.all([loadStatus(), loadOcsConfig(), loadLogs()]);
        setInterval(loadStatus, 10000);
        setInterval(loadLogs, 3000);
    });

    window.addEventListener("hashchange", () => {
        const page = window.location.hash.replace("#", "") || "overview";
        navigateTo(page);
    });
}());
