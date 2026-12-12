(function () {
    'use strict';
    const symbols = ['SPY', 'QQQ', 'SMH', 'IGV'];
    const colors = { SPY: '#4fc3f7', QQQ: '#ce93d8', SMH: '#ffb74d', IGV: '#81c784' };
    let charts = [];
    // 5 年 rolling proxy band（μ±1.5σ）；集中在此處，方便日後重新校準。
    const defaultBands = {
        SPY: { lower: 15.00, p25: 17.50, p75: 20.50, upper: 23.00 },
        QQQ: { lower: 20.00, p25: 23.50, p75: 28.00, upper: 32.00 },
        SMH: { lower: 18.00, p25: 27.96, p75: 34.66, upper: 40.00 },
        IGV: { lower: 14.77, p25: 33.08, p75: 53.78, upper: 81.10 }
    };
    function rangeScaleOptions(range) {
        const scale = {};
        if (range?.min !== undefined && range.min !== null) scale.min = range.min;
        if (range?.max !== undefined && range.max !== null) scale.max = range.max;
        return scale;
    }
    const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    function render(history) {
        const snapshot = history?.snapshots?.[history.snapshots.length - 1];
        const values = snapshot?.etfs || {};
        if (!snapshot) throw new Error('沒有有效的 forward P/E 快照');
        const available = symbols.filter(s => Number.isFinite(values[s]?.value)).length;
        const status = document.getElementById('forward-pe-status');
        const historyDays = (history.snapshots || []).length;
        status.textContent = `✅ 已載入 ${snapshot.date} Trefis 快照（${available}/4 個 ETF 有可驗證值；歷史 ${historyDays} 個交易日）`;
        status.className = 'forward-pe-status ' + (available === 4 ? 'success' : 'warning');
        document.getElementById('forward-pe-latest').innerHTML = symbols.map(symbol => {
            const item = values[symbol] || {};
            const value = Number.isFinite(item.value) ? `${item.value.toFixed(2)}x` : 'N/A';
            const coverage = Number.isFinite(item.coverage) ? `涵蓋 ${(item.coverage * 100).toFixed(1)}% 權重` : '無驗證涵蓋率';
            const asOf = item.asOf || snapshot.asOf || snapshot.date || '—';
            return `<div class="forward-pe-metric"><b style="color:${colors[symbol]}">${symbol}</b><strong>${value}</strong><small>${esc(item.status || 'unavailable')} · ${coverage} · 資料日 ${esc(asOf)}</small></div>`;
        }).join('');
        const source = history.sources?.provider || 'Trefis';
        const forecast = values[symbols.find(s => values[s]?.forecastPeriod)]?.forecastPeriod;
        document.getElementById('forward-pe-meta').textContent = `快照日：${snapshot.date}｜來源：${source}｜預測期間：${forecast || '各 ETF 以來源頁面標示為準'}｜每筆資料均保留 sourceUrl、涵蓋權重與計算說明`;
        const labels = (history.snapshots || []).map(s => s.date);
        const timeLabels = labels.map(date => new Date(`${date}T00:00:00`));
        const grid = document.getElementById('forward-pe-chart-grid');
        grid.innerHTML = symbols.map(symbol => `<div class="forward-pe-mini-chart"><canvas id="chart-forward-pe-${symbol.toLowerCase()}" aria-label="${symbol} forward P/E 趨勢圖"></canvas></div>`).join('');
        if (typeof Chart === 'undefined' || !Chart._adapters || !Chart._adapters._date) {
            symbols.forEach(symbol => drawForwardFallback(symbol, history, values, colors[symbol]));
            return;
        }
        const oldForwardCharts = charts.slice();
        charts.forEach(existing => existing.destroy());
        window.__trendCharts = (window.__trendCharts || []).filter(chart => !oldForwardCharts.includes(chart));
        const bands = history.valuationBands || defaultBands;
        const activeRange = window.__getChartRangeBounds?.() || {};
        charts = symbols.map(symbol => {
            const band = bands[symbol] || defaultBands[symbol];
            const { lower, p25, p75, upper } = band;
            const valuesForSymbol = (history.snapshots || []).map(s => Number.isFinite(s.etfs?.[symbol]?.value) ? s.etfs[symbol].value : null);
            return new Chart(document.getElementById(`chart-forward-pe-${symbol.toLowerCase()}`), {
                type: 'line',
                data: { datasets: [
                    { label: '外圍範圍下限', data: timeLabels.map(x => ({ x, y: lower })), borderColor: 'transparent', backgroundColor: 'transparent', pointRadius: 0, borderWidth: 0 },
                    { label: `外圍範圍 ${lower.toFixed(2)}–${upper.toFixed(2)}x`, data: timeLabels.map(x => ({ x, y: upper })), borderColor: 'transparent', backgroundColor: `${colors[symbol]}14`, pointRadius: 0, borderWidth: 0, fill: { target: '-1' } },
                    { label: `P25 ${p25.toFixed(2)}x`, data: timeLabels.map(x => ({ x, y: p25 })), borderColor: `${colors[symbol]}aa`, backgroundColor: 'transparent', borderDash: [5, 4], pointRadius: 0, borderWidth: 1, fill: false },
                    { label: `P75 ${p75.toFixed(2)}x`, data: timeLabels.map(x => ({ x, y: p75 })), borderColor: `${colors[symbol]}aa`, backgroundColor: `${colors[symbol]}24`, borderDash: [5, 4], pointRadius: 0, borderWidth: 1, fill: { target: '-1' } },
                    { label: symbol, data: valuesForSymbol.map((y, i) => y == null ? null : ({ x: timeLabels[i], y })), borderColor: colors[symbol], backgroundColor: colors[symbol], borderWidth: 2, pointRadius: 2, tension: .2, spanGaps: false }
                ] },
                options: { responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
                    plugins: { legend: { position: 'top', labels: { color: '#aaa', boxWidth: 12, filter: item => item.datasetIndex >= 2 } },
                        title: { display: true, text: `${symbol} · P25–P75 ${p25.toFixed(2)}–${p75.toFixed(2)}x`, color: colors[symbol], align: 'start', font: { size: 13 } } },
                    scales: { x: { type: 'time', time: { unit: 'month' }, ticks: { color: '#888', maxTicksLimit: 6 }, grid: { color: '#1a2a3a' }, ...rangeScaleOptions(activeRange) }, y: { title: { display: true, text: 'Forward P/E (x)', color: '#888' }, ticks: { color: '#888' }, grid: { color: '#1a2a3a' }, suggestedMin: Math.max(0, lower - (upper - lower) * .08), suggestedMax: upper + (upper - lower) * .08 } } }
            });
        });
        window.__trendCharts = [...(window.__trendCharts || []), ...charts];
    }

    // Called by charts.js whenever the shared 1Y/3Y/5Y/all/custom range
    // changes. Updating the existing instances preserves synchronized hover.
    window.__setForwardPeRange = function (range) {
        charts.forEach(chart => {
            const scale = chart.options?.scales?.x;
            if (!scale) return;
            delete scale.min;
            delete scale.max;
            Object.assign(scale, rangeScaleOptions(range));
            chart.update('none');
        });
    };
    function drawForwardFallback(symbol, history, values, color) {
        const canvas = document.getElementById(`chart-forward-pe-${symbol.toLowerCase()}`);
        if (!canvas) return;
        const ctx = canvas.getContext('2d'); const w = canvas.width = Math.max(canvas.clientWidth * 2, 600); const h = canvas.height = 420;
        const vals = (history.snapshots || []).map(s => Number(s.etfs?.[symbol]?.value)).filter(Number.isFinite);
        if (!vals.length) { ctx.fillStyle = '#aaa'; ctx.fillText(`${symbol}: N/A`, 20, 30); return; }
        const min = Math.min(...vals), max = Math.max(...vals), span = max - min || 1;
        ctx.fillStyle = '#121e2a'; ctx.fillRect(0, 0, w, h); ctx.strokeStyle = color; ctx.lineWidth = 3; ctx.beginPath();
        vals.forEach((v, i) => { const x = 24 + i * (w - 48) / Math.max(vals.length - 1, 1); const y = h - 35 - (v - min) / span * (h - 75); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); }); ctx.stroke();
        ctx.fillStyle = '#aaa'; ctx.font = '24px sans-serif'; ctx.fillText(`${symbol} · latest ${vals[vals.length - 1].toFixed(2)}x`, 20, 28);
    }
    async function load() {
        try { const response = await fetch('./forward-pe-history.json?t=' + Date.now(), { cache: 'no-store' }); if (!response.ok) throw new Error(`HTTP ${response.status}`); render(await response.json()); }
        catch (error) { const status = document.getElementById('forward-pe-status'); status.textContent = '⚠️ Forward P/E 暫時無法載入：' + error.message; status.className = 'forward-pe-status error'; }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', load); else load();
})();
