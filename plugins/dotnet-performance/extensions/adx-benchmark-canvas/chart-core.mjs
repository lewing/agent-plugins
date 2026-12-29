// Pure chart helpers shared by Node (tests, exports) and the canvas iframe.
// renderer.mjs injects every exported function into the page with
// Function.prototype.toString, so these functions must stay self-contained:
// only reference each other, globals, and arguments; avoid backticks and
// template interpolation; never emit a closing script tag.

export function durationUnit(minimum, maximum) {
    var magnitude = Math.max(Math.abs(minimum), Math.abs(maximum == null ? minimum : maximum));
    if (!Number.isFinite(magnitude) || magnitude === 0 || (magnitude >= 1 && magnitude < 1000)) return { symbol: "ns", factor: 1 };
    if (magnitude > 0 && magnitude < 1) return { symbol: "ps", factor: 0.001 };
    if (magnitude < 1000000) return { symbol: "µs", factor: 1000 };
    if (magnitude < 1000000000) return { symbol: "ms", factor: 1000000 };
    return { symbol: "s", factor: 1000000000 };
}

export function formatDuration(value, unit, locale) {
    if (!Number.isFinite(value)) return "unavailable";
    unit = unit || durationUnit(value);
    var scaled = value / unit.factor;
    var magnitude = Math.abs(scaled);
    var digits = scaled === 0 ? 0 : magnitude >= 100 ? 0 : magnitude >= 10 ? 1 : magnitude >= 1 ? 2
        : Math.min(6, Math.max(3, 2 - Math.floor(Math.log10(magnitude))));
    return scaled.toLocaleString(locale, { minimumFractionDigits: digits, maximumFractionDigits: digits }) + "\u00a0" + unit.symbol;
}

export function formatRatio(value) {
    if (!Number.isFinite(value)) return "unavailable";
    return Number(value.toPrecision(3)).toString() + "×";
}

export function median(values) {
    if (!values.length) return null;
    var sorted = values.slice().sort(function (a, b) { return a - b; });
    var middle = Math.floor(sorted.length / 2);
    return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

// Linear "nice" ticks (1/2/2.5/5 × 10^k), matching nice_ticks in
// perf-autofiler-triage/scripts/lab-steps-plot.py; includes 1 when requested.
export function niceTicks(minimum, maximum, includeOne) {
    var raw = (maximum - minimum) / 4;
    var magnitude = raw > 0 ? Math.pow(10, Math.floor(Math.log10(raw))) : 0.1;
    var step = [1, 2, 2.5, 5, 10].map(function (m) { return m * magnitude; }).find(function (s) { return s >= raw; });
    var result = [];
    for (var tick = Math.ceil(minimum / step) * step; tick <= maximum + step * 1e-9; tick += step) {
        result.push(Number(tick.toPrecision(12)));
    }
    if (includeOne && minimum <= 1 && maximum >= 1 && result.every(function (t) { return Math.abs(t - 1) > step / 3; })) result.push(1);
    return result.sort(function (a, b) { return a - b; });
}

export function logTicks(minimum, maximum, includeOne) {
    var low = Math.floor(Math.log10(minimum)), high = Math.ceil(Math.log10(maximum));
    function collect(mantissas) {
        var out = [];
        for (var power = low; power <= high; power++) {
            mantissas.forEach(function (m) {
                var tick = Number((m * Math.pow(10, power)).toPrecision(12));
                if (tick >= minimum * (1 - 1e-9) && tick <= maximum * (1 + 1e-9)) out.push(tick);
            });
        }
        return out;
    }
    var result = collect(high - low > 6 ? [1] : [1, 2, 5]);
    if (result.length < 3) result = collect([1, 2, 3, 4, 5, 6, 7, 8, 9]);
    if (result.length < 2) result = [minimum, maximum];
    if (includeOne && minimum <= 1 && maximum >= 1 && result.indexOf(1) < 0) result.push(1);
    return result.sort(function (a, b) { return a - b; });
}

// Returns a projection of a value onto [0, 1] (0 = bottom of the plot).
// Log scale requires a strictly positive domain; otherwise it falls back to
// linear and reports log: false so the caller can tell the user.
export function yScale(minimum, maximum, options) {
    options = options || {};
    var log = !!options.log && minimum > 0 && maximum > 0;
    if (log) {
        if (minimum === maximum) { minimum = minimum / 1.1; maximum = maximum * 1.1; }
        var lmin = Math.log(minimum), lmax = Math.log(maximum);
        return {
            log: true,
            min: minimum,
            max: maximum,
            project: function (value) { return (Math.log(Math.max(value, minimum)) - lmin) / (lmax - lmin); },
            ticks: logTicks(minimum, maximum, options.includeOne),
        };
    }
    if (minimum === maximum) { minimum = Math.max(0, minimum * 0.95); maximum = maximum * 1.05 || 1; }
    return {
        log: false,
        min: minimum,
        max: maximum,
        project: function (value) { return (value - minimum) / (maximum - minimum); },
        ticks: niceTicks(minimum, maximum, options.includeOne),
    };
}

// Groups time-series rows into one line per (benchmark, series); lines of
// different benchmarks must never be joined.
export function groupTimeSeries(rows) {
    var groups = new Map();
    var seriesOrder = [];
    rows.forEach(function (row) {
        if (seriesOrder.indexOf(row.series.id) < 0) seriesOrder.push(row.series.id);
        var key = JSON.stringify([row.benchmark.id, row.series.id]);
        var group = groups.get(key);
        if (!group) {
            group = {
                key: key,
                benchmarkId: row.benchmark.id,
                benchmarkName: row.benchmark.name,
                seriesId: row.series.id,
                seriesLabel: row.series.label,
                rows: [],
            };
            groups.set(key, group);
        }
        group.rows.push(row);
    });
    var list = Array.from(groups.values());
    list.forEach(function (group) {
        group.rows.sort(function (a, b) { return Date.parse(a.build.timestamp) - Date.parse(b.build.timestamp); });
        group.colorIndex = seriesOrder.indexOf(group.seriesId);
    });
    list.sort(function (a, b) {
        return a.benchmarkName < b.benchmarkName ? -1 : a.benchmarkName > b.benchmarkName ? 1
            : a.benchmarkId < b.benchmarkId ? -1 : a.benchmarkId > b.benchmarkId ? 1
                : a.colorIndex - b.colorIndex;
    });
    return { groups: list, seriesOrder: seriesOrder };
}

// Baseline used to normalize one (benchmark, series) line, or null when the
// line has no usable baseline. Rows must be sorted by build time.
export function timeSeriesBaseline(rows, normalize) {
    var values;
    if (normalize.mode === "first-n-median") {
        values = rows.slice(0, normalize.firstN || 5).map(function (row) { return row.valueNs; });
    } else if (normalize.mode === "build") {
        values = rows.filter(function (row) { return row.build.name === normalize.buildName; }).map(function (row) { return row.valueNs; });
    } else {
        return 1;
    }
    var baseline = median(values);
    return baseline != null && baseline > 0 && Number.isFinite(baseline) ? baseline : null;
}

export function toTimeSeriesPoints(rows, divisor) {
    return rows.map(function (row) {
        var spread = row.stddevNs != null ? row.stddevNs : row.stderrNs;
        return {
            row: row,
            t: Date.parse(row.build.timestamp),
            value: row.valueNs / divisor,
            q1: row.q1Ns != null ? row.q1Ns / divisor : null,
            q3: row.q3Ns != null ? row.q3Ns / divisor : null,
            errLow: spread != null ? Math.max(0, row.valueNs - spread) / divisor : null,
            errHigh: spread != null ? (row.valueNs + spread) / divisor : null,
        };
    });
}

// max/min of plotted values; Infinity when the range includes non-positive values.
export function valueSpan(points) {
    var values = points.map(function (point) { return point.value; });
    if (!values.length) return 1;
    var low = Math.min.apply(null, values), high = Math.max.apply(null, values);
    if (high <= 0) return 1;
    return low > 0 ? high / low : Infinity;
}

// Builds the panel model for the time-series view. view uses the normalized
// chart spec fields: layout, normalize, logScale, topN.
export function buildTimeSeriesModel(rows, view) {
    var valid = rows.filter(function (row) { return row.status === "valid"; });
    var grouped = groupTimeSeries(valid);
    var normalize = view.normalize || { mode: "none" };
    var normalized = normalize.mode === "first-n-median" || normalize.mode === "build";
    var groups = [], dropped = [];
    grouped.groups.forEach(function (group) {
        var baseline = normalized ? timeSeriesBaseline(group.rows, normalize) : 1;
        if (baseline == null) { dropped.push(group.key); return; }
        groups.push(Object.assign({}, group, { baseline: baseline, points: toTimeSeriesPoints(group.rows, baseline) }));
    });
    var benchmarkIds = [];
    groups.forEach(function (group) { if (benchmarkIds.indexOf(group.benchmarkId) < 0) benchmarkIds.push(group.benchmarkId); });
    var layout = view.layout || "auto";
    var multiples = layout === "small-multiples" || (layout === "auto" && benchmarkIds.length > 1);
    var panels = multiples
        ? benchmarkIds.map(function (id) {
            var members = groups.filter(function (group) { return group.benchmarkId === id; });
            return { benchmarkId: id, title: members[0].benchmarkName, groups: members };
        })
        : (groups.length ? [{ benchmarkId: null, title: null, groups: groups }] : []);
    var limit = multiples ? Math.max(1, view.topN || 50) : panels.length;
    var hiddenPanels = Math.max(0, panels.length - limit);
    panels = panels.slice(0, limit);
    var logFallback = false, wideRange = false;
    panels.forEach(function (panel) {
        var points = [].concat.apply([], panel.groups.map(function (group) { return group.points; }));
        var lows = points.map(function (p) { return Math.min(p.value, p.q1 != null ? p.q1 : p.value, p.errLow != null ? p.errLow : p.value); });
        var highs = points.map(function (p) { return Math.max(p.value, p.q3 != null ? p.q3 : p.value, p.errHigh != null ? p.errHigh : p.value); });
        var positiveLows = lows.filter(function (v) { return v > 0; });
        var minValue = Math.min.apply(null, points.map(function (p) { return p.value; }));
        var wantLog = !!view.logScale && minValue > 0;
        if (view.logScale && !wantLog) logFallback = true;
        var low = wantLog ? Math.min.apply(null, positiveLows) : Math.min.apply(null, lows);
        var high = Math.max.apply(null, highs);
        if (normalized) { low = Math.min(low, 1); high = Math.max(high, 1); }
        panel.scale = yScale(low, high, { log: wantLog, includeOne: normalized });
        panel.times = points.map(function (p) { return p.t; });
        panel.span = valueSpan(points);
        var mixed = panel.groups.some(function (group) { return group.benchmarkId !== panel.groups[0].benchmarkId; });
        if (!normalized && mixed && panel.span > 10) wideRange = true;
    });
    var allTimes = [].concat.apply([], panels.map(function (panel) { return panel.times; }));
    return {
        normalized: normalized,
        multiples: multiples,
        panels: panels,
        hiddenPanels: hiddenPanels,
        droppedGroups: dropped.length,
        seriesOrder: grouped.seriesOrder,
        timeRange: allTimes.length ? { min: Math.min.apply(null, allTimes), max: Math.max.apply(null, allTimes) } : null,
        logFallback: logFallback,
        wideRange: wideRange,
    };
}
