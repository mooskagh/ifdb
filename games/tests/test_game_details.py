from copy import deepcopy
from hashlib import sha256
from io import StringIO
from typing import Any

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.db import connection
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import now

from games.game_details import GameDetailsBuilder, GameMedia, GamePerson
from games.gameinfo import Attribution, GameInfo, GameUrl, Person, Tag, parse
from games.models import (
    URL,
    Game,
    GameAuthor,
    GameComment,
    GameDescriptionAttribution,
    GameRevision,
    GameTag,
    GameURL,
    GameURLCategory,
    Personality,
    PersonalityAlias,
    StoredFile,
    URLFetch,
)
from games.tools import RenderCommentMarkdown, RenderMarkdown
from play.models import Playable


class GameDetailsContentTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        call_command("initifdb", stdout=StringIO(), stderr=StringIO())

    def _request(self) -> Any:
        request = RequestFactory().get("/game/draft/")
        request.user = AnonymousUser()
        return request

    def _counts(self) -> dict[str, int]:
        models = (
            Game,
            GameAuthor,
            GameDescriptionAttribution,
            GameTag,
            GameURL,
            Personality,
            PersonalityAlias,
            URL,
        )
        return {model.__name__: model.objects.count() for model in models}

    def test_parsed_idless_content_renders_without_persistence(self) -> None:
        canonical = """---
- name: "Draft game"
- release_date: "2024-01-02"
- personalities:
  - author:
    - "Draft author"
  - artist:
    - "Draft participant"
- tags:
  - ["tag", "Draft tag"]
- urls:
  - ["game_page", "Draft page", "https://draft.example/game"]
  - ["poster", "Draft poster", "https://draft.example/poster.png"]
- attributions:
  - "draft.example"
---
A **markdown** description.
"""
        before_rows = self._counts()
        info = parse(canonical)
        after_parse_rows = self._counts()
        original = deepcopy(info)

        with CaptureQueriesContext(connection) as queries:
            content = GameDetailsBuilder(info).GetContentDict()
            html = render_to_string(
                "games/game.html", vars(content), request=self._request()
            )

        self.assertEqual(before_rows, after_parse_rows)
        self.assertEqual(info, original)
        self.assertEqual(self._counts(), before_rows)
        self.assertFalse(
            any(
                query["sql"]
                .lstrip()
                .upper()
                .startswith(("INSERT", "UPDATE", "DELETE"))
                for query in queries.captured_queries
            )
        )
        self.assertEqual(content.title, "Draft game")
        self.assertEqual(content.description, info.description)
        self.assertIn("<strong>markdown</strong>", content.markdown)
        self.assertEqual(
            content.authors,
            [GamePerson("Draft author", None)],
        )
        self.assertEqual(
            content.participants[0].items,
            [GamePerson("Draft participant", None)],
        )
        self.assertEqual(content.metadata.tags[0].name, "draft tag")
        self.assertIsNone(content.metadata.tags[0].search_query)
        self.assertEqual(
            content.links[0].items[0].remote_url,
            "https://draft.example/game",
        )
        self.assertEqual(
            content.media,
            [
                GameMedia(
                    "img",
                    "Draft poster",
                    img="https://draft.example/poster.png",
                )
            ],
        )
        self.assertEqual(content.description_attributions, ["draft.example"])
        self.assertIn("Draft game", html)
        self.assertIn("Draft author", html)
        self.assertIn("Draft participant", html)
        self.assertIn("draft tag", html)
        self.assertIn("<strong>markdown</strong>", html)
        self.assertNotIn('class="author-link"', html)
        self.assertNotIn("game--voting-panel", html)
        self.assertNotIn("Комментарии", html)
        self.assertNotIn("Добавлено", html)

    def test_persisted_ids_enrich_without_replacing_canonical_values(
        self,
    ) -> None:
        personality = Personality.objects.create(name="Linked personality")
        alias = PersonalityAlias.objects.create(
            name="Linked alias", personality=personality
        )
        fantasy = GameTag.objects.get(symbolic_id="g_fantasy")
        page = URL.objects.create(
            original_url="https://stored.example/page",
            failing_since=now(),
            creation_date=now(),
        )
        poster = URL.objects.create(
            original_url="https://stored.example/poster.png",
            creation_date=now(),
        )
        stored_poster = StoredFile.objects.create(
            content_hash=sha256(b"poster").hexdigest(),
            storage_path="poster.png",
            file_size=10,
        )
        URLFetch.objects.create(url=poster, stored_file=stored_poster)
        attr = GameDescriptionAttribution.objects.create(name="stored.example")
        info = GameInfo(
            name="Canonical title",
            description="Canonical description",
            personalities={
                "author": [Person(alias.id, "")],
                "artist": [Person(None, "Draft artist")],
            },
            tags=[
                Tag("genre", fantasy.symbolic_id, fantasy.id, None),
                Tag("tag", None, None, "Draft tag"),
            ],
            urls=[
                GameUrl(
                    "game_page",
                    page.id,
                    "Canonical page",
                    "https://canonical.example/page",
                ),
                GameUrl(
                    "poster",
                    poster.id,
                    "Canonical poster",
                    "https://canonical.example/poster.png",
                ),
            ],
            attributions=[
                Attribution(attr.id, ""),
                Attribution(None, "draft.example"),
            ],
        )
        original = deepcopy(info)

        content = GameDetailsBuilder(info).GetContentDict()

        self.assertEqual(
            content.authors,
            [GamePerson("Linked alias", personality.id)],
        )
        self.assertEqual(
            content.participants[0].items,
            [GamePerson("Draft artist", None)],
        )
        genre = content.metadata.genres[0]
        self.assertEqual(genre.name, fantasy.name)
        self.assertIsNotNone(genre.search_query)
        self.assertEqual(content.metadata.tags[0].name, "Draft tag")
        self.assertIsNone(content.metadata.tags[0].search_query)
        page_link = content.links[0].items[0]
        self.assertEqual(page_link.description, "Canonical page")
        self.assertEqual(
            page_link.remote_url, "https://canonical.example/page"
        )
        self.assertTrue(page_link.is_link_broken)
        self.assertEqual(
            content.media[0],
            GameMedia("img", "Canonical poster", img=poster.get_local_url()),
        )
        self.assertEqual(
            content.description_attributions,
            ["draft.example", "stored.example"],
        )
        self.assertEqual(info, original)

    def test_public_page_without_published_revision_returns_500(self) -> None:
        game = Game.objects.create(
            state=Game.State.PUBLISHED,
            title="Unrevised Game",
            creation_time=now(),
        )

        response = self.client.get(reverse("show_game", args=[game.id]))

        self.assertEqual(response.status_code, 500)
        self.assertTemplateUsed(response, "games/error.html")
        self.assertContains(
            response, "У игры нет опубликованной версии.", status_code=500
        )

    def test_public_page_renders_from_published_revision(self) -> None:
        game = Game.objects.create(
            state=Game.State.PUBLISHED,
            title="Direct Game Title",
            description="Direct Game Body",
            creation_time=now(),
        )
        rev = GameRevision.objects.create(
            game=game,
            created_at=now(),
            published_at=now(),
            status=GameRevision.Status.ACCEPTED,
            origin=GameRevision.Origin.MANUAL_EDIT,
            canonical_text="""---
- name: "Revision Title"
---
Revision Body
""",
        )
        game.refresh_from_db()
        self.assertEqual(game.published_revision, rev)

        response = self.client.get(reverse("show_game", args=[game.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Revision Title")
        self.assertContains(response, "Revision Body")
        self.assertNotContains(response, "Direct Game Title")
        self.assertNotContains(response, "Direct Game Body")
        self.assertEqual(response.context["game"].id, game.id)

    def test_from_game_uses_published_revision_when_present(self) -> None:
        game = Game.objects.create(
            state=Game.State.PUBLISHED,
            title="Direct Game Title",
            description="Direct Game Body",
            creation_time=now(),
        )
        GameRevision.objects.create(
            game=game,
            created_at=now(),
            published_at=now(),
            status=GameRevision.Status.ACCEPTED,
            origin=GameRevision.Origin.MANUAL_EDIT,
            canonical_text="""---
- name: "Revision Title"
---
Revision Body
""",
        )
        game.refresh_from_db()
        info = GameInfo.from_game(game)
        self.assertEqual(info.name, "Revision Title")
        self.assertEqual(info.description, "Revision Body\n")

    def test_playable_button_on_game_page(self) -> None:
        game = Game.objects.create(
            state=Game.State.PUBLISHED,
            title="Playable Game Title",
            creation_time=now(),
        )
        cat_online = GameURLCategory.objects.get(symbolic_id="play_online")
        url_obj = URL.objects.create(
            original_url="https://example.com/play-other",
            creation_date=now(),
        )
        GameURL.objects.create(
            game=game,
            url=url_obj,
            category=cat_online,
            description="Другой онлайн",
        )
        GameRevision.objects.create(
            game=game,
            created_at=now(),
            published_at=now(),
            status=GameRevision.Status.ACCEPTED,
            origin=GameRevision.Origin.MANUAL_EDIT,
            canonical_text="""---
- name: "Playable Game Title"
- urls:
  - ["play_online", "Другой онлайн", "https://example.com/play-other"]
---
Game Description
""",
        )

        playable = Playable.objects.create(
            game=game,
            template="instead_em",
            template_version="1.0",
            slug="quest-test",
            state=Playable.State.READY,
            visible=True,
        )

        response = self.client.get(reverse("show_game", args=[game.id]))
        self.assertEqual(response.status_code, 200)
        expected_btn = f"Играть на {settings.PLAYABLE_BASE_DOMAIN}"
        expected_href = f"http://quest-test.{settings.PLAYABLE_BASE_DOMAIN}"
        self.assertContains(response, expected_btn)
        self.assertContains(response, expected_href)
        self.assertContains(response, "Другой онлайн")

        # Verify the playable button appears BEFORE other "Играть" buttons
        pos_playable = response.content.find(expected_btn.encode("utf-8"))
        pos_other = response.content.find("Другой онлайн".encode("utf-8"))
        self.assertNotEqual(pos_playable, -1)
        self.assertNotEqual(pos_other, -1)
        self.assertLess(pos_playable, pos_other)

        # Custom label overrides default "Играть на <domain>"
        playable.label = "Играть в ремейк"
        playable.save(update_fields=["label"])
        response = self.client.get(reverse("show_game", args=[game.id]))
        self.assertContains(response, "Играть в ремейк")
        self.assertNotContains(response, expected_btn)

        # Clearing label falls back to default
        playable.label = ""
        playable.save(update_fields=["label"])
        response = self.client.get(reverse("show_game", args=[game.id]))
        self.assertContains(response, expected_btn)

        # When visible is False, button should not be rendered
        playable.visible = False
        playable.save(update_fields=["visible"])
        response = self.client.get(reverse("show_game", args=[game.id]))
        self.assertNotContains(response, expected_btn)
        self.assertContains(response, "Другой онлайн")

        # When visible is True but state is not READY, no button
        playable.visible = True
        playable.state = Playable.State.BUILDING
        playable.save(update_fields=["visible", "state"])
        response = self.client.get(reverse("show_game", args=[game.id]))
        self.assertNotContains(response, expected_btn)

    def test_indented_description_renders_in_game_content_text(self) -> None:
        canonical = """---
title: Indented game
---
    First indented paragraph line.
"""
        info = parse(canonical)
        content = GameDetailsBuilder(info).GetContentDict()
        html = render_to_string(
            "games/game.html", vars(content), request=self._request()
        )
        self.assertIn('<div class="card--body game--content-text">', html)
        self.assertIn(
            "<pre><code>First indented paragraph line.\n</code></pre>", html
        )

    def test_render_markdown_preserves_urls_and_colon_lines(self) -> None:
        url = "https://rinakaraseva.gitverse.site/anna-story"
        self.assertEqual(RenderMarkdown(url), f"<p>{url}</p>")
        self.assertIn(
            url,
            RenderMarkdown(f"{url}\nSecond line"),
        )
        self.assertIn(
            "Note: this should not disappear",
            RenderMarkdown("Note: this should not disappear"),
        )

    def test_comment_with_url_renders_on_game_details_page(self) -> None:
        game = Game.objects.create(
            title="Commented game",
            state=Game.State.PUBLISHED,
            creation_time=now(),
        )
        rev = GameRevision.objects.create(
            game=game,
            created_at=now(),
            published_at=now(),
            status=GameRevision.Status.ACCEPTED,
            origin=GameRevision.Origin.MANUAL_EDIT,
            canonical_text="""---
- name: "Commented game"
---
Game Description
""",
        )
        game.published_revision = rev
        game.save(update_fields=["published_revision"])

        url_comment = "https://rinakaraseva.gitverse.site/anna-story"
        GameComment.objects.create(
            game=game,
            creation_time=now(),
            text=url_comment,
            username="irkus",
        )
        response = self.client.get(reverse("show_game", args=[game.id]))
        self.assertEqual(response.status_code, 200)
        expected_link = (
            f'<a href="{url_comment}" target="_blank" '
            'rel="nofollow noopener noreferrer">'
            f"{url_comment}</a>"
        )
        self.assertContains(response, expected_link)

    def test_render_comment_markdown_converts_urls_to_links(self) -> None:
        url = "https://rinakaraseva.gitverse.site/anna-story"
        rendered = RenderCommentMarkdown(url)
        self.assertIn(f'href="{url}"', rendered)
        self.assertIn('target="_blank"', rendered)
        self.assertIn('rel="nofollow noopener noreferrer"', rendered)

        # Trailing punctuation should be excluded from the link
        rendered_punct = RenderCommentMarkdown(f"Check {url}.")
        self.assertIn(
            f'<a href="{url}" target="_blank" '
            'rel="nofollow noopener noreferrer">'
            f"{url}</a>.",
            rendered_punct,
        )

        # Markdown links should also receive target="_blank" and nofollow
        rendered_md = RenderCommentMarkdown("[Story](https://example.com)")
        self.assertIn(
            '<a href="https://example.com" target="_blank" '
            'rel="nofollow noopener noreferrer">Story</a>',
            rendered_md,
        )

        # Internal links should remain unchanged
        rendered_internal = RenderCommentMarkdown("[About](/about)")
        self.assertEqual(
            rendered_internal, '<p><a href="/about">About</a></p>'
        )

        # Code blocks should not have links created
        rendered_code = RenderCommentMarkdown("`https://example.com`")
        self.assertEqual(
            rendered_code, "<p><code>https://example.com</code></p>"
        )
