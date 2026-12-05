"""HTTP upload -> one opted-in ComfyUI frontend -> acknowledged widget edit."""

import asyncio
import hmac
import ipaddress
import os
import time
import uuid
import warnings
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from PIL import Image

PREFIX = "/bby_nodes/k34"
MAX_IMAGE = 20 * 1024 * 1024
MAX_TAGS = 256 * 1024
SESSION_TTL = 45
ACK_TIMEOUT = 10


class BridgeError(Exception):
    def __init__(self, code, message, status=400):
        self.code, self.message, self.status = code, message, status


class K34Bridge:
    def __init__(self, server, input_directory):
        self.server = server
        self.input_directory = Path(input_directory)
        self.sessions = {}
        self.pending = {}

    def _origin(self, request):
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            raise BridgeError("origin_denied", "Cross-origin browser requests are not supported.", 403)

    def _authorize(self, request):
        self._origin(request)
        token = os.environ.get("BBY_K34_TOKEN", "")
        if token:
            supplied = request.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()):
                raise BridgeError("unauthorized", "A valid Bearer token is required.", 401)
        else:
            try:
                local = ipaddress.ip_address(request.remote).is_loopback
            except ValueError:
                local = False
            if not local:
                raise BridgeError("local_only", "Set BBY_K34_TOKEN on ComfyUI for remote senders.", 403)

    def _active(self):
        now = time.monotonic()
        self.sessions = {key: value for key, value in self.sessions.items()
                         if now - value["seen"] < SESSION_TTL and key in self.server.sockets}
        return self.sessions

    async def session(self, request):
        self._origin(request)
        data = await request.json()
        client_id = data.get("client_id")
        if not isinstance(client_id, str) or client_id not in self.server.sockets:
            raise BridgeError("disconnected", "Frontend WebSocket is not connected.", 409)
        if data.get("enabled") is not True:
            self.sessions.pop(client_id, None)
        else:
            self.sessions[client_id] = {
                "client_id": client_id,
                "name": str(data.get("name", "ComfyUI"))[:100],
                "ready": data.get("ready") is True,
                "error": str(data.get("error", ""))[:500],
                "revision": str(data.get("revision", ""))[:200],
                "seen": time.monotonic(),
            }
        return web.json_response({"ok": True})

    async def clients(self, request):
        self._authorize(request)
        return web.json_response({"ok": True, "api_version": 1, "clients": [
            {k: v for k, v in session.items() if k != "seen"}
            for session in self._active().values()
        ]})

    async def _upload(self, request):
        if request.content_type != "multipart/form-data":
            raise BridgeError("invalid_request", "Use multipart/form-data with image and tags fields.")
        fields = {}
        reader = await request.multipart()
        async for part in reader:
            if part.name not in {"image", "tags", "client_id", "queue"} or part.name in fields:
                raise BridgeError("invalid_request", "Unknown or duplicate multipart field.")
            limit = MAX_IMAGE if part.name == "image" else MAX_TAGS if part.name == "tags" else 200
            value = bytearray()
            while chunk := await part.read_chunk():
                value.extend(chunk)
                if len(value) > limit:
                    raise BridgeError("too_large", f"{part.name} exceeds {limit} bytes.", 413)
            fields[part.name] = bytes(value)
        if not fields.get("image") or "tags" not in fields:
            raise BridgeError("invalid_request", "Both image and tags are required (tags may be empty).")
        try:
            tags = fields["tags"].decode("utf-8")
            client_id = fields.get("client_id", b"").decode("utf-8")
            queue = fields.get("queue", b"").decode("utf-8") or "default"
        except UnicodeDecodeError:
            raise BridgeError("invalid_request", "Text fields must be UTF-8.")
        if queue not in {"default", "yes", "no"}:
            raise BridgeError("invalid_request", "queue must be default, yes or no.")
        return fields["image"], tags, client_id, queue

    def _save_image(self, content, request_id):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(content)) as image:
                    extension = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(image.format)
                    if not extension:
                        raise ValueError("unsupported format")
                    image.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise BridgeError("invalid_image", "Expected a valid PNG, JPEG or WebP image.")
        directory = self.input_directory / "k34"
        directory.mkdir(parents=True, exist_ok=True)
        filename = request_id + extension
        (directory / filename).write_bytes(content)
        return "k34/" + filename

    async def send(self, request):
        self._authorize(request)
        content, tags, client_id, queue = await self._upload(request)
        sessions = self._active()
        if not client_id:
            if len(sessions) != 1:
                raise BridgeError("select_client", "Enable exactly one receiver or supply client_id.", 409)
            client_id = next(iter(sessions))
        session = sessions.get(client_id)
        if not session:
            raise BridgeError("receiver_unavailable", "The selected receiver is not connected and enabled.", 409)
        if not session["ready"]:
            raise BridgeError("targets_not_ready", session["error"] or "Designate both targets in ComfyUI.", 409)
        if any(item["client_id"] == client_id for item in self.pending.values()):
            raise BridgeError("receiver_busy", "A transfer to this receiver is still pending.", 409)
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = {"client_id": client_id, "future": future}
        try:
            image = await asyncio.to_thread(self._save_image, content, request_id)
            # Disk validation yields: recheck the receiver without rejecting ordinary heartbeats.
            current = self._active().get(client_id)
            if not current or not current["ready"] or current["revision"] != session["revision"]:
                raise BridgeError("receiver_changed", "Receiver changed during upload; send again.", 409)
            await self.server.send_json("bby.k34.receive", {
                "request_id": request_id, "image": image, "tags": tags,
                "queue": queue, "revision": session["revision"],
            }, client_id)
            result = await asyncio.wait_for(future, ACK_TIMEOUT)
            return web.json_response({"request_id": request_id, "image": image, **result},
                                     status=200 if result["ok"] else 409)
        except asyncio.TimeoutError:
            return web.json_response({"ok": False, "request_id": request_id, "image": image,
                                      "error": {"code": "ack_timeout", "message":
                                                "No frontend acknowledgement. The edit may have applied; inspect ComfyUI before retrying."}},
                                     status=504)
        finally:
            self.pending.pop(request_id, None)

    async def ack(self, request):
        self._origin(request)
        data = await request.json()
        pending = self.pending.get(data.get("request_id"))
        if not pending or pending["client_id"] != data.get("client_id"):
            raise BridgeError("unknown_request", "No pending transfer for this client.", 404)
        future = pending["future"]
        if not future.done():
            if data.get("ok") is True:
                result = {"ok": True, "status": "applied", "targets": data.get("targets", {}),
                          "queue": data.get("queue", "disabled")}
                if data.get("queue_error"):
                    result["queue_error"] = str(data["queue_error"])[:1000]
            else:
                result = {"ok": False, "error": {"code": "frontend_rejected",
                          "message": str(data.get("error", "Frontend rejected the update."))[:1000]}}
            future.set_result(result)
        return web.json_response({"ok": True})


def _handler(method):
    async def handle(request):
        try:
            return await method(request)
        except BridgeError as exc:
            return web.json_response({"ok": False, "error": {"code": exc.code, "message": exc.message}},
                                     status=exc.status)
        except (ValueError, KeyError, TypeError, AttributeError):
            return web.json_response({"ok": False, "error": {"code": "invalid_request",
                                      "message": "Malformed request."}}, status=400)
    return handle


def register_routes(server, input_directory):
    bridge = K34Bridge(server, input_directory)
    for verb, path, method in [
        ("get", "/clients", bridge.clients), ("post", "/send", bridge.send),
        ("post", "/session", bridge.session), ("post", "/ack", bridge.ack),
    ]:
        getattr(server.routes, verb)(PREFIX + path)(_handler(method))
    return bridge


try:
    import folder_paths
    from server import PromptServer
except ImportError:
    pass  # Can be imported by standalone tests without loading ComfyUI.
else:
    if getattr(PromptServer, "instance", None) is not None:
        register_routes(PromptServer.instance, folder_paths.get_input_directory())
