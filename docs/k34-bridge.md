# k34 bridge (API v1)

The bridge receives an image and tag text from a native k34 sender, saves the
image in ComfyUI's `input/k34/`, and edits two designated widgets in the workflow
currently open in one connected ComfyUI browser tab. It keeps node IDs, positions,
settings and graph connections intact. It does not load or replace a workflow.

## ComfyUI setup

1. Restart ComfyUI after installing this pack, then reload the browser page.
2. In the workflow, right-click an existing **Load Image** node and select
   **k34: Use as image target**.
3. Right-click a node with a STRING widget (for example **CLIP Text Encode**),
   select **k34: Use as prompt target**, then select its widget, e.g. `text`.
4. Open ComfyUI settings and search for **k34**. Turn on **Enable receiving in
   this browser**, and optionally give the receiver a recognizable name.
5. **Queue after receive** defaults to **on**. Turn it off to update the workflow
   without requesting a run. ComfyUI's own Auto Queue continues to work; when it
   is active the bridge leaves queueing to it, avoiding an extra explicit run.
   To keep the workflow idle, turn off both queue options. Senders can override
   this setting per transfer with the `queue` field (see the sender API), so one
   sender can have both a "send only" and a "send and queue" button.

Target choices are saved as node properties (`bby_k34_image: true` and
`bby_k34_prompt: "widget_name"`) when you save the workflow. Selecting a new target
clears the previous target for that role. The bridge supports root-graph nodes;
designate a source outside a subgraph if needed. Prompt text **replaces** the
selected widget's full contents, verbatim, including an empty string.

Both targets must exist exactly once, be active, and have editable, unconnected
widgets. A linked prompt widget is rejected: designate its upstream STRING
source instead. Connections are never removed to force an update. Changing
workflow/targets during a transfer rejects that transfer. Receivers do not
replay uploads on reconnect.

## Sender connection settings

| Setting in k34 | Default / meaning |
| --- | --- |
| ComfyUI base URL | `http://127.0.0.1:8188` (actual ComfyUI host and port; no separate bridge port) |
| Bearer token | Empty for a sender on the ComfyUI machine; required for remote senders when configured below |
| Receiver client ID | Optional if exactly one receiver is enabled; otherwise select one from `GET /bby_nodes/k34/clients` |
| Request timeout | At least 30 seconds, plus image upload time; the server waits up to 10 seconds for the frontend acknowledgement |

By default the sender endpoints accept only loopback requests. For a sender on
another machine, set the environment variable `BBY_K34_TOKEN` to a shared secret
**before launching ComfyUI**, make ComfyUI listen on the intended network interface,
and configure the same secret in k34. With the variable set, every sender request
(including local discovery) must include `Authorization: Bearer <secret>`.
ComfyUI's existing host, port, TLS and reverse proxy configuration apply. Use
HTTPS when sending the secret over an untrusted network. The bridge does not
add CORS support; use the native sender/backend rather than a cross-origin
browser fetch. A reverse proxy must preserve the host/origin and client address
appropriately; local-only mode sees the proxy's address.

The frontend needs no copy of the sender token. Its same-origin registration
uses its existing ComfyUI WebSocket client ID. Receiving is opt-in; no frontend
means no successful transfer. Client IDs can change after reconnect/reload, so
refresh discovery after `receiver_unavailable`. Receiver names are display
labels, not unique identifiers. Settings use ComfyUI's normal settings storage.

## Sender HTTP API

All paths below are relative to the base URL. Responses are JSON. Auth failures,
validation failures and frontend rejections use this envelope:

```json
{"ok": false, "error": {"code": "targets_not_ready", "message": "Designate exactly one k34 image target and one prompt target in the root workflow."}}
```

### `GET /bby_nodes/k34/clients`

Lists opted-in, connected receivers with a recent heartbeat (45-second expiry).

```json
{
  "ok": true,
  "api_version": 1,
  "clients": [
    {
      "client_id": "a-comfy-websocket-client-id",
      "name": "Desktop workflow",
      "ready": true,
      "error": "",
      "revision": "7"
    }
  ]
}
```

Show `name` in the receiver picker, retain `client_id` for sends, and display
`error` when `ready` is false. `revision` is an opaque frontend value; the sender
does not need to send it. Heartbeats run every 10 seconds; readiness is also
checked again in the frontend immediately before editing.

### `POST /bby_nodes/k34/send`

Use `multipart/form-data`, letting the HTTP library supply its boundary.

| Field | Required | Format |
| --- | --- | --- |
| `image` | Yes | Binary PNG, JPEG or WebP; maximum 20 MiB. Actual contents are verified. Original bytes are retained, with a generated filename. |
| `tags` | Yes | UTF-8 text, at most 256 KiB. Empty is valid. |
| `client_id` | No | Exact discovery client ID, at most 200 bytes. Omit only when exactly one receiver is enabled. |
| `queue` | No | `default`, `yes` or `no`. `yes` requests a run after the edit, `no` never runs; omitted or `default` follows the receiving browser's **Queue after receive** setting. |

Unknown and duplicate fields are rejected. Sender filenames are ignored. Image
URLs, base64 JSON and arbitrary filesystem paths are not accepted.

Example using curl (one line; omit Authorization when no token is configured):

```sh
curl --fail-with-body -H "Authorization: Bearer YOUR_SECRET" -F "image=@picture.png" --form-string "tags=1girl, blue eyes, outdoors" --form-string "client_id=CLIENT_ID" http://127.0.0.1:8188/bby_nodes/k34/send
```

An acknowledged update returns **HTTP 200**:

```json
{
  "ok": true,
  "request_id": "b0ca256ea0f548d7bcf65d32d6ffaf89",
  "image": "k34/b0ca256ea0f548d7bcf65d32d6ffaf89.png",
  "status": "applied",
  "targets": {
    "image": {"node_id": 12, "widget": "image"},
    "prompt": {"node_id": 23, "widget": "text"}
  },
  "queue": "requested"
}
```

`status: applied` confirms both widget values were set. `queue` is `requested`
when the normal frontend `app.queuePrompt(0, 1)` path was invoked (per-send
`queue=yes` or the setting on), `disabled` when no queue was requested (per-send
`queue=no` or the setting off), or `auto` when ComfyUI's Auto Queue controls
generation — Auto Queue fires on the widget edits, so even `queue=no` cannot
suppress it; turn Auto Queue off in that browser to stay idle. `failed` with
`queue_error` means a synchronous queue invocation
failed but the widget edits remain applied. `requested` is a queue request,
not confirmation of server prompt validation or completed generation; normal
ComfyUI dialogs/progress show later queue and execution errors. Seed controls,
subgraphs and custom prompt hooks run through ComfyUI's normal queue path.

| HTTP status | Common error codes / meaning |
| --- | --- |
| 400 | `invalid_request`, `invalid_image`: malformed fields or unsupported/corrupt image |
| 401 | `unauthorized`: missing/incorrect configured token |
| 403 | `local_only`, `origin_denied`: remote sender without configured token or cross-origin browser call |
| 409 | `select_client`, `receiver_unavailable`, `targets_not_ready`, `receiver_busy`, `receiver_changed`, `frontend_rejected` |
| 413 | `too_large`: upload or text exceeds its limit |
| 504 | `ack_timeout`: frontend did not acknowledge within 10 seconds; response includes `request_id` and stored `image` |

An upload is not a durable job. With a 504 or lost HTTP response, **the edit and
queue request may already have happened**. Inspect ComfyUI before retrying;
there is no automatic retry or idempotency key. Only one in-flight transfer per
receiver is allowed. Images remain in `input/k34/`, including ones stored before
a frontend rejection/timeout; remove unwanted images using ordinary input-file
housekeeping.

## Internal frontend transport

These routes are for the bundled extension, not for the k34 sender:

- `POST /bby_nodes/k34/session`: JSON `{client_id, enabled, name, ready, error,
  revision}`; registers/refreshes a receiver, or unregisters with `enabled: false`.
  The client ID must belong to a live ComfyUI WebSocket.
- WebSocket event `bby.k34.receive`: targeted to that client only, with
  `{request_id, image, tags, queue, revision}`. `image` is relative to ComfyUI's input
  directory, suitable for the existing Load Image widget.
- `POST /bby_nodes/k34/ack`: JSON `{client_id, request_id, ok, targets, queue}`
  on success or `{client_id, request_id, ok: false, error: "message"}` on rejection.
  Only the matching pending client/request pair can acknowledge a transfer.

## Verification

```sh
python -m unittest discover -s tests -p test_k34_bridge.py -v
node --test tests/k34_bridge.test.cjs
```

For an interactive smoke test, designate targets in a connected workflow,
enable receiving, send a small image and tags, check both widgets and their
existing links, then save/reload the workflow to check target persistence. Turn
off Queue after receive and Auto Queue for a smoke test that should stay idle.
