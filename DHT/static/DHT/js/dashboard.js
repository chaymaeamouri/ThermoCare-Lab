(() => {
    const state = {
        refrigeratorCode: "",
        source: "reel",
        sourceOverridden: false,
        range: "all",
        auth: { authenticated: false, username: null, role: null },
        openIncident: null,
        durationTimer: null,
        ageTimer: null,
        refreshTimer: null,
        simulationTimer: null,
        simulationEnabled: false,
        simulationIntervalSeconds: 20,
        latestMeasurementAtMs: null,
        lastSimWallAtMs: null,
        periodSeconds: 1200,
        showTempChart: true,
        showHumChart: true,
        tempChart: null,
        humidityChart: null,
        chartSeries: {
            timestamps: [],
            temperatures: [],
            humidities: [],
            minTemp: 2.0,
            maxTemp: 8.0,
        },
        zoomStartPct: 0,
        zoomEndPct: 100,
    };

    const RANGE_LABELS = {
        all: "Tout l'historique",
        "1h": "1 heure",
        "6h": "6 heures",
        "24h": "24 heures",
        "7d": "7 jours",
        "30d": "30 jours",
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
            const detail = extractErrorMessage(data) || `Erreur HTTP ${response.status}`;
            throw new Error(detail);
        }
        return data;
    }

    function extractErrorMessage(data) {
        if (!data) return "";
        if (typeof data.detail === "string") return data.detail;
        const firstKey = Object.keys(data)[0];
        if (!firstKey) return "";
        const val = data[firstKey];
        if (Array.isArray(val) && val.length > 0) return String(val[0]);
        return String(val);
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
        const date = new Date(isoString);
        if (Number.isNaN(date.getTime())) return isoString;
        return date.toLocaleString("fr-FR", {
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
        });
    }

    function formatDuration(totalSeconds) {
        if (totalSeconds === null || totalSeconds === undefined) return "--:--:--";
        const sec = Math.max(0, Math.floor(totalSeconds));
        const days = Math.floor(sec / 86400);
        const hours = Math.floor((sec % 86400) / 3600);
        const mins = Math.floor((sec % 3600) / 60);
        const secs = sec % 60;
        const pad = (n) => String(n).padStart(2, "0");
        if (days > 0) {
            return `${days}j ${pad(hours)}:${pad(mins)}:${pad(secs)}`;
        }
        return `${pad(hours)}:${pad(mins)}:${pad(secs)}`;
    }

    function formatAgeText(seconds) {
        if (seconds === null || seconds === undefined) return "Il y a --";
        const sec = Math.max(0, Math.floor(seconds));
        if (sec < 60) return `Il y a ${sec} s`;
        const mins = Math.floor(sec / 60);
        if (mins < 60) return `Il y a ${mins} min ${sec % 60} s`;
        const hrs = Math.floor(mins / 60);
        return `Il y a ${hrs} h ${mins % 60} min`;
    }

    function applyThemeButtonLabel() {
        const btn = document.getElementById("theme-toggle-btn");
        if (!btn) return;
        const isDark = document.documentElement.getAttribute("data-theme") === "dark";
        btn.textContent = isDark ? "Thème clair" : "Thème sombre";
    }

    function renderSparkline(containerId, values, color) {
        const container = document.getElementById(containerId);
        if (!container) return;
        container.innerHTML = "";
        if (!values || values.length < 2) {
            return;
        }
        const slice = values.slice(-24);
        const min = Math.min(...slice);
        const max = Math.max(...slice);
        const span = max - min || 1;
        const width = 220;
        const height = 40;
        const points = slice
            .map((val, idx) => {
                const x = (idx / (slice.length - 1)) * width;
                const y = height - 4 - ((val - min) / span) * (height - 8);
                return `${x.toFixed(1)},${y.toFixed(1)}`;
            })
            .join(" ");

        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
        svg.setAttribute("preserveAspectRatio", "none");
        svg.setAttribute("class", "sparkline-svg");

        const poly = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
        poly.setAttribute("fill", "none");
        poly.setAttribute("stroke", color);
        poly.setAttribute("stroke-width", "2.2");
        poly.setAttribute("points", points);
        svg.appendChild(poly);
        container.appendChild(svg);
    }

    function populateRefrigerators(refrigerators, selected) {
        const select = document.getElementById("refrigerator-select");
        select.innerHTML = "";
        if (!refrigerators || refrigerators.length === 0) {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = "Aucun réfrigérateur";
            select.appendChild(opt);
            state.refrigeratorCode = "";
            return;
        }
        refrigerators.forEach((fridge) => {
            const opt = document.createElement("option");
            opt.value = fridge.code;
            opt.textContent = `${fridge.code} — ${fridge.name}`;
            select.appendChild(opt);
        });
        const currentCode = selected ? selected.code : refrigerators[0].code;
        state.refrigeratorCode = currentCode;
        select.value = currentCode;
    }

    function startAgeTicker(data) {
        window.clearInterval(state.ageTimer);
        const tempAgeEl = document.getElementById("kpi-temp-age");
        const humAgeEl = document.getElementById("kpi-hum-age");
        const sensorBadge = document.getElementById("sensor-link-badge");

        if (!data.latest_measurement) {
            tempAgeEl.textContent = "Il y a --";
            humAgeEl.textContent = "Il y a --";
            sensorBadge.textContent = "Capteur hors ligne";
            sensorBadge.className = "badge badge-neutral";
            return;
        }

        const initialAge = Number(data.sensor_age_seconds || 0);
        const fetchedAt = Date.now();
        const isOfflineBase = data.sensor_status === "OFFLINE";

        const updateAge = () => {
            const elapsedSinceFetch = Math.floor((Date.now() - fetchedAt) / 1000);
            const ageSec = initialAge + elapsedSinceFetch;
            const text = formatAgeText(ageSec);
            tempAgeEl.textContent = text;
            humAgeEl.textContent = text;

            const limitSec =
                state.source === "simulation"
                    ? 2 * Math.max(1, state.simulationIntervalSeconds)
                    : 2 * Math.max(1, state.periodSeconds);
            if (!isOfflineBase && ageSec <= limitSec) {
                sensorBadge.textContent = "Relevé reçu";
                sensorBadge.className = "badge badge-ok";
            } else {
                sensorBadge.textContent = "Capteur hors ligne";
                sensorBadge.className = "badge badge-alert";
            }
        };
        updateAge();
        state.ageTimer = window.setInterval(updateAge, 1000);
    }

    function updateKPIs(data) {
        const fridge = data.refrigerator;
        const latest = data.latest_measurement;

        if (data.source) {
            state.source = data.source;
            const sourceSelect = document.getElementById("source-select");
            if (sourceSelect) sourceSelect.value = state.source;
        }

        const tempVal = document.getElementById("kpi-temp-value");
        const tempBadge = document.getElementById("kpi-temp-badge");
        const tempRange = document.getElementById("kpi-temp-range");
        const humVal = document.getElementById("kpi-humidity-value");
        const sensorUid = document.getElementById("kpi-sensor-uid");
        const fridgeName = document.getElementById("kpi-fridge-name");
        const statusBadge = document.getElementById("kpi-status-badge");

        if (fridge) {
            tempRange.textContent = `Plage autorisée : ${fridge.min_temp.toFixed(1)} °C – ${fridge.max_temp.toFixed(1)} °C`;
            fridgeName.textContent = `Réfrigérateur : ${fridge.code} (${fridge.name})`;
        } else {
            tempRange.textContent = "Plage autorisée : --";
            fridgeName.textContent = "Réfrigérateur : aucun";
        }

        if (latest) {
            tempVal.textContent = `${latest.temperature.toFixed(1)} °C`;
            humVal.textContent = `${latest.humidity.toFixed(1)} %`;
            sensorUid.textContent = latest.sensor_uid ? `Capteur ${latest.sensor_uid}` : "Capteur --";
            if (latest.in_range) {
                tempBadge.textContent = "Conforme";
                tempBadge.className = "badge badge-ok";
            } else {
                tempBadge.textContent = "Hors plage";
                tempBadge.className = "badge badge-alert";
            }
        } else {
            tempVal.textContent = "-- °C";
            humVal.textContent = "-- %";
            sensorUid.textContent = "Capteur --";
            tempBadge.textContent = "Aucune donnée";
            tempBadge.className = "badge badge-neutral";
        }

        statusBadge.textContent = data.status;
        statusBadge.className =
            data.status === "NORMAL"
                ? "badge badge-ok"
                : data.status === "ALERT"
                ? "badge badge-alert"
                : "badge badge-neutral";

        // Prévision IA à 15 minutes
        const predBadge = document.getElementById("kpi-prediction-badge");
        const predVal = document.getElementById("kpi-prediction-value");
        const predMeta = document.getElementById("kpi-prediction-meta");
        const pStatus = data.prediction_status;

        if (pStatus === "CURRENT_OUT_OF_RANGE") {
            predBadge.textContent = "Hors plage";
            predBadge.className = "badge badge-alert";
            predVal.textContent =
                data.prediction_15m !== null && data.prediction_15m !== undefined
                    ? `${Number(data.prediction_15m).toFixed(2)} °C`
                    : "Alerte active";
            predMeta.textContent = "Température déjà hors plage. Vérifier le réfrigérateur.";
        } else if (pStatus === "PREDICTION_ALERT") {
            predBadge.textContent = "Alerte préventive · Vérifier le frigo";
            predBadge.className = "badge badge-alert";
            predVal.textContent = `${Number(data.prediction_15m).toFixed(2)} °C`;
            predMeta.textContent = "Dépassement prévu à +15 min";
        } else if (pStatus === "PREDICTION_OK") {
            predBadge.textContent = "Prévision dans la plage";
            predBadge.className = "badge badge-ok";
            predVal.textContent = `${Number(data.prediction_15m).toFixed(2)} °C`;
            predMeta.textContent = "Estimation stable à +15 min";
        } else {
            predBadge.textContent = "Prévision indisponible";
            predBadge.className = "badge badge-neutral";
            predVal.textContent = "Non disponible";
            predMeta.textContent = "Prévision indisponible";
        }

        syncSimulationUI(data.reglages);
        startAgeTicker(data);
    }

    function syncSimulationUI(reglages) {
        if (!reglages) return;
        const badge = document.getElementById("sim-status-badge");
        const metaText = document.getElementById("sim-meta-text");
        const toggleBtn = document.getElementById("sim-toggle-btn");
        const banner = document.getElementById("simulation-banner");

        const simIntervalSec = Math.max(1, Number(reglages.simulation_interval_seconds) || 20);
        const periodSec = Math.max(1, Number(reglages.period_seconds) || 1200);
        state.periodSeconds = periodSec;
        const periodMin = Math.max(1, Math.round(periodSec / 60));
        const enabled = Boolean(reglages.simulation_enabled);

        metaText.textContent = `1 relevé / ${simIntervalSec} s = ${periodMin} min`;
        if (enabled) {
            badge.textContent = "Simulation : ON";
            badge.className = "badge badge-warn";
            toggleBtn.textContent = "Arrêter simulation";
        } else {
            badge.textContent = "Simulation : OFF";
            badge.className = "badge badge-neutral";
            toggleBtn.textContent = "Activer simulation";
        }

        if (banner) {
            banner.classList.toggle("hidden", !enabled && state.source !== "simulation");
        }

        const intervalChanged = state.simulationIntervalSeconds !== simIntervalSec;
        if (state.simulationEnabled !== enabled || intervalChanged) {
            state.simulationEnabled = enabled;
            state.simulationIntervalSeconds = simIntervalSec;
            window.clearInterval(state.simulationTimer);
            state.simulationTimer = null;
            if (enabled) {
                state.simulationTimer = window.setInterval(() => {
                    runSimulationStep(true, true).catch(() => {});
                }, simIntervalSec * 1000);
            }
        }
    }

    async function runSimulationStep(silent = false, autoMode = false) {
        const body = { scenario: "auto", auto: autoMode };
        if (state.refrigeratorCode) {
            body.refrigerator = state.refrigeratorCode;
        }
        const created = await apiFetch("/api/simulation/step/", {
            method: "POST",
            body: JSON.stringify(body),
        });
        state.source = "simulation";
        state.sourceOverridden = true;
        if (!silent && created.created !== false) {
            showFeedback(
                `Relevé simulé : ${Number(created.temperature).toFixed(1)} °C / ${Number(created.humidity).toFixed(1)} %.`
            );
        }
        await loadDashboard();
    }

    function renderHistoryList(ulElement, items, emptyMessage, formatter) {
        if (!ulElement) return;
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

    function renderAckChecklist(ulElement, summary) {
        if (!ulElement) return;
        ulElement.innerHTML = "";
        (summary || []).forEach((item) => {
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
            ulElement.appendChild(li);
        });
    }

    function startDynamicDurationTimer(incident) {
        window.clearInterval(state.durationTimer);
        const durationEl = document.getElementById("inc-duration");
        if (!incident || incident.status !== "OPEN") {
            durationEl.textContent = "--:--:--";
            return;
        }
        const openedMs = new Date(incident.opened_at).getTime();
        const updateClock = () => {
            const seconds = Number.isNaN(openedMs)
                ? incident.duration_seconds
                : Math.max(0, Math.floor((Date.now() - openedMs) / 1000));
            durationEl.textContent = formatDuration(seconds);
        };
        updateClock();
        state.durationTimer = window.setInterval(updateClock, 1000);
    }

    function renderOpenIncident(incident) {
        state.openIncident = incident;
        const card = document.getElementById("incident-card");
        const badge = document.getElementById("incident-status-badge");
        const emptyBanner = document.getElementById("no-open-incident");
        const panel = document.getElementById("open-incident-panel");

        if (!incident) {
            card.classList.remove("incident-card-alert");
            card.classList.add("incident-card-ok");
            badge.textContent = "Aucun incident en cours";
            badge.className = "badge badge-ok";
            emptyBanner.classList.remove("hidden");
            panel.classList.add("hidden");
            startDynamicDurationTimer(null);
            return;
        }

        card.classList.remove("incident-card-ok");
        card.classList.add("incident-card-alert");
        badge.textContent = `Incident #${incident.id} en cours`;
        badge.className = "badge badge-alert";
        emptyBanner.classList.add("hidden");
        panel.classList.remove("hidden");

        document.getElementById("inc-id").textContent = `#${incident.id}`;
        document.getElementById("inc-opened-at").textContent = formatDate(incident.opened_at);
        document.getElementById("inc-minmax").textContent =
            `${incident.min_temp_observed.toFixed(1)} / ${incident.max_temp_observed.toFixed(1)} °C`;
        document.getElementById("inc-count").textContent = String(incident.out_of_range_count);
        document.getElementById("inc-criticality").textContent =
            incident.severity_level_label || (incident.is_high_severity ? "Gravité élevée (≥ 5 h)" : "Moins de 5 h");

        startDynamicDurationTimer(incident);

        const acksCount = Number(incident.acks_count || 0);
        const ackBadge = document.getElementById("ack-progress-badge");
        ackBadge.textContent = `${acksCount}/3`;
        ackBadge.className = acksCount === 3 ? "badge badge-ok" : "badge badge-warn";

        renderAckChecklist(document.getElementById("ack-role-checklist"), incident.acks_summary);

        const userRole = state.auth.role || document.body.dataset.userRole || "TECHNICIAN";
        const ownAck = (incident.acks_summary || []).find((row) => row.role === userRole);
        const ackBtn = document.getElementById("ack-submit-btn");
        if (ackBtn) {
            const alreadyDone = Boolean(ownAck && ownAck.acknowledged);
            ackBtn.disabled = alreadyDone;
            ackBtn.textContent = alreadyDone
                ? `Réception confirmée (${userRole})`
                : `Confirmer la réception (${userRole})`;
        }

        renderHistoryList(
            document.getElementById("comment-list"),
            incident.comments,
            "Aucun commentaire enregistré.",
            (comment) => ({
                meta: `${comment.username} (${comment.role || "Opérateur"}) • ${formatDate(comment.created_at)}`,
                body: comment.content,
            })
        );

        renderHistoryList(
            document.getElementById("alert-log-list"),
            incident.notifications,
            "Aucune alerte journalisée.",
            (n) => ({
                meta: `${n.notification_type} N${n.escalation_level} • ${n.recipient_role} • ${n.channel} (${n.delivery_status}) • ${formatDate(n.attempted_at)}`,
                body: n.error_detail
                    ? `${n.recipient_address} — Erreur : ${n.error_detail}`
                    : `Destinataire : ${n.recipient_address}`,
            })
        );
    }

    function updateVisibleStats(startPct = 0, endPct = 100) {
        const statsBar = document.getElementById("chart-stats-bar");
        const { timestamps, temperatures, humidities } = state.chartSeries;
        if (!statsBar || !timestamps || timestamps.length === 0) {
            if (statsBar) statsBar.classList.add("hidden");
            return;
        }

        const n = timestamps.length;
        const startIdx = Math.max(0, Math.floor((startPct / 100) * (n - 1)));
        const endIdx = Math.min(n - 1, Math.ceil((endPct / 100) * (n - 1)));
        const visibleTemps = temperatures.slice(startIdx, endIdx + 1);
        const visibleHums = humidities.slice(startIdx, endIdx + 1);
        const visibleTs = timestamps.slice(startIdx, endIdx + 1);

        if (visibleTemps.length === 0) {
            statsBar.classList.add("hidden");
            return;
        }

        const avg = (arr) => arr.reduce((acc, v) => acc + v, 0) / arr.length;
        statsBar.classList.remove("hidden");
        document.getElementById("stat-visible-period").textContent =
            visibleTs.length > 1
                ? `${formatDate(visibleTs[0])} → ${formatDate(visibleTs[visibleTs.length - 1])}`
                : formatDate(visibleTs[0]);
        document.getElementById("stat-visible-count").textContent = String(visibleTemps.length);
        document.getElementById("stat-temp-min").textContent = `${Math.min(...visibleTemps).toFixed(1)} °C`;
        document.getElementById("stat-temp-avg").textContent = `${avg(visibleTemps).toFixed(1)} °C`;
        document.getElementById("stat-temp-max").textContent = `${Math.max(...visibleTemps).toFixed(1)} °C`;
        document.getElementById("stat-hum-min").textContent = `${Math.min(...visibleHums).toFixed(1)} %`;
        document.getElementById("stat-hum-avg").textContent = `${avg(visibleHums).toFixed(1)} %`;
        document.getElementById("stat-hum-max").textContent = `${Math.max(...visibleHums).toFixed(1)} %`;
    }

    function applyChartVisibility() {
        const tempWrapper = document.getElementById("temp-chart-wrapper");
        const humWrapper = document.getElementById("hum-chart-wrapper");
        const tempBtn = document.getElementById("toggle-temp-chart-btn");
        const humBtn = document.getElementById("toggle-hum-chart-btn");

        if (tempWrapper) tempWrapper.classList.toggle("hidden", !state.showTempChart);
        if (humWrapper) humWrapper.classList.toggle("hidden", !state.showHumChart);
        if (tempBtn) tempBtn.textContent = state.showTempChart ? "Masquer la courbe" : "Voir la courbe";
        if (humBtn) humBtn.textContent = state.showHumChart ? "Masquer la courbe" : "Voir la courbe";

        if (state.showTempChart && state.tempChart) state.tempChart.resize();
        if (state.showHumChart && state.humidityChart) state.humidityChart.resize();
    }

    function renderCharts(chartData) {
        const emptyBox = document.getElementById("charts-empty");
        const periodLabel = document.getElementById("chart-period-label");
        periodLabel.textContent = `Période : ${RANGE_LABELS[state.range] || state.range}`;

        const timestamps = (chartData && chartData.timestamps) || [];
        const temps = (chartData && chartData.temperatures) || [];
        const hums = (chartData && chartData.humidities) || [];
        const minTemp = chartData && chartData.min_temp !== null ? chartData.min_temp : 2.0;
        const maxTemp = chartData && chartData.max_temp !== null ? chartData.max_temp : 8.0;

        state.chartSeries = { timestamps, temperatures: temps, humidities: hums, minTemp, maxTemp };
        renderSparkline("temp-sparkline", temps, "#0b6b8a");
        renderSparkline("hum-sparkline", hums, "#2563eb");

        const hasData = timestamps.length > 0;
        emptyBox.classList.toggle("hidden", hasData);
        if (!hasData) {
            updateVisibleStats(0, 100);
        }

        if (typeof echarts === "undefined") {
            return;
        }

        const tempContainer = document.getElementById("temp-chart");
        const humContainer = document.getElementById("humidity-chart");
        if (!state.tempChart) {
            state.tempChart = echarts.init(tempContainer);
            state.tempChart.on("datazoom", (evt) => {
                const batch = (evt.batch && evt.batch[0]) || evt;
                const start = batch.start !== undefined ? batch.start : 0;
                const end = batch.end !== undefined ? batch.end : 100;
                state.zoomStartPct = start;
                state.zoomEndPct = end;
                updateVisibleStats(start, end);
            });
            window.addEventListener("resize", () => state.tempChart && state.tempChart.resize());
        }
        if (!state.humidityChart) {
            state.humidityChart = echarts.init(humContainer);
            window.addEventListener("resize", () => state.humidityChart && state.humidityChart.resize());
        }

        const labels = timestamps.map((ts) => formatDate(ts));

        state.tempChart.setOption(
            {
                tooltip: { trigger: "axis" },
                toolbox: {
                    feature: {
                        dataZoom: {
                            yAxisIndex: "none",
                            title: { zoom: "Sélectionner une zone", back: "Annuler zoom" },
                        },
                        restore: { title: "Réinitialiser" },
                        saveAsImage: { title: "PNG" },
                    },
                },
                grid: { left: 48, right: 24, top: 42, bottom: 68 },
                xAxis: { type: "category", data: labels },
                yAxis: { type: "value", name: "°C", scale: true },
                dataZoom: [
                    { type: "inside", start: state.zoomStartPct, end: state.zoomEndPct },
                    { type: "slider", start: state.zoomStartPct, end: state.zoomEndPct, bottom: 10 },
                ],
                series: [
                    {
                        name: "Température (°C)",
                        type: "line",
                        data: temps,
                        smooth: false,
                        symbolSize: 7,
                        itemStyle: { color: "#0b6b8a" },
                        markLine: {
                            silent: true,
                            lineStyle: { type: "dashed", color: "#c0392b" },
                            data: [
                                { yAxis: minTemp, name: "Min" },
                                { yAxis: maxTemp, name: "Max" },
                            ],
                        },
                        markArea: {
                            silent: true,
                            itemStyle: { color: "rgba(21, 109, 63, 0.10)" },
                            data: [[{ yAxis: minTemp }, { yAxis: maxTemp }]],
                        },
                    },
                ],
            },
            true
        );

        state.humidityChart.setOption(
            {
                tooltip: { trigger: "axis" },
                toolbox: {
                    feature: {
                        dataZoom: {
                            yAxisIndex: "none",
                            title: { zoom: "Sélectionner une zone", back: "Annuler zoom" },
                        },
                        restore: { title: "Réinitialiser" },
                        saveAsImage: { title: "PNG" },
                    },
                },
                grid: { left: 48, right: 24, top: 42, bottom: 68 },
                xAxis: { type: "category", data: labels },
                yAxis: { type: "value", name: "%", min: 0, max: 100 },
                dataZoom: [
                    { type: "inside", start: state.zoomStartPct, end: state.zoomEndPct },
                    { type: "slider", start: state.zoomStartPct, end: state.zoomEndPct, bottom: 10 },
                ],
                series: [
                    {
                        name: "Humidité (%)",
                        type: "line",
                        data: hums,
                        smooth: false,
                        symbolSize: 7,
                        itemStyle: { color: "#2563eb" },
                    },
                ],
            },
            true
        );

        updateVisibleStats(state.zoomStartPct, state.zoomEndPct);
        applyChartVisibility();
    }

    function renderMeasurementsTable(measurements) {
        const tbody = document.getElementById("measurements-table-body");
        const countLabel = document.getElementById("measurements-count-label");
        const rowsDesc = [...(measurements || [])].reverse();
        countLabel.textContent = `${rowsDesc.length} relevé${rowsDesc.length > 1 ? "s" : ""}`;

        tbody.innerHTML = "";
        if (rowsDesc.length === 0) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 4;
            td.className = "empty-cell";
            td.textContent = "Aucun relevé enregistré sur cette période.";
            tr.appendChild(td);
            tbody.appendChild(tr);
            return;
        }

        rowsDesc.forEach((m) => {
            const tr = document.createElement("tr");
            const vals = [
                formatDate(m.recorded_at),
                `${m.temperature.toFixed(1)} °C`,
                `${m.humidity.toFixed(1)} %`,
            ];
            vals.forEach((val) => {
                const td = document.createElement("td");
                td.textContent = val;
                tr.appendChild(td);
            });
            const statusTd = document.createElement("td");
            const badge = document.createElement("span");
            badge.className = m.in_range ? "badge badge-ok" : "badge badge-alert";
            badge.textContent = m.in_range ? "Conforme" : "Hors plage";
            statusTd.appendChild(badge);
            tr.appendChild(statusTd);
            tbody.appendChild(tr);
        });
    }

    function updateCsvLink() {
        const params = new URLSearchParams();
        if (state.refrigeratorCode) {
            params.set("refrigerator", state.refrigeratorCode);
        }
        params.set("range", state.range);
        params.set("source", state.source);
        document.getElementById("export-csv-btn").href =
            `/api/measurements/export/csv/?${params.toString()}`;
    }

    async function loadDashboard() {
        const params = new URLSearchParams();
        if (state.refrigeratorCode) {
            params.set("refrigerator", state.refrigeratorCode);
        }
        params.set("range", state.range);
        if (state.sourceOverridden) {
            params.set("source", state.source);
        }

        const dashData = await apiFetch(`/api/dashboard/?${params.toString()}`);
        populateRefrigerators(dashData.refrigerators, dashData.refrigerator);
        updateKPIs(dashData);
        renderOpenIncident(dashData.open_incident);
        updateCsvLink();

        const measParams = new URLSearchParams();
        if (state.refrigeratorCode) {
            measParams.set("refrigerator", state.refrigeratorCode);
        }
        measParams.set("range", state.range);
        measParams.set("source", state.source);
        measParams.set("order", "asc");
        measParams.set("limit", "500");

        const measData = await apiFetch(`/api/measurements/?${measParams.toString()}`);
        renderCharts(measData.chart);
        renderMeasurementsTable(measData.results);
    }

    async function loadAuth() {
        state.auth = await apiFetch("/api/auth/me/");
        if (!state.auth.authenticated) {
            window.location.href = "/login/";
        }
    }

    function exportChartPng(chartInstance, filename) {
        if (!chartInstance) {
            showFeedback("Graphique indisponible pour l'export PNG.", true);
            return;
        }
        const dataUrl = chartInstance.getDataURL({
            type: "png",
            pixelRatio: 2,
            backgroundColor: "#ffffff",
        });
        const link = document.createElement("a");
        link.href = dataUrl;
        link.download = filename;
        link.click();
    }

    function bindEvents() {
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

        document.getElementById("source-select").addEventListener("change", (e) => {
            state.source = e.target.value;
            state.sourceOverridden = true;
            state.zoomStartPct = 0;
            state.zoomEndPct = 100;
            loadDashboard().catch((err) => showFeedback(err.message, true));
        });

        document.getElementById("refrigerator-select").addEventListener("change", (e) => {
            state.refrigeratorCode = e.target.value;
            state.zoomStartPct = 0;
            state.zoomEndPct = 100;
            loadDashboard().catch((err) => showFeedback(err.message, true));
        });

        document.getElementById("range-select").addEventListener("change", (e) => {
            state.range = e.target.value;
            state.zoomStartPct = 0;
            state.zoomEndPct = 100;
            loadDashboard().catch((err) => showFeedback(err.message, true));
        });

        document.getElementById("refresh-btn").addEventListener("click", () => {
            loadDashboard().catch((err) => showFeedback(err.message, true));
        });

        document.getElementById("toggle-temp-chart-btn").addEventListener("click", () => {
            state.showTempChart = !state.showTempChart;
            applyChartVisibility();
        });

        document.getElementById("toggle-hum-chart-btn").addEventListener("click", () => {
            state.showHumChart = !state.showHumChart;
            applyChartVisibility();
        });

        document.getElementById("reset-zoom-btn").addEventListener("click", () => {
            state.zoomStartPct = 0;
            state.zoomEndPct = 100;
            if (state.tempChart) {
                state.tempChart.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
            }
            if (state.humidityChart) {
                state.humidityChart.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
            }
            updateVisibleStats(0, 100);
        });

        document.getElementById("export-png-temp-btn").addEventListener("click", () => {
            const code = state.refrigeratorCode || "cryoguard";
            exportChartPng(state.tempChart, `temperature_${code}.png`);
        });

        document.getElementById("export-png-hum-btn").addEventListener("click", () => {
            const code = state.refrigeratorCode || "cryoguard";
            exportChartPng(state.humidityChart, `humidite_${code}.png`);
        });

        document.getElementById("logout-btn").addEventListener("click", async () => {
            try {
                await apiFetch("/api/auth/logout/", { method: "POST", body: JSON.stringify({}) });
                window.location.href = "/login/";
            } catch (err) {
                showFeedback(err.message, true);
            }
        });

        document.getElementById("sim-toggle-btn").addEventListener("click", async () => {
            try {
                const nextEnabled = !state.simulationEnabled;
                const updated = await apiFetch("/api/settings/", {
                    method: "PATCH",
                    body: JSON.stringify({ simulation_enabled: nextEnabled }),
                });
                state.source = nextEnabled ? "simulation" : "reel";
                state.sourceOverridden = true;
                syncSimulationUI(updated);
                showFeedback(
                    updated.simulation_enabled
                        ? "Mode simulation activé."
                        : "Mode simulation arrêté."
                );
                await loadDashboard();
            } catch (err) {
                showFeedback(err.message, true);
            }
        });

        document.getElementById("sim-step-btn").addEventListener("click", async () => {
            try {
                await runSimulationStep(false, false);
            } catch (err) {
                showFeedback(err.message, true);
            }
        });

        document.getElementById("ack-form").addEventListener("submit", async (e) => {
            e.preventDefault();
            if (!state.openIncident) return;
            const noteInput = document.getElementById("ack-note-input");
            try {
                await apiFetch(`/api/incidents/${state.openIncident.id}/ack/`, {
                    method: "POST",
                    body: JSON.stringify({ note: noteInput.value.trim() }),
                });
                noteInput.value = "";
                showFeedback("Réception confirmée.");
                await loadDashboard();
            } catch (err) {
                showFeedback(err.message, true);
            }
        });

        document.getElementById("comment-form").addEventListener("submit", async (e) => {
            e.preventDefault();
            if (!state.openIncident) return;
            const contentInput = document.getElementById("comment-content-input");
            try {
                await apiFetch(`/api/incidents/${state.openIncident.id}/comment/`, {
                    method: "POST",
                    body: JSON.stringify({ content: contentInput.value.trim() }),
                });
                contentInput.value = "";
                showFeedback("Commentaire envoyé.");
                await loadDashboard();
            } catch (err) {
                showFeedback(err.message, true);
            }
        });
    }

    document.addEventListener("DOMContentLoaded", async () => {
        bindEvents();
        try {
            await loadAuth();
            await loadDashboard();
        } catch (err) {
            showFeedback(err.message, true);
        }
        state.refreshTimer = window.setInterval(() => {
            loadDashboard().catch(() => {});
        }, 10000);
    });
})();
