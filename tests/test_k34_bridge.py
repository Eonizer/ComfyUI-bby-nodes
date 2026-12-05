"""Run with: python -m unittest discover -s tests -p test_k34_bridge.py"""

import asyncio
import importlib.util
import os
import tempfile
import threading
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

spec = importlib.util.spec_from_file_location("k34_bridge", Path(__file__).parents[1] / "k34_bridge.py")
bridge_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge_module)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {"BBY_K34_TOKEN": ""})
        self.env.start()
        self.temp = tempfile.TemporaryDirectory()
        self.events = asyncio.Queue()

        async def send_json(event, data, sid):
            await self.events.put((event, data, sid))

        self.server = SimpleNamespace(routes=web.RouteTableDef(), sockets={"tab1": object(), "tab2": object()},
                                      send_json=send_json)
        self.bridge = bridge_module.register_routes(self.server, self.temp.name)
        app = web.Application(client_max_size=22 * 1024 * 1024)
        app.add_routes(self.server.routes)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        content = BytesIO()
        Image.new("RGB", (3, 2), "red").save(content, format="PNG")
        self.image = content.getvalue()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()
        self.env.stop()

    async def register(self, client_id="tab1", **kwargs):
        data = dict(client_id=client_id, enabled=True, ready=True, revision="1", name="Test")
        data.update(kwargs)
        response = await self.client.post(bridge_module.PREFIX + "/session", json=data)
        self.assertEqual(response.status, 200)

    def form(self, tags="猫, red hair", image=None, client_id=None, queue=None):
        form = FormData()
        # Sender-supplied filename must never become a filesystem path.
        form.add_field("image", self.image if image is None else image, filename="../../outside.png")
        form.add_field("tags", tags)
        if client_id is not None:
            form.add_field("client_id", client_id)
        if queue is not None:
            form.add_field("queue", queue)
        return form

    async def acknowledge(self, data, **kwargs):
        result = dict(client_id="tab1", request_id=data["request_id"], ok=True, queue="requested",
                      targets={"image": {"node_id": 1, "widget": "image"},
                               "prompt": {"node_id": 2, "widget": "text"}})
        result.update(kwargs)
        return await self.client.post(bridge_module.PREFIX + "/ack", json=result)

    async def test_upload_waits_for_targeted_ack_and_preserves_bytes(self):
        await self.register()
        transfer = asyncio.create_task(self.client.post(bridge_module.PREFIX + "/send", data=self.form()))
        event, data, sid = await asyncio.wait_for(self.events.get(), 2)
        self.assertEqual((event, sid, data["tags"], data["revision"], data["queue"]),
                         ("bby.k34.receive", "tab1", "猫, red hair", "1", "default"))
        self.assertFalse(transfer.done())
        path = Path(self.temp.name, data["image"])
        self.assertEqual(path.parent, Path(self.temp.name, "k34"))
        self.assertEqual(path.read_bytes(), self.image)
        wrong = await self.acknowledge(data, client_id="tab2")
        self.assertEqual(wrong.status, 404)
        await self.acknowledge(data)
        response = await transfer
        body = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual((body["status"], body["queue"]), ("applied", "requested"))
        self.assertFalse(self.bridge.pending)

    async def test_queue_hint_reaches_the_frontend_and_bad_values_are_rejected(self):
        await self.register()
        transfer = asyncio.create_task(self.client.post(bridge_module.PREFIX + "/send", data=self.form(queue="no")))
        _, data, _ = await asyncio.wait_for(self.events.get(), 2)
        self.assertEqual(data["queue"], "no")
        # The frontend decides the real outcome; here it honoured "no" and reported "disabled".
        await self.acknowledge(data, queue="disabled")
        response = await transfer
        body = await response.json()
        self.assertEqual((response.status, body["status"], body["queue"]), (200, "applied", "disabled"))
        response = await self.client.post(bridge_module.PREFIX + "/send", data=self.form(queue="maybe"))
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"]["code"], "invalid_request")
        # A rejected field must not leave a pending transfer behind.
        self.assertFalse(self.bridge.pending)

    async def test_receiver_selection_and_readiness(self):
        response = await self.client.post(bridge_module.PREFIX + "/send", data=self.form())
        self.assertEqual(response.status, 409)
        await self.register()
        await self.register("tab2")
        response = await self.client.post(bridge_module.PREFIX + "/send", data=self.form())
        self.assertEqual((await response.json())["error"]["code"], "select_client")
        await self.register(ready=False, error="Target is linked")
        response = await self.client.post(bridge_module.PREFIX + "/send", data=self.form(client_id="tab1"))
        self.assertEqual((await response.json())["error"]["message"], "Target is linked")
        del self.server.sockets["tab2"]
        response = await self.client.get(bridge_module.PREFIX + "/clients")
        self.assertEqual([c["client_id"] for c in (await response.json())["clients"]], ["tab1"])

    async def test_rejection_and_concurrent_transfer(self):
        await self.register()
        transfer = asyncio.create_task(self.client.post(bridge_module.PREFIX + "/send", data=self.form(tags="")))
        _, data, _ = await asyncio.wait_for(self.events.get(), 2)
        self.assertEqual(data["tags"], "")
        busy = await self.client.post(bridge_module.PREFIX + "/send", data=self.form())
        self.assertEqual((await busy.json())["error"]["code"], "receiver_busy")
        await self.acknowledge(data, ok=False, error="Workflow changed")
        response = await transfer
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["error"]["message"], "Workflow changed")

    async def test_timeout_does_not_report_success(self):
        await self.register()
        with patch.object(bridge_module, "ACK_TIMEOUT", 0.02):
            response = await self.client.post(bridge_module.PREFIX + "/send", data=self.form())
        self.assertEqual(response.status, 504)
        self.assertEqual((await response.json())["error"]["code"], "ack_timeout")
        self.assertFalse(self.bridge.pending)

    async def test_workflow_change_during_disk_write_is_rejected(self):
        await self.register()
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        save_image = self.bridge._save_image

        def delayed_save(*args):
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            return save_image(*args)

        with patch.object(self.bridge, "_save_image", delayed_save):
            transfer = asyncio.create_task(self.client.post(bridge_module.PREFIX + "/send", data=self.form()))
            await asyncio.wait_for(started.wait(), 2)
            try:
                busy = await self.client.post(bridge_module.PREFIX + "/send", data=self.form())
                self.assertEqual((await busy.json())["error"]["code"], "receiver_busy")
                await self.register(revision="new-workflow")
            finally:
                release.set()
            response = await transfer
        self.assertEqual((await response.json())["error"]["code"], "receiver_changed")
        self.assertTrue(self.events.empty())
        self.assertFalse(self.bridge.pending)

    async def test_invalid_and_oversize_uploads_write_nothing(self):
        await self.register()
        response = await self.client.post(bridge_module.PREFIX + "/send", data=self.form(image=b"not an image"))
        self.assertEqual((await response.json())["error"]["code"], "invalid_image")
        with patch.object(bridge_module, "MAX_IMAGE", 5):
            response = await self.client.post(bridge_module.PREFIX + "/send", data=self.form())
        self.assertEqual(response.status, 413)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        response = await self.client.post(bridge_module.PREFIX + "/send", json={})
        self.assertEqual(response.status, 400)

    async def test_auth_and_origin(self):
        with patch.dict(os.environ, {"BBY_K34_TOKEN": "secret"}):
            response = await self.client.get(bridge_module.PREFIX + "/clients")
            self.assertEqual(response.status, 401)
            response = await self.client.get(bridge_module.PREFIX + "/clients", headers={"Authorization": "Bearer secret"})
            self.assertEqual(response.status, 200)
            # The same-origin extension does not need to know the sender's token.
            await self.register()
        request = SimpleNamespace(remote="192.168.0.4", headers={}, host="localhost")
        with self.assertRaises(bridge_module.BridgeError) as error:
            self.bridge._authorize(request)
        self.assertEqual(error.exception.code, "local_only")
        response = await self.client.post(bridge_module.PREFIX + "/session", json={},
                                          headers={"Origin": "http://other.example"})
        self.assertEqual(response.status, 403)


if __name__ == "__main__":
    unittest.main()
