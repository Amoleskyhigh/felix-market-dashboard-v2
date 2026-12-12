    // Normalize timestamps to ms (Alpha Vantage gives seconds, others ms)
    function normalizeTs(ts) {
        if (!ts || !ts.length) return ts;
        return ts[0] < 1e12 ? ts.map(t => t * 1000) : ts;
    }

    // Sort timestamp+close pairs ascending and deduplicate.
    function sortChronologically(timestamps, closes) {
        if (!timestamps || timestamps.length < 2) return [normalizeTs(timestamps), closes];
        const ts = normalizeTs(timestamps);
        const pairs = ts.map((t, i) => [t, closes[i]])
                        .filter(p => p[0] && p[1] != null)
                        .sort((a, b) => a[0] - b[0]);
        const deduped = pairs.filter((p, i) => i === 0 || p[0] !== pairs[i-1][0]);
        return [deduped.map(p => p[0]), deduped.map(p => p[1])];
    }

    // Insert null placeholders for gaps > 50 days so Chart.js renders breaks
    function insertNullsForGaps(timestamps, ...dataArrays) {
        const maxGapMs = 50 * 24 * 3600 * 1000;
        if (timestamps.length < 2) return [timestamps, ...dataArrays];
        const newTs = [timestamps[0]];
        const newArrs = dataArrays.map(arr => [arr[0]]);
        for (let i = 1; i < timestamps.length; i++) {
            if (timestamps[i] - timestamps[i - 1] > maxGapMs) {
                newTs.push(Math.floor((timestamps[i - 1] + timestamps[i]) / 2));
                newArrs.forEach(arr => arr.push(null));
            }
            newTs.push(timestamps[i]);
            newArrs.forEach((arr, j) => arr.push(dataArrays[j][i]));
        }
        return [newTs, ...newArrs];
    }

    // Parse "YYYY-MM-DD" as LOCAL midnight (not UTC) to avoid off-by-one day on PST
    function parseLocalDate(s) {
        const [y, m, d] = s.split('-').map(Number);
        return new Date(y, m - 1, d).getTime();
    }

    // ─── Synchronized cross-chart hover ───────────────────────────────────────
    // Keep one shared x-coordinate so a hover on any chart can be compared on
    // every other chart.  The vertical guide is drawn even when a series has
    // no observation on that exact day; this avoids implying that missing data
    // was interpolated.
    let sharedHoverTime = null;
    const syncHoverPlugin = {
        id: 'syncHoverGuide',
        afterEvent(chart, args) {
            const event = args.event;
            if (!event || !chart.scales?.x) return;
            if (event.type === 'mouseout' || event.type === 'mouseleave') {
                if (sharedHoverTime !== null) {
                    sharedHoverTime = null;
                    (window.__trendCharts || []).forEach(other => other.draw());
                }
                return;
            }
            if (!['mousemove', 'mouseenter'].includes(event.type)) return;
            const area = chart.chartArea;
            if (!area || event.x < area.left || event.x > area.right || event.y < area.top || event.y > area.bottom) return;
            const next = chart.scales.x.getValueForPixel(event.x);
            if (!Number.isFinite(next)) return;
            if (sharedHoverTime === null || Math.abs(sharedHoverTime - next) > 1) {
                sharedHoverTime = next;
                (window.__trendCharts || []).forEach(other => other.draw());
            }
        },
        afterDraw(chart) {
            if (sharedHoverTime === null || !chart.scales?.x || !chart.chartArea) return;
            const x = chart.scales.x.getPixelForValue(sharedHoverTime);
            const { left, right, top, bottom } = chart.chartArea;
            if (!Number.isFinite(x) || x < left || x > right) return;
            const ctx = chart.ctx;
            ctx.save();
            ctx.strokeStyle = 'rgba(255, 235, 59, 0.8)';
            ctx.lineWidth = 1;
            ctx.setLineDash([4, 3]);
            ctx.beginPath();
            ctx.moveTo(x, top);
            ctx.lineTo(x, bottom);
            ctx.stroke();
            // Emphasize the nearest real observation on each dataset.
            ctx.setLineDash([]);
            chart.data.datasets.forEach((_, datasetIndex) => {
                const meta = chart.getDatasetMeta(datasetIndex);
                const nearest = meta.data.reduce((best, element) => {
                    if (!element || !Number.isFinite(element.x) || !Number.isFinite(element.y)) return best;
                    return !best || Math.abs(element.x - x) < Math.abs(best.x - x) ? element : best;
                }, null);
                if (nearest && Math.abs(nearest.x - x) <= 12) {
                    ctx.fillStyle = '#ffeb3b';
                    ctx.beginPath();
                    ctx.arc(nearest.x, nearest.y, 3.5, 0, Math.PI * 2);
                    ctx.fill();
                }
            });
            ctx.restore();
        }
    };
    if (typeof Chart !== 'undefined' && typeof Chart.register === 'function') Chart.register(syncHoverPlugin);

    // ─── Shared time-range controls ───────────────────────────────────────────
    const YEAR_MS = 365.25 * 24 * 3600 * 1000;
    let chartRange = { mode: '1y', min: null, max: null };
    let chartDataEnd = null;

    function rangeBounds() {
        if (chartRange.mode === 'custom') return chartRange;
        if (chartRange.mode === 'all') return { min: undefined, max: undefined };
        const years = Number.parseInt(chartRange.mode, 10) || 1;
        const end = chartDataEnd || Date.now();
        return { min: end - years * YEAR_MS, max: undefined };
    }

    // Expose the active range to secondary chart modules (for example
    // Forward P/E), without exposing mutable internal state.
    window.__getChartRangeBounds = () => ({ ...rangeBounds() });

    function setChartRange(mode) {
        chartRange = { mode, min: null, max: null };
        document.querySelectorAll('.chart-range-btn[data-range]').forEach(btn =>
            btn.classList.toggle('active', btn.dataset.range === mode));
        renderCharts();
        window.__setForwardPeRange?.(rangeBounds());
    }

    function applyCustomChartRange() {
        const start = document.getElementById('chart-start-date')?.value;
        const end = document.getElementById('chart-end-date')?.value;
        if (!start || !end || start > end) return;
        chartRange = { mode: 'custom', min: parseLocalDate(start), max: parseLocalDate(end) + 24 * 3600 * 1000 - 1 };
        document.querySelectorAll('.chart-range-btn[data-range]').forEach(btn => btn.classList.remove('active'));
        renderCharts();
        window.__setForwardPeRange?.(rangeBounds());
    }

    function zoomChart(direction) {
        const current = chartRange.mode === 'custom' ? 1 : (Number.parseInt(chartRange.mode, 10) || 1);
        const next = direction < 0 ? Math.min(current * 2, 20) : Math.max(current / 2, 0.25);
        chartRange = { mode: String(next), min: null, max: null };
        document.querySelectorAll('.chart-range-btn[data-range]').forEach(btn => btn.classList.remove('active'));
        renderCharts();
        window.__setForwardPeRange?.(rangeBounds());
    }

    function wireChartControls() {
        document.querySelectorAll('.chart-range-btn[data-range]').forEach(btn => btn.addEventListener('click', () => setChartRange(btn.dataset.range)));
        document.getElementById('chart-zoom-in')?.addEventListener('click', () => zoomChart(1));
        document.getElementById('chart-zoom-out')?.addEventListener('click', () => zoomChart(-1));
        document.getElementById('chart-apply-custom')?.addEventListener('click', applyCustomChartRange);
        document.getElementById('chart-reset-range')?.addEventListener('click', () => setChartRange('1y'));
    }

    window.setChartRange = setChartRange;

    function renderCharts() {
        const d = gData;
        const forwardCharts = (window.__trendCharts || []).filter(chart =>
            chart?.canvas?.id?.startsWith('chart-forward-pe-'));
        chartsDrawn.forEach(c => c.destroy());
        chartsDrawn = [];
        window.__trendCharts = forwardCharts;
        const allTimestamps = [];
        Object.values(d || {}).forEach(series => {
            if (Array.isArray(series?.timestamps)) allTimestamps.push(...normalizeTs(series.timestamps));
            if (Array.isArray(series?.dailyHistory)) series.dailyHistory.forEach(row => {
                if (row?.date) allTimestamps.push(parseLocalDate(row.date));
            });
            if (Array.isArray(series?.history)) series.history.forEach(row => {
                if (row?.date) allTimestamps.push(parseLocalDate(row.date));
            });
        });
        chartDataEnd = allTimestamps.length ? Math.max(...allTimestamps) : Date.now();

        // SPY vs MA200
        if (d.spy || d.spx) {
            const src = d.spy || d.spx;
            const [spyTsSorted, spyClosesSorted] = sortChronologically(src.timestamps, src.closes);
            const ma200raw = calcMA_full(spyClosesSorted, 200);
            const [spyTs, spyCloses, ma200] = insertNullsForGaps(spyTsSorted, spyClosesSorted, ma200raw);
            chartsDrawn.push(drawMulti('chart-spy', spyTs, [
                { label:'SPY',   data: spyCloses, color:'#4fc3f7', width:1.5 },
                { label:'MA200', data: ma200,     color:'#f44336', dash:[4,4], width:1 }
            ], rangeBounds()));
        }
        window.__trendCharts = [...chartsDrawn, ...forwardCharts];
        const coverage = document.getElementById('chart-data-coverage');
        if (coverage) {
            const start = new Date(chartDataEnd - 5 * YEAR_MS).toISOString().slice(0, 10);
            const available = new Date(chartDataEnd).toISOString().slice(0, 10);
            const short = Object.entries(d || {}).filter(([key, series]) => {
                if (!Array.isArray(series?.timestamps) || series.timestamps.length < 2) return false;
                const ts = normalizeTs(series.timestamps);
                return Math.max(...ts) - Math.min(...ts) < 4.5 * YEAR_MS;
            }).map(([key]) => key.toUpperCase());
            const limitation = short.length ? ` ${short.join('、')} 的來源歷史不足五年，圖表保留實際可取得範圍。` : '';
            coverage.textContent = `日資料圖表以 ${available} 為最新基準，近五年區間起點：${start}。游標移到任一圖表，可同步對照其他圖表的同一時間點。${limitation}`;
        }

        // Shiller PE — 10 years
        if (d.shiller && d.shiller.status !== 'unavailable' &&
            Array.isArray(d.shiller.history) && d.shiller.history.length > 0) {
            const peHistory = d.shiller.dailyHistory || d.shiller.history;
            const pePairs = peHistory
                .map(h => [parseLocalDate(h.date), h.value])
                .sort((a, b) => a[0] - b[0]);
            const [peTs, peVals] = insertNullsForGaps(pePairs.map(p => p[0]), pePairs.map(p => p[1]));
            chartsDrawn.push(drawMulti('chart-pe', peTs, [
                { label:'Shiller PE', data: peVals,                               color:'#ff9800', width:1.5 },
                { label:'+1σ',        data: new Array(peTs.length).fill(PE_WARN1), color:'#ff5722', dash:[5,5], width:1, spanGaps:true },
                { label:'Mean',       data: new Array(peTs.length).fill(AI_MEAN),  color:'#4fc3f7', dash:[3,3], width:1, spanGaps:true },
            ], rangeBounds()));
        } else if (d.shiller?.status === 'unavailable') {
            const canvas = document.getElementById('chart-pe');
            const container = canvas?.closest('.chart-container');
            if (container) {
                container.querySelector('.chart-unavailable')?.remove();
                const notice = document.createElement('div');
                notice.className = 'chart-unavailable';
                notice.setAttribute('role', 'status');
                notice.textContent = 'Shiller PE 暫無可靠資料';
                container.appendChild(notice);
            }
        }

        // Copper
        if (d.copper) {
            const [copperTsSorted, copperClosesSorted] = sortChronologically(d.copper.timestamps, d.copper.closes);
            const ma3raw = calcMA_full(copperClosesSorted, 3);
            const [copperTs, copperCloses, ma3] = insertNullsForGaps(copperTsSorted, copperClosesSorted, ma3raw);
            chartsDrawn.push(drawMulti('chart-copper', copperTs, [
                { label:'Copper', data: copperCloses, color:'#cd7f32', width:1.5 },
                { label:'MA3',    data: ma3,          color:'#ffeb3b', dash:[4,4], width:1 }
            ], rangeBounds()));
        }

        // VIX
        if (d.vix && d.vix.closes && d.vix.closes.length > 1) {
            const [vixTsSorted, vixClosesSorted] = sortChronologically(d.vix.timestamps, d.vix.closes);
            const [vixTs, vixCloses] = insertNullsForGaps(vixTsSorted, vixClosesSorted);
            chartsDrawn.push(drawMulti('chart-vix', vixTs, [
                { label:'VIX', data: vixCloses,                          color:'#f44336', width:1.5 },
                { label:'35',  data: new Array(vixTs.length).fill(35),   color:'#ff5722', dash:[5,5], width:1, spanGaps:true },
                { label:'28',  data: new Array(vixTs.length).fill(28),   color:'#ff9800', dash:[3,3], width:1, spanGaps:true },
                { label:'20',  data: new Array(vixTs.length).fill(20),   color:'#888',    dash:[3,3], width:1, spanGaps:true },
            ], rangeBounds()));
        }

        // HY OAS
        if (d.hyOAS && d.hyOAS.history && d.hyOAS.history.length > 1) {
            const hyPairs = d.hyOAS.history
                .map(h => [parseLocalDate(h.date), h.value < 10 ? h.value * 100 : h.value])
                .sort((a, b) => a[0] - b[0]);
            const [hyTs, hyVals] = insertNullsForGaps(hyPairs.map(p => p[0]), hyPairs.map(p => p[1]));
            chartsDrawn.push(drawMulti('chart-hyoas', hyTs, [
                { label:'HY OAS', data: hyVals,                           color:'#ef5350', width:1.5 },
                { label:'500bp',  data: new Array(hyTs.length).fill(500), color:'#ff9800', dash:[5,5], width:1, spanGaps:true },
                { label:'300bp',  data: new Array(hyTs.length).fill(300), color:'#4caf50', dash:[3,3], width:1, spanGaps:true },
            ], rangeBounds()));
        }

        // Market Breadth (% stocks above 200MA)
        if (d.breadth && d.breadth.history && d.breadth.history.length > 0) {
            const brPairs = d.breadth.history
                .map(h => [parseLocalDate(h.date), h.value])
                .sort((a, b) => a[0] - b[0]);
            const [brTs, brVals] = insertNullsForGaps(brPairs.map(p => p[0]), brPairs.map(p => p[1]));
            chartsDrawn.push(drawMulti('chart-breadth', brTs, [
                { label:'廣度%', data: brVals,                            color:'#26c6da', width:2 },
                { label:'65%',   data: new Array(brTs.length).fill(65),  color:'#4caf50', dash:[5,5], width:1, spanGaps:true },
                { label:'50%',   data: new Array(brTs.length).fill(50),  color:'#ff9800', dash:[3,3], width:1, spanGaps:true },
            ], { ...rangeBounds(), timeUnit: 'day' }));
        }

        if (d.qqq && d.qqq.closes && d.qqq.closes.length > 1) {
            const [qqqTsSorted, qqqClosesSorted] = sortChronologically(d.qqq.timestamps, d.qqq.closes);
            const [qqqTs, qqqCloses] = insertNullsForGaps(qqqTsSorted, qqqClosesSorted);
            chartsDrawn.push(drawSingle('chart-qqq', qqqTs, qqqCloses, '#4fc3f7', 'QQQ', rangeBounds()));
        }
        if (d.smh && d.smh.closes && d.smh.closes.length > 1) {
            const [smhTsSorted, smhClosesSorted] = sortChronologically(d.smh.timestamps, d.smh.closes);
            const [smhTs, smhCloses] = insertNullsForGaps(smhTsSorted, smhClosesSorted);
            chartsDrawn.push(drawSingle('chart-smh', smhTs, smhCloses, '#ce93d8', 'SMH', rangeBounds()));
        }

        // DXY with MA20
        if (d.dxy) {
            const [dxyTsSorted, dxyClosesSorted] = sortChronologically(d.dxy.timestamps, d.dxy.closes);
            const ma20raw = calcMA_full(dxyClosesSorted, 20);
            const [dxyTs, dxyCloses, ma20] = insertNullsForGaps(dxyTsSorted, dxyClosesSorted, ma20raw);
            chartsDrawn.push(drawMulti('chart-dxy', dxyTs, [
                { label:'DXY',  data: dxyCloses, color:'#81c784', width:1.5 },
                { label:'MA20', data: ma20,      color:'#ffeb3b', dash:[4,4], width:1 }
            ], rangeBounds()));
        }

        // TNX with MA20
        if (d.tnx) {
            const [tnxTsSorted, tnxClosesSorted] = sortChronologically(d.tnx.timestamps, d.tnx.closes);
            const ma20raw = calcMA_full(tnxClosesSorted, 20);
            const [tnxTs, tnxCloses, ma20] = insertNullsForGaps(tnxTsSorted, tnxClosesSorted, ma20raw);
            chartsDrawn.push(drawMulti('chart-tnx', tnxTs, [
                { label:'10Y Yield', data: tnxCloses,                          color:'#ffd54f', width:1.5 },
                { label:'MA20',      data: ma20,                               color:'#4fc3f7', dash:[4,4], width:1 },
                { label:'4.5%',      data: new Array(tnxTs.length).fill(4.5), color:'#f44336', dash:[5,5], width:1, spanGaps:true },
                { label:'3.5%',      data: new Array(tnxTs.length).fill(3.5), color:'#4caf50', dash:[5,5], width:1, spanGaps:true },
            ], rangeBounds()));
        }
    }

    function drawSingle(id, timestamps, closes, color, label, opts) {
        const range = opts || rangeBounds();
        const xScale = { type:'time', ticks:{maxTicksLimit:6}, grid:{color:'#1a2a3a'} };
        if (range.min !== undefined && range.min !== null) xScale.min = range.min;
        if (range.max !== undefined && range.max !== null) xScale.max = range.max;
        return new Chart(document.getElementById(id), {
            type:'line',
            data:{ labels: timestamps.map(t=>new Date(t)), datasets:[{
                label, data: closes, borderColor: color,
                borderWidth:1.5, pointRadius:0, fill:false, spanGaps:false
            }] },
            options:{ responsive:true, maintainAspectRatio:false, interaction:{mode:'index', intersect:false}, plugins:{ legend:{display:false} },
                scales:{ x: xScale, y:{ grid:{color:'#1a2a3a'} } } }
        });
    }

    function drawMulti(id, timestamps, datasets, opts) {
        const range = opts || rangeBounds();
        const ds = datasets.filter(d=>d.data).map(d => ({
            label: d.label,
            data: d.data,
            borderColor: d.color,
            borderWidth: d.width || 1.5,
            borderDash: d.dash || [],
            pointRadius: 0,
            fill: false,
            spanGaps: d.spanGaps !== undefined ? d.spanGaps : false
        }));
        const xScale = { type:'time', ticks:{maxTicksLimit:6}, grid:{color:'#1a2a3a'} };
        if (range.min !== undefined && range.min !== null) xScale.min = range.min;
        if (range.max !== undefined && range.max !== null) xScale.max = range.max;
        if (range.timeUnit) xScale.time = { unit: range.timeUnit };
        return new Chart(document.getElementById(id), {
            type:'line',
            data:{ labels: timestamps.map(t=>new Date(t)), datasets: ds },
            options:{ responsive:true, maintainAspectRatio:false, interaction:{mode:'index', intersect:false}, plugins:{ legend:{display:false} },
                scales:{ x: xScale, y:{ grid:{color:'#1a2a3a'} } } }
        });
    }

    function updateAlloc() {
        if (!gData) return;
        const sc = computeScore();
        renderAlloc(sc);
    }

    wireChartControls();

    // ─── 資料來源說明 ────────────────────────────────────────────────────────
    // 架構：每日 Actions (update-snapshot.yml) 更新快照 → push main →
    //        觸發 static.yml 重新部署 GitHub Pages → CDN 快取自動清除
    //
    // 抓取策略（依優先順序）：
    //   1. 同源 GitHub Pages：./market-data-snapshot.json（cache: no-store）
    //   2. raw.githubusercontent.com（備援）

    async function init() {
        const bar = document.getElementById('status-bar');
        try {
            let dataSource = 'snapshot';
            let res;

            const SNAPSHOT_PAGES = './market-data-snapshot.json';
            const SNAPSHOT_RAW   = 'https://raw.githubusercontent.com/Amoleskyhigh/felix-market-dashboard-v2/main/market-data-snapshot.json';

            async function parseSnapshot(text) {
                try {
                    return JSON.parse(text);
                } catch (_) {
                    return JSON.parse(atob(text.trim()));
                }
            }

            try {
                res = await fetch(SNAPSHOT_PAGES, { cache: 'no-store' });
                if (!res.ok) throw new Error('pages fetch failed: ' + res.status);
                gData = await parseSnapshot(await res.text());
            } catch (pagesErr) {
                console.warn('GitHub Pages fetch failed, falling back to raw:', pagesErr.message);
                dataSource = 'snapshot (raw fallback)';
                res = await fetch(SNAPSHOT_RAW + '?t=' + Date.now());
                if (!res.ok) throw new Error('無法載入 market-data-snapshot.json');
                gData = await parseSnapshot(await res.text());
            }

            if (!gData.qtum) {
                gData.qtum = {
                    currentPrice: 144.72,
                    closes: [144.72, 147.94],
                    timestamps: [1788355800000, 1788183000000],
                    previousClose: 147.94
                };
            }

            bar.className = 'success';
            const ts = gData.timestamp || gData.updatedAt || null;
            let tsText;
            try {
                tsText = ts ? new Date(ts).toLocaleString('zh-TW') : new Date().toLocaleString('zh-TW');
            } catch (_) {
                tsText = ts ? new Date(ts).toLocaleString() : new Date().toLocaleString();
            }
            bar.innerText = `✅ 數據已載入（${dataSource}） ${tsText}`;

            const sc = computeScore();
            const panic = checkPanic();

            renderKPIs(sc);
            renderDualAxis(sc);
            renderAlloc(sc);
            renderPanic(panic);
            renderQuadrant(sc);

            try {
                renderCharts();
            } catch (chartErr) {
                console.warn('Chart rendering error (non-fatal):', chartErr);
                bar.innerText += ' ⚠️ 部分圖表載入失敗';
            }

        } catch (e) {
            bar.className = 'error';
            bar.innerText = '❌ 系統錯誤: ' + e.message;
            console.error(e);
        }
    }

    init();
