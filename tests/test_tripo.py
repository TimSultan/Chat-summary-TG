"""/tripo: photos in the DM, a 3D model back, through image generator web's Tripo endpoint.

The web app is stood in for by a local aiohttp server that answers /api/model3d the way
api/model3d.js does, so the bot's real HTTP client, polling and delivery all run. What is
pinned, in order of what costs the most when wrong:

- the request is the web node's Ultra-geometry one, with the chosen polygon budget and
  every other option off, and it is submitted exactly once per press;
- the model comes back into the DM, zipped or as a link when Telegram would refuse it;
- only the owner grants credits; everybody else spends one per generation, and gets it
  back when no model came of it;
- photos land in the right views, an album in order.
"""

import asyncio
import base64
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot_listener
import mesh_export
import tripo
from tests.async_case import AsyncTestCase
from tests.glb_fixture import make_glb, noisy_grid, read_stl

DM = 555
OWNER = {"id": 42, "username": "sultan_kembayev", "first_name": "Султан"}
STRANGER = {"id": 77, "username": "someone", "first_name": "Кто-то"}
TASK_ID = "0f4e2a3c-1b2d-4e5f-8a9b-0c1d2e3f4a5b"


def _store_in(test_case) -> None:
    """Credits go to a directory of the test's own."""
    folder = tempfile.TemporaryDirectory()
    test_case.addCleanup(folder.cleanup)
    patcher = patch("stats._stats_dir", return_value=Path(folder.name))
    patcher.start()
    test_case.addCleanup(patcher.stop)


def _png(size=(1600, 1200), mode="RGB", color=(200, 30, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, color).save(buffer, "PNG")
    return buffer.getvalue()


def _webp() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", (64, 64), (90, 90, 90, 255)).save(buffer, "WEBP")
    return buffer.getvalue()


def _photo_message(message_id: int, file_id: str, sender=OWNER, caption=None) -> dict:
    message = {
        "message_id": message_id,
        "chat": {"id": DM, "type": "private"},
        "from": sender,
        "photo": [
            {"file_id": f"{file_id}-small", "width": 90, "height": 90},
            {"file_id": file_id, "width": 1280, "height": 960},
        ],
    }
    if caption:
        message["caption"] = caption
    return message


def _command(sender=OWNER, chat_type="private", text="/tripo") -> dict:
    return {
        "message_id": 1,
        "chat": {"id": DM, "type": chat_type},
        "from": sender,
        "text": text,
    }


class FakeApi:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.deleted = []
        self.answers = []
        self.markups = []
        self.documents = []
        self.photos = []
        self.downloads = []
        self._next_id = 100

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def send_message(self, chat_id, text, reply_to_message_id=None, reply_markup=None,
                           parse_mode="Markdown", disable_notification=False):
        message_id = self._id()
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup,
                          "message_id": message_id, "parse_mode": parse_mode})
        return {"message_id": message_id}

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None, parse_mode=None):
        self.edits.append({"message_id": message_id, "text": text, "reply_markup": reply_markup})

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.markups.append(message_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)

    async def answer_callback_query(self, callback_query_id, text=None):
        self.answers.append(text)

    async def download_file(self, file_id):
        self.downloads.append(file_id)
        return _png()

    async def send_document_file(self, chat_id, path, caption=None, **kwargs):
        path = Path(path)
        self.documents.append({"name": path.name, "data": path.read_bytes(), "caption": caption})
        return {"message_id": self._id()}

    async def send_photo_file(self, chat_id, path, caption=None, **kwargs):
        self.photos.append({"name": Path(path).name, "caption": caption})
        return {"message_id": self._id()}

    # helpers

    def panels(self) -> list[dict]:
        return [m for m in self.sent if (m["reply_markup"] or {}).get("inline_keyboard")
                and m["reply_markup"]["inline_keyboard"][-1][0]["callback_data"] == "tripo:go"]


class FakeWeb:
    """image generator web's /api/model3d, plus Tripo's file CDN."""

    def __init__(self):
        self.bodies = []
        self.submit_errors = []
        self.status_replies = []
        self.model = make_glb()
        self.expire_once = set()
        self.file_hits = []
        app = web.Application(client_max_size=10 * 1024 * 1024)
        app.router.add_post("/api/model3d", self._model3d)
        app.router.add_get("/files/{name}", self._file)
        self.server = TestServer(app)

    async def start(self):
        await self.server.start_server()

    async def close(self):
        await self.server.close()

    @property
    def base_url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    def url(self, name: str) -> str:
        return str(self.server.make_url(f"/files/{name}"))

    def finished(self, model="model.glb", render="render.webp") -> dict:
        files = [{"Type": "GLB", "Url": self.url(model)}]
        if render:
            files.append({"Type": "IMAGE", "Url": self.url(render)})
        return {"done": True, "status": "success", "progress": 100, "files": files,
                "errorMessage": ""}

    def submits(self) -> list[dict]:
        return [b for b in self.bodies if b["action"] == "submit"]

    async def _model3d(self, request):
        body = await request.json()
        self.bodies.append(body)
        if body.get("provider") != "tripo":
            return web.json_response({"error": "wrong provider"}, status=400)
        if body["action"] == "submit":
            if self.submit_errors:
                status, payload = self.submit_errors.pop(0)
                return web.json_response(payload, status=status)
            return web.json_response({"taskId": TASK_ID, "diagnostics": []})
        if body["action"] == "status":
            reply = self.status_replies.pop(0) if len(self.status_replies) > 1 else self.status_replies[0]
            return web.json_response({**reply, "diagnostics": []})
        return web.json_response({"error": "unknown action"}, status=400)

    async def _file(self, request):
        name = request.match_info["name"]
        self.file_hits.append(name)
        if name in self.expire_once:
            self.expire_once.discard(name)
            return web.Response(status=403, text="expired")
        if name.startswith("render"):
            return web.Response(body=_webp(), content_type="image/webp")
        return web.Response(body=self.model, content_type="model/gltf-binary")


# ---------------------------------------------------------------------------
# Pure pieces
# ---------------------------------------------------------------------------


class SettingsTests(unittest.TestCase):
    def test_the_four_polygon_budgets(self):
        self.assertEqual(
            [tripo.format_faces(f) for f in tripo.FACE_LIMITS],
            ["100k", "500k", "1M", "2M"],
        )
        self.assertIn(tripo.DEFAULT_FACE_LIMIT, tripo.FACE_LIMITS)

    def test_the_panel_offers_every_budget_says_what_it_is_and_marks_the_chosen_one(self):
        flow = tripo.new_flow(1, DM, 0)
        flow["faces"] = 2_000_000
        rows = tripo.panel_keyboard(flow)["inline_keyboard"]
        budgets = [b for row in rows[1:3] for b in row]
        self.assertEqual(
            [b["callback_data"] for b in budgets],
            [f"tripo:faces:{f}" for f in tripo.FACE_LIMITS],
        )
        self.assertEqual(
            [b["text"] for b in budgets],
            ["100k полигонов", "500k полигонов", "1M полигонов", "• 2M полигонов •"],
        )

    def test_the_panel_names_the_model_and_the_polygon_count(self):
        text = tripo.panel_text(tripo.new_flow(1, DM, 0), credits=3)
        self.assertIn("модель <b>Tripo v3.1</b> (последняя)", text)
        self.assertIn("Количество полигонов: <b>1M</b>", text)

    def test_the_panel_opens_with_the_balance_then_where_to_get_more(self):
        lines = tripo.panel_text(tripo.new_flow(1, DM, 0), credits=3).splitlines()
        self.assertTrue(lines[0].startswith("Осталось кредитов: <b>3</b>"))
        self.assertEqual(lines[1], '<a href="https://t.me/sultan_kembayev">Получить кредиты</a>')
        # The owner needs neither: the first line says so and there is no link.
        owner = tripo.panel_text(tripo.new_flow(1, DM, 0, unlimited=True), credits=None)
        self.assertTrue(owner.startswith("Кредиты: без ограничений\n"))
        self.assertNotIn("Получить кредиты", owner)

    def test_the_request_is_ultra_geometry_with_everything_else_off(self):
        payload = tripo.submit_payload({"front": "F", "back": "B"}, 2_000_000)
        self.assertEqual(payload["provider"], "tripo")
        self.assertEqual(payload["mode"], "image")
        self.assertEqual(payload["modelVersion"], tripo.MODEL_VERSION)
        self.assertEqual(payload["geometryQuality"], "detailed")
        self.assertEqual(payload["faceLimit"], 2_000_000)
        for option in ("texture", "pbr", "quad", "generateParts"):
            self.assertIs(payload[option], False, option)
        self.assertEqual(payload["mainImageBase64"], "F")
        self.assertEqual(payload["viewImages"], {"back": "B"})
        self.assertNotIn("tripoKey", payload)

    def test_callback_data_round_trips(self):
        self.assertEqual(tripo.parse_callback("tripo:faces:500000"), ("faces", "500000"))
        self.assertEqual(tripo.parse_callback("tripo:go"), ("go", None))
        self.assertEqual(tripo.parse_callback(f"tripo:task:{TASK_ID}"), ("task", TASK_ID))
        self.assertIsNone(tripo.parse_callback("viaclean:toggle"))

    def test_task_buttons_fit_telegram_and_an_overlong_id_drops_the_button(self):
        data = tripo.task_keyboard(TASK_ID)["inline_keyboard"][0][0]["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)
        self.assertIsNone(tripo.task_keyboard("x" * 80))

    def test_endpoint_accepts_a_base_url_or_the_endpoint_itself(self):
        for value in ("https://gen.example.app", "https://gen.example.app/", "https://gen.example.app/api/model3d"):
            with patch.dict(os.environ, {"TRIPO_WEB_URL": value}):
                self.assertEqual(tripo.web_endpoint(), "https://gen.example.app/api/model3d")

    def test_without_an_address_it_uses_the_railway_deployment(self):
        railway = f"{tripo.DEFAULT_WEB_URL}/api/model3d"
        self.assertTrue(railway.startswith("https://") and ".up.railway.app/" in railway)
        for value in (" ", "", "https://old-gen.vercel.app", "https://OLD-GEN.VERCEL.APP/api/model3d"):
            with patch.dict(os.environ, {"TRIPO_WEB_URL": value}):
                self.assertEqual(tripo.web_endpoint(), railway, value)
        with patch.dict(os.environ):
            os.environ.pop("TRIPO_WEB_URL", None)
            self.assertEqual(tripo.web_endpoint(), railway)


class PhotoTests(unittest.TestCase):
    def test_an_album_fills_the_views_in_order_and_then_replaces_the_last(self):
        flow = tripo.new_flow(1, DM, 0)
        placed = [tripo.accept_photo(flow, f"p{i}") for i in range(5)]
        self.assertEqual(placed, ["front", "left", "back", "right", "right"])
        self.assertEqual(flow["views"]["right"], "p4")

    def test_a_chosen_view_takes_the_next_photo_then_the_first_empty_one_follows(self):
        flow = tripo.new_flow(1, DM, 0)
        flow["target"] = "back"
        self.assertEqual(tripo.accept_photo(flow, "b"), "back")
        self.assertEqual(flow["target"], "front")

    def test_pictures_are_recognised_as_photos_or_image_files(self):
        self.assertEqual(tripo.image_from_message(_photo_message(1, "big")), ("big", None))
        image_doc = {"document": {"file_id": "doc", "mime_type": "image/png", "file_size": 1000}}
        self.assertEqual(tripo.image_from_message(image_doc), ("doc", None))
        self.assertEqual(tripo.image_from_message({"document": {"mime_type": "application/pdf"}}), (None, None))
        self.assertEqual(tripo.image_from_message({"text": "hi"}), (None, None))
        huge = {"document": {"file_id": "x", "mime_type": "image/jpeg", "file_size": 30 * 1024 * 1024}}
        file_id, problem = tripo.image_from_message(huge)
        self.assertIsNone(file_id)
        self.assertIn("20 МБ", problem)

    def test_images_are_encoded_like_the_web_node_does(self):
        encoded = tripo.prepare_image(_png((1600, 1200)))
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (800, 600))

    def test_transparency_becomes_white_not_black(self):
        encoded = tripo.prepare_image(_png((100, 100), mode="RGBA", color=(0, 0, 0, 0)))
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
            self.assertGreater(min(image.convert("L").getextrema()), 240)

    def test_a_phone_photo_is_turned_upright(self):
        source = Image.new("RGB", (400, 200), (10, 10, 10))
        exif = source.getexif()
        exif[0x0112] = 6  # rotate 90° clockwise to display
        buffer = io.BytesIO()
        source.save(buffer, "JPEG", exif=exif)
        encoded = tripo.prepare_image(buffer.getvalue())
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
            self.assertEqual(image.size, (200, 400))


class CreditStoreTests(unittest.TestCase):
    def setUp(self):
        _store_in(self)

    def test_spending_needs_a_credit_and_refunding_restores_it(self):
        self.assertFalse(tripo.spend_credit(7))
        tripo.change_credits("7", 1)
        self.assertTrue(tripo.spend_credit(7))
        self.assertFalse(tripo.spend_credit(7))
        self.assertEqual(tripo.refund_credit(7, TASK_ID), 1)

    def test_a_pending_grant_is_claimed_once_by_username(self):
        tripo.change_credits("@Painter", 2)
        tripo.change_credits("painter", 1)
        self.assertEqual(tripo.remember_user({"id": 9, "username": "PAINTER"})["credits"], 3)
        self.assertEqual(tripo.remember_user({"id": 9, "username": "painter"})["credits"], 3)

    def test_every_change_is_logged(self):
        tripo.change_credits("7", 2, by="Султан")
        tripo.spend_credit(7)
        tripo.refund_credit(7, TASK_ID)
        log = tripo._read_credits()["log"]
        self.assertEqual([(e["change"], e["why"]) for e in log], [(2, "grant"), (-1, "generation"), (1, "refund")])
        self.assertEqual(log[0]["by"], "Султан")
        self.assertEqual(log[2]["task"], TASK_ID)

    def test_a_damaged_store_reads_as_empty_rather_than_crashing(self):
        tripo._credits_path().write_text("{not json", encoding="utf-8")
        self.assertEqual(tripo.balance(7), 0)

    def test_parsing_a_change(self):
        self.assertEqual(tripo.parse_credit_change("@a 5"), ("@a", 5))
        self.assertEqual(tripo.parse_credit_change("123 -2"), ("123", -2))
        for bad in ("", "@a", "@a x", "@a 0", "@a 5000", "@ 3"):
            with self.subTest(bad=bad):
                self.assertIsInstance(tripo.parse_credit_change(bad), str)


# ---------------------------------------------------------------------------
# The bot, end to end against a stand-in web app
# ---------------------------------------------------------------------------


class TripoBotTests(AsyncTestCase):
    async def asyncSetUp(self):
        self.web = FakeWeb()
        await self.web.start()
        self.addAsyncCleanup(self.web.close)
        for name, value in (
            ("PANEL_REFRESH_DELAY_SECONDS", 0),
            ("POLL_INTERVAL_SECONDS", 0),
            ("SUBMIT_BACKOFF_SECONDS", (0, 0)),
        ):
            patcher = patch.object(tripo, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"TRIPO_WEB_URL": self.web.base_url, "TRIPO_API_KEY": "tsk_test"})
        env.start()
        self.addCleanup(env.stop)
        _store_in(self)
        self.api = FakeApi()
        self.flows = {}
        self.tasks = set()

    async def settle(self):
        while self.tasks:
            await asyncio.gather(*list(self.tasks))

    async def open_panel(self, message=None, who=OWNER):
        await bot_listener.handle_tripo_command(
            self.api, message or _command(who), self.flows, self.tasks,
        )
        await self.settle()
        return self.flows[who["id"]]

    async def send_photo(self, message_id, file_id, sender=OWNER):
        taken = await bot_listener.maybe_handle_tripo_photo(
            self.api, _photo_message(message_id, file_id, sender=sender), self.flows, self.tasks,
        )
        await self.settle()
        return taken

    async def press(self, data, presser=OWNER, message_id=None):
        flow = self.flows.get(presser["id"])
        callback = {
            "id": f"cb{len(self.api.answers)}",
            "from": presser,
            "data": data,
            "message": {
                "message_id": message_id if message_id is not None else (flow or {}).get("panel_id"),
                "chat": {"id": DM, "type": "private"},
            },
        }
        await bot_listener.handle_tripo_callback(self.api, callback, self.flows, self.tasks)
        await self.settle()

    # --- access

    async def test_somebody_without_credits_is_refused_and_nothing_opens(self):
        await bot_listener.handle_tripo_command(self.api, _command(STRANGER), self.flows, self.tasks)
        self.assertEqual(self.flows, {})
        refusal = self.api.sent[-1]
        self.assertEqual(refusal["parse_mode"], "HTML")
        self.assertEqual(refusal["text"], tripo.no_credits_text())
        self.assertTrue(refusal["text"].startswith("Осталось кредитов: <b>0</b>"))
        self.assertIn(f'<a href="{tripo.CREDITS_CONTACT_URL}">Получить кредиты</a>', refusal["text"])
        # Remembered, so the owner can now grant to their @username and reach them.
        self.assertTrue(tripo.is_known(STRANGER["id"]))

    async def test_somebody_with_a_credit_gets_the_panel_with_their_balance(self):
        tripo.remember_user(STRANGER)
        tripo.change_credits("@someone", 2)
        flow = await self.open_panel(who=STRANGER)
        self.assertFalse(flow["unlimited"])
        self.assertTrue(self.api.panels()[-1]["text"].startswith("Осталось кредитов: <b>2</b>"))
        go =self.api.panels()[-1]["reply_markup"]["inline_keyboard"][-1][0]["text"]
        self.assertEqual(go, "Отправить на генерацию · 1 кредит")

    async def test_the_owner_needs_no_credits(self):
        flow = await self.open_panel()
        self.assertTrue(flow["unlimited"])
        self.assertTrue(self.api.panels()[-1]["text"].startswith("Кредиты: без ограничений"))

    async def test_without_a_tripo_key_anywhere_it_says_where_to_put_one(self):
        # What the Railway deployment answers when it has no TRIPO_API_KEY and the bot sent none.
        self.web.submit_errors = [(400, {"error": "Tripo API key required. Add it in Settings."})]
        await self.stranger_ready(1)
        await self.press("tripo:go", presser=STRANGER)
        failure = [e for e in self.api.edits if "Не получилось" in e["text"]][-1]["text"]
        self.assertIn("TRIPO_API_KEY", failure)
        self.assertNotIn("Settings", failure)
        self.assertEqual(tripo.balance(STRANGER["id"]), 1)

    async def test_a_stranger_cannot_press_somebody_elses_panel(self):
        await self.open_panel()
        await self.press("tripo:go", presser=STRANGER, message_id=self.flows[OWNER["id"]]["panel_id"])
        self.assertIn("устарела", self.api.answers[-1])
        self.assertEqual(self.web.bodies, [])

    async def test_a_stranger_cannot_make_the_bot_fetch_a_task(self):
        self.web.status_replies = [self.web.finished(render=None)]
        await self.press(f"tripo:task:{TASK_ID}", presser=STRANGER, message_id=999)
        self.assertEqual(self.web.bodies, [])
        self.assertEqual(self.api.documents, [])

    # --- credits

    async def stranger_ready(self, credits: int):
        """A non-owner with `credits`, their panel open and a front photo in it."""
        tripo.remember_user(STRANGER)
        tripo.change_credits(str(STRANGER["id"]), credits)
        flow = await self.open_panel(who=STRANGER)
        await self.send_photo(10, "front-id", sender=STRANGER)
        return flow

    async def test_a_generation_costs_one_credit(self):
        self.web.status_replies = [self.web.finished(render=None)]
        await self.stranger_ready(2)
        await self.press("tripo:go", presser=STRANGER)
        self.assertEqual(len(self.api.documents), 1)
        self.assertEqual(tripo.balance(STRANGER["id"]), 1)
        self.assertTrue(self.api.panels()[-1]["text"].startswith("Осталось кредитов: <b>1</b>"))

    async def test_the_owner_is_never_charged(self):
        self.web.status_replies = [self.web.finished(render=None)]
        await self.open_panel()
        await self.send_photo(10, "front-id")
        await self.press("tripo:go")
        self.assertEqual(len(self.api.documents), 1)
        self.assertFalse(tripo.is_known(OWNER["id"]))

    async def test_without_a_credit_left_nothing_is_sent(self):
        flow = await self.stranger_ready(1)
        tripo.change_credits(str(STRANGER["id"]), -1)
        await self.press("tripo:go", presser=STRANGER)
        self.assertIn("Кредиты закончились", self.api.answers[-1])
        self.assertEqual(self.web.bodies, [])
        self.assertFalse(flow["running"])

    async def test_a_generation_that_never_started_gives_the_credit_back(self):
        self.web.submit_errors = [(400, {"error": "Tripo input must be a JPEG or PNG image."})]
        await self.stranger_ready(1)
        await self.press("tripo:go", presser=STRANGER)
        self.assertEqual(tripo.balance(STRANGER["id"]), 1)
        self.assertIn("Кредит возвращён, осталось 1.", [e for e in self.api.edits if "Не получилось" in e["text"]][-1]["text"])

    async def test_a_failed_tripo_task_gives_the_credit_back(self):
        self.web.status_replies = [{"done": True, "status": "failed", "progress": 0, "files": []}]
        await self.stranger_ready(1)
        await self.press("tripo:go", presser=STRANGER)
        self.assertEqual(tripo.balance(STRANGER["id"]), 1)

    async def test_a_timed_out_task_keeps_the_credit_because_tripo_may_still_finish(self):
        self.web.status_replies = [{"done": False, "status": "running", "progress": 50, "files": []}]
        await self.stranger_ready(1)
        with patch.object(tripo, "POLL_LIMIT", 2):
            await self.press("tripo:go", presser=STRANGER)
        self.assertEqual(tripo.balance(STRANGER["id"]), 0)
        last = [e for e in self.api.edits if "Не получилось" in e["text"]][-1]
        self.assertEqual(last["reply_markup"], tripo.task_keyboard(TASK_ID))

    async def test_a_photo_telegram_will_not_hand_over_gives_the_credit_back(self):
        async def broken(file_id):
            raise bot_listener.ChatSummaryError("file is gone")

        await self.stranger_ready(1)
        self.api.download_file = broken
        await self.press("tripo:go", presser=STRANGER)
        self.assertEqual(tripo.balance(STRANGER["id"]), 1)
        self.assertEqual(self.web.bodies, [])

    # --- /tripocredits

    async def credits_command(self, text, sender=OWNER):
        await bot_listener.handle_tripo_credits_command(self.api, _command(sender, text=text), text)

    async def test_only_the_owner_grants(self):
        await self.credits_command("/tripocredits @someone 5", sender=STRANGER)
        self.assertEqual(self.api.sent[-1]["text"], bot_listener.TRIPO_OWNER_ONLY)
        self.assertEqual(tripo.balance(STRANGER["id"]), 0)

    async def test_a_chat_admin_or_a_delegate_does_not_grant_either(self):
        """Only the owner: being a chat administrator, or a hardcoded delegate of the
        management commands, spends nobody's Tripo money."""
        async def everybody_is_admin(*args, **kwargs):
            return True

        delegates = bot_listener.PRIVILEGED_MANAGEMENT_USERNAMES | {"someone"}
        with patch.object(bot_listener, "_is_chat_admin", everybody_is_admin), \
                patch.object(bot_listener, "_is_chat_admin_or_privileged", everybody_is_admin), \
                patch.object(bot_listener, "PRIVILEGED_MANAGEMENT_USERNAMES", delegates):
            await self.credits_command("/tripocredits @someone 5", sender=STRANGER)
        self.assertEqual(self.api.sent[-1]["text"], bot_listener.TRIPO_OWNER_ONLY)
        self.assertEqual(tripo.balance(STRANGER["id"]), 0)

    async def test_a_grant_to_somebody_unknown_waits_for_their_first_tripo(self):
        await self.credits_command("/tripocredits @Someone 3")
        self.assertIn("дождутся", self.api.sent[-1]["text"])
        flow = await self.open_panel(who=STRANGER)
        self.assertEqual(tripo.balance(STRANGER["id"]), 3)
        self.assertFalse(flow["unlimited"])

    async def test_a_grant_to_somebody_known_tells_them(self):
        tripo.remember_user(STRANGER)
        await self.credits_command("/tripocredits @someone 4")
        note = [m for m in self.api.sent if m["chat_id"] == STRANGER["id"]][-1]
        self.assertIn("Баланс: 4", note["text"])
        self.assertIn("Уведомил", self.api.sent[-1]["text"])

    async def test_taking_away_never_goes_below_zero_and_says_nothing_to_them(self):
        tripo.remember_user(STRANGER)
        tripo.change_credits("@someone", 2)
        await self.credits_command(f"/tripocredits {STRANGER['id']} -5")
        self.assertEqual(tripo.balance(STRANGER["id"]), 0)
        self.assertFalse([m for m in self.api.sent if m["chat_id"] == STRANGER["id"]])

    async def test_the_list_shows_balances_and_what_is_waiting(self):
        tripo.remember_user(STRANGER)
        tripo.change_credits("@someone", 2)
        tripo.change_credits("@later", 1)
        await self.credits_command("/tripocredits")
        text = self.api.sent[-1]["text"]
        self.assertIn("@someone (Кто-то) — <b>2</b>", text)
        self.assertIn("@later — <b>1</b>", text)

    async def test_a_malformed_grant_explains_itself(self):
        for text in ("/tripocredits @someone", "/tripocredits @someone lots", "/tripocredits @someone 0"):
            with self.subTest(text=text):
                await self.credits_command(text)
                self.assertTrue(self.api.sent[-1]["text"])
        self.assertFalse(tripo.is_known(STRANGER["id"]))

    # --- the panel

    async def test_photos_fill_views_and_the_panel_moves_below_them(self):
        flow = await self.open_panel()
        first_panel = flow["panel_id"]
        self.assertTrue(await self.send_photo(10, "front-id"))
        self.assertTrue(await self.send_photo(11, "left-id"))
        self.assertEqual(flow["views"], {"front": "front-id", "left": "left-id"})
        self.assertIn(first_panel, self.api.deleted)
        self.assertEqual(self.api.panels()[-1]["message_id"], flow["panel_id"])
        self.assertIn("спереди ✓ · слева ✓ · сзади —", self.api.panels()[-1]["text"])

    async def test_an_album_posts_one_panel_not_one_per_photo(self):
        await self.open_panel()
        with patch.object(tripo, "PANEL_REFRESH_DELAY_SECONDS", 0.05):
            for i, file_id in enumerate(("a", "b", "c", "d")):
                await bot_listener.maybe_handle_tripo_photo(
                    self.api, _photo_message(10 + i, file_id), self.flows, self.tasks,
                )
            await self.settle()
        self.assertEqual(len(self.api.panels()), 2)  # the opening one and one after the album
        self.assertEqual(set(self.flows[OWNER["id"]]["views"]), set(tripo.VIEWS))

    async def test_a_photo_with_no_panel_open_is_left_for_others(self):
        self.assertFalse(await self.send_photo(10, "x"))

    async def test_a_photo_captioned_with_the_command_is_the_front_view(self):
        flow = await self.open_panel(_photo_message(1, "captioned", caption="/tripo"))
        self.assertEqual(flow["views"], {"front": "captioned"})
        self.assertEqual(flow["target"], "left")

    async def test_buttons_choose_the_view_and_the_budget(self):
        flow = await self.open_panel()
        await self.press("tripo:view:back")
        await self.press("tripo:faces:500000")
        self.assertEqual((flow["target"], flow["faces"]), ("back", 500_000))
        await self.press("tripo:faces:123")  # not on the panel: ignored
        await self.press("tripo:faces:200000")  # an old panel's budget, no longer offered
        self.assertEqual(flow["faces"], 500_000)
        self.assertIn("Количество полигонов: <b>500k</b>", self.api.edits[-1]["text"])

    async def test_an_old_panel_is_refused(self):
        await self.open_panel()
        await self.press("tripo:faces:500000", message_id=1)
        self.assertIn("устарела", self.api.answers[-1])
        self.assertEqual(self.flows[OWNER["id"]]["faces"], tripo.DEFAULT_FACE_LIMIT)

    async def test_generation_needs_a_front_view(self):
        await self.open_panel()
        await self.press("tripo:go")
        self.assertEqual(self.api.answers[-1], "Сначала пришли фото спереди.")
        self.assertEqual(self.web.bodies, [])

    async def test_close_forgets_the_panel(self):
        await self.open_panel()
        await self.press("tripo:cancel")
        self.assertEqual(self.flows, {})
        self.assertEqual(self.api.edits[-1]["text"], "Tripo закрыт.")

    # --- generating

    async def test_one_press_generates_once_and_sends_the_model_back(self):
        self.web.status_replies = [
            {"done": False, "status": "running", "progress": 40, "files": []},
            self.web.finished(),
        ]
        flow = await self.open_panel()
        await self.send_photo(10, "front-id")
        await self.send_photo(11, "left-id")
        await self.press("tripo:view:right")
        await self.send_photo(12, "right-id")
        await self.press("tripo:faces:2000000")
        await self.press("tripo:go")

        submits = self.web.submits()
        self.assertEqual(len(submits), 1)
        body = submits[0]
        self.assertEqual(body["faceLimit"], 2_000_000)
        self.assertEqual(body["geometryQuality"], "detailed")
        self.assertEqual(body["tripoKey"], "tsk_test")
        self.assertEqual(set(body["viewImages"]), {"left", "right"})
        for option in ("texture", "pbr", "quad", "generateParts"):
            self.assertIs(body[option], False)
        self.assertEqual(sorted(self.api.downloads), ["front-id", "left-id", "right-id"])
        # Every status read carries the key too, and polling stopped once Tripo was done.
        statuses = [b for b in self.web.bodies if b["action"] == "status"]
        self.assertEqual(len(statuses), 2)
        self.assertTrue(all(b["tripoKey"] == "tsk_test" and b["taskId"] == TASK_ID for b in statuses))
        # ...and asks the web app not to keep a copy: the model is sent on, never stored.
        self.assertTrue(all(b["store"] is False for b in statuses))

        # Tripo's GLB went out as an STL, standing up and 100 mm along its longest side.
        self.assertEqual(len(self.api.documents), 1)
        document = self.api.documents[0]
        self.assertEqual(document["name"], f"tripo_2M_{TASK_ID[:8]}.stl")
        triangles = read_stl(document["data"])
        self.assertEqual(len(triangles), 12)
        self.assertAlmostEqual(max(p[2] for t in triangles for p in t[1:]), 100.0, places=3)
        self.assertIn("2M", document["caption"])
        self.assertIn("STL · 100 мм по длинной стороне", document["caption"])
        self.assertEqual(len(self.api.photos), 1)  # Tripo's render, above the model

        self.assertFalse(flow["running"])
        self.assertIn("\nГотово.\n", self.api.edits[-1]["text"])
        self.assertEqual(self.api.edits[-1]["reply_markup"], {"inline_keyboard": []})
        # A fresh panel follows, photos kept, ready for another budget.
        self.assertEqual(self.api.panels()[-1]["message_id"], flow["panel_id"])
        self.assertEqual(len(flow["views"]), 3)

    async def test_a_double_tap_does_not_pay_twice(self):
        release = asyncio.Event()
        self.web.status_replies = [self.web.finished()]
        original = tripo.TripoWebClient.status

        async def held_status(client, task_id):
            await release.wait()
            return await original(client, task_id)

        flow = await self.open_panel()
        await self.send_photo(10, "front-id")
        panel = flow["panel_id"]
        with patch.object(tripo.TripoWebClient, "status", held_status):
            await bot_listener.handle_tripo_callback(self.api, {
                "id": "a", "from": OWNER, "data": "tripo:go",
                "message": {"message_id": panel, "chat": {"id": DM}},
            }, self.flows, self.tasks)
            flow["panel_id"] = panel  # a second panel pressed while the first run is going
            await bot_listener.handle_tripo_callback(self.api, {
                "id": "b", "from": OWNER, "data": "tripo:go",
                "message": {"message_id": panel, "chat": {"id": DM}},
            }, self.flows, self.tasks)
            self.assertEqual(self.api.answers[-1], "Генерация уже идёт.")
            for _ in range(50):
                if self.web.submits():
                    break
                await asyncio.sleep(0.01)
            release.set()
            await self.settle()
        self.assertEqual(len(self.web.submits()), 1)
        self.assertEqual(len(self.api.documents), 1)

    async def test_a_busy_tripo_is_waited_out(self):
        self.web.submit_errors = [(429, {"error": "concurrency full"})]
        self.web.status_replies = [self.web.finished(render=None)]
        await self.open_panel()
        await self.send_photo(10, "front-id")
        await self.press("tripo:go")
        self.assertEqual(len(self.web.submits()), 2)
        self.assertEqual(len(self.api.documents), 1)

    async def test_a_tripo_failure_is_reported_with_the_check_button(self):
        self.web.status_replies = [{"done": True, "status": "failed", "progress": 0, "files": [],
                                    "errorMessage": "bad <image>"}]
        await self.open_panel()
        await self.send_photo(10, "front-id")
        await self.press("tripo:go")
        failure = [e for e in self.api.edits if "Не получилось" in e["text"]][-1]
        self.assertIn("bad &lt;image&gt;", failure["text"])
        self.assertEqual(failure["reply_markup"], tripo.task_keyboard(TASK_ID))
        self.assertEqual(self.api.documents, [])

    async def test_an_upload_refusal_from_the_web_app_is_shown_not_retried(self):
        self.web.submit_errors = [(400, {"error": "Tripo input must be a JPEG or PNG image."})]
        await self.open_panel()
        await self.send_photo(10, "front-id")
        await self.press("tripo:go")
        self.assertEqual(len(self.web.submits()), 1)
        self.assertIn("JPEG or PNG", [e for e in self.api.edits if "Не получилось" in e["text"]][-1]["text"])

    async def test_an_expired_link_is_signed_afresh_once(self):
        self.web.status_replies = [self.web.finished(render=None)]
        self.web.expire_once = {"model.glb"}
        await self.open_panel()
        await self.send_photo(10, "front-id")
        await self.press("tripo:go")
        self.assertEqual(self.web.file_hits.count("model.glb"), 2)
        self.assertEqual(len(self.api.documents), 1)

    async def test_a_model_it_cannot_convert_goes_out_as_the_glb_zipped_if_need_be(self):
        self.web.model = b"glTF" + bytes(200_000)  # unreadable; zeros deflate to almost nothing
        self.web.status_replies = [self.web.finished(render=None)]
        await self.open_panel()
        await self.send_photo(10, "front-id")
        with patch.object(tripo, "TELEGRAM_UPLOAD_LIMIT", 100_000):
            await self.press("tripo:go")
        document = self.api.documents[0]
        self.assertTrue(document["name"].endswith(".glb.zip"))
        with zipfile.ZipFile(io.BytesIO(document["data"])) as archive:
            self.assertEqual(archive.read(archive.namelist()[0]), self.web.model)

    async def test_a_model_too_big_even_zipped_goes_out_as_a_link(self):
        self.web.model = os.urandom(50_000)  # random bytes neither convert nor deflate
        self.web.status_replies = [self.web.finished(render=None)]
        await self.open_panel()
        await self.send_photo(10, "front-id")
        with patch.object(tripo, "TELEGRAM_UPLOAD_LIMIT", 10_000):
            await self.press("tripo:go")
        self.assertEqual(self.api.documents, [])
        link = [m for m in self.api.sent if "Скачать GLB" in m["text"]][-1]
        self.assertIn(self.web.url("model.glb"), link["text"])
        self.assertEqual(link["reply_markup"], tripo.link_keyboard(TASK_ID))

    async def test_an_stl_too_big_is_zipped_then_an_obj_then_a_link(self):
        # Random heights: the STL's floats barely deflate, the OBJ's text does.
        self.web.model = noisy_grid(60)
        sizes = await asyncio.to_thread(_converted_sizes, self.web.model)
        self.assertLess(sizes["obj.zip"], sizes["stl.zip"])
        self.web.status_replies = [self.web.finished(render=None)]
        await self.open_panel()
        await self.send_photo(10, "front-id")
        for limit, name, note in (
            (sizes["stl"], ".stl", "STL ·"),
            (sizes["stl.zip"], ".stl.zip", "STL ·"),
            (sizes["obj.zip"], ".obj.zip", "OBJ (STL больше 50 МБ даже в архиве)"),
        ):
            with self.subTest(limit=limit), patch.object(tripo, "TELEGRAM_UPLOAD_LIMIT", limit):
                await self.press("tripo:go")
                document = self.api.documents[-1]
                self.assertTrue(document["name"].endswith(name), document["name"])
                self.assertIn(note, document["caption"])
        with zipfile.ZipFile(io.BytesIO(self.api.documents[-1]["data"])) as archive:
            obj = archive.read(archive.namelist()[0]).decode()
        self.assertEqual(obj.count("\nf "), 2 * 59 * 59)
        with patch.object(tripo, "TELEGRAM_UPLOAD_LIMIT", sizes["obj.zip"] - 1):
            await self.press("tripo:go")
        self.assertEqual(len(self.api.documents), 3)
        self.assertEqual(len([m for m in self.api.sent if "Скачать GLB" in m["text"]]), 1)

    # --- after a restart

    async def test_the_check_button_recovers_a_model_after_a_restart(self):
        self.web.status_replies = [self.web.finished(render=None)]
        await self.press(f"tripo:task:{TASK_ID}", message_id=999)  # no flows: a fresh process
        self.assertEqual(self.api.answers[-1], "Проверяю…")
        self.assertEqual(self.web.submits(), [])
        self.assertEqual(len(self.api.documents), 1)
        self.assertEqual(self.api.documents[0]["name"], f"tripo_{TASK_ID[:8]}.stl")

    async def test_the_check_button_only_reports_progress_while_this_process_is_polling(self):
        self.flows[OWNER["id"]] = {**tripo.new_flow(OWNER["id"], DM, 0),
                                   "running": True, "task_id": TASK_ID, "progress": 63}
        await self.press(f"tripo:task:{TASK_ID}", message_id=999)
        self.assertEqual(self.api.answers[-1], "Ещё генерируется: 63%")
        self.assertEqual(self.web.bodies, [])

    async def test_new_link_sends_a_link_without_downloading(self):
        self.web.status_replies = [self.web.finished(render=None)]
        await self.press(f"tripo:link:{TASK_ID}", message_id=999)
        self.assertEqual(self.web.file_hits, [])
        self.assertIn(self.web.url("model.glb"), self.api.sent[-1]["text"])


class DispatchTests(AsyncTestCase):
    """The router sends /tripo, its photos and its buttons to the handlers above."""

    async def test_the_command_and_its_buttons_are_routed(self):
        api = FakeApi()
        flows = {}
        with patch.dict(os.environ, {"TRIPO_WEB_URL": "https://gen.example.app"}), \
                patch.object(bot_listener, "handle_tripo_command") as command, \
                patch.object(bot_listener, "handle_tripo_callback") as button:
            command.return_value = None
            button.return_value = None
            cfg = type("Cfg", (), {"listener_allowed_chats": [], "stats_enabled": False})()
            await bot_listener._dispatch_update(
                {"message": _command()}, api, None, cfg, None, "bot", 1, set(),
                asyncio.Queue(), set(), None, {}, {}, {}, {}, tripo_flows=flows,
            )
            await bot_listener._dispatch_update(
                {"callback_query": {"id": "x", "data": "tripo:go", "from": OWNER,
                                    "message": {"message_id": 5, "chat": {"id": DM}}}},
                api, None, cfg, None, "bot", 1, set(),
                asyncio.Queue(), set(), None, {}, {}, {}, {}, tripo_flows=flows,
            )
        command.assert_called_once()
        button.assert_called_once()
        self.assertIs(command.call_args.args[2], flows)

    async def test_the_credits_command_is_routed_and_not_taken_for_tripo(self):
        api = FakeApi()
        with patch.object(bot_listener, "handle_tripo_credits_command") as credits, \
                patch.object(bot_listener, "handle_tripo_command") as command:
            cfg = type("Cfg", (), {"listener_allowed_chats": [], "stats_enabled": False})()
            await bot_listener._dispatch_update(
                {"message": _command(text="/tripocredits @someone 2")}, api, None, cfg, None, "bot", 1,
                set(), asyncio.Queue(), set(), None, {}, {}, {}, {}, tripo_flows={},
            )
        credits.assert_called_once()
        command.assert_not_called()

    async def test_the_command_is_ignored_in_a_group(self):
        api = FakeApi()
        with patch.object(bot_listener, "handle_tripo_command") as command:
            cfg = type("Cfg", (), {"listener_allowed_chats": [], "stats_enabled": False})()
            await bot_listener._dispatch_update(
                {"message": _command(chat_type="supergroup")}, api, None, cfg, None, "bot", 1,
                set(), asyncio.Queue(), set(), None, {}, {}, {}, {}, tripo_flows={},
            )
        command.assert_not_called()


def _converted_sizes(glb: bytes) -> dict[str, int]:
    """What each candidate file comes to for this GLB, to set limits between them. Named
    as the bot names them: a zip stores the name, so a longer one makes a bigger archive."""
    stem = Path(tripo.model_name(TASK_ID, tripo.DEFAULT_FACE_LIMIT, "glb")).stem
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        sizes = {}
        for kind, convert in (("stl", mesh_export.glb_to_stl), ("obj", mesh_export.glb_to_obj)):
            source = folder / f"{stem}.glb"
            source.write_bytes(glb)
            target = folder / f"{stem}.{kind}"
            convert(source, target)
            sizes[kind] = target.stat().st_size
            sizes[f"{kind}.zip"] = tripo.zip_model(target).stat().st_size
        return sizes


if __name__ == "__main__":
    unittest.main()

