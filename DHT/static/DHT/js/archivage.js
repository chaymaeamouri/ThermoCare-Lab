(() => {
    const state = {
        selectedIncidentId: null,
        incidentsById: {},
    };

    function getCookie(name) {
        const value = `; ${document.cookie}`;
        const parts = value.split(`; ${name}=`);
        if (parts.length === 2) {
            return decodeURIComponent(parts.pop().split(";").shift());
        }
        return "";
    }

    async function apiFetch(url, options = {}) {
        const config = {
            credentials: "same-origin",
            headers: {
                Accept: "application/json",
                ...(options.headers || {}),
            },
            ...options,
        };
        if (config.method && config.method.toUpperCase() !== "GET") {
            config.headers["X-CSRFToken"] = getCookie("csrftoken");
            if (!config.headers["Content-Type"]) {
                config.headers["Content-Type"] = "application/json";
            }
        }
        const response = await fetch(url, config);
        const contentType = response.headers.get("Content-Type") || "";
        const data = contentType.includes("application/json")
            ? await response.json()
            : null;
        if (!response.ok) {
            const detail = (data && data.detail) || `Erreur HTTP ${response.status}`;
            throw new Error(detail);
        }
        return data;
    }

    function showFeedback(message, isError = false) {
        const box = document.getElementById("global-feedback");
        box.textContent = message;
        box.className = `feedback ${isError ? "feedback-error" : "feedback-ok"}`;
        window.clearTimeout(box._hideTimer);
        box._hideTimer = window.setTimeout(() => {
            box.classList.add("hidden");
        }, 5000);
    }

    function formatDate(isoString) {
        if (!isoString) return "--";
        const d = new Date(isoString);
        if (Number.isNaN(d.getTime())) return isoString;
        return d.toLocaleString("fr-FR", {
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
        });
    }

    function formatDuration(totalSeconds) {
        if (totalSeconds === null || totalSeconds === undefined) return "--";
        const sec = Math.max(0, Math.floor(totalSeconds));
        const days = Math.floor(sec / 86400);
        const hours = Math.floor((sec % 86400) / 3600);
        const mins = Math.floor((sec % 3600) / 60);
        const secs = sec % 60;
        const pad = (n) => String(n).padStart(2, "0");
        return days > 0
            ? `${days}j ${pad(hours)}:${pad(mins)}:${pad(secs)}`
            : `${pad(hours)}:${pad(mins)}:${pad(secs)}`;
    }

    function applyThemeButtonLabel() {
        const btn = document.getElementById("theme-toggle-btn");
        if (!btn) return;
        const isDark = document.documentElement.getAttribute("data-theme") === "dark";
        btn.textContent = isDark ? "Thème clair" : "Thème sombre";
    }

    function renderHistoryList(ulElement, items, emptyMessage, formatter) {
        ulElement.innerHTML = "";
        if (!items || items.length === 0) {
            const li = document.createElement("li");
            li.className = "muted-text";
            li.textContent = emptyMessage;
            ulElement.appendChild(li);
            return;
        }
        items.forEach((item) => {
            const li = document.createElement("li");
            const meta = document.createElement("span");
            meta.className = "history-meta";
            const body = document.createElement("span");
            const formatted = formatter(item);
            meta.textContent = formatted.meta;
            body.textContent = formatted.body;
            li.appendChild(meta);
            li.appendChild(body);
            ulElement.appendChild(li);
        });
    }

    function showDetail(inc) {
        state.selectedIncidentId = inc.id;
        const box = document.getElementById("arch-detail-box");
        box.classList.remove("hidden");
        document.getElementById("arch-detail-title").textContent =
            `Incident #${inc.id} (${inc.source === "simulation" ? "Simulation" : "Réel"} — ${inc.status})`;
        document.getElementById("arch-det-start").textContent = formatDate(inc.opened_at);
        document.getElementById("arch-det-end").textContent = inc.closed_at ? formatDate(inc.closed_at) : "En cours";
        document.getElementById("arch-det-duration").textContent = formatDuration(inc.duration_seconds);
        document.getElementById("arch-det-minmax").textContent =
            `${inc.min_temp_observed.toFixed(1)} °C / ${inc.max_temp_observed.toFixed(1)} °C`;

        const acksCount = Number(inc.acks_count || 0);
        const ackBadge = document.getElementById("arch-det-ack-badge");
        ackBadge.textContent = `${acksCount}/3`;
        ackBadge.className = acksCount === 3 ? "badge badge-ok" : "badge badge-warn";

        const ackList = document.getElementById("arch-det-ack-list");
        ackList.innerHTML = "";
        (inc.acks_summary || []).forEach((item) => {
            const li = document.createElement("li");
            li.className = "role-ack-item";
            const left = document.createElement("strong");
            left.textContent = item.role_label;
            const right = document.createElement("span");
            if (item.acknowledged) {
                right.className = "badge badge-ok";
                right.textContent = `${item.username || ""} • ${formatDate(item.acknowledged_at)}`;
            } else {
                right.className = "badge badge-neutral";
                right.textContent = "En attente";
            }
            li.appendChild(left);
            li.appendChild(right);
            ackList.appendChild(li);
        });

        renderHistoryList(
            document.getElementById("arch-det-comment-list"),
            inc.comments,
            "Aucun commentaire.",
            (c) => ({
                meta: `${c.username} (${c.role || "Opérateur"}) • ${formatDate(c.created_at)}`,
                body: c.content,
            })
        );

        renderHistoryList(
            document.getElementById("arch-det-alert-list"),
            inc.notifications,
            "Aucune alerte journalisée.",
            (n) => ({
                meta: `${n.notification_type} N${n.escalation_level} • ${n.recipient_role} • ${n.channel} (${n.delivery_status}) • ${formatDate(n.attempted_at)}`,
                body: n.error_detail
                    ? `${n.recipient_address} — Erreur : ${n.error_detail}`
                    : `Destinataire : ${n.recipient_address}`,
            })
        );
    }

    async function archiveIncident(incidentId) {
        try {
            await apiFetch(`/api/incidents/${incidentId}/archive/`, {
                method: "POST",
                body: JSON.stringify({}),
            });
            showFeedback(`Incident #${incidentId} archivé.`);
            await loadIncidents();
        } catch (err) {
            showFeedback(err.message, true);
        }
    }

    async function loadIncidents() {
        const params = new URLSearchParams();
        const source = document.getElementById("arch-source-filter").value;
        const statusFilter = document.getElementById("arch-status-filter").value;
        if (source) params.set("source", source);
        if (statusFilter) params.set("status", statusFilter);

        const data = await apiFetch(`/api/incidents/?${params.toString()}`);
        const counts = data.counts || { open: 0, closed_total: 0, total: data.count };
        document.getElementById("arch-open-count").textContent = String(counts.open);
        document.getElementById("arch-closed-count").textContent = String(counts.closed_total);
        document.getElementById("arch-total-count").textContent = String(counts.total);

        const tbody = document.getElementById("arch-incidents-body");
        tbody.innerHTML = "";
        state.incidentsById = {};

        if (!data.results || data.results.length === 0) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 9;
            td.className = "empty-cell";
            td.textContent = "Aucun incident enregistré.";
            tr.appendChild(td);
            tbody.appendChild(tr);
            return;
        }

        data.results.forEach((inc) => {
            state.incidentsById[inc.id] = inc;
            const tr = document.createElement("tr");
            const values = [
                `#${inc.id}`,
                inc.source === "simulation" ? "Simulation" : "Réel",
                formatDate(inc.opened_at),
                inc.closed_at ? formatDate(inc.closed_at) : "--",
                formatDuration(inc.duration_seconds),
                inc.status,
                inc.severity_level_label || (inc.is_high_severity ? "Gravité élevée (≥ 5 h)" : "Moins de 5 h"),
                `${inc.acks_count || 0}/3`,
            ];
            values.forEach((val, idx) => {
                const td = document.createElement("td");
                if (idx === 5) {
                    const span = document.createElement("span");
                    span.textContent = val;
                    span.className =
                        val === "OPEN"
                            ? "badge badge-alert"
                            : val === "CLOSED"
                            ? "badge badge-ok"
                            : "badge badge-neutral";
                    td.appendChild(span);
                } else {
                    td.textContent = val;
                }
                tr.appendChild(td);
            });

            const actionTd = document.createElement("td");
            const rowWrap = document.createElement("div");
            rowWrap.className = "button-row";

            const detBtn = document.createElement("button");
            detBtn.type = "button";
            detBtn.className = "btn btn-outline btn-sm";
            detBtn.textContent = "Détails";
            detBtn.addEventListener("click", () => showDetail(inc));
            rowWrap.appendChild(detBtn);

            if (inc.status === "CLOSED") {
                const archBtn = document.createElement("button");
                archBtn.type = "button";
                archBtn.className = "btn btn-secondary btn-sm";
                archBtn.textContent = "Archiver";
                archBtn.addEventListener("click", () => archiveIncident(inc.id));
                rowWrap.appendChild(archBtn);
            }

            actionTd.appendChild(rowWrap);
            tr.appendChild(actionTd);
            tbody.appendChild(tr);

            if (state.selectedIncidentId === inc.id) {
                showDetail(inc);
            }
        });
    }

    document.addEventListener("DOMContentLoaded", async () => {
        applyThemeButtonLabel();
        document.getElementById("theme-toggle-btn").addEventListener("click", () => {
            const isDark = document.documentElement.getAttribute("data-theme") === "dark";
            if (isDark) {
                document.documentElement.removeAttribute("data-theme");
                localStorage.setItem("cryoguard-theme", "light");
            } else {
                document.documentElement.setAttribute("data-theme", "dark");
                localStorage.setItem("cryoguard-theme", "dark");
            }
            applyThemeButtonLabel();
        });

        document.getElementById("logout-btn").addEventListener("click", async () => {
            await apiFetch("/api/auth/logout/", { method: "POST", body: JSON.stringify({}) });
            window.location.href = "/login/";
        });

        document.getElementById("arch-source-filter").addEventListener("change", () => {
            loadIncidents().catch((err) => showFeedback(err.message, true));
        });
        document.getElementById("arch-status-filter").addEventListener("change", () => {
            loadIncidents().catch((err) => showFeedback(err.message, true));
        });
        document.getElementById("arch-refresh-btn").addEventListener("click", () => {
            loadIncidents().catch((err) => showFeedback(err.message, true));
        });
        document.getElementById("arch-close-detail-btn").addEventListener("click", () => {
            state.selectedIncidentId = null;
            document.getElementById("arch-detail-box").classList.add("hidden");
        });

        document.getElementById("arch-comment-form").addEventListener("submit", async (e) => {
            e.preventDefault();
            if (!state.selectedIncidentId) return;
            const input = document.getElementById("arch-comment-input");
            try {
                await apiFetch(`/api/incidents/${state.selectedIncidentId}/comment/`, {
                    method: "POST",
                    body: JSON.stringify({ content: input.value.trim() }),
                });
                input.value = "";
                showFeedback("Commentaire envoyé.");
                await loadIncidents();
            } catch (err) {
                showFeedback(err.message, true);
            }
        });

        const urlParams = new URLSearchParams(window.location.search);
        const querySource = urlParams.get("source");
        const queryIncident = Number(urlParams.get("incident"));
        if (querySource === "reel" || querySource === "simulation") {
            document.getElementById("arch-source-filter").value = querySource;
        }
        if (queryIncident) {
            state.selectedIncidentId = queryIncident;
        }

        await loadIncidents();
    });
})();
