import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const PREFIX = "/bby_nodes/k34";
const IMAGE = "bby_k34_image";
const PROMPT = "bby_k34_prompt";
const ENABLED = "bby.K34.Enabled";
const NAME = "bby.K34.Name";
const QUEUE = "bby.K34.QueueAfterReceive";
const instance = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`;
let revision = 0;
let lastSignature;
let registration = Promise.resolve();

function nodes() {
    return app.graph?._nodes ?? [];
}

function enabled() {
    return app.ui.settings.getSettingValue(ENABLED, false) === true;
}

function autoQueueActive() {
    const mode = app.extensionManager?.queueSettings?.mode;
    return Boolean(mode && mode !== "disabled" || app.ui?.autoQueueEnabled);
}

function targets() {
    const images = nodes().filter((n) => n.properties?.[IMAGE]);
    const prompts = nodes().filter((n) => n.properties?.[PROMPT]);
    if (images.length !== 1 || prompts.length !== 1) {
        throw new Error("Designate exactly one k34 image target and one prompt target in the root workflow.");
    }
    const imageNode = images[0];
    const promptNode = prompts[0];
    if (imageNode.type !== "LoadImage") throw new Error("The image target must be a Load Image node.");
    const imageWidget = imageNode.widgets?.find((w) => w.name === "image");
    const promptWidget = promptNode.widgets?.find((w) => w.name === promptNode.properties[PROMPT]);
    for (const [node, widget] of [[imageNode, imageWidget], [promptNode, promptWidget]]) {
        if (!widget || widget.serialize === false || widget === promptWidget && typeof widget.value !== "string") {
            throw new Error(`Target widget is unavailable on node ${node.id}.`);
        }
        if (node.inputs?.some((i) => (i.widget?.name === widget.name || i.name === widget.name) && i.link != null)) {
            throw new Error(`Target ${node.id}.${widget.name} is linked. Designate its upstream source instead.`);
        }
        if (node.mode === 2 || node.mode === 4) throw new Error(`Target node ${node.id} is muted or bypassed.`);
    }
    return { imageNode, imageWidget, promptNode, promptWidget };
}

function state() {
    const signature = JSON.stringify(nodes().map((n) => [n.id, n.properties?.[IMAGE], n.properties?.[PROMPT]]));
    if (signature !== lastSignature) {
        lastSignature = signature;
        revision++;
    }
    let error = "";
    try { targets(); } catch (e) { error = e.message; }
    return {
        client_id: api.clientId,
        enabled: enabled(),
        name: app.ui.settings.getSettingValue(NAME, "ComfyUI"),
        ready: !error,
        error,
        revision: `${instance}:${revision}`,
    };
}

async function post(path, body) {
    const response = await api.fetchApi(PREFIX + path, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`k34 ${path}: HTTP ${response.status}`);
}

function publish() {
    // Serialize heartbeat/settings updates so an older registration cannot win a race.
    registration = registration.catch(() => {}).then(async () => {
        if (api.clientId) await post("/session", state());
    });
    registration.catch((e) => console.warn(e));
}

function designate(node, property, value) {
    app.graph.beforeChange?.();
    for (const other of nodes()) {
        if (other.properties) delete other.properties[property];
    }
    node.properties ??= {};
    if (value) node.properties[property] = value;
    revision++;
    app.graph.afterChange?.();
    app.graph.setDirtyCanvas(true, true);
    publish();
}

function setWidget(node, widget, value) {
    widget.value = value;
    // LoadImage's normal callback refreshes the preview; STRING callbacks update text controls.
    widget.callback?.call(widget, value, app.canvas, node, app.canvas?.graph_mouse, {});
}

async function receive(data) {
    const ack = { request_id: data.request_id, client_id: api.clientId, ok: false };
    try {
        if (!enabled()) throw new Error("k34 receiving is disabled.");
        if (state().revision !== data.revision) throw new Error("Workflow or targets changed during transfer. Send again.");
        const { imageNode, imageWidget, promptNode, promptWidget } = targets();
        if (typeof data.image !== "string" || typeof data.tags !== "string") throw new Error("Invalid transfer.");
        const oldImage = imageWidget.value;
        const oldPrompt = promptWidget.value;
        const values = imageWidget.options?.values;
        const addedOption = Array.isArray(values) && !values.includes(data.image);
        app.graph.beforeChange?.();
        try {
            if (addedOption) values.push(data.image);
            setWidget(imageNode, imageWidget, data.image);
            setWidget(promptNode, promptWidget, data.tags);
        } catch (error) {
            // Restore both values even if a third-party widget callback fails.
            imageWidget.value = oldImage;
            promptWidget.value = oldPrompt;
            if (addedOption) values.splice(values.indexOf(data.image), 1);
            for (const [node, widget, value] of [[imageNode, imageWidget, oldImage], [promptNode, promptWidget, oldPrompt]]) {
                try { setWidget(node, widget, value); } catch { /* values have already been restored */ }
            }
            throw error;
        } finally {
            app.graph.afterChange?.();
            app.graph.setDirtyCanvas(true, true);
            // Current frontends only feed ChangeTracker/auto-queue from canvas-event captures,
            // not from graph.beforeChange/afterChange; without this, Auto Queue in "change" mode
            // reacts to these edits late (next interaction or a stale promptQueued capture),
            // racing later sends and replaying queued copies.
            try { app.extensionManager?.workflow?.activeWorkflow?.changeTracker?.captureCanvasState(); } catch { /* ChangeTracker absent on older frontends */ }
        }
        ack.ok = true;
        ack.targets = {
            image: { node_id: imageNode.id, widget: imageWidget.name },
            prompt: { node_id: promptNode.id, widget: promptWidget.name },
        };
        // The sender's per-transfer "queue" request (yes/no) overrides the browser setting;
        // "default" (or older senders) fall back to it.
        const wantQueue = data.queue === "yes" || data.queue === "no"
            ? data.queue === "yes"
            : app.ui.settings.getSettingValue(QUEUE, true);
        ack.queue = autoQueueActive() ? "auto" : "disabled";
        if (wantQueue && !autoQueueActive()) {
            ack.queue = "requested";
            // Use the normal frontend path so seed controls and custom graphToPrompt hooks run.
            // A queue request can take longer than the upload acknowledgement timeout.
            try {
                Promise.resolve(app.queuePrompt(0, 1)).catch((error) => console.error("k34 queue failed:", error));
            } catch (error) {
                ack.queue = "failed";
                ack.queue_error = error.message;
            }
        }
        app.extensionManager?.toast?.add?.({ severity: "success", summary: "k34", detail: "Image and tags received", life: 3000 });
    } catch (error) {
        ack.error = error.message;
        console.warn("k34 transfer rejected:", error);
    }
    // A lost acknowledgement must never cause the edit to be replayed automatically.
    try { await post("/ack", ack); } catch (error) { console.warn(error); }
    publish();
}

app.registerExtension({
    name: "bby_nodes.K34Bridge",
    setup() {
        app.ui.settings.addSetting({ id: ENABLED, name: "k34: Enable receiving in this browser",
            type: "boolean", defaultValue: false, onChange: publish });
        app.ui.settings.addSetting({ id: NAME, name: "k34: Receiver name", type: "text",
            defaultValue: "ComfyUI", onChange: publish });
        app.ui.settings.addSetting({ id: QUEUE, name: "k34: Queue after receive", type: "boolean",
            defaultValue: true });
        api.addEventListener("bby.k34.receive", (event) => { void receive(event.detail); });
        api.addEventListener("status", publish);
        // Refresh promptly on graph edits; heartbeat also notices target deletion and mode changes.
        api.addEventListener("graphChanged", publish);
        setInterval(publish, 10000);
        publish();
    },
    afterConfigureGraph() {
        revision++;
        publish();
    },
    beforeRegisterNodeDef(nodeType, nodeData) {
        const previous = nodeType.prototype.getExtraMenuOptions;
        nodeType.prototype.getExtraMenuOptions = function (_, options) {
            const result = previous?.apply(this, arguments);
            if (!nodes().includes(this)) return result;
            if (nodeData.name === "LoadImage") {
                options.push({ content: this.properties?.[IMAGE] ? "k34: Clear image target" : "k34: Use as image target",
                    callback: () => designate(this, IMAGE, !this.properties?.[IMAGE]) });
            }
            const specs = { ...nodeData.input?.required, ...nodeData.input?.optional };
            const strings = this.widgets?.filter((w) => specs[w.name]?.[0] === "STRING" && w.serialize !== false) ?? [];
            if (strings.length) {
                options.push({ content: "k34: Use as prompt target", submenu: { options: strings.map((w) => ({
                    content: w.name, callback: () => designate(this, PROMPT, w.name),
                })) } });
            }
            if (this.properties?.[PROMPT]) options.push({ content: "k34: Clear prompt target",
                callback: () => designate(this, PROMPT, null) });
            return result;
        };
    },
});
