import assert from "node:assert/strict";
import test from "node:test";
import * as core from "./chart-core.mjs";
import { buildTimeSeriesModel, groupTimeSeries, timeSeriesBaseline, yScale } from "./chart-core.mjs";
import { renderHtml, SHARED_SCRIPT } from "./renderer.mjs";
import { mergeAndNormalizeChart, normalizeAnalysis, normalizeChartSpec, ValidationError } from "./schema.mjs";

const SERIES = ["coreclr-interpreter", "coreclr-r2r", "coreclr-r2r-composite"];

function row(benchmark, series, day, valueNs, extra = {}) {
    return {
        benchmark: { id: `Bench.${benchmark}`, name: benchmark },
        build: { timestamp: `2026-09-${String(day).padStart(2, "0")}T00:00:00Z`, name: `202609${String(day).padStart(2, "0")}.1` },
        series: { id: series, label: series },
        valueNs,
        status: "valid",
        ...extra,
    };
}

// Benchmarks whose magnitudes differ by orders of magnitude, like the 83354 repro.
function dataset(benchmarks = 8, days = 6) {
    const rows = [];
    for (let b = 0; b < benchmarks; b++) {
        SERIES.forEach((series, s) => {
            for (let day = 1; day <= days; day++) {
                rows.push(row(`B${b}`, series, day, 230 * 10 ** (b % 5) * (1 + s * 0.2)));
            }
        });
    }
    return rows;
}

test("time series groups by benchmark and series, never joining benchmarks", () => {
    const { groups } = groupTimeSeries(dataset(2, 3).slice().reverse());
    assert.equal(groups.length, 6);
    for (const group of groups) {
        assert.ok(group.rows.every((r) => r.benchmark.id === group.benchmarkId && r.series.id === group.seriesId));
        const times = group.rows.map((r) => Date.parse(r.build.timestamp));
        assert.deepEqual(times, times.slice().sort((a, b) => a - b));
    }
    const sameSeries = groups.filter((group) => group.seriesId === "coreclr-r2r");
    assert.equal(sameSeries[0].colorIndex, sameSeries[1].colorIndex, "series keeps its color across panels");
});

test("log scale projects geometrically and falls back to linear for non-positive values", () => {
    const log = yScale(100, 10_000, { log: true });
    assert.equal(log.log, true);
    assert.ok(Math.abs(log.project(1_000) - 0.5) < 1e-9);
    assert.ok(log.ticks.includes(100) && log.ticks.includes(1_000) && log.ticks.includes(10_000));
    const linear = yScale(100, 10_000, { log: false });
    assert.ok(Math.abs(linear.project(1_000) - 0.5) > 0.3);
    assert.equal(yScale(0, 10, { log: true }).log, false);

    const rows = dataset(1, 3);
    assert.equal(buildTimeSeriesModel(rows, { logScale: true, topN: 50 }).panels[0].scale.log, true);
    assert.equal(buildTimeSeriesModel(rows, { logScale: false, topN: 50 }).panels[0].scale.log, false);
    const zero = buildTimeSeriesModel([...rows, row("B0", SERIES[0], 9, 0)], { logScale: true, topN: 50 });
    assert.equal(zero.logFallback, true);
    assert.equal(zero.panels[0].scale.log, false);
});

test("auto layout draws one panel per benchmark, capped by topN, with independent scales", () => {
    const rows = dataset();
    const model = buildTimeSeriesModel(rows, { topN: 50 });
    assert.equal(model.multiples, true);
    assert.equal(model.panels.length, 8);
    assert.ok(model.panels.every((panel) => panel.groups.length === 3));
    assert.equal(model.wideRange, false);
    assert.notEqual(model.panels[0].scale.max, model.panels[4].scale.max);

    const capped = buildTimeSeriesModel(rows, { topN: 3 });
    assert.equal(capped.panels.length, 3);
    assert.equal(capped.hiddenPanels, 5);

    const single = buildTimeSeriesModel(dataset(1), { topN: 50 });
    assert.equal(single.multiples, false);
});

test("overlay warns on a wide shared range unless normalized", () => {
    const rows = dataset();
    const overlay = buildTimeSeriesModel(rows, { layout: "overlay", topN: 50 });
    assert.equal(overlay.panels.length, 1);
    assert.equal(overlay.panels[0].groups.length, 24);
    assert.equal(overlay.wideRange, true);
    const normalized = buildTimeSeriesModel(rows, { layout: "overlay", topN: 50, normalize: { mode: "first-n-median", firstN: 3 } });
    assert.equal(normalized.normalized, true);
    assert.equal(normalized.wideRange, false);
    assert.ok(normalized.panels[0].groups.every((group) => group.points.every((p) => Math.abs(p.value - 1) < 1e-9)));
});

test("normalize baselines use first-N median or a named build, dropping lines without one", () => {
    const rows = [100, 300, 200, 1_000].map((value, i) => row("A", SERIES[0], i + 1, value));
    assert.equal(timeSeriesBaseline(rows, { mode: "first-n-median", firstN: 3 }), 200);
    assert.equal(timeSeriesBaseline(rows, { mode: "build", buildName: "20260904.1" }), 1_000);
    assert.equal(timeSeriesBaseline(rows, { mode: "build", buildName: "missing" }), null);
    assert.equal(timeSeriesBaseline(rows, { mode: "none" }), 1);

    const model = buildTimeSeriesModel(
        [...rows, row("B", SERIES[0], 9, 50)],
        { topN: 50, normalize: { mode: "build", buildName: "20260902.1" } });
    assert.equal(model.droppedGroups, 1);
    assert.deepEqual(model.panels[0].groups[0].points.map((p) => p.value), [1 / 3, 1, 2 / 3, 10 / 3]);
    assert.ok(model.panels[0].scale.ticks.includes(1));
});

test("chart layout and normalize are optional, validated, and merged", () => {
    const defaults = normalizeChartSpec({});
    assert.equal(defaults.layout, "auto");
    assert.deepEqual(defaults.normalize, { mode: "none" });
    assert.deepEqual(normalizeChartSpec({ normalize: { mode: "first-n-median" } }).normalize, { mode: "first-n-median", firstN: 5 });
    assert.throws(() => normalizeChartSpec({ normalize: { mode: "build" } }), ValidationError);
    assert.throws(() => normalizeChartSpec({ layout: "grid" }), ValidationError);

    const first = mergeAndNormalizeChart(defaults, { normalize: { mode: "first-n-median", firstN: 8 } });
    const build = mergeAndNormalizeChart(first, { normalize: { mode: "build", buildName: "x" } });
    assert.deepEqual(build.normalize, { mode: "build", buildName: "x" });
    assert.deepEqual(mergeAndNormalizeChart(build, { normalize: { mode: "none" } }).normalize, { mode: "none" });
});

test("build.commit is optional and SHA prefixes of 7+ hex characters validate", () => {
    const base = { version: 1, analysisId: "a", metadata: { title: "t", createdAt: "2026-09-15T18:00:00Z" }, chart: {} };
    const legacy = normalizeAnalysis({ ...base, rows: [row("A", SERIES[0], 1, 10)] });
    assert.equal(legacy.rows[0].build.commit, undefined);
    const withCommit = normalizeAnalysis({ ...base, rows: [row("A", SERIES[0], 1, 10, {
        runtimeSha: "3c4631e63b",
        build: { timestamp: "2026-09-01T00:00:00Z", name: "x", commit: "3c4631e63b" },
    })] });
    assert.equal(withCommit.rows[0].build.commit, "3c4631e63b");
    assert.equal(withCommit.rows[0].runtimeSha, "3c4631e63b");
    assert.throws(() => normalizeAnalysis({ ...base, rows: [row("A", SERIES[0], 1, 10, {
        build: { timestamp: "2026-09-01T00:00:00Z", commit: "commit abc" },
    })] }), ValidationError);
});

test("page embeds the shared chart core without breaking the script literal", () => {
    for (const fn of Object.values(core).filter((value) => typeof value === "function")) {
        const source = fn.toString();
        assert.ok(!source.includes("`") && !source.includes("${") && !source.includes("</script"), fn.name);
        assert.ok(SHARED_SCRIPT.includes(`function ${fn.name}(`), fn.name);
    }
    const html = renderHtml();
    assert.ok(html.includes("function buildTimeSeriesModel("));
    assert.equal(html.match(/function durationUnit\(/g).length, 1);
    new Function(html.split("<script>")[1].split("</script>")[0]);
});
