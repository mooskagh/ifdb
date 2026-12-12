import base64
import hashlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any, cast

import jwt
from cryptography.hazmat.primitives.asymmetric import ed25519
from django.conf import settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile

from core.cors import cors_playable
from curation.models import GameCuration
from curation.overrides import (
    build_initial_overrides,
    update_overrides_from_diff,
)
from curation.playables import notify_playable_candidate
from games import gameinfo
from games.models import (
    Game,
    GameRevision,
    GameURL,
    GameURLCategory,
)
from games.uploads import handle_existing_game_upload

from .auth import api_auth
from .openapi import get_openapi_spec


def _extract_canonical_text(
    request: HttpRequest,
) -> tuple[str, dict[str, Any]]:
    content_type = request.content_type or ""
    if "application/json" in content_type:
        try:
            data = json.loads(request.body)
            if not isinstance(data, dict):
                return "", {}
            return data.get("canonical_text", ""), data
        except json.JSONDecodeError:
            return "", {}
    return request.body.decode("utf-8", errors="replace"), {}


def _game_response_data(game: Game) -> dict[str, Any]:
    rev = (
        game.published_revision
        if game.state == Game.State.PUBLISHED and game.published_revision
        else GameRevision.objects.filter(game=game).order_by("-id").first()
    )
    canonical_text = rev.canonical_text if rev else ""

    return {
        "id": game.id,
        "title": game.title,
        "state": game.state.lower(),
        "revision_id": rev.id if rev else None,
        "canonical_text": canonical_text,
        "created_at": (
            game.creation_time.isoformat() if game.creation_time else None
        ),
        "updated_at": (game.edit_time.isoformat() if game.edit_time else None),
    }


@require_http_methods(["GET"])
def openapi_spec(request: HttpRequest) -> HttpResponse:
    return JsonResponse(get_openapi_spec())


@require_http_methods(["GET"])
def api_docs(request: HttpRequest) -> HttpResponse:
    html = """<!DOCTYPE html>
<html>
  <head>
    <title>IFDB API Documentation</title>
    <meta charset="utf-8"/>
    <style>body { margin: 0; padding: 0; }</style>
  </head>
  <body>
    <redoc spec-url="/api/openapi.json"></redoc>
    <script src="https://cdn.jsdelivr.net/npm/redoc@next/bundles/redoc.standalone.js"></script>
  </body>
</html>"""
    return HttpResponse(html, content_type="text/html")


@csrf_exempt
@require_http_methods(["POST"])
@api_auth(perm="games:write")
def game_create(request: HttpRequest) -> HttpResponse:
    canonical_text, payload = _extract_canonical_text(request)
    if not canonical_text.strip():
        return JsonResponse(
            {"error": "Bad Request", "detail": "Missing canonical_text"},
            status=400,
        )

    requested_state = str(payload.get("state", "draft")).lower()
    if requested_state not in {"draft", "published"}:
        return JsonResponse(
            {
                "error": "Bad Request",
                "detail": "state must be 'draft' or 'published'",
            },
            status=400,
        )

    target_state = (
        Game.State.PUBLISHED
        if requested_state == "published"
        else Game.State.DRAFT
    )

    token = getattr(request, "api_token", None)
    if (
        target_state == Game.State.PUBLISHED
        and token
        and not token.has_perm("games:publish")
    ):
        return JsonResponse(
            {
                "error": "Forbidden",
                "detail": "Publishing requires 'games:publish' scope",
            },
            status=403,
        )

    try:
        info = gameinfo.parse(canonical_text)
    except Exception as exc:
        return JsonResponse(
            {
                "error": "Bad Request",
                "detail": f"Failed to parse canonical text: {exc}",
            },
            status=400,
        )

    now = timezone.now()
    with transaction.atomic():
        game, backfilled_text = info.save(None, state=target_state)
        game.added_by = request.user
        game.save(update_fields=["added_by"])

        is_pub = target_state == Game.State.PUBLISHED
        revision = GameRevision.objects.create(
            game=game,
            created_at=now,
            created_by=request.user,
            origin=GameRevision.Origin.API,
            status=(
                GameRevision.Status.ACCEPTED
                if is_pub
                else GameRevision.Status.PROPOSED
            ),
            published_at=now if is_pub else None,
            published_by=request.user if is_pub else None,
            previous_canonical_text="" if is_pub else None,
            canonical_text=backfilled_text,
        )

        if is_pub:
            game.published_revision = revision
            game.published_revision_id = revision.pk
            game.save(update_fields=["published_revision"])

        GameCuration.objects.get_or_create(
            game=game,
            defaults={
                "include_overrides": build_initial_overrides(
                    info, is_rich_source=False
                ),
                "exclude_overrides": {},
            },
        )

    return JsonResponse(_game_response_data(game), status=201)


@csrf_exempt
@require_http_methods(["GET", "PUT", "PATCH"])
def game_detail_router(request: HttpRequest, game_id: int) -> HttpResponse:
    if request.method == "GET":
        return _game_get(request, game_id)
    return _game_update(request, game_id)


@api_auth(perm="games:read")
def _game_get(request: HttpRequest, game_id: int) -> HttpResponse:
    try:
        game = Game.objects.select_related("published_revision").get(
            pk=game_id
        )
    except Game.DoesNotExist:
        return JsonResponse(
            {"error": "Not Found", "detail": f"Game {game_id} does not exist"},
            status=404,
        )
    return JsonResponse(_game_response_data(game))


@api_auth(perm="games:write")
def _game_update(request: HttpRequest, game_id: int) -> HttpResponse:
    try:
        game = Game.objects.select_related("published_revision").get(
            pk=game_id
        )
    except Game.DoesNotExist:
        return JsonResponse(
            {"error": "Not Found", "detail": f"Game {game_id} does not exist"},
            status=404,
        )

    canonical_text, _ = _extract_canonical_text(request)
    if not canonical_text.strip():
        return JsonResponse(
            {"error": "Bad Request", "detail": "Missing canonical_text"},
            status=400,
        )

    try:
        info = gameinfo.parse(canonical_text)
    except Exception as exc:
        return JsonResponse(
            {
                "error": "Bad Request",
                "detail": f"Failed to parse canonical text: {exc}",
            },
            status=400,
        )

    now = timezone.now()
    with transaction.atomic():
        prev_rev = (
            game.published_revision
            if game.state == Game.State.PUBLISHED and game.published_revision
            else GameRevision.objects.filter(game=game).order_by("-id").first()
        )
        prev_text = prev_rev.canonical_text if prev_rev else ""

        _, backfilled_text = info.save(game)

        is_pub = game.state == Game.State.PUBLISHED
        revision = GameRevision.objects.create(
            game=game,
            created_at=now,
            created_by=request.user,
            origin=GameRevision.Origin.API,
            status=(
                GameRevision.Status.ACCEPTED
                if is_pub
                else GameRevision.Status.PROPOSED
            ),
            published_at=now if is_pub else None,
            published_by=request.user if is_pub else None,
            previous_canonical_text=prev_text,
            canonical_text=backfilled_text,
        )

        if is_pub:
            game.published_revision = revision
            game.published_revision_id = revision.pk
            game.save(update_fields=["published_revision"])

        curation, _ = GameCuration.objects.get_or_create(game=game)
        if is_pub:
            before_info = (
                gameinfo.parse(prev_text) if prev_text else gameinfo.GameInfo()
            )
            update_overrides_from_diff(curation, before_info, info)
            curation.save(
                update_fields=["include_overrides", "exclude_overrides"]
            )

    return JsonResponse(_game_response_data(game))


@csrf_exempt
@require_http_methods(["POST"])
@api_auth(perm="games:publish")
def game_publish(request: HttpRequest, game_id: int) -> HttpResponse:
    try:
        game = Game.objects.select_related("published_revision").get(
            pk=game_id
        )
    except Game.DoesNotExist:
        return JsonResponse(
            {"error": "Not Found", "detail": f"Game {game_id} does not exist"},
            status=404,
        )

    if game.state == Game.State.PUBLISHED:
        return JsonResponse({"id": game.id, "state": game.state.lower()})

    with transaction.atomic():
        latest_rev = (
            GameRevision.objects.filter(game=game).order_by("-id").first()
        )
        if latest_rev is None:
            now = timezone.now()
            info = (
                gameinfo.GameInfo.from_game(game)
                if game.published_revision_id
                else gameinfo.GameInfo(
                    name=game.title, description=game.description
                )
            )
            latest_rev = GameRevision.objects.create(
                game=game,
                created_at=now,
                created_by=request.user,
                origin=GameRevision.Origin.API,
                status=GameRevision.Status.PROPOSED,
                canonical_text=info.to_canonical(),
            )
        game.publish_revision(latest_rev, actor=request.user)

        curation, _ = GameCuration.objects.get_or_create(game=game)
        before_text = latest_rev.previous_canonical_text or ""
        before_info = (
            gameinfo.parse(before_text) if before_text else gameinfo.GameInfo()
        )
        after_info = gameinfo.parse(latest_rev.canonical_text)
        update_overrides_from_diff(curation, before_info, after_info)
        curation.save(update_fields=["include_overrides", "exclude_overrides"])

    return JsonResponse({"id": game.id, "state": game.state.lower()})


@csrf_exempt
@require_http_methods(["POST"])
@api_auth(perm="games:publish")
def game_unpublish(request: HttpRequest, game_id: int) -> HttpResponse:
    try:
        game = Game.objects.get(pk=game_id)
    except Game.DoesNotExist:
        return JsonResponse(
            {"error": "Not Found", "detail": f"Game {game_id} does not exist"},
            status=404,
        )

    if game.state == Game.State.DRAFT:
        return JsonResponse({"id": game.id, "state": game.state.lower()})

    game.state = Game.State.DRAFT
    game.edit_time = timezone.now()
    game.save(update_fields=["state", "edit_time"])

    return JsonResponse({"id": game.id, "state": game.state.lower()})


@csrf_exempt
@require_http_methods(["POST"])
@api_auth(perm="files:upload")
def file_upload(
    request: HttpRequest, game_id: int | None = None
) -> HttpResponse:
    if "file" not in request.FILES:
        return JsonResponse(
            {
                "error": "Bad Request",
                "detail": "No file provided in 'file' field",
            },
            status=400,
        )

    target_game_id = game_id or request.POST.get("game_id")
    if target_game_id is None:
        return JsonResponse(
            {
                "error": "Bad Request",
                "detail": "game_id is required",
            },
            status=400,
        )

    try:
        game = Game.objects.get(pk=int(target_game_id))
    except (ValueError, Game.DoesNotExist):
        return JsonResponse(
            {
                "error": "Not Found",
                "detail": f"Game {target_game_id} does not exist",
            },
            status=404,
        )

    uploaded = cast("UploadedFile[Any]", request.FILES["file"])
    url, stored_file, fetch = handle_existing_game_upload(
        game=game,
        uploaded_file=uploaded,
        user=request.user,
        build_absolute_uri=request.build_absolute_uri,
    )
    url_full = url.original_url

    category_slug = request.POST.get("category", "download_direct")
    description = request.POST.get("description", "").strip()

    cat, _ = GameURLCategory.objects.get_or_create(
        symbolic_id=category_slug,
        defaults={"title": category_slug, "allow_cloning": True},
    )

    with transaction.atomic():
        GameURL.objects.update_or_create(
            game=game,
            url=url,
            defaults={"category": cat, "description": description or None},
        )

        prev_rev = (
            game.published_revision
            if game.state == Game.State.PUBLISHED and game.published_revision
            else GameRevision.objects.filter(game=game).order_by("-id").first()
        )
        prev_text = prev_rev.canonical_text if prev_rev else ""

        current_info = (
            gameinfo.parse(prev_text)
            if prev_text
            else gameinfo.GameInfo(
                name=game.title, description=game.description
            )
        )
        current_info.urls.append(
            gameinfo.GameUrl(
                category=cat.symbolic_id,
                url_id=url.id,
                description=description or None,
                url=url_full,
            )
        )
        _, fresh_canonical = current_info.save(game)

        now = timezone.now()
        is_pub = game.state == Game.State.PUBLISHED
        rev = GameRevision.objects.create(
            game=game,
            created_at=now,
            created_by=request.user,
            origin=GameRevision.Origin.API,
            status=(
                GameRevision.Status.ACCEPTED
                if is_pub
                else GameRevision.Status.PROPOSED
            ),
            published_at=now if is_pub else None,
            published_by=request.user if is_pub else None,
            previous_canonical_text=prev_text,
            canonical_text=fresh_canonical,
        )
        if is_pub:
            game.published_revision = rev
            game.published_revision_id = rev.pk
            game.save(update_fields=["published_revision"])

        curation, _ = GameCuration.objects.get_or_create(game=game)
        if is_pub:
            before_info = (
                gameinfo.parse(prev_text) if prev_text else gameinfo.GameInfo()
            )
            update_overrides_from_diff(curation, before_info, current_info)
            curation.save(
                update_fields=["include_overrides", "exclude_overrides"]
            )

    try:
        notify_playable_candidate(url, url_fetch=fetch, game_id=game.id)
    except Exception:
        logging.getLogger("curation").exception(
            "Failed playable candidate notification for game %s url %s",
            game.id,
            url.id,
        )

    return JsonResponse(
        {
            "game_id": game.id,
            "url_id": url.id,
            "url": url_full,
            "filename": uploaded.name,
            "category": cat.symbolic_id,
            "description": description,
            "canonical_snippet": [cat.symbolic_id, description, url.id],
            "canonical_text": fresh_canonical,
        },
        status=201,
    )


def _sso_private_key() -> ed25519.Ed25519PrivateKey:
    key_str = settings.SSO_PRIVATE_KEY or settings.SECRET_KEY
    seed = hashlib.sha256(f"ifdb-sso-ed25519:{key_str}".encode()).digest()
    return ed25519.Ed25519PrivateKey.from_private_bytes(seed)


def _sso_kid(pub_bytes: bytes) -> str:
    digest = hashlib.sha256(pub_bytes).digest()[:8]
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@cors_playable(methods="GET")
@require_http_methods(["GET"])
@api_auth(allow_session=True)
def sso_ticket(request: HttpRequest) -> HttpResponse:
    client_id = request.GET.get("client_id", "").strip()
    if not client_id:
        return JsonResponse(
            {"error": "Bad Request", "detail": "Missing client_id"},
            status=400,
        )
    priv = _sso_private_key()
    kid = _sso_kid(priv.public_key().public_bytes_raw())
    now = int(time.time())
    token = str(
        jwt.encode(
            {
                "iss": settings.SSO_ISSUER,
                "sub": str(request.user.pk),
                "aud": client_id,
                "iat": now,
                "exp": now + 60,
            },
            priv,
            algorithm="EdDSA",
            headers={"kid": kid},
        )
    )
    return JsonResponse({"ticket": token})


@require_http_methods(["GET"])
def sso_jwks(request: HttpRequest) -> HttpResponse:
    pub_bytes = _sso_private_key().public_key().public_bytes_raw()
    x = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii")
    return JsonResponse({
        "keys": [
            {
                "kty": "OKP",
                "crv": "Ed25519",
                "kid": _sso_kid(pub_bytes),
                "use": "sig",
                "alg": "EdDSA",
                "x": x,
            }
        ]
    })
