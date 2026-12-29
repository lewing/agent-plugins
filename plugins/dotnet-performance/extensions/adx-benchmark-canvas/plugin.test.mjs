import assert from "node:assert/strict";
import { cp, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

test("declared plugin installation registers and runs the v1 canvas without ADX credentials", async () => {
    const pluginRoot = fileURLToPath(new URL("../../", import.meta.url));
    const manifest = JSON.parse(await readFile(path.join(pluginRoot, "plugin.json"), "utf8"));
    const root = await mkdtemp(path.join(os.tmpdir(), "adx-plugin-test-"));
    const installed = path.join(root, "installed-plugin");
    const workspace = path.join(root, "session-workspace");
    const sent = [];
    let canvas;
    let hooks;
    const instanceId = "perf-triage-panel";
    try {
        assert.deepEqual(manifest.extensions, ["./extensions"]);
        for (const directory of manifest.extensions) {
            await cp(path.join(pluginRoot, directory), path.join(installed, directory), { recursive: true });
        }
        const directories = await readdir(path.join(installed, "extensions"));
        assert.ok(directories.includes("adx-benchmark-canvas"));
        globalThis.__adxPluginSession = {
            workspacePath: workspace,
            send: async (message) => { sent.push(message); },
        };
        // Only the SDK host boundary is stubbed; all relocated canvas modules run unchanged.
        const sdkUrl = `data:text/javascript,${encodeURIComponent(`
            export class CanvasError extends Error {
                constructor(code, message) { super(message); this.code = code; }
            }
            export const createCanvas = (options) => options;
            export async function joinSession(options) {
                globalThis.__adxPluginRegistration = options;
                return globalThis.__adxPluginSession;
            }
        `)}`;
        hooks = registerHooks({
            resolve(specifier, context, nextResolve) {
                if (specifier === "@microsoft/copilot-sdk/extension") {
                    return { url: sdkUrl, shortCircuit: true };
                }
                return nextResolve(specifier, context);
            },
        });
        await import(pathToFileURL(path.join(installed, "extensions", "adx-benchmark-canvas", "extension.mjs")));
        const registration = globalThis.__adxPluginRegistration;
        assert.deepEqual(Object.keys(registration).sort(), ["canvases", "hooks"]);
        assert.equal(registration.canvases.length, 1);
        const context = await registration.hooks.onSessionStart();
        assert.match(context.additionalContext, /foreground agent, not the iframe/);
        canvas = registration.canvases[0];
        assert.equal(canvas.id, "adx-benchmark-viz");
        assert.deepEqual(Object.keys(canvas.inputSchema.properties).sort(), ["analysisId", "dataArtifactPath"]);
        assert.deepEqual(canvas.actions.map((action) => action.name), [
            "set_analysis", "append_rows", "set_view", "select_benchmark", "get_state", "clear_analysis",
        ]);
        const invoke = (name, input = {}) =>
            canvas.actions.find((action) => action.name === name).handler({ instanceId, input });
        const row = {
            benchmark: { id: "System.Tests.Example", name: "Example", family: "System.Tests" },
            build: { timestamp: "2026-11-24T12:00:00Z", name: "20261124.1" },
            series: { id: "native-tiered", label: "Native tiered", runId: "lane-run-1" },
            valueNs: 360052.73437500006,
        };
        const analysis = {
            version: 1,
            analysisId: "issue-123-native",
            metadata: { title: "Native triage", createdAt: "2026-11-25T12:00:00Z" },
            chart: { visualization: "time-series" },
            rows: [row],
        };
        await mkdir(path.join(workspace, "files"), { recursive: true });
        await writeFile(path.join(workspace, "files", "input.json"), JSON.stringify(analysis), "utf8");
        const opened = await canvas.open({
            instanceId,
            input: { analysisId: analysis.analysisId, dataArtifactPath: "files/input.json" },
        });
        assert.match(opened.url, /^http:\/\/127\.0\.0\.1:\d+\/$/);
        const response = await fetch(opened.url);
        assert.equal(response.status, 200);
        assert.match(response.headers.get("content-security-policy"), /connect-src 'self'/);
        const state = () => fetch(`${opened.url}api/state`).then((result) => result.json());
        assert.equal((await state()).analysis.rows[0].valueNs, row.valueNs);
        assert.deepEqual(await invoke("append_rows", { rows: [{ ...row, valueNs: 123.456789 }] }), {
            analysisId: analysis.analysisId, rowCount: 1, processed: 1, added: 0, replaced: 1, revision: 2,
        });
        await invoke("set_view", { visualization: "ranked-table", topN: 10 });
        await invoke("select_benchmark", {
            benchmarkId: row.benchmark.id, buildTimestamp: row.build.timestamp, seriesId: row.series.id,
        });
        await canvas.open({
            instanceId,
            input: { analysisId: analysis.analysisId, dataArtifactPath: "files/input.json" },
        });
        assert.equal((await state()).analysis.rows[0].valueNs, 123.456789);
        assert.equal((await invoke("get_state")).visualization, "ranked-table");
        const ask = await fetch(`${opened.url}api/ask`, { method: "POST" });
        assert.equal(ask.status, 200);
        assert.match(sent[0].prompt, /focused read-only PerformanceData query/);
        assert.match(sent[0].prompt, /perf-triage-panel/);
        const exported = await fetch(`${opened.url}api/export`, {
            method: "POST", body: JSON.stringify({ format: "json" }),
        }).then((result) => result.json());
        const exportData = JSON.parse(await readFile(path.join(workspace, exported.artifactPath), "utf8"));
        assert.equal(exportData.rows[0].valueNs, 123.456789);
        await assert.rejects(invoke("set_view", { kql: "Measurements | take 1" }),
            (error) => error.code === "unknown_field");
        await assert.rejects(invoke("set_analysis", { analysis: { ...analysis, version: 2 } }),
            (error) => error.code === "unsupported_version");
        await assert.rejects(invoke("set_analysis", { artifactPath: "../outside.json" }),
            (error) => error.code === "invalid_artifact_path");
        await assert.rejects(invoke("set_analysis", {
            analysis: { ...analysis, analysisId: "other-analysis" },
        }), (error) => error.code === "analysis_id_mismatch");
        assert.equal((await fetch(`${opened.url}api/query`, { method: "POST" })).status, 404);
        await invoke("set_analysis", { artifactPath: "files/input.json" });
        assert.equal((await state()).analysis.rows[0].valueNs, row.valueNs);
        await invoke("clear_analysis");
        assert.equal((await state()).analysis, null);
        assert.deepEqual(await readdir(installed), ["extensions"]);
    } finally {
        if (canvas) await canvas.onClose({ instanceId });
        hooks?.deregister();
        delete globalThis.__adxPluginSession;
        delete globalThis.__adxPluginRegistration;
        await rm(root, { recursive: true, force: true });
    }
});
