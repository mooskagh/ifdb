from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import User
from curation.models import GameCuration
from games.draft_token import decode_draft_token, encode_draft_token
from games.models import Game, GameRevision


class DraftTokenTests(TestCase):
    def test_roundtrip_and_determinism(self) -> None:
        token = encode_draft_token(42)
        self.assertEqual(token, encode_draft_token(42))
        self.assertEqual(decode_draft_token(token), 42)
        self.assertNotIn("42", token)

    def test_invalid_and_tampered_tokens(self) -> None:
        token = encode_draft_token(123)
        flipped = ("A" if token[0] != "A" else "B") + token[1:]
        self.assertIsNone(decode_draft_token(flipped))
        self.assertIsNone(decode_draft_token(""))
        self.assertIsNone(decode_draft_token("not-a-valid-token"))
        self.assertIsNone(decode_draft_token("привет"))
        with self.assertRaises(ValueError):
            encode_draft_token(0)


class DraftViewTests(TestCase):
    def _make_game(
        self,
        title: str,
        *,
        state: str = Game.State.DRAFT,
        with_published_revision: bool = False,
        with_proposed_revision: bool = False,
        redirect_to: Game | None = None,
    ) -> Game:
        game = Game.objects.create(
            title=title,
            state=state,
            redirect_to=redirect_to,
            creation_time=timezone.now(),
        )
        canonical = f'---\n- name: "{title}"\n---\nDraft body\n'
        if with_published_revision:
            rev = GameRevision.objects.create(
                game=game,
                created_at=timezone.now(),
                origin=GameRevision.Origin.MANUAL_EDIT,
                status=GameRevision.Status.ACCEPTED,
                canonical_text=canonical,
            )
            game.published_revision = rev
            game.save(update_fields=["published_revision"])
        if with_proposed_revision:
            GameRevision.objects.create(
                game=game,
                created_at=timezone.now(),
                origin=GameRevision.Origin.MANUAL_EDIT,
                status=GameRevision.Status.PROPOSED,
                canonical_text=canonical,
            )
        return game

    def test_anonymous_can_view_draft_with_proposed_revision(self) -> None:
        game = self._make_game(
            "Secret Draft", state=Game.State.DRAFT, with_proposed_revision=True
        )
        url = reverse(
            "show_draft", kwargs={"secret": encode_draft_token(game.id)}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Secret Draft")
        self.assertContains(
            response, "Это черновик игры. Страница доступна только по ссылке."
        )
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")

    def test_draft_uses_latest_accepted_or_proposed_ignoring_rejected(
        self,
    ) -> None:
        game = self._make_game(
            "Old Accepted",
            state=Game.State.DRAFT,
            with_published_revision=True,
        )
        GameRevision.objects.create(
            game=game,
            created_at=timezone.now(),
            origin=GameRevision.Origin.MANUAL_EDIT,
            status=GameRevision.Status.PROPOSED,
            canonical_text='---\n- name: "Newer Proposed"\n---\n',
        )
        GameRevision.objects.create(
            game=game,
            created_at=timezone.now(),
            origin=GameRevision.Origin.MANUAL_EDIT,
            status=GameRevision.Status.REJECTED,
            canonical_text='---\n- name: "Newest Rejected"\n---\n',
        )
        url = reverse(
            "show_draft", kwargs={"secret": encode_draft_token(game.id)}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Newer Proposed")
        self.assertNotContains(response, "Newest Rejected")

    def test_regular_user_can_view_draft_without_vote_or_comment_controls(
        self,
    ) -> None:
        user = User.objects.create_user(
            username="reader", email="reader@example.com", password="pw"
        )
        game = self._make_game(
            "API Draft", state=Game.State.DRAFT, with_published_revision=True
        )
        self.client.force_login(user)
        url = reverse(
            "show_draft", kwargs={"secret": encode_draft_token(game.id)}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "API Draft")
        self.assertFalse(response.context["vote_perm"])
        self.assertFalse(response.context["comment_perm"])

    def test_published_game_redirects_to_show_game(self) -> None:
        game = self._make_game(
            "Live Game",
            state=Game.State.PUBLISHED,
            with_published_revision=True,
        )
        url = reverse(
            "show_draft", kwargs={"secret": encode_draft_token(game.id)}
        )
        response = self.client.get(url)
        self.assertRedirects(
            response,
            reverse("show_game", kwargs={"game_id": game.id}),
            fetch_redirect_response=False,
        )

    def test_abandoned_redirect_and_bad_secret_return_404(self) -> None:
        target = self._make_game(
            "Target", state=Game.State.PUBLISHED, with_published_revision=True
        )
        abandoned = self._make_game("Gone", state=Game.State.ABANDONED)
        redirected = self._make_game(
            "Moved", state=Game.State.REDIRECT, redirect_to=target
        )
        for secret in [
            "invalid",
            encode_draft_token(999999),
            encode_draft_token(abandoned.id),
            encode_draft_token(redirected.id),
        ]:
            response = self.client.get(
                reverse("show_draft", kwargs={"secret": secret})
            )
            self.assertEqual(response.status_code, 404)

    def test_moderation_view_links_to_draft_url(self) -> None:
        admin = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="pw"
        )
        game = self._make_game(
            "Moder Draft", state=Game.State.DRAFT, with_proposed_revision=True
        )
        GameCuration.objects.create(game=game)
        self.client.force_login(admin)
        response = self.client.get(
            reverse("curation_history_detail", kwargs={"game_id": game.id})
        )
        self.assertEqual(response.status_code, 200)
        draft_url = reverse(
            "show_draft", kwargs={"secret": encode_draft_token(game.id)}
        )
        self.assertContains(response, f'href="{draft_url}"')
