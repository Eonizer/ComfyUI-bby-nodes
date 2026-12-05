// Run with: node --test tests/k34_bridge.test.cjs
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function fixture() {
    const settings = new Map([["bby.K34.Enabled", true]]);
    const posts = [];
    const calls = [];
    const links = { 3: { origin_id: 1, target_id: 4 } };
    const image = { id: 1, type: "LoadImage", mode: 0, properties: { bby_k34_image: true },
        widgets: [{ name: "image", value: "old.png", options: { values: ["old.png"] }, callback: () => calls.push("image") }],
        inputs: [], outputs: [{ links: [3] }] };
    const prompt = { id: 2, type: "CLIPTextEncode", mode: 0, properties: { bby_k34_prompt: "text" },
        widgets: [{ name: "text", value: "old tags", callback: () => calls.push("text") }],
        inputs: [{ name: "clip", link: 7 }], outputs: [{ links: [8] }] };
    const graph = { _nodes: [image, prompt], links, beforeChange: () => calls.push("before"),
        afterChange: () => calls.push("after"), setDirtyCanvas() {} };
    const app = { graph, canvas: {}, ui: { settings: {
        getSettingValue: (key, fallback) => settings.has(key) ? settings.get(key) : fallback,
        addSetting: (setting) => { if (!settings.has(setting.id)) settings.set(setting.id, setting.defaultValue); },
    } }, extensionManager: { queueSettings: { mode: "disabled" } },
        queuePrompt: () => { calls.push("queue"); return Promise.resolve(true); },
        registerExtension(extension) { this.extension = extension; } };
    const api = { clientId: "tab1", addEventListener() {}, fetchApi: async (url, options) => {
        posts.push({ url, body: JSON.parse(options.body) }); return { ok: true };
    } };
    const context = vm.createContext({ app, api, console: { warn() {}, error() {} }, setInterval() {} });
    const source = fs.readFileSync(path.join(__dirname, "../web/k34_bridge.js"), "utf8").replace(/^import .*;\r?\n/gm, "");
    vm.runInContext(source + "\nglobalThis.bridge = { state, receive, designate, targets };", context);
    function transfer(extra) {
        return context.bridge.receive({ request_id: "request1", image: "k34/new.png", tags: "猫, new tags",
            revision: context.bridge.state().revision, ...extra });
    }
    function ack() { return posts.find((p) => p.url.endsWith("/ack")).body; }
    return { app, image, prompt, graph, settings, posts, calls, context, transfer, ack };
}

test("edits existing widgets, preserves all links and queues once by default", async () => {
    const f = fixture();
    const before = JSON.stringify([f.graph.links, f.image.inputs, f.image.outputs, f.prompt.inputs, f.prompt.outputs]);
    await f.transfer();
    assert.equal(f.image.widgets[0].value, "k34/new.png");
    assert.equal(f.prompt.widgets[0].value, "猫, new tags");
    assert.equal(JSON.stringify([f.graph.links, f.image.inputs, f.image.outputs, f.prompt.inputs, f.prompt.outputs]), before);
    assert.deepEqual(f.calls, ["before", "image", "text", "after", "queue"]);
    assert.equal(f.ack().ok, true);
    assert.equal(f.ack().queue, "requested");
    assert.equal(f.graph._nodes.length, 2);
});

test("queue setting can leave the updated workflow idle", async () => {
    const f = fixture();
    f.settings.set("bby.K34.QueueAfterReceive", false);
    await f.transfer();
    assert.equal(f.ack().queue, "disabled");
    assert.ok(!f.calls.includes("queue"));
});

test("per-send queue yes overrides a disabled setting", async () => {
    const f = fixture();
    f.settings.set("bby.K34.QueueAfterReceive", false);
    await f.transfer({ queue: "yes" });
    assert.equal(f.ack().queue, "requested");
    assert.ok(f.calls.includes("queue"));
});

test("per-send queue no overrides an enabled setting", async () => {
    const f = fixture();
    await f.transfer({ queue: "no" });
    assert.equal(f.ack().queue, "disabled");
    assert.ok(!f.calls.includes("queue"));
});

test("queue default and unknown values follow the setting", async () => {
    for (const queue of ["default", "maybe", undefined]) {
        const f = fixture();
        await f.transfer({ queue });
        assert.equal(f.ack().queue, "requested");
        f.settings.set("bby.K34.QueueAfterReceive", false);
        await f.transfer({ queue, request_id: "request2" });
        assert.equal(f.posts.filter((p) => p.url.endsWith("/ack")).at(-1).body.queue, "disabled");
    }
});

test("queue no cannot suppress an active Auto Queue", async () => {
    const f = fixture();
    f.app.extensionManager.queueSettings.mode = "change";
    await f.transfer({ queue: "no" });
    assert.equal(f.ack().queue, "auto");
    assert.ok(!f.calls.includes("queue"));
});

test("a Load Image node with an empty initial dropdown can receive its first image", async () => {
    const f = fixture();
    f.image.widgets[0].value = undefined;
    f.image.widgets[0].options.values = [];
    await f.transfer();
    assert.equal(f.ack().ok, true);
    assert.equal(f.image.widgets[0].value, "k34/new.png");
});

test("Auto Queue remains allowed and does not get an extra explicit queue", async () => {
    const f = fixture();
    f.app.extensionManager.queueSettings.mode = "change";
    await f.transfer();
    assert.equal(f.ack().ok, true);
    assert.equal(f.ack().queue, "auto");
    assert.ok(!f.calls.includes("queue"));
});

test("receive captures the workflow ChangeTracker so Auto Queue reacts at edit time", async () => {
    const f = fixture();
    f.app.extensionManager.workflow = { activeWorkflow: { changeTracker: { captureCanvasState: () => f.calls.push("capture") } } };
    await f.transfer();
    assert.deepEqual(f.calls, ["before", "image", "text", "after", "capture", "queue"]);
});

test("a rejected transfer never touches the ChangeTracker", async () => {
    const f = fixture();
    f.app.extensionManager.workflow = { activeWorkflow: { changeTracker: { captureCanvasState: () => f.calls.push("capture") } } };
    f.prompt.inputs.push({ name: "text", widget: { name: "text" }, link: 9 });
    await f.transfer();
    assert.equal(f.ack().ok, false);
    assert.ok(!f.calls.includes("capture"));
});

test("linked target, missing target and duplicate target reject before either edit", async () => {
    for (const scenario of ["linked", "missing", "duplicate"]) {
        const f = fixture();
        if (scenario === "linked") f.prompt.inputs.push({ name: "text", widget: { name: "text" }, link: 9 });
        if (scenario === "missing") delete f.prompt.properties.bby_k34_prompt;
        if (scenario === "duplicate") f.graph._nodes.push({ id: 5, properties: { bby_k34_image: true } });
        await f.transfer();
        assert.equal(f.ack().ok, false);
        assert.equal(f.image.widgets[0].value, "old.png");
        assert.equal(f.prompt.widgets[0].value, "old tags");
        assert.deepEqual(f.calls, []);
    }
});

test("disabled receiver and workflow switch reject a stale transfer", async () => {
    for (const scenario of ["disabled", "switched"]) {
        const f = fixture();
        const revision = f.context.bridge.state().revision;
        if (scenario === "disabled") f.settings.set("bby.K34.Enabled", false);
        else f.app.extension.afterConfigureGraph();
        await f.context.bridge.receive({ request_id: "old", image: "k34/new.png", tags: "new", revision });
        assert.equal(f.ack().ok, false);
        assert.deepEqual(f.calls, []);
    }
});

test("a browser reload cannot accept a previous frontend instance's transfer", async () => {
    const previous = fixture();
    const current = fixture();
    await current.context.bridge.receive({ request_id: "old", image: "k34/new.png", tags: "old tab",
        revision: previous.context.bridge.state().revision });
    assert.equal(current.ack().ok, false);
    assert.deepEqual(current.calls, []);
});

test("widget callback failure rolls both values back and does not queue", async () => {
    const f = fixture();
    f.prompt.widgets[0].callback = () => { throw new Error("broken callback"); };
    await f.transfer();
    assert.equal(f.ack().ok, false);
    assert.equal(f.image.widgets[0].value, "old.png");
    assert.equal(f.prompt.widgets[0].value, "old tags");
    assert.deepEqual(f.image.widgets[0].options.values, ["old.png"]);
    assert.ok(!f.calls.includes("queue"));
});

test("context menu designates existing nodes and saved properties select widget by name", () => {
    const f = fixture();
    function PromptNode() {}
    f.app.extension.beforeRegisterNodeDef(PromptNode, { name: "CLIPTextEncode", input: { required: { text: ["STRING", {}] } } });
    const options = [];
    PromptNode.prototype.getExtraMenuOptions.call(f.prompt, null, options);
    assert.ok(options.some((o) => o.content === "k34: Use as prompt target"));
    const other = { id: 6, properties: {}, widgets: [{ name: "text", value: "" }] };
    f.graph._nodes.push(other);
    f.context.bridge.designate(other, "bby_k34_prompt", "text");
    assert.equal(f.prompt.properties.bby_k34_prompt, undefined);
    assert.equal(other.properties.bby_k34_prompt, "text");
});
