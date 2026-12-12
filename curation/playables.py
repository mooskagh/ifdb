from dataclasses import dataclass
from logging import getLogger
from pathlib import Path

from django.conf import settings

from curation.models import GameCuration, GameHistoryAuditLog
from games.models import URL, Game, GameTag, GameURL, URLFetch
from play.blueprint import (
    BlueprintInfo,
    Compatibility,
    check_compatibility,
    discover_blueprints,
)
from play.models import Playable

logger = getLogger("curation")

_ACTIVE_PLAYABLE_STATES = (
    Playable.State.PENDING,
    Playable.State.BUILDING,
    Playable.State.READY,
)


@dataclass(frozen=True, slots=True)
class _BlueprintMatch:
    slug: str
    display_name: str
    compatibility: Compatibility


def _resolve_filename(url: URL, url_fetch: URLFetch | None, path: Path) -> str:
    if url_fetch is not None and url_fetch.original_filename:
        return str(url_fetch.original_filename)
    latest = url.get_latest_fetch()
    if latest is not None and latest.original_filename:
        return str(latest.original_filename)
    return path.name


def _compatible_blueprints(
    discovered: list[BlueprintInfo],
    path: Path,
    game_platforms: list[str],
) -> list[_BlueprintMatch]:
    matches: list[_BlueprintMatch] = []
    for info in discovered:
        try:
            compat = check_compatibility(
                info.blueprint, path, tags=game_platforms
            )
        except Exception:
            logger.exception(
                "Blueprint compatibility check failed for %s on %s",
                info.name,
                path,
            )
            continue
        if compat:
            matches.append(
                _BlueprintMatch(
                    slug=info.name,
                    display_name=info.blueprint.get_spec().name,
                    compatibility=compat,
                )
            )
    return matches


def _flag_curation(game: Game, note_line: str) -> None:
    curation, created = GameCuration.objects.get_or_create(
        game=game,
        defaults={
            "state": GameCuration.State.NEEDS_ATTENTION,
            "note": note_line,
        },
    )
    if created:
        GameHistoryAuditLog.record_note_change(game, None, None, curation.note)
        return

    old_state = curation.state
    old_note = curation.note
    existing_lines = (old_note or "").splitlines()
    new_note = (
        old_note
        if note_line in existing_lines
        else "\n".join(filter(None, [old_note, note_line]))
    )
    curation.note = new_note

    update_fields = ["note"]
    if old_state in (
        GameCuration.State.SETTLED,
        GameCuration.State.NEEDS_ATTENTION,
    ):
        curation.state = GameCuration.State.NEEDS_ATTENTION
        update_fields.append("state")

    curation.save(update_fields=update_fields)
    GameHistoryAuditLog.record_note_change(game, None, old_note, curation.note)
    if old_state != curation.state:
        GameHistoryAuditLog.record_change(
            game,
            None,
            GameHistoryAuditLog.AuditField.STATE,
            old_state,
            curation.state,
        )


def notify_playable_candidate(
    url: URL,
    *,
    url_fetch: URLFetch | None = None,
    game_id: int | None = None,
) -> int:
    """Flag games in curation when a new file can power a playable site.

    Two cases are handled separately via settings:
    - ``PLAYABLE_NOTIFY_NEW``: the game has no active Playable yet.
    - ``PLAYABLE_NOTIFY_VERSION_UPDATE``: the game already has an active
      Playable of a matching blueprint type (possible new version).

    Returns the number of games flagged.
    """
    notify_new = bool(getattr(settings, "PLAYABLE_NOTIFY_NEW", True))
    notify_update = bool(
        getattr(settings, "PLAYABLE_NOTIFY_VERSION_UPDATE", True)
    )
    if not notify_new and not notify_update:
        return 0

    path = url.get_local_file_path(must_exist=True)
    if path is None:
        return 0

    game_urls = GameURL.objects.filter(
        url=url, category__symbolic_id="download_direct"
    ).select_related("game")
    if game_id is not None:
        game_urls = game_urls.filter(game_id=game_id)

    games_by_id: dict[int, Game] = {}
    for gu in game_urls:
        games_by_id.setdefault(gu.game_id, gu.game)
    if not games_by_id:
        return 0

    discovered = discover_blueprints()
    if not discovered:
        return 0

    filename = _resolve_filename(url, url_fetch, path)
    verb = "Загружен" if url.is_uploaded else "Скачан"
    flagged = 0

    for game in games_by_id.values():
        existing_curation = GameCuration.objects.filter(game=game).first()
        if (
            existing_curation is not None
            and existing_curation.state == GameCuration.State.ABANDONED
        ):
            continue

        existing_templates = set(
            Playable.objects.filter(
                game=game, state__in=_ACTIVE_PLAYABLE_STATES
            ).values_list("template", flat=True)
        )
        if not existing_templates and not notify_new:
            continue
        if existing_templates and not notify_update:
            continue

        game_platforms = list(
            GameTag.objects.filter(
                game=game, category__symbolic_id="platform"
            ).values_list("name", flat=True)
        )
        matches = _compatible_blueprints(discovered, path, game_platforms)
        if not matches:
            continue

        if not existing_templates:
            bp_summary = ", ".join(
                f"{m.display_name} ({m.compatibility.value})" for m in matches
            )
            note_line = (
                f"{verb} файл {filename} — можно создать сайт: {bp_summary}"
            )
        else:
            same_type = [m for m in matches if m.slug in existing_templates]
            if not same_type:
                continue
            bp_summary = ", ".join(
                f"{m.display_name} ({m.compatibility.value})"
                for m in same_type
            )
            note_line = (
                f"{verb} файл {filename} — возможно, новая версия сайта: "
                f"{bp_summary}"
            )

        _flag_curation(game, note_line)
        flagged += 1

    return flagged
