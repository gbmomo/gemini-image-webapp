import base64
import io
import os
import re
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image


_IMPORT_TEMP_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("SECRET_KEY", "test-only-secret-key-with-at-least-32-bytes")
os.environ.setdefault("ADMIN_PASSWORD", "ImportAdmin123")
os.environ.setdefault(
    "CREDENTIAL_ENCRYPTION_KEY",
    "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=",
)
os.environ["DISABLE_BACKGROUND_TASKS"] = "true"
os.environ["DATABASE_FILE"] = os.path.join(_IMPORT_TEMP_DIR.name, "import.sqlite")
os.environ["DATA_DIR"] = os.path.join(_IMPORT_TEMP_DIR.name, "data")
os.environ["IMAGES_DIR"] = os.path.join(_IMPORT_TEMP_DIR.name, "images")
os.environ["THUMBNAILS_DIR"] = os.path.join(_IMPORT_TEMP_DIR.name, "thumbnails")

import app as app_module  # noqa: E402
import database  # noqa: E402


class AppRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_file_patch = patch.object(
            database, "DATABASE_FILE", os.path.join(self.temp_dir.name, "users.sqlite")
        )
        self.database_file_patch.start()
        self.path_patches = [
            patch.object(app_module, "DATA_DIR", os.path.join(self.temp_dir.name, "data")),
            patch.object(app_module, "SESSIONS_DIR", os.path.join(self.temp_dir.name, "sessions")),
            patch.object(app_module, "IMAGES_DIR", os.path.join(self.temp_dir.name, "images")),
            patch.object(app_module, "THUMBNAILS_DIR", os.path.join(self.temp_dir.name, "thumbnails")),
            patch.object(
                app_module,
                "MAINTENANCE_LOCK_FILE",
                os.path.join(self.temp_dir.name, "maintenance.lock"),
            ),
        ]
        for path_patch in self.path_patches:
            path_patch.start()
        for directory in (
            app_module.DATA_DIR,
            app_module.SESSIONS_DIR,
            app_module.IMAGES_DIR,
            app_module.THUMBNAILS_DIR,
        ):
            os.makedirs(directory, exist_ok=True)

        self.admin_password_patch = patch.dict(
            os.environ, {"ADMIN_PASSWORD": "AdminPassword123"}
        )
        self.admin_password_patch.start()
        database.init_db()
        database.create_admin_user()
        success, _, self.user_id = database.create_user(
            "regular-user", "Password123", "regular@example.com"
        )
        self.assertTrue(success)
        self.admin_id = next(
            user["id"] for user in database.get_all_users() if user["username"] == "admin"
        )

        self.previous_csrf_setting = app_module.app.config.get("WTF_CSRF_ENABLED", True)
        app_module.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app_module.active_chats_lock:
            app_module.active_chats.clear()

    def tearDown(self):
        app_module.app.config["WTF_CSRF_ENABLED"] = self.previous_csrf_setting
        self.admin_password_patch.stop()
        for path_patch in reversed(self.path_patches):
            path_patch.stop()
        self.database_file_patch.stop()
        self.temp_dir.cleanup()

    def _client_for(self, user_id):
        client = app_module.app.test_client()
        user = database.get_user_by_id(user_id)
        with client.session_transaction() as flask_session:
            flask_session["user_id"] = user_id
            flask_session["username"] = user["username"]
            flask_session["is_admin"] = user["is_admin"]
        return client

    def _create_session(self, user_id):
        session_id = str(uuid.uuid4())
        now = "2026-08-03T12:00:00"
        app_module.save_sessions(user_id, {
            session_id: {
                "title": "新对话",
                "created_at": now,
                "updated_at": now,
                "messages": [],
                "settings": None,
            }
        })
        return session_id

    def _generate_payload(self, session_id, **overrides):
        payload = {
            "session_id": session_id,
            "prompt": "test image",
            "model": "gemini-3.1-flash-lite-image",
            "image_size": "1K",
            "aspect_ratio": "1:1",
            "reference_images": [],
        }
        payload.update(overrides)
        return payload

    def _image_part(self, image_format="PNG", *, thought=False, signature=None):
        image_buffer = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(image_buffer, format=image_format)
        return app_module.types.Part(
            inline_data=app_module.types.Blob(
                data=image_buffer.getvalue(), mime_type=f"image/{image_format.lower()}"
            ),
            thought=thought,
            thought_signature=signature,
        )

    def test_generation_without_final_image_refunds_reserved_credits(self):
        session_id = self._create_session(self.user_id)
        response_parts = [
            self._image_part(thought=True),
            app_module.types.Part(text="I cannot create that image"),
        ]
        fake_chat = SimpleNamespace(
            send_message=lambda contents: SimpleNamespace(parts=response_parts)
        )
        client = self._client_for(self.user_id)

        with patch.object(app_module, "ensure_client_current", return_value=True), patch.object(
            app_module, "get_or_create_chat", return_value=fake_chat
        ):
            response = client.post(
                "/api/generate", json=self._generate_payload(session_id)
            )

        self.assertEqual(422, response.status_code)
        self.assertEqual(4, database.get_user_by_id(self.user_id)["credits"])
        self.assertEqual([], app_module.load_sessions(self.user_id)[session_id]["messages"])
        self.assertEqual([], os.listdir(app_module.IMAGES_DIR))

    def test_response_processing_failure_removes_partially_written_files(self):
        class BrokenPart:
            thought = False

            @property
            def text(self):
                raise RuntimeError("broken response part")

        response = SimpleNamespace(parts=[self._image_part(), BrokenPart()])

        with self.assertRaises(RuntimeError):
            app_module._process_gemini_response(response, str(uuid.uuid4()))

        self.assertEqual([], os.listdir(app_module.IMAGES_DIR))
        self.assertEqual([], os.listdir(app_module.THUMBNAILS_DIR))

    def test_refund_database_error_does_not_escape_cleanup_path(self):
        session_id = str(uuid.uuid4())
        image_filename = "failed-generation.png"
        image_path = os.path.join(app_module.IMAGES_DIR, image_filename)
        with open(image_path, "wb") as image_file:
            image_file.write(b"image")
        with app_module.active_chats_lock:
            app_module.active_chats[session_id] = {"chat": object()}

        with patch.object(
            app_module, "resolve_generation_charge", side_effect=RuntimeError("database busy")
        ):
            app_module._handle_generation_failure(
                "charge-id",
                {"image": f"/static/images/{image_filename}", "thumbnail": None},
                [],
                session_id,
                False,
            )

        self.assertFalse(os.path.exists(image_path))
        with app_module.active_chats_lock:
            self.assertNotIn(session_id, app_module.active_chats)

    def test_stale_generation_charges_reconcile_from_session_evidence(self):
        expired_at = (datetime.now() - timedelta(seconds=1)).isoformat()
        self.assertTrue(
            database.reserve_generation_credits(
                self.user_id, 1, "charge-without-output", expired_at
            )[0]
        )
        self.assertEqual(1, app_module.reconcile_stale_generation_charges())
        self.assertEqual(4, database.get_user_by_id(self.user_id)["credits"])

        session_id = self._create_session(self.user_id)
        self.assertTrue(
            database.reserve_generation_credits(
                self.user_id, 1, "charge-with-output", expired_at
            )[0]
        )
        sessions = app_module.load_sessions(self.user_id)
        sessions[session_id]["messages"].append({
            "role": "assistant",
            "image": "/static/images/completed.png",
            "generation_charge_id": "charge-with-output",
        })
        app_module.save_sessions(self.user_id, sessions)

        self.assertEqual(1, app_module.reconcile_stale_generation_charges())
        self.assertEqual(3, database.get_user_by_id(self.user_id)["credits"])
        with database.get_db() as connection:
            statuses = dict(connection.execute(
                "SELECT charge_id, status FROM generation_charges"
            ).fetchall())
        self.assertEqual("refunded", statuses["charge-without-output"])
        self.assertEqual("committed", statuses["charge-with-output"])

    def test_generation_saves_final_formats_and_rebuilds_signed_parts(self):
        session_id = self._create_session(self.user_id)
        reference_buffer = io.BytesIO()
        Image.new("RGB", (2, 2), "white").save(reference_buffer, format="JPEG")
        encoded_reference = base64.b64encode(reference_buffer.getvalue()).decode("ascii")
        output_image = self._image_part("JPEG", signature=b"image-signature")
        response_parts = [
            app_module.types.Part(text="draft thought", thought=True),
            self._image_part(thought=True),
            output_image,
            app_module.types.Part(text="Final ", thought_signature=b"text-signature"),
            app_module.types.Part(text="caption"),
        ]
        fake_chat = SimpleNamespace(
            send_message=lambda contents: SimpleNamespace(parts=response_parts)
        )
        client = self._client_for(self.user_id)

        with patch.object(app_module, "ensure_client_current", return_value=True), patch.object(
            app_module, "get_or_create_chat", return_value=fake_chat
        ):
            response = client.post(
                "/api/generate",
                json=self._generate_payload(
                    session_id,
                    model="gemini-nano-banana-2.1",
                    reference_images=[f"data:image/jpeg;base64,{encoded_reference}"],
                ),
            )

        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertEqual(3, database.get_user_by_id(self.user_id)["credits"])
        self.assertEqual("medium", payload["settings"]["thinking_level"])
        self.assertEqual("Final caption", payload["text"])
        self.assertEqual(1, len(payload["reference_images"]))
        reference_filename = payload["reference_images"][0]
        self.assertTrue(reference_filename.endswith(".jpg"))
        with open(os.path.join(app_module.IMAGES_DIR, reference_filename), "rb") as image_file:
            self.assertEqual(b"\xff\xd8", image_file.read(2))
        self.assertTrue(payload["image"].endswith(".jpg"))
        self.assertTrue(payload["thumbnail"].endswith(".jpg"))
        with client.get(payload["image"]) as image_response:
            self.assertEqual("image/jpeg", image_response.mimetype)
            self.assertEqual(output_image.inline_data.data, image_response.data)
        messages = app_module.load_sessions(self.user_id)[session_id]["messages"]
        self.assertEqual([reference_filename], messages[0]["reference_images"])
        self.assertEqual(payload["image"], messages[1]["image"])
        self.assertIn("generation_charge_id", messages[1])
        public_messages = client.get(f"/api/sessions/{session_id}").get_json()["messages"]
        self.assertNotIn("generation_charge_id", public_messages[1])
        self.assertNotIn("model_parts", public_messages[1])
        history = app_module.rebuild_chat_history(self.user_id, session_id)
        model_parts = history[1].parts
        self.assertEqual("image/jpeg", model_parts[0].inline_data.mime_type)
        self.assertEqual(output_image.inline_data.data, model_parts[0].inline_data.data)
        self.assertEqual(b"image-signature", model_parts[0].thought_signature)
        self.assertEqual(["Final ", "caption"], [part.text for part in model_parts[1:]])
        self.assertEqual(b"text-signature", model_parts[1].thought_signature)

    def test_transparent_png_generation_preserves_rgba_and_creates_webp_thumbnail(self):
        session_id = self._create_session(self.user_id)
        database.update_user_credits(self.user_id, 10)  # 4 + 10 = 14 credits
        rgba_buffer = io.BytesIO()
        rgba_image = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
        rgba_image.putpixel((4, 4), (255, 128, 0, 255))
        rgba_image.save(rgba_buffer, format="PNG")
        transparent_png = app_module.types.Part(
            inline_data=app_module.types.Blob(
                data=rgba_buffer.getvalue(), mime_type="image/png"
            )
        )
        fake_chat = SimpleNamespace(
            send_message=lambda contents: SimpleNamespace(parts=[transparent_png])
        )
        client = self._client_for(self.user_id)

        with patch.object(app_module, "ensure_client_current", return_value=True), patch.object(
            app_module, "get_or_create_chat", return_value=fake_chat
        ):
            response = client.post(
                "/api/generate",
                json=self._generate_payload(
                    session_id,
                    model="gemini-nano-banana-3",
                    image_size="8K",
                ),
            )

        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertEqual(2, database.get_user_by_id(self.user_id)["credits"])
        self.assertTrue(payload["image"].endswith(".png"))
        self.assertTrue(payload["thumbnail"].endswith(".webp"))
        with client.get(payload["image"]) as image_response:
            self.assertEqual("image/png", image_response.mimetype)
            self.assertEqual(rgba_buffer.getvalue(), image_response.data)
        with client.get(payload["thumbnail"]) as thumb_response:
            self.assertEqual(200, thumb_response.status_code)
            self.assertEqual("image/webp", thumb_response.mimetype)
            with Image.open(io.BytesIO(thumb_response.data)) as thumb_img:
                self.assertEqual("WEBP", thumb_img.format)
                self.assertLess(thumb_img.convert("RGBA").getchannel("A").getextrema()[0], 255)

    def test_build_genai_client_pins_v1beta_api_version(self):
        with patch.object(app_module.genai, "Client", return_value="client") as client_cls:
            app_module._build_genai_client("google_ai", "test-api-key")
            google_options = client_cls.call_args.kwargs["http_options"]
            self.assertEqual("v1beta", google_options.api_version)
            self.assertEqual(300000, google_options.timeout)

            app_module._build_genai_client(
                "custom", "test-api-key", "https://proxy.example.test"
            )
            custom_options = client_cls.call_args.kwargs["http_options"]
            self.assertEqual("v1beta", custom_options.api_version)
            self.assertEqual(300000, custom_options.timeout)
            self.assertEqual("https://proxy.example.test", custom_options.base_url)

    def test_invalid_reference_image_is_rejected_before_charging(self):
        session_id = self._create_session(self.user_id)
        client = self._client_for(self.user_id)
        with patch.object(app_module, "ensure_client_current", return_value=True):
            response = client.post(
                "/api/generate",
                json=self._generate_payload(
                    session_id,
                    reference_images=["data:image/png;base64,bm90LWEtcmVhbC1pbWFnZQ=="],
                ),
            )

        self.assertEqual(400, response.status_code)
        self.assertEqual(4, database.get_user_by_id(self.user_id)["credits"])

    def test_invalid_thinking_level_is_rejected_before_charging(self):
        session_id = self._create_session(self.user_id)
        client = self._client_for(self.user_id)
        response = client.post(
            "/api/generate",
            json=self._generate_payload(
                session_id,
                model="gemini-3-pro-image",
                thinking_level="high",
            ),
        )

        self.assertEqual(400, response.status_code)
        self.assertEqual(4, database.get_user_by_id(self.user_id)["credits"])

    def test_legacy_session_detail_returns_normalized_thinking_level(self):
        session_id = self._create_session(self.user_id)
        sessions = app_module.load_sessions(self.user_id)
        sessions[session_id]["settings"] = {
            "aspect_ratio": "1:1",
            "image_size": "1K",
            "model": "gemini-3.1-flash-image",
        }
        app_module.save_sessions(self.user_id, sessions)

        response = self._client_for(self.user_id).get(f"/api/sessions/{session_id}")

        self.assertEqual(200, response.status_code)
        self.assertEqual("minimal", response.get_json()["settings"]["thinking_level"])

    def test_legacy_session_replays_mislabeled_jpeg_and_keeps_original_model(self):
        session_id = self._create_session(self.user_id)
        filename = "legacy.png"
        legacy_bytes = self._image_part("JPEG").inline_data.data
        with open(os.path.join(app_module.IMAGES_DIR, filename), "wb") as image_file:
            image_file.write(legacy_bytes)
        sessions = app_module.load_sessions(self.user_id)
        sessions[session_id]["settings"] = {
            "model": "gemini-3.1-flash-image", "image_size": "512", "aspect_ratio": "1:8",
        }
        sessions[session_id]["messages"] = [
            {"role": "user", "content": "Generate an image"},
            {"role": "assistant", "image": f"/static/images/{filename}",
             "thought_signature": base64.b64encode(b"old-signature").decode("ascii")},
        ]
        app_module.save_sessions(self.user_id, sessions)
        client = self._client_for(self.user_id)
        with client.get(f"/static/images/{filename}") as image_response:
            self.assertEqual("image/jpeg", image_response.mimetype)
            self.assertIn("legacy.jpg", image_response.headers["Content-Disposition"])
            self.assertEqual(legacy_bytes, image_response.data)
        history = app_module.rebuild_chat_history(self.user_id, session_id)
        self.assertEqual("image/jpeg", history[1].parts[0].inline_data.mime_type)
        self.assertEqual(b"old-signature", history[1].parts[0].thought_signature)

        unavailable = app_module.genai_errors.ClientError(
            404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "Model unavailable"}}
        )
        fake_chat = SimpleNamespace(send_message=Mock(side_effect=[
            SimpleNamespace(parts=[self._image_part()]), unavailable,
        ]))
        request = {"session_id": session_id, "prompt": "Edit the old image"}
        with patch.object(app_module, "ensure_client_current", return_value=True), patch.object(
            app_module, "get_or_create_chat", return_value=fake_chat
        ) as get_chat:
            response = client.post("/api/generate", json=request)
            failed = client.post("/api/generate", json=request)

        self.assertEqual(200, response.status_code)
        self.assertEqual("gemini-3.1-flash-image", get_chat.call_args.kwargs["model"])
        self.assertEqual("512", get_chat.call_args.kwargs["image_size"])
        self.assertEqual(404, failed.status_code)
        self.assertEqual("MODEL_NOT_FOUND", failed.get_json()["error_code"])
        self.assertEqual(3, database.get_user_by_id(self.user_id)["credits"])
        self.assertEqual(4, len(app_module.load_sessions(self.user_id)[session_id]["messages"]))

    def test_locked_thinking_level_change_is_rejected_before_charging(self):
        session_id = self._create_session(self.user_id)
        sessions = app_module.load_sessions(self.user_id)
        sessions[session_id]["settings"] = {
            "aspect_ratio": "1:1",
            "image_size": "1K",
            "model": "gemini-3.1-flash-image",
            "thinking_level": "high",
        }
        app_module.save_sessions(self.user_id, sessions)
        client = self._client_for(self.user_id)

        with patch.object(app_module, "ensure_client_current", return_value=True), patch.object(
            app_module, "get_or_create_chat"
        ) as get_chat:
            response = client.post(
                "/api/generate",
                json=self._generate_payload(
                    session_id,
                    model="gemini-3.1-flash-image",
                    thinking_level="minimal",
                ),
            )

        self.assertEqual(400, response.status_code)
        self.assertIn("新建", response.get_json()["error"])
        self.assertEqual(4, database.get_user_by_id(self.user_id)["credits"])
        get_chat.assert_not_called()

    def test_original_nano_banana_is_available_only_in_existing_sessions(self):
        session_id = self._create_session(self.user_id)
        model = "gemini-2.5-flash-image"
        payload = self._generate_payload(session_id, model=model)
        client = self._client_for(self.user_id)
        fake_chat = SimpleNamespace(
            send_message=lambda contents: SimpleNamespace(parts=[self._image_part()])
        )
        with patch.object(app_module, "ensure_client_current", return_value=True), patch.object(
            app_module, "get_or_create_chat", return_value=fake_chat
        ) as get_chat:
            response = client.post("/api/generate", json=payload)
            self.assertEqual(400, response.status_code)
            get_chat.assert_not_called()
            self.assertEqual(4, database.get_user_by_id(self.user_id)["credits"])

            sessions = app_module.load_sessions(self.user_id)
            sessions[session_id]["settings"] = {
                "model": model, "image_size": "1K", "aspect_ratio": "1:1",
            }
            app_module.save_sessions(self.user_id, sessions)
            response = client.post("/api/generate", json=payload)

        self.assertEqual(200, response.status_code)
        self.assertEqual(model, get_chat.call_args.kwargs["model"])
        self.assertEqual(model, response.get_json()["settings"]["model"])

    def test_successful_generation_persists_thinking_level(self):
        session_id = self._create_session(self.user_id)
        response_part = self._image_part()
        fake_chat = SimpleNamespace(
            send_message=lambda contents: SimpleNamespace(parts=[response_part])
        )
        client = self._client_for(self.user_id)

        with patch.object(app_module, "ensure_client_current", return_value=True), patch.object(
            app_module, "get_or_create_chat", return_value=fake_chat
        ) as get_chat:
            response = client.post(
                "/api/generate",
                json=self._generate_payload(
                    session_id,
                    model="gemini-3.1-flash-image",
                    thinking_level="high",
                ),
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual("high", response.get_json()["settings"]["thinking_level"])
        self.assertEqual(
            "high",
            app_module.load_sessions(self.user_id)[session_id]["settings"]["thinking_level"],
        )
        self.assertEqual("high", get_chat.call_args.kwargs["thinking_level"])

    def test_reference_image_parser_is_restricted_to_allowlisted_formats(self):
        reference_buffer = io.BytesIO()
        Image.new("RGB", (2, 2), "white").save(reference_buffer, format="JPEG")
        encoded_reference = base64.b64encode(reference_buffer.getvalue()).decode("ascii")
        original_open = Image.open

        with patch.object(app_module.Image, "open", wraps=original_open) as image_open:
            app_module._process_reference_images(
                [f"data:image/jpeg;base64,{encoded_reference}"],
                str(uuid.uuid4()),
                0,
            )

        self.assertEqual(app_module.PIL_ALLOWED_FORMATS, image_open.call_args.kwargs["formats"])

    def test_insecure_secret_keys_are_rejected(self):
        for value in ("your_random_secret_key_here", "too-short"):
            with self.subTest(value=value), patch.dict(os.environ, {"SECRET_KEY": value}):
                with self.assertRaises(ValueError):
                    app_module._validated_secret_key()

    def test_custom_endpoint_rejects_embedded_credentials_and_remote_http_in_production(self):
        self.assertIsNotNone(
            app_module._validate_custom_base_url("https://user:password@example.com/v1")
        )
        with patch.dict(os.environ, {"FLASK_ENV": "production"}):
            self.assertIsNotNone(
                app_module._validate_custom_base_url("http://api.example.com/v1")
            )
            self.assertIsNone(
                app_module._validate_custom_base_url("http://127.0.0.1:8045/v1")
            )

    def test_admin_must_reenter_key_when_changing_custom_endpoint(self):
        self.assertTrue(database.save_api_settings(
            "custom", "existing-api-key", "https://old.example.test/v1"
        )[0])
        client = self._client_for(self.admin_id)

        response = client.post("/api/admin/api-settings", json={
            "provider": "custom",
            "api_key": "",
            "custom_base_url": "https://new.example.test/v1",
            "default_model": "gemini-3.1-flash-image",
        })

        self.assertEqual(400, response.status_code)
        self.assertIn("重新输入 API Key", response.get_json()["error"])

    def test_admin_delete_rejection_preserves_admin_history_and_image(self):
        session_id = self._create_session(self.admin_id)
        image_path = os.path.join(app_module.IMAGES_DIR, "admin-owned.png")
        with open(image_path, "wb") as image_file:
            image_file.write(b"image")
        sessions = app_module.load_sessions(self.admin_id)
        sessions[session_id]["messages"] = [
            {"role": "assistant", "image": "/static/images/admin-owned.png"}
        ]
        app_module.save_sessions(self.admin_id, sessions)

        response = self._client_for(self.admin_id).delete(
            f"/api/admin/users/{self.admin_id}"
        )

        self.assertEqual(400, response.status_code)
        self.assertTrue(os.path.exists(app_module.get_user_sessions_file(self.admin_id)))
        self.assertTrue(os.path.exists(image_path))

    def test_media_requires_owner_or_admin(self):
        session_id = self._create_session(self.user_id)
        filename = "owned.png"
        Image.new("RGB", (2, 2)).save(os.path.join(app_module.IMAGES_DIR, filename))
        sessions = app_module.load_sessions(self.user_id)
        sessions[session_id]["messages"] = [
            {"role": "assistant", "image": f"/static/images/{filename}"}
        ]
        app_module.save_sessions(self.user_id, sessions)

        owner_response = self._client_for(self.user_id).get(f"/static/images/{filename}")
        anonymous_response = app_module.app.test_client().get(f"/static/images/{filename}")
        bypass_response = app_module.app.test_client().get(
            f"/static/images/../images/{filename}"
        )
        public_asset_response = app_module.app.test_client().get("/static/css/style.css")
        success, _, other_user_id = database.create_user(
            "other-user", "Password123", "other@example.com"
        )
        self.assertTrue(success)
        other_response = self._client_for(other_user_id).get(f"/static/images/{filename}")
        admin_response = self._client_for(self.admin_id).get(f"/static/images/{filename}")
        statuses = [
            owner_response.status_code,
            anonymous_response.status_code,
            bypass_response.status_code,
            public_asset_response.status_code,
            other_response.status_code,
            admin_response.status_code,
        ]
        for response in (
            owner_response,
            anonymous_response,
            bypass_response,
            public_asset_response,
            other_response,
            admin_response,
        ):
            response.close()

        self.assertEqual([200, 302, 404, 200, 403, 200], statuses)

    def test_unsafe_api_requests_require_valid_csrf_token(self):
        app_module.app.config["WTF_CSRF_ENABLED"] = True
        client = self._client_for(self.user_id)
        page = client.get("/")
        self.addCleanup(page.close)
        token_match = re.search(
            r'<meta name="csrf-token" content="([^"]+)">',
            page.get_data(as_text=True),
        )
        self.assertIsNotNone(token_match)

        rejected = client.post("/api/sessions")
        accepted = client.post(
            "/api/sessions",
            headers={"X-CSRFToken": token_match.group(1)},
        )
        self.addCleanup(rejected.close)
        self.addCleanup(accepted.close)

        self.assertEqual(400, rejected.status_code)
        self.assertEqual(200, accepted.status_code)

    def test_anonymous_session_probe_does_not_invalidate_login_csrf(self):
        app_module.app.config["WTF_CSRF_ENABLED"] = True
        client = app_module.app.test_client()
        page = client.get("/")
        token_match = re.search(
            r'<meta name="csrf-token" content="([^"]+)">',
            page.get_data(as_text=True),
        )
        self.assertIsNotNone(token_match)
        with client.session_transaction() as flask_session:
            session_csrf_token = flask_session.get("csrf_token")
        self.assertIsNotNone(session_csrf_token)

        unauthorized = client.get("/api/sessions")
        self.assertEqual(401, unauthorized.status_code)
        with client.session_transaction() as flask_session:
            self.assertEqual(session_csrf_token, flask_session.get("csrf_token"))

        login = client.post(
            "/api/login",
            headers={"X-CSRFToken": token_match.group(1)},
            json={"username": "admin", "password": "AdminPassword123"},
        )
        self.assertEqual(200, login.status_code)
        self.assertTrue(login.get_json()["success"])

    def test_anonymous_home_shows_full_page_without_opening_auth_dialog(self):
        client = app_module.app.test_client()

        page = client.get("/")
        models = client.get("/api/models")
        protected_sessions = client.get("/api/sessions")

        self.assertEqual(200, page.status_code)
        html = page.get_data(as_text=True)
        self.assertIn('id="promptInput"', html)
        self.assertIn('id="modelSelect"', html)
        self.assertIn('id="thinkingLevelSelect"', html)
        self.assertIn('id="btnGuestLogin"', html)
        self.assertIn('id="btnGuestRegister"', html)
        auth_tag = re.search(r'<div class="auth-modal-overlay[^>]*id="authModalOverlay"', html)
        self.assertIsNotNone(auth_tag)
        self.assertNotIn("auth-modal-show", auth_tag.group(0))
        self.assertEqual(200, models.status_code)
        self.assertEqual(401, protected_sessions.status_code)


if __name__ == "__main__":
    unittest.main()
