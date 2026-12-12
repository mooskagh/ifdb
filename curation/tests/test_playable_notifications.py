from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZipFile

from django.core import mail
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now

from api.models import APIToken
from core.models import User
from curation.models import GameCuration
from games.fetcher import fetch_url
from games.models import URL, Game, GameURL, GameURLCategory
from play.models import Playable


def _html_zip(body: bytes = b"<h1>Hello</h1>") -> bytes:
    buf = BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr("index.html", body)
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, data: bytes, filename: str) -> None:
        self._buf = BytesIO(data)
        self.metadata: dict[str, Any] = {
            "filename": filename,
            "content-type": "application/zip",
        }

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        self._buf.close()


class PlayableCandidateNotificationTests(TestCase):
    def setUp(self) -> None:
        self._tmpdir = TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        files_fs = FileSystemStorage(
            location=str(Path(self._tmpdir.name) / "files"), base_url="/f/"
        )
        override = override_settings(
            FILES_FS=files_fs,
            CURATION_NOTIFICATION_EMAIL="curation@example.com",
            DEFAULT_FROM_EMAIL="noreply@crem.xyz",
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            PLAYABLE_NOTIFY_NEW=True,
            PLAYABLE_NOTIFY_VERSION_UPDATE=True,
        )
        override.enable()
        self.addCleanup(override.disable)

        self.cat = GameURLCategory.objects.create(
            symbolic_id="download_direct", title="Download", allow_cloning=True
        )
        self.game = Game.objects.create(
            title="Test Game",
            creation_time=now(),
            edit_time=now(),
            state=Game.State.PUBLISHED,
        )
        self.curation = GameCuration.objects.create(
            game=self.game, state=GameCuration.State.SETTLED
        )
        self.url = URL.objects.create(
            original_url="https://example.com/game.zip", creation_date=now()
        )
        self.game_url = GameURL.objects.create(
            game=self.game, url=self.url, category=self.cat
        )

    def _fetch(self, data: bytes, filename: str) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            fetch_url(
                self.url,
                downloader=lambda _u, timeout=300: _FakeResponse(
                    data, filename
                ),
            )

    def _reset_curation(self) -> None:
        mail.outbox.clear()
        self.curation.state = GameCuration.State.SETTLED
        self.curation.note = None
        self.curation.save(update_fields=["state", "note"])

    def test_fetch_new_compatible_file_and_ignore_unchanged(self) -> None:
        self._fetch(b"not a playable archive", "readme.bin")
        self.curation.refresh_from_db()
        self.assertEqual(self.curation.state, GameCuration.State.SETTLED)
        self.assertEqual(len(mail.outbox), 0)

        data = _html_zip()
        self._fetch(data, "game.zip")
        self.curation.refresh_from_db()
        self.assertEqual(
            self.curation.state, GameCuration.State.NEEDS_ATTENTION
        )
        self.assertIn("Static files (partial)", self.curation.note or "")
        self.assertEqual(len(mail.outbox), 1)

        self._reset_curation()
        self._fetch(data, "game.zip")
        self.curation.refresh_from_db()
        self.assertEqual(self.curation.state, GameCuration.State.SETTLED)
        self.assertEqual(len(mail.outbox), 0)

    def test_existing_playable_same_vs_different_type(self) -> None:
        playable = Playable.objects.create(
            game=self.game,
            game_url=self.game_url,
            template="urqw",
            template_version="1",
            state=Playable.State.READY,
        )
        self._fetch(_html_zip(b"v1"), "extras.zip")
        self.curation.refresh_from_db()
        self.assertEqual(self.curation.state, GameCuration.State.SETTLED)

        playable.template = "static_files"
        playable.save(update_fields=["template"])
        self._fetch(_html_zip(b"v2"), "game_v2.zip")
        self.curation.refresh_from_db()
        self.assertEqual(
            self.curation.state, GameCuration.State.NEEDS_ATTENTION
        )
        self.assertIn("новая версия сайта", self.curation.note or "")
        self.assertEqual(len(mail.outbox), 1)

        self._reset_curation()
        with override_settings(PLAYABLE_NOTIFY_VERSION_UPDATE=False):
            self._fetch(_html_zip(b"v3"), "game_v3.zip")
        self.curation.refresh_from_db()
        self.assertEqual(self.curation.state, GameCuration.State.SETTLED)
        self.assertEqual(len(mail.outbox), 0)

    def test_upload_triggers_notification(self) -> None:
        user = User.objects.create_user(
            username="uploader", password="pw", email="u@example.com"
        )
        token = APIToken.objects.create(
            user=user, name="upload", permissions=["*"]
        )
        uploaded = SimpleUploadedFile(
            "webgame.zip", _html_zip(), content_type="application/zip"
        )
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                reverse("api_file_upload"),
                {
                    "file": uploaded,
                    "game_id": self.game.id,
                    "category": "download_direct",
                },
                headers={"Authorization": f"Bearer {token.key}"},
            )
        self.assertEqual(resp.status_code, 201)
        self.curation.refresh_from_db()
        self.assertEqual(
            self.curation.state, GameCuration.State.NEEDS_ATTENTION
        )
        self.assertEqual(len(mail.outbox), 1)
