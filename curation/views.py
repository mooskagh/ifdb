import copy
import json
import shutil
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from logging import getLogger
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    Avg,
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    Func,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    When,
)
from django.db.models.functions import Coalesce, TruncMonth
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import format_html, format_html_join
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.timezone import now
from django_celery_beat.models import IntervalSchedule, PeriodicTask

from core.models import BlogFeed, FeedCache
from core.tasks import fetch_feeds
from games.draft_token import encode_draft_token
from games.fetcher import FetchOutcome, fetch_url
from games.gameinfo import GameInfo, parse
from games.importer.discord import PostNewGameToDiscord
from games.models import (
    URL,
    Game,
    GameRevision,
    GameTag,
    GameURL,
    GameURLCategory,
    URLFetch,
)
from games.tasks import fetch_urls
from play.blueprint import (
    BlueprintInfo,
    BlueprintModule,
    BlueprintSpec,
    Compatibility,
    check_compatibility,
    discover_blueprints,
)
from play.caddy import configure_caddy_playable
from play.domain import (
    generate_playable_domain,
    is_domain_busy,
    is_valid_domain_slug,
)
from play.models import (
    EXTERNAL_TEMPLATE,
    Playable,
    PlaySegment,
    PlaySession,
)
from play.tasks import generate_playable

from . import openrouter
from .diff import build_diff
from .manual import _latest_applied_edit
from .manual_reconcile import (
    column_for_game,
    initial_payload,
    save_reconcile_payload,
)
from .merge import (
    contest_related_usage,
    merge_game_into_game,
)
from .models import (
    EditPipeline,
    GameCuration,
    GameHistoryAuditLog,
    GameSource,
    GameSourceFetch,
    LLMModel,
    LlmTrajectory,
    SourceDiscoveryStatus,
)
from .overrides import (
    format_overrides_for_display,
    format_overrides_yaml,
    update_overrides_from_diff,
)
from .passes.merge_sources import description_diff, merge_descriptions
from .providers import REGISTERED_PROVIDERS
from .sources import (
    Outcome,
    add_orphan_source,
    attach_source,
    attach_url_source,
    is_source_link,
    matching_sources,
)
from .tasks import (
    discover_sources,
    edit_sources,
    fetch_sources,
    import_sources,
    reconcile_sources,
)

logger = getLogger(__name__)

GROUP_WINDOW = timedelta(minutes=1)


def _version_sort_key(v: str) -> tuple[tuple[int, int | str], ...]:
    parts: list[tuple[int, int | str]] = []
    for piece in v.split("."):
        if piece.isdigit():
            parts.append((0, int(piece)))
        else:
            parts.append((1, piece))
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class BlueprintResult:
    slug: str
    display_name: str
    accepted: Compatibility | bool


@dataclass(frozen=True, slots=True)
class PlayableItem:
    slug: str
    display_name: str
    compatibility: Compatibility | bool | None
    playable: Playable | None = None
    available_versions: tuple[str, ...] = ()

    @property
    def has_compatibility(self) -> bool:
        return self.compatibility is not None


@dataclass(frozen=True, slots=True)
class PlayableFile:
    game_url: GameURL
    has_local_copy: bool
    compatibility: tuple[BlueprintResult, ...] | None
    file_missing: bool = False
    playables: tuple[Playable, ...] = ()
    items: tuple[PlayableItem, ...] = ()
    playable: Playable | None = None

    @property
    def is_compatible(self) -> bool:
        if not self.compatibility:
            return False
        return any(result.accepted for result in self.compatibility)

    @property
    def compatible_blueprint(self) -> BlueprintResult | None:
        if not self.compatibility:
            return None
        return next(
            (result for result in self.compatibility if result.accepted), None
        )

    @property
    def local_url(self) -> str | None:
        return self.game_url.get_local_url()


@dataclass(frozen=True, slots=True)
class CandidateCreateItem:
    key: int
    pair_val: str
    domain_name: str
    version: str = ""


def _build_playable_files(
    game_id: int | None, should_check_compatibility: bool
) -> list[PlayableFile]:
    if game_id is None:
        return []

    discovered: list[BlueprintInfo] = (
        discover_blueprints() if should_check_compatibility else []
    )
    blueprint_specs_with_info: list[tuple[BlueprintInfo, BlueprintSpec]] = [
        (info, info.blueprint.get_spec()) for info in discovered
    ]
    blueprint_versions_map: dict[str, tuple[str, ...]] = {
        info.name: tuple(spec.versions)
        for info, spec in blueprint_specs_with_info
    }

    direct_downloads = list(
        GameURL.objects
        .filter(game_id=game_id, category__symbolic_id="download_direct")
        .select_related("url", "category")
        .prefetch_related("url__fetches__stored_file")
        .order_by("pk")
    )
    playables_by_url: dict[int, list[Playable]] = defaultdict(list)
    for playable in Playable.objects.filter(
        game_id=game_id, game_url__isnull=False
    ).select_related("game_url"):
        if playable.game_url_id:
            playables_by_url[playable.game_url_id].append(playable)

    playable_files: list[PlayableFile] = []
    for game_url in direct_downloads:
        url = game_url.url
        has_local_copy = url.has_stored_copy()
        file_playables = tuple(playables_by_url.get(game_url.pk, []))
        items = tuple(
            PlayableItem(
                slug=p.template,
                display_name=p.template,
                compatibility=None,
                playable=p,
                available_versions=blueprint_versions_map.get(p.template)
                or ((p.template_version,) if p.template_version else ()),
            )
            for p in file_playables
        )

        playable_files.append(
            PlayableFile(
                game_url=game_url,
                has_local_copy=has_local_copy,
                compatibility=None,
                playables=file_playables,
                items=items,
                playable=file_playables[0] if file_playables else None,
            )
        )

    if not should_check_compatibility or not any(
        playable_file.has_local_copy for playable_file in playable_files
    ):
        return playable_files

    blueprint_specs: list[tuple[str, BlueprintModule, str]] = [
        (info.name, info.blueprint, spec.name)
        for info, spec in blueprint_specs_with_info
    ]
    checked_files: list[PlayableFile] = []
    for playable_file in playable_files:
        url = playable_file.game_url.url
        if not url.has_stored_copy():
            checked_files.append(playable_file)
            continue

        path = url.get_local_file_path(must_exist=True)
        if not path:
            checked_files.append(
                PlayableFile(
                    game_url=playable_file.game_url,
                    has_local_copy=playable_file.has_local_copy,
                    compatibility=None,
                    file_missing=True,
                    playables=playable_file.playables,
                    items=playable_file.items,
                    playable=playable_file.playable,
                )
            )
            continue

        game_platforms = list(
            GameTag.objects.filter(
                game__id=game_id, category__symbolic_id="platform"
            ).values_list("name", flat=True)
        )
        try:
            compatibility = tuple(
                BlueprintResult(
                    slug=slug,
                    display_name=display_name,
                    accepted=check_compatibility(
                        blueprint, path, tags=game_platforms
                    ),
                )
                for slug, blueprint, display_name in blueprint_specs
            )
        except FileNotFoundError:
            checked_files.append(
                PlayableFile(
                    game_url=playable_file.game_url,
                    has_local_copy=playable_file.has_local_copy,
                    compatibility=None,
                    file_missing=True,
                    playables=playable_file.playables,
                    items=playable_file.items,
                    playable=playable_file.playable,
                )
            )
        else:
            playables_by_template: dict[str, list[Playable]] = defaultdict(
                list
            )
            for p in playable_file.playables:
                playables_by_template[p.template].append(p)

            items_list: list[PlayableItem] = []
            used_playables: set[int] = set()
            for res in compatibility:
                matching = playables_by_template.get(res.slug, [])
                if matching:
                    for p in matching:
                        items_list.append(
                            PlayableItem(
                                slug=res.slug,
                                display_name=res.display_name,
                                compatibility=res.accepted,
                                playable=p,
                                available_versions=blueprint_versions_map.get(
                                    res.slug, ()
                                ),
                            )
                        )
                        used_playables.add(p.pk)
                else:
                    items_list.append(
                        PlayableItem(
                            slug=res.slug,
                            display_name=res.display_name,
                            compatibility=res.accepted,
                            playable=None,
                            available_versions=blueprint_versions_map.get(
                                res.slug, ()
                            ),
                        )
                    )

            for p in playable_file.playables:
                if p.pk not in used_playables:
                    items_list.append(
                        PlayableItem(
                            slug=p.template,
                            display_name=p.template,
                            compatibility=None,
                            playable=p,
                            available_versions=blueprint_versions_map.get(
                                p.template
                            )
                            or (
                                (p.template_version,)
                                if p.template_version
                                else ()
                            ),
                        )
                    )

            checked_files.append(
                PlayableFile(
                    game_url=playable_file.game_url,
                    has_local_copy=playable_file.has_local_copy,
                    compatibility=compatibility,
                    playables=playable_file.playables,
                    items=tuple(items_list),
                    playable=playable_file.playable,
                )
            )
    return checked_files


FETCH_SOURCES_TASK_NAME = "Fetch sources"
FETCH_SOURCES_TASK = "curation.tasks.fetch_sources"
DISCOVER_SOURCES_TASK_NAME = "Discover sources"
DISCOVER_SOURCES_TASK = "curation.tasks.discover_sources"
RECONCILE_SOURCES_TASK_NAME = "Reconcile sources"
RECONCILE_SOURCES_TASK = "curation.tasks.reconcile_sources"
FETCH_FEEDS_TASK_NAME = "Fetch feeds"
FETCH_FEEDS_TASK = "core.tasks.fetch_feeds"
EDIT_SOURCES_TASK_NAME = "Edit sources"
EDIT_SOURCES_TASK = "curation.tasks.edit_sources"
FETCH_URLS_TASK_NAME = "Fetch URLs"
FETCH_URLS_TASK = "games.tasks.fetch_urls"
INTERVAL_PERIODS = [
    (IntervalSchedule.MINUTES, "минут"),
    (IntervalSchedule.HOURS, "часов"),
    (IntervalSchedule.DAYS, "дней"),
]
INTERVAL_PERIOD_VALUES = {period for period, _label in INTERVAL_PERIODS}


def _display_passes(passes):
    display = []
    for item in passes:
        if isinstance(item, str):
            display.append({"name": item, "params": {}})
        elif isinstance(item, dict):
            display.append({
                "name": item.get("name", "—"),
                "params": {k: v for k, v in item.items() if k != "name"},
            })
        else:
            display.append({"name": str(item), "params": {}})
    return display


def _group_timeline(timeline):
    """Collapse consecutive same-kind entries within GROUP_WINDOW."""
    groups = []
    for entry in timeline:  # timeline is already sorted by ts
        last = groups[-1] if groups else None
        if (
            last
            and last["kind"] == entry["kind"]
            and entry["ts"] - last["ts_start"] <= GROUP_WINDOW
        ):
            last["entries"].append(entry)
            last["ts_end"] = entry["ts"]
        else:
            groups.append({
                "kind": entry["kind"],
                "color": entry["color"],
                "ts_start": entry["ts"],
                "ts_end": entry["ts"],
                "who": entry["who"],
                "entries": [entry],
            })
    return groups


# Fields editable from the detail view, mapped to their model choices.
EDITABLE_FIELDS = {
    "auto_updates": (
        GameCuration.AutoUpdate,
        GameHistoryAuditLog.AuditField.AUTO_UPDATES,
    ),
    "state": (GameCuration.State, GameHistoryAuditLog.AuditField.STATE),
}

HISTORY_STATE_SHORT = {
    GameCuration.State.SETTLED: "готово",
    GameCuration.State.SCHEDULED_FOR_UPDATE: "заплан.",
    GameCuration.State.PROCESSING: "обраб.",
    GameCuration.State.NEEDS_ATTENTION: "внимание",
    GameCuration.State.ABANDONED: "заброш.",
}
HISTORY_AUTO_SHORT = {
    GameCuration.AutoUpdate.REJECT: "откл.",
    GameCuration.AutoUpdate.PROPOSE: "предл.",
    GameCuration.AutoUpdate.ACCEPT: "авто",
}


def history_list(request):
    q = request.GET.get("q", "").strip()
    state = request.GET.get("state") or ""
    auto = request.GET.get("auto") or ""
    sort = request.GET.get("sort") or "relevance"

    pending_edits = GameRevision.objects.filter(
        game=OuterRef("game_id"), status=GameRevision.Status.PROPOSED
    ).order_by("-created_at", "-pk")
    histories = GameCuration.objects.select_related("game").annotate(
        updated=Coalesce("game__edit_time", "game__creation_time"),
        pending_edit_id=Subquery(pending_edits.values("pk")[:1]),
    )
    if q:
        histories = histories.filter(game__title__icontains=q)
    if state:
        histories = histories.filter(state=state)
    if auto:
        histories = histories.filter(auto_updates=auto)

    if sort == "updated":
        histories = histories.order_by("-updated")
    elif sort == "action":
        latest_revision_action = (
            GameRevision.objects
            .filter(game=OuterRef("game_id"))
            .annotate(action_at=Coalesce("published_at", "created_at"))
            .order_by("-action_at", "-pk")
        )
        histories = histories.annotate(
            last_action=Coalesce(
                Subquery(latest_revision_action.values("action_at")[:1]),
                "updated",
            )
        ).order_by("-last_action", "-pk")
    else:
        sort = "relevance"
        histories = histories.annotate(
            attention_rank=Case(
                When(state=GameCuration.State.NEEDS_ATTENTION, then=0),
                default=1,
                output_field=IntegerField(),
            ),
        ).order_by("attention_rank", "-updated")

    page = Paginator(histories, 500).get_page(request.GET.get("page"))
    histories = page.object_list

    for history in histories:
        history.state_short = HISTORY_STATE_SHORT.get(
            history.state, history.state
        )
        history.auto_short = HISTORY_AUTO_SHORT.get(
            history.auto_updates, history.auto_updates
        )

    return render(
        request,
        "curation/history_list.html",
        {
            "page": page,
            "histories": histories,
            "q": q,
            "state": state,
            "auto": auto,
            "sort": sort,
            "state_choices": GameCuration.State.choices,
            "auto_choices": GameCuration.AutoUpdate.choices,
        },
    )


def blueprint_list(request):
    discovered = discover_blueprints()
    blueprint_map = {info.name: info.blueprint for info in discovered}
    in_use_counts = list(
        Playable.objects
        .values("template", "template_version")
        .annotate(game_count=Count("game", distinct=True))
        .order_by("template", "template_version")
    )
    in_use_by_template: dict[str, list[dict[str, object]]] = defaultdict(list)
    distinct_templates_in_use: set[str] = set()
    distinct_versions_in_use: set[str] = set()
    template_versions_map: dict[str, list[str]] = defaultdict(list)
    for row in in_use_counts:
        t_str = str(row["template"])
        v_str = str(row["template_version"])
        in_use_by_template[t_str].append({
            "version": v_str,
            "count": int(row["game_count"]),
        })
        if t_str:
            distinct_templates_in_use.add(t_str)
        if v_str:
            distinct_versions_in_use.add(v_str)
            template_versions_map[t_str].append(v_str)

    blueprints: list[dict[str, object]] = []
    bp_spec_versions: dict[str, list[str]] = {}
    seen_slugs: set[str] = set()
    for info in discovered:
        spec = info.blueprint.get_spec()
        versions = list(spec.versions)
        bp_spec_versions[info.name] = versions
        latest_version = versions[-1] if versions else None
        available_versions = [
            {"version": v, "is_latest": (v == latest_version)}
            for v in versions
        ]
        versions_in_use = in_use_by_template.get(info.name, [])
        versions_in_use.sort(
            key=lambda item: _version_sort_key(str(item["version"]))
        )
        blueprints.append({
            "display_name": spec.name,
            "slug": info.name,
            "available_versions": available_versions,
            "versions_in_use": versions_in_use,
        })
        seen_slugs.add(info.name)

    for tmpl, in_use_list in in_use_by_template.items():
        if tmpl not in seen_slugs:
            in_use_list.sort(
                key=lambda item: _version_sort_key(str(item["version"]))
            )
            blueprints.append({
                "display_name": tmpl,
                "slug": tmpl,
                "available_versions": [],
                "versions_in_use": in_use_list,
            })
            seen_slugs.add(tmpl)

    if request.method == "POST":
        is_ajax = (
            request.headers.get("x-requested-with") == "XMLHttpRequest"
            or "application/json" in request.headers.get("accept", "")
            or request.content_type == "application/json"
        )

        json_payload: dict[str, object] | None = None
        if request.content_type == "application/json":
            try:
                raw_body = (
                    request.body.decode("utf-8")
                    if isinstance(request.body, bytes)
                    else str(request.body)
                )
                loaded = json.loads(raw_body)
                if isinstance(loaded, dict):
                    json_payload = loaded
                else:
                    return JsonResponse(
                        {
                            "success": False,
                            "error": "Некорректный JSON в теле запроса.",
                        },
                        status=400,
                    )
            except Exception:
                return JsonResponse(
                    {
                        "success": False,
                        "error": "Некорректный JSON в теле запроса.",
                    },
                    status=400,
                )

        if json_payload is not None:
            action = json_payload.get("action")
        else:
            action = request.POST.get("action")

        if action == "bulk_visibility":
            playable_ids = [
                int(pk)
                for pk in request.POST.getlist("playable_ids")
                if pk.isdigit()
            ]
            if not playable_ids:
                messages.warning(request, "Список проигрывателей пуст.")
                return redirect(request.get_full_path())
            updated_count = 0
            for playable in Playable.objects.filter(pk__in=playable_ids):
                new_visible = f"visible_{playable.pk}" in request.POST
                if playable.visible != new_visible:
                    playable.visible = new_visible
                    playable.save(update_fields=["visible", "updated"])
                    updated_count += 1
            messages.success(
                request,
                "Видимость проигрывателей обновлена "
                f"(изменено: {updated_count}).",
            )
            return redirect(request.get_full_path())

        if action in ("recreate_blueprint", "recreate_all"):
            template_slug = (
                request.POST.get("template")
                or request.POST.get("blueprint_slug")
                or ""
            ).strip()
            selected_version = request.POST.get("version", "").strip()
            if not template_slug:
                messages.error(request, "Не указан шаблон для пересоздания.")
                return redirect(request.get_full_path())

            bp = blueprint_map.get(template_slug)
            if not bp:
                messages.error(request, f"Шаблон '{template_slug}' не найден.")
                return redirect(request.get_full_path())

            spec = bp.get_spec()
            if selected_version:
                if selected_version not in spec.versions:
                    messages.error(
                        request,
                        f"Версия '{selected_version}' недопустима для "
                        f"шаблона '{template_slug}'.",
                    )
                    return redirect(request.get_full_path())
                target_version = selected_version
            else:
                target_version = spec.versions[-1] if spec.versions else ""

            playables_to_recreate = list(
                Playable.objects.filter(template=template_slug)
            )
            if not playables_to_recreate:
                messages.info(
                    request,
                    f"Нет созданных сайтов для шаблона «{spec.name}».",
                )
                return redirect(request.get_full_path())

            recreated_count = 0
            for p in playables_to_recreate:
                if p.state in (
                    Playable.State.PENDING,
                    Playable.State.BUILDING,
                ):
                    continue
                destination = Path(settings.PLAYABLE_DIR) / str(p.pk)
                if destination.exists():
                    shutil.rmtree(destination, ignore_errors=True)
                p.template_version = target_version
                p.state = Playable.State.PENDING
                p.save(update_fields=["template_version", "state", "updated"])
                generate_playable.delay(p.pk)
                recreated_count += 1

            messages.success(
                request,
                f"Запущено пересоздание всех сайтов для «{spec.name}» "
                f"(версия {target_version}): {recreated_count}.",
            )
            return redirect(request.get_full_path())

        items_to_create: list[CandidateCreateItem] = []
        is_single = False

        if json_payload is not None:
            single_val = json_payload.get("single_create")
            visible = bool(json_payload.get("visible", True))
            if single_val is not None and str(single_val).isdigit():
                is_single = True
                key = int(single_val)
                pair_val = str(
                    json_payload.get("pair")
                    or json_payload.get(f"pair_{key}")
                    or ""
                ).strip()
                domain_name = (
                    str(
                        json_payload.get("domain")
                        or json_payload.get(f"domain_{key}")
                        or ""
                    )
                    .strip()
                    .lower()
                )
                version_val = str(
                    json_payload.get("version")
                    or json_payload.get(f"version_{key}")
                    or ""
                ).strip()
                items_to_create.append(
                    CandidateCreateItem(
                        key=key,
                        pair_val=pair_val,
                        domain_name=domain_name,
                        version=version_val,
                    )
                )
            elif action == "bulk_create":
                raw_items = json_payload.get("items")
                if isinstance(raw_items, list):
                    for raw in raw_items:
                        if isinstance(raw, dict) and "game_id" in raw:
                            try:
                                key = int(raw["game_id"])
                            except (ValueError, TypeError):
                                continue
                            pair_val = str(raw.get("pair", "")).strip()
                            domain_name = (
                                str(raw.get("domain", "")).strip().lower()
                            )
                            version_val = str(raw.get("version", "")).strip()
                            items_to_create.append(
                                CandidateCreateItem(
                                    key=key,
                                    pair_val=pair_val,
                                    domain_name=domain_name,
                                    version=version_val,
                                )
                            )
                else:
                    selected_keys = [
                        int(pk)
                        for pk in json_payload.get("selected_games", [])
                        if str(pk).isdigit()
                    ]
                    for key in selected_keys:
                        pair_val = str(
                            json_payload.get(f"pair_{key}", "")
                        ).strip()
                        domain_name = (
                            str(json_payload.get(f"domain_{key}", ""))
                            .strip()
                            .lower()
                        )
                        version_val = str(
                            json_payload.get(f"version_{key}", "")
                        ).strip()
                        items_to_create.append(
                            CandidateCreateItem(
                                key=key,
                                pair_val=pair_val,
                                domain_name=domain_name,
                                version=version_val,
                            )
                        )
        else:
            single_create = request.POST.get("single_create")
            is_single = bool(single_create and single_create.isdigit())
            visible = (
                "visible" in request.POST
                if (
                    "has_visible_field" in request.POST
                    or "visible" in request.POST
                )
                else True
            )
            if is_single and single_create:
                key = int(single_create)
                pair_val = request.POST.get(f"pair_{key}", "").strip()
                domain_name = (
                    (
                        request.POST.get(f"domain_{key}", "")
                        or request.POST.get(f"domain_{key}", "")
                    )
                    .strip()
                    .lower()
                )
                version_val = (
                    request.POST.get(f"version_{key}")
                    or request.POST.get("version", "")
                ).strip()
                items_to_create.append(
                    CandidateCreateItem(
                        key=key,
                        pair_val=pair_val,
                        domain_name=domain_name,
                        version=version_val,
                    )
                )
            elif action == "bulk_create":
                selected_keys = [
                    int(pk)
                    for pk in request.POST.getlist("selected_games")
                    if pk.isdigit()
                ]
                if not selected_keys:
                    selected_keys = [
                        int(pk)
                        for pk in request.POST.getlist("selected_urls")
                        if pk.isdigit()
                    ]
                for key in selected_keys:
                    pair_val = request.POST.get(f"pair_{key}", "").strip()
                    domain_name = (
                        (
                            request.POST.get(f"domain_{key}", "")
                            or request.POST.get(f"domain_{key}", "")
                        )
                        .strip()
                        .lower()
                    )
                    version_val = request.POST.get(
                        f"version_{key}", ""
                    ).strip()
                    items_to_create.append(
                        CandidateCreateItem(
                            key=key,
                            pair_val=pair_val,
                            domain_name=domain_name,
                            version=version_val,
                        )
                    )

        if not items_to_create:
            if is_ajax:
                return JsonResponse(
                    {
                        "success": False,
                        "error": "Не выбрано ни одного элемента для создания.",
                    },
                    status=400,
                )
            messages.warning(
                request,
                "Не выбрано ни одной игры для создания проигрывателя.",
            )
            return redirect(request.get_full_path())

        gu_ids: list[int] = []
        for item in items_to_create:
            if ":" in item.pair_val:
                gu_id_str, _ = item.pair_val.split(":", 1)
                if gu_id_str.isdigit():
                    gu_ids.append(int(gu_id_str))

        prefetched_game_urls: dict[int, GameURL] = {
            gu.pk: gu
            for gu in GameURL.objects.filter(pk__in=gu_ids).select_related(
                "game", "url"
            )
        }

        all_item_keys = [item.key for item in items_to_create]
        existing_playable_game_ids: set[int] = set(
            Playable.objects.filter(
                game_id__in=all_item_keys,
                state__in=(
                    Playable.State.PENDING,
                    Playable.State.BUILDING,
                    Playable.State.READY,
                ),
            ).values_list("game_id", flat=True)
        )

        success_count = 0
        created_game_ids: list[int] = []
        errors: list[str] = []
        for item in items_to_create:
            key = item.key
            pair_val = item.pair_val
            game_url: GameURL | None = None
            blueprint_slug = ""
            if ":" in pair_val:
                gu_id_str, bp_slug = pair_val.split(":", 1)
                if gu_id_str.isdigit():
                    game_url = prefetched_game_urls.get(int(gu_id_str))
                    blueprint_slug = bp_slug.strip()

            if not game_url:
                candidate_game = Game.objects.filter(pk=key).first()
                if candidate_game:
                    for gu in (
                        GameURL.objects
                        .filter(
                            game=candidate_game,
                            category__symbolic_id="download_direct",
                        )
                        .filter(url__fetches__isnull=False)
                        .select_related("url")
                    ):
                        path = gu.url.get_local_file_path(must_exist=True)
                        if not path:
                            continue
                        candidate_platforms = [
                            t.name
                            for t in getattr(
                                candidate_game, "platform_tags", []
                            )
                        ] or [
                            t.name
                            for t in candidate_game.tags.filter(
                                category__symbolic_id="platform"
                            )
                        ]
                        for slug, bp in blueprint_map.items():
                            try:
                                if check_compatibility(
                                    bp, path, tags=candidate_platforms
                                ):
                                    game_url = gu
                                    blueprint_slug = slug
                                    break
                            except Exception:
                                continue
                        if game_url:
                            break
                else:
                    game_url = (
                        GameURL.objects
                        .filter(pk=key)
                        .select_related("game", "url")
                        .first()
                    )
                    blueprint_slug = (
                        request.POST.get(f"blueprint_{key}", "").strip()
                        if json_payload is None
                        else ""
                    )

            if not game_url:
                msg = f"Не найден файл для элемента #{key}."
                errors.append(msg)
                if not is_ajax:
                    messages.error(request, msg)
                continue

            game = game_url.game
            if game.pk in existing_playable_game_ids:
                msg = f"Для игры «{game.title}» сайт уже создан или создаётся."
                errors.append(msg)
                if not is_ajax:
                    messages.info(request, msg)
                continue

            if not blueprint_slug or blueprint_slug not in blueprint_map:
                path = game_url.url.get_local_file_path(must_exist=True)
                if path:
                    try:
                        game_platforms = [
                            t.name
                            for t in game.tags.filter(
                                category__symbolic_id="platform"
                            )
                        ]
                        for slug, bp in blueprint_map.items():
                            try:
                                if check_compatibility(
                                    bp, path, tags=game_platforms
                                ):
                                    blueprint_slug = slug
                                    break
                            except (OSError, Exception):
                                continue
                    except Exception:
                        pass
                if not blueprint_slug or blueprint_slug not in blueprint_map:
                    msg = (
                        "Не найден совместимый проигрыватель для игры "
                        f"«{game.title}»."
                    )
                    errors.append(msg)
                    if not is_ajax:
                        messages.error(request, msg)
                    continue

            bp = blueprint_map[blueprint_slug]
            spec = bp.get_spec()
            version = item.version
            if not (version and version in spec.versions):
                version = spec.versions[-1] if spec.versions else ""

            domain_name = item.domain_name
            if not domain_name and json_payload is None:
                domain_name = (
                    request.POST
                    .get(f"domain_{game_url.pk}", "")
                    .strip()
                    .lower()
                )

            slug: str | None = None
            if domain_name:
                if not is_valid_domain_slug(domain_name):
                    msg = (
                        f"Игра «{game.title}»: некорректное доменное имя "
                        f"'{domain_name}'. Используйте только строчные "
                        "латинские буквы, цифры и дефис."
                    )
                    errors.append(msg)
                    if not is_ajax:
                        messages.error(request, msg)
                    continue
                busy, reason = is_domain_busy(domain_name)
                if busy:
                    msg = (
                        f"Игра «{game.title}»: домен '{domain_name}' уже "
                        f"занят: {reason}."
                    )
                    errors.append(msg)
                    if not is_ajax:
                        messages.error(request, msg)
                    continue
                slug = domain_name

            new_playable = Playable.objects.create(
                game=game,
                game_url=game_url,
                template=blueprint_slug,
                template_version=version,
                template_config={},
                config={},
                slug=slug,
                state=Playable.State.PENDING,
                visible=visible,
            )
            generate_playable.delay(new_playable.pk)
            existing_playable_game_ids.add(game.pk)
            success_count += 1
            created_game_ids.append(game.pk)

        if is_ajax:
            if is_single and not created_game_ids:
                return JsonResponse(
                    {
                        "success": False,
                        "error": errors[0]
                        if errors
                        else "Не удалось создать сайт.",
                    },
                    status=400,
                )
            return JsonResponse({
                "success": True,
                "created_ids": created_game_ids,
                "errors": errors,
            })

        if success_count > 0:
            messages.success(
                request, f"Запущено создание проигрывателей: {success_count}."
            )
        return redirect(request.get_full_path())

    selected_template = request.GET.get("template", "").strip()
    selected_version = request.GET.get("version", "").strip()
    site_search = request.GET.get("search", "").strip()
    sort = request.GET.get("sort", "-updated").strip()
    per_page_param = request.GET.get("per_page", "100").strip().lower()

    sort_mapping: dict[str, list[str]] = {
        "-updated": ["-updated", "-created", "-pk"],
        "updated": ["updated", "created", "pk"],
        "-created": ["-created", "-updated", "-pk"],
        "created": ["created", "updated", "pk"],
        "game": ["game__title", "-updated", "-pk"],
        "-game": ["-game__title", "-updated", "-pk"],
        "site": ["slug", "-updated", "-pk"],
        "-site": ["-slug", "-updated", "-pk"],
        "template": ["template", "template_version", "-updated", "-pk"],
        "-template": ["-template", "-template_version", "-updated", "-pk"],
        "state": ["state", "-updated", "-pk"],
        "-state": ["-state", "-updated", "-pk"],
        "visible": ["-visible", "-updated", "-pk"],
        "-visible": ["visible", "-updated", "-pk"],
        "-id": ["-pk"],
        "id": ["pk"],
    }
    if sort not in sort_mapping:
        sort = "-updated"
    order_fields = sort_mapping[sort]

    playables_qs = Playable.objects.select_related("game")
    if selected_template:
        playables_qs = playables_qs.filter(template=selected_template)
    if selected_version:
        playables_qs = playables_qs.filter(template_version=selected_version)
    if site_search:
        clean_search = site_search
        base_domain_suffix = f".{settings.PLAYABLE_BASE_DOMAIN}"
        if clean_search.lower().endswith(base_domain_suffix.lower()):
            clean_search = clean_search[: -len(base_domain_suffix)].strip()
        search_filter = Q(game__title__icontains=clean_search) | Q(
            slug__icontains=clean_search
        )
        if clean_search.isdigit():
            pk_val = int(clean_search)
            search_filter |= Q(pk=pk_val) | Q(game__pk=pk_val)
        playables_qs = playables_qs.filter(search_filter)

    allowed_per_page = (50, 100, 250, 500)
    per_page: int | str
    if per_page_param == "all":
        per_page = "all"
        effective_page_size = 100000
    elif per_page_param.isdigit() and int(per_page_param) in allowed_per_page:
        per_page = int(per_page_param)
        effective_page_size = per_page
    else:
        per_page = 100
        effective_page_size = 100

    playables_paginator = Paginator(
        playables_qs.order_by(*order_fields), effective_page_size
    )
    playables_page = playables_paginator.get_page(request.GET.get("page", "1"))

    for p in playables_page:
        p_versions = bp_spec_versions.get(p.template, [])
        if not p_versions and p.template_version:
            p_versions = [p.template_version]
        p.available_versions = p_versions  # type: ignore[attr-defined]

    base_params: dict[str, str] = {}
    if selected_template:
        base_params["template"] = selected_template
    if selected_version:
        base_params["version"] = selected_version
    if site_search:
        base_params["search"] = site_search
    if per_page != 100:
        base_params["per_page"] = str(per_page)
    playables_base_query = urlencode(base_params)

    filter_templates: list[dict[str, str]] = []
    seen_template_slugs: set[str] = set()
    for bp in blueprints:
        slug_str = str(bp["slug"])
        filter_templates.append({
            "slug": slug_str,
            "display_name": f"{bp['display_name']} ({slug_str})",
        })
        seen_template_slugs.add(slug_str)

    for tmpl in sorted(distinct_templates_in_use):
        if tmpl not in seen_template_slugs:
            filter_templates.append({
                "slug": tmpl,
                "display_name": tmpl,
            })
            seen_template_slugs.add(tmpl)

    blueprint_versions: set[str] = set()
    for info in discovered:
        for v in bp_spec_versions.get(info.name, []):
            blueprint_versions.add(v)
            if v not in template_versions_map[info.name]:
                template_versions_map[info.name].append(v)

    filter_versions = sorted(
        distinct_versions_in_use | blueprint_versions,
        key=_version_sort_key,
    )

    for tmpl in template_versions_map:
        template_versions_map[tmpl].sort(key=_version_sort_key)

    def _make_col_sort(col: str, default_desc: bool) -> dict[str, str]:
        asc = col
        desc = f"-{col}"
        if sort == asc:
            return {"next_sort": desc, "indicator": "▲"}
        if sort == desc:
            return {"next_sort": asc, "indicator": "▼"}
        return {
            "next_sort": desc if default_desc else asc,
            "indicator": "",
        }

    columns_sort = {
        "id": _make_col_sort("id", default_desc=True),
        "game": _make_col_sort("game", default_desc=False),
        "site": _make_col_sort("site", default_desc=False),
        "template": _make_col_sort("template", default_desc=False),
        "state": _make_col_sort("state", default_desc=False),
        "visible": _make_col_sort("visible", default_desc=True),
        "created": _make_col_sort("created", default_desc=True),
        "updated": _make_col_sort("updated", default_desc=True),
    }

    candidate_games = Game.objects.filter(
        playable__isnull=True,
        gameurl__category__symbolic_id="download_direct",
        gameurl__url__fetches__isnull=False,
    )
    available_platforms = [
        p
        for p in (
            GameTag.objects
            .filter(
                category__symbolic_id="platform",
                game__in=candidate_games,
            )
            .values_list("name", flat=True)
            .distinct()
            .order_by("name")
        )
        if p
    ]

    scan = request.GET.get("scan") == "1"
    platform = request.GET.get("platform", "").strip()
    blueprint_filter = request.GET.get("blueprint", "").strip()
    q = request.GET.get("q", "").strip()
    candidate_page = None
    candidate_matches: list[dict[str, object]] = []

    if scan:
        candidate_qs = (
            Game.objects
            .filter(playable__isnull=True)
            .filter(
                gameurl__category__symbolic_id="download_direct",
                gameurl__url__fetches__isnull=False,
            )
            .exclude(state=Game.State.REDIRECT)
            .distinct()
            .order_by("title", "pk")
        )
        if platform:
            candidate_qs = candidate_qs.filter(
                tags__category__symbolic_id="platform",
                tags__name__iexact=platform,
            )
        if q:
            candidate_qs = candidate_qs.filter(title__icontains=q)

        candidate_paginator = Paginator(candidate_qs, 100)
        candidate_page_num = request.GET.get("candidate_page") or (
            request.GET.get("page", "1")
            if scan
            and not selected_template
            and not selected_version
            and not site_search
            else "1"
        )
        candidate_page = candidate_paginator.get_page(candidate_page_num)

        if blueprint_filter and blueprint_filter in blueprint_map:
            active_blueprints = [
                (
                    blueprint_filter,
                    blueprint_map[blueprint_filter],
                    blueprint_map[blueprint_filter].get_spec().name,
                )
            ]
        else:
            active_blueprints = [
                (info.name, info.blueprint, info.blueprint.get_spec().name)
                for info in discovered
            ]

        page_games = list(
            Game.objects
            .filter(pk__in=[g.pk for g in candidate_page])
            .prefetch_related(
                Prefetch(
                    "tags",
                    queryset=GameTag.objects.select_related("category").filter(
                        category__symbolic_id="platform"
                    ),
                    to_attr="platform_tags",
                ),
                Prefetch(
                    "gameurl_set",
                    queryset=GameURL.objects
                    .filter(
                        category__symbolic_id="download_direct",
                    )
                    .filter(url__fetches__isnull=False)
                    .select_related("url", "category")
                    .order_by("pk"),
                ),
            )
            .order_by("title", "pk")
        )

        for game in page_games:
            pairs = []
            for gu in game.gameurl_set.all():
                path = gu.url.get_local_file_path(must_exist=True)
                if not path:
                    continue
                game_platforms = [
                    t.name for t in getattr(game, "platform_tags", [])
                ]
                for b_slug, bp, b_name in active_blueprints:
                    try:
                        compat = check_compatibility(
                            bp, path, tags=game_platforms
                        )
                        if compat:
                            pairs.append({
                                "game_url": gu,
                                "blueprint_slug": b_slug,
                                "blueprint_name": b_name,
                                "compatibility": compat,
                                "available_versions": list(
                                    bp.get_spec().versions
                                ),
                            })
                    except (OSError, Exception):
                        continue

            if pairs:
                candidate_matches.append({
                    "game": game,
                    "platforms": [
                        t.name for t in getattr(game, "platform_tags", [])
                    ],
                    "pairs": pairs,
                })

    return render(
        request,
        "curation/blueprint_list.html",
        {
            "blueprints": blueprints,
            "playables": playables_page,
            "selected_template": selected_template,
            "selected_version": selected_version,
            "site_search": site_search,
            "per_page": per_page,
            "playables_base_query": playables_base_query,
            "filter_templates": filter_templates,
            "filter_versions": filter_versions,
            "template_versions_dict": dict(template_versions_map),
            "sort": sort,
            "columns_sort": columns_sort,
            "playable_base_domain": settings.PLAYABLE_BASE_DOMAIN,
            "available_platforms": available_platforms,
            "scan": scan,
            "platform": platform,
            "blueprint_filter": blueprint_filter,
            "q": q,
            "candidate_page": candidate_page,
            "candidate_matches": candidate_matches,
        },
    )


def blueprint_candidate_ids(request):
    platform = request.GET.get("platform", "").strip()
    q = request.GET.get("q", "").strip()

    candidate_qs = (
        Game.objects
        .filter(playable__isnull=True)
        .filter(
            gameurl__category__symbolic_id="download_direct",
            gameurl__url__fetches__isnull=False,
        )
        .exclude(state=Game.State.REDIRECT)
        .distinct()
        .order_by("title", "pk")
    )
    if platform:
        candidate_qs = candidate_qs.filter(
            tags__category__symbolic_id="platform",
            tags__name__iexact=platform,
        )
    if q:
        candidate_qs = candidate_qs.filter(title__icontains=q)

    game_ids = list(candidate_qs.values_list("pk", flat=True))
    return JsonResponse({"game_ids": game_ids, "total": len(game_ids)})


def blueprint_candidate_check(request, game_pk: int):
    game = (
        Game.objects
        .filter(pk=game_pk)
        .exclude(state=Game.State.REDIRECT)
        .prefetch_related(
            Prefetch(
                "tags",
                queryset=GameTag.objects.select_related("category").filter(
                    category__symbolic_id="platform"
                ),
                to_attr="platform_tags",
            ),
            Prefetch(
                "gameurl_set",
                queryset=GameURL.objects
                .filter(
                    category__symbolic_id="download_direct",
                    url__fetches__isnull=False,
                )
                .select_related("url", "category")
                .order_by("pk"),
            ),
        )
        .first()
    )
    if not game:
        return JsonResponse({"compatible": False})

    if Playable.objects.filter(
        game=game,
        state__in=(
            Playable.State.PENDING,
            Playable.State.BUILDING,
            Playable.State.READY,
        ),
    ).exists():
        return JsonResponse({"compatible": False})

    blueprint_filter = request.GET.get("blueprint", "").strip()
    discovered = discover_blueprints()
    blueprint_map = {info.name: info.blueprint for info in discovered}
    if blueprint_filter and blueprint_filter in blueprint_map:
        active_blueprints = [
            (
                blueprint_filter,
                blueprint_map[blueprint_filter],
                blueprint_map[blueprint_filter].get_spec().name,
            )
        ]
    else:
        active_blueprints = [
            (info.name, info.blueprint, info.blueprint.get_spec().name)
            for info in discovered
        ]

    pairs: list[dict[str, object]] = []
    for gu in game.gameurl_set.all():
        path = gu.url.get_local_file_path(must_exist=True)
        if not path:
            continue
        game_platforms = [
            t.name for t in getattr(game, "platform_tags", [])
        ] or [
            t.name for t in game.tags.filter(category__symbolic_id="platform")
        ]
        for b_slug, bp, b_name in active_blueprints:
            try:
                compat = check_compatibility(bp, path, tags=game_platforms)
                if compat:
                    pairs.append({
                        "game_url": gu,
                        "blueprint_slug": b_slug,
                        "blueprint_name": b_name,
                        "compatibility": compat,
                        "available_versions": list(bp.get_spec().versions),
                    })
            except (OSError, Exception):
                continue

    if not pairs:
        return JsonResponse({"compatible": False})

    item = {
        "game": game,
        "platforms": [t.name for t in getattr(game, "platform_tags", [])],
        "pairs": pairs,
    }
    row_html = render_to_string(
        "curation/_blueprint_candidate_row.html",
        {
            "item": item,
            "playable_base_domain": settings.PLAYABLE_BASE_DOMAIN,
        },
        request=request,
    )
    return JsonResponse({
        "compatible": True,
        "game_id": game.pk,
        "title": game.title,
        "html": row_html,
    })


def discovery_status(request):
    current = [
        latest
        for provider in REGISTERED_PROVIDERS
        if (
            latest := SourceDiscoveryStatus.objects
            .filter(source_type=provider.source_type)
            .order_by("-last_seen")
            .first()
        )
    ]
    history = SourceDiscoveryStatus.objects.order_by("-last_seen")[:1000]

    return render(
        request,
        "curation/discovery_status.html",
        {"current": current, "history": history},
    )


def tasks(request):
    if request.method == "POST":
        return _tasks_post(request)

    return _render_tasks(request)


def _tasks_post(request):
    action = request.POST.get("action")
    if action == "run_discover_sources":
        source_type = request.POST.get("source_type")
        types = [source_type] if source_type in _discoverable_types() else None
        discover_sources.delay(types=types)
        messages.success(
            request, "Задание на вытягивание списков игр запущено."
        )
    elif action == "run_reconcile_sources":
        reconcile_sources.delay()
        messages.success(
            request, "Задание на обработку новых источников запущено."
        )
    elif action == "run_fetch_sources":
        limit = _positive_int(request.POST.get("run_limit"), default=5)
        fetch_sources.delay(limit=limit)
        messages.success(
            request, "Задание на выкачивание источников запущено."
        )
    elif action == "run_fetch_feeds":
        limit = _positive_int(request.POST.get("run_limit"), default=5)
        fetch_feeds.delay(limit=limit)
        messages.success(request, "Задание на выкачивание форумов запущено.")
    elif action == "run_edit_sources":
        limit = _positive_int(request.POST.get("run_limit"), default=5)
        pipeline = _pipeline_from_post(request.POST)
        edit_sources.delay(limit=limit, pipeline_id=pipeline.pk)
        messages.success(request, "Задание на обработку очереди запущено.")
    elif action == "save_fetch_sources":
        limit = _positive_int(request.POST.get("periodic_limit"), default=5)
        _save_periodic_task(
            FETCH_SOURCES_TASK_NAME,
            FETCH_SOURCES_TASK,
            request.POST,
            kwargs={"limit": limit},
        )
        messages.success(
            request, "Расписание выкачивания источников сохранено."
        )
    elif action == "save_discover_sources":
        pipeline = _pipeline_from_post(request.POST)
        _save_periodic_task(
            DISCOVER_SOURCES_TASK_NAME,
            DISCOVER_SOURCES_TASK,
            request.POST,
            kwargs={
                "types": None,
                "auto_import_new": request.POST.get("auto_import_new") == "on",
                "pipeline_id": pipeline.pk,
            },
        )
        messages.success(
            request, "Расписание вытягивания списков игр сохранено."
        )
    elif action == "save_reconcile_sources":
        _save_periodic_task(
            RECONCILE_SOURCES_TASK_NAME,
            RECONCILE_SOURCES_TASK,
            request.POST,
        )
        messages.success(
            request, "Расписание обработки новых источников сохранено."
        )
    elif action == "save_fetch_feeds":
        limit = _positive_int(request.POST.get("periodic_limit"), default=5)
        _save_periodic_task(
            FETCH_FEEDS_TASK_NAME,
            FETCH_FEEDS_TASK,
            request.POST,
            kwargs={"limit": limit},
        )
        messages.success(request, "Расписание выкачивания форумов сохранено.")
    elif action == "run_fetch_urls":
        limit = _positive_int(request.POST.get("run_limit"), default=10)
        fetch_urls.delay(limit=limit)
        messages.success(
            request, "Задание на выкачивание файлов игр запущено."
        )
    elif action == "save_edit_sources":
        limit = _positive_int(request.POST.get("periodic_limit"), default=5)
        pipeline = _pipeline_from_post(request.POST)
        _save_periodic_task(
            EDIT_SOURCES_TASK_NAME,
            EDIT_SOURCES_TASK,
            request.POST,
            kwargs={"limit": limit, "pipeline_id": pipeline.pk},
        )
        messages.success(request, "Расписание обработки очереди сохранено.")
    elif action == "save_fetch_urls":
        limit = _positive_int(request.POST.get("periodic_limit"), default=10)
        _save_periodic_task(
            FETCH_URLS_TASK_NAME,
            FETCH_URLS_TASK,
            request.POST,
            kwargs={"limit": limit},
        )
        messages.success(
            request, "Расписание выкачивания файлов игр сохранено."
        )
    else:
        return HttpResponseBadRequest("Unknown action.")
    return redirect("curation_tasks")


def _render_tasks(request):
    orphan_total = GameSource.objects.filter(
        game__isnull=True, keep_orphan=False
    ).count()
    orphan_ready = (
        GameSource.objects
        .filter(
            game__isnull=True,
            keep_orphan=False,
            gamesourcefetch__isnull=False,
        )
        .distinct()
        .count()
    )
    scheduled_histories = GameCuration.objects.filter(
        state=GameCuration.State.SCHEDULED_FOR_UPDATE
    ).count()
    unattempted_urls = (
        URL.objects
        .filter(
            is_uploaded=False,
            gameurl__category__allow_cloning=True,
            last_attempt__isnull=True,
            gameurl__isnull=False,
        )
        .exclude(original_url__isnull=True)
        .exclude(original_url="")
        .distinct()
        .count()
    )
    return render(
        request,
        "curation/tasks.html",
        {
            "discoverable_types": _discoverable_type_choices(),
            "orphan_ready": orphan_ready,
            "orphan_total": orphan_total,
            "scheduled_histories": scheduled_histories,
            "unattempted_urls": unattempted_urls,
            "periods": INTERVAL_PERIODS,
            "discover_sources": _periodic_task_config(
                DISCOVER_SOURCES_TASK_NAME,
                default_every=1,
                default_period=IntervalSchedule.HOURS,
            ),
            "reconcile_sources": _periodic_task_config(
                RECONCILE_SOURCES_TASK_NAME,
                default_every=5,
                default_period=IntervalSchedule.MINUTES,
            ),
            "fetch_sources": _periodic_task_config(
                FETCH_SOURCES_TASK_NAME,
                default_every=5,
                default_period=IntervalSchedule.MINUTES,
                default_periodic_limit=5,
                default_run_limit=5,
            ),
            "fetch_feeds": _periodic_task_config(
                FETCH_FEEDS_TASK_NAME,
                default_every=1,
                default_period=IntervalSchedule.HOURS,
                default_periodic_limit=5,
                default_run_limit=5,
            ),
            "edit_sources": _periodic_task_config(
                EDIT_SOURCES_TASK_NAME,
                default_every=5,
                default_period=IntervalSchedule.MINUTES,
                default_periodic_limit=5,
                default_run_limit=5,
            ),
            "fetch_urls": _periodic_task_config(
                FETCH_URLS_TASK_NAME,
                default_every=1,
                default_period=IntervalSchedule.HOURS,
                default_periodic_limit=10,
                default_run_limit=10,
            ),
            "edit_pipelines": EditPipeline.objects.order_by("id"),
        },
    )


def _pipeline_from_post(data):
    return get_object_or_404(EditPipeline, pk=data.get("pipeline"))


def _pipelines_from_reconcile_payload(data):
    raw = data.get("pipeline_by_client_id") or {}
    if not isinstance(raw, dict):
        raise ValueError("Некорректный список обработок.")

    pipeline_ids_by_client_id = {}
    for client_id, pipeline_id in raw.items():
        if pipeline_id in (None, ""):
            continue
        try:
            pipeline_ids_by_client_id[str(client_id)] = int(pipeline_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Некорректная обработка.") from exc

    pipeline_ids = set(pipeline_ids_by_client_id.values())
    pipelines = {
        pipeline.pk: pipeline
        for pipeline in EditPipeline.objects.filter(pk__in=pipeline_ids)
    }
    if missing := pipeline_ids - set(pipelines):
        raise ValueError(f"Обработки не найдены: {sorted(missing)}.")
    return {
        client_id: pipelines[pipeline_id]
        for client_id, pipeline_id in pipeline_ids_by_client_id.items()
    }


def _discoverable_types():
    return {provider.source_type for provider in REGISTERED_PROVIDERS}


def _discoverable_type_choices():
    labels = dict(GameSource.SourceType.choices)
    return [
        (provider.source_type, labels[provider.source_type])
        for provider in REGISTERED_PROVIDERS
    ]


def _periodic_task_config(
    name,
    *,
    default_every,
    default_period,
    default_periodic_limit=None,
    default_run_limit=None,
):
    task = (
        PeriodicTask.objects
        .filter(name=name)
        .select_related("interval")
        .first()
    )
    kwargs = _task_kwargs(task)
    return {
        "enabled": task.enabled if task else False,
        "every": task.interval.every
        if task and task.interval
        else default_every,
        "period": task.interval.period
        if task and task.interval
        else default_period,
        "periodic_limit": kwargs.get("limit", default_periodic_limit),
        "run_limit": default_run_limit,
        "pipeline_id": kwargs.get("pipeline_id"),
        "auto_import_new": kwargs.get("auto_import_new", False),
    }


def _task_kwargs(task):
    if not task or not task.kwargs:
        return {}
    try:
        return json.loads(task.kwargs)
    except json.JSONDecodeError:
        return {}


def _save_periodic_task(name, task, data, kwargs=None):
    every = _positive_int(data.get("every"), default=1)
    period = data.get("period")
    if period not in INTERVAL_PERIOD_VALUES:
        period = IntervalSchedule.HOURS
    schedule, _ = IntervalSchedule.objects.get_or_create(
        every=every,
        period=period,
    )
    PeriodicTask.objects.update_or_create(
        name=name,
        defaults={
            "interval": schedule,
            "task": task,
            "args": json.dumps([]),
            "kwargs": json.dumps(kwargs or {}),
            "enabled": data.get("enabled") == "on",
        },
    )


def _positive_int(value, *, default):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def llm_trajectories(request):
    aggregates = {
        "count": Count("id"),
        "total_cost": Sum("cost"),
        "avg_cost_cents": Avg("cost") * 100,
        "avg_prompt_tokens": Avg("prompt_tokens"),
        "avg_cached_input_tokens": Avg("cached_input_tokens"),
        "avg_cache_write_tokens": Avg("cache_write_tokens"),
        "avg_completion_tokens": Avg("completion_tokens"),
    }
    months = list(
        LlmTrajectory.objects
        .annotate(month=TruncMonth("created_at"))
        .values("month")
        .annotate(**aggregates)
        .order_by("-month")
    )
    breakdowns = (
        LlmTrajectory.objects
        .annotate(month=TruncMonth("created_at"))
        .values("month", "workflow__name", "model__name")
        .annotate(**aggregates)
        .order_by("-month", "workflow__name", "model__name")
    )
    month_by_key = {month["month"]: month for month in months}
    for month in months:
        month["breakdowns"] = []
    for row in breakdowns:
        month_by_key[row["month"]]["breakdowns"].append(row)

    trajectories = (
        LlmTrajectory.objects
        .select_related("workflow", "game")
        .annotate(
            cost_cents=F("cost") * 100,
            messages_count=Func(
                F("messages"),
                function="jsonb_array_length",
                output_field=IntegerField(),
            ),
        )
        .order_by("-created_at", "-pk")
    )
    page = Paginator(trajectories, 100).get_page(request.GET.get("page"))

    return render(
        request,
        "curation/llm_trajectories.html",
        {
            "months": months,
            "page": page,
            "trajectories": page.object_list,
        },
    )


def llm_trajectory_detail(request, trajectory_id):
    trajectory = get_object_or_404(
        LlmTrajectory.objects.select_related(
            "workflow", "model", "game", "edit"
        ).annotate(cost_cents=F("cost") * 100),
        pk=trajectory_id,
    )
    return render(
        request,
        "curation/llm_trajectory_detail.html",
        {"trajectory": trajectory},
    )


def source_list(request):
    q = request.GET.get("q", "").strip()
    source_type = request.GET.get("type", "")
    state = request.GET.get("state", "")
    attached = request.GET.get("attached", "")
    sort = request.GET.get("sort") or "last_attempt"
    latest_fetch = GameSourceFetch.objects.filter(
        source=OuterRef("pk")
    ).order_by("-last_fetch", "-pk")
    sources = (
        GameSource.objects
        .select_related("game")
        .annotate(
            latest_fetch_id=Subquery(latest_fetch.values("pk")[:1]),
            latest_fetch_at=Subquery(latest_fetch.values("last_fetch")[:1]),
            latest_fetch_first_at=Subquery(
                latest_fetch.values("first_fetch")[:1]
            ),
        )
        .annotate(
            latest_fetch_is_new=Case(
                When(last_attempt=F("latest_fetch_first_at"), then=True),
                default=False,
                output_field=BooleanField(),
            )
        )
    )

    if q:
        sources = sources.filter(
            Q(url__icontains=q) | Q(game__title__icontains=q)
        )
    if source_type in GameSource.SourceType.values:
        sources = sources.filter(type=source_type)
    else:
        source_type = ""
    if state == "failed":
        sources = sources.filter(
            Q(failing_since__isnull=False) | Q(last_error__gt="")
        )
    elif state == "missing":
        sources = sources.filter(missing_since__isnull=False)
    elif state == "ok":
        sources = sources.filter(
            failing_since__isnull=True,
            missing_since__isnull=True,
        ).filter(Q(last_error__isnull=True) | Q(last_error=""))
    else:
        state = ""
    if attached == "orphan":
        sources = sources.filter(game__isnull=True)
    elif attached == "pending_orphan":
        sources = sources.filter(game__isnull=True, keep_orphan=False)
    elif attached == "attached":
        sources = sources.filter(game__isnull=False)
    else:
        attached = ""

    match sort:
        case "last_fetch":
            sources = sources.order_by(
                F("latest_fetch_at").desc(nulls_last=True), "-pk"
            )
        case "last_new_fetch":
            sources = sources.order_by(
                F("latest_fetch_first_at").desc(nulls_last=True), "-pk"
            )
        case "created":
            sources = sources.order_by(
                F("created_at").desc(nulls_last=True), "-pk"
            )
        case "url":
            sources = sources.order_by("type", "url", "pk")
        case _:
            sort = "last_attempt"
            sources = sources.order_by(
                F("last_attempt").desc(nulls_last=True), "-pk"
            )
    page = Paginator(sources, 100).get_page(request.GET.get("page"))

    return render(
        request,
        "curation/source_list.html",
        {
            "page": page,
            "sources": page.object_list,
            "q": q,
            "source_type": source_type,
            "state": state,
            "attached": attached,
            "sort": sort,
            "source_type_choices": GameSource.SourceType.choices,
        },
    )


def game_file_list(request):
    q = request.GET.get("q", "").strip()
    category_id = request.GET.get("category", "")
    state = request.GET.get("state", "")
    sort = request.GET.get("sort") or "last_attempt"
    attached = request.GET.get("attached", "yes")
    if attached not in ("yes", "no", "all"):
        attached = "yes"
    downloadable = (
        attached != "no" and request.GET.get("downloadable", "1") == "1"
    )
    versions = (
        request.GET.get("versions") or request.GET.get("version_count") or ""
    ).strip()
    if not versions and request.GET.get("multiple_versions") == "1":
        versions = ">=2"

    latest_fetch = URLFetch.objects.filter(url=OuterRef("pk")).order_by(
        "-last_fetch", "-pk"
    )
    associations = GameURL.objects.select_related("game", "category").order_by(
        "category__order", "game__title", "pk"
    )

    urls = (
        URL.objects
        .prefetch_related(Prefetch("gameurl_set", queryset=associations))
        .annotate(
            version_count=Count("fetches", distinct=True),
            latest_fetch_id=Subquery(latest_fetch.values("pk")[:1]),
            latest_fetch_at=Subquery(latest_fetch.values("last_fetch")[:1]),
            latest_fetch_first_at=Subquery(
                latest_fetch.values("first_fetch")[:1]
            ),
            latest_stored_file_path=Subquery(
                latest_fetch.values("stored_file__storage_path")[:1]
            ),
        )
        .annotate(
            latest_fetch_is_new=Case(
                When(last_attempt=F("latest_fetch_first_at"), then=True),
                default=False,
                output_field=BooleanField(),
            )
        )
    )

    if attached == "yes":
        urls = urls.filter(gameurl__isnull=False)
    elif attached == "no":
        urls = urls.filter(gameurl__isnull=True)
    if versions == "0":
        urls = urls.filter(version_count=0)
    elif versions in (">=2", "gte2", "2+", "≥2", "⩾2"):
        versions = ">=2"
        urls = urls.filter(version_count__gte=2)
    elif versions in (">=3", "gte3", "3+", "≥3", "⩾3"):
        versions = ">=3"
        urls = urls.filter(version_count__gte=3)
    else:
        versions = ""

    if q:
        matching_games = GameURL.objects.filter(url=OuterRef("pk")).filter(
            Q(game__title__icontains=q) | Q(description__icontains=q)
        )
        urls = urls.filter(
            Q(original_url__icontains=q) | Exists(matching_games)
        )
    if category_id:
        try:
            urls = urls.filter(gameurl__category_id=int(category_id))
        except (ValueError, TypeError):
            category_id = ""
    if downloadable:
        urls = urls.filter(
            is_uploaded=False, gameurl__category__allow_cloning=True
        )

    urls = urls.distinct()

    if state == "failed":
        urls = urls.filter(
            Q(failing_since__isnull=False) | Q(last_error__gt="")
        )
    elif state == "ok":
        urls = urls.filter(failing_since__isnull=True).filter(
            Q(last_error__isnull=True) | Q(last_error="")
        )
    elif state == "uploaded":
        urls = urls.filter(is_uploaded=True)
    elif state == "has_fetch":
        urls = urls.filter(latest_fetch_id__isnull=False)
    elif state == "no_attempt":
        urls = urls.filter(last_attempt__isnull=True)
    else:
        state = ""

    match sort:
        case "last_fetch":
            urls = urls.order_by(
                F("latest_fetch_at").desc(nulls_last=True), "-pk"
            )
        case "last_new_fetch":
            urls = urls.order_by(
                F("latest_fetch_first_at").desc(nulls_last=True), "-pk"
            )
        case "created":
            urls = urls.order_by("-creation_date", "-pk")
        case "url":
            category_order = GameURL.objects.filter(
                url=OuterRef("pk")
            ).order_by("category__order", "pk")
            urls = urls.annotate(
                first_category_order=Subquery(
                    category_order.values("category__order")[:1]
                )
            ).order_by("first_category_order", "original_url", "pk")
        case "game":
            first_game = GameURL.objects.filter(url=OuterRef("pk")).order_by(
                "game__title", "pk"
            )
            urls = urls.annotate(
                first_game_title=Subquery(first_game.values("game__title")[:1])
            ).order_by("first_game_title", "-pk")
        case "queue":
            urls = urls.order_by(
                F("last_attempt").asc(nulls_first=True),
                Case(
                    When(last_attempt__isnull=True, then=F("creation_date"))
                ).desc(),
                Case(When(last_attempt__isnull=True, then=F("pk"))).desc(),
                "pk",
            )
        case _:
            sort = "last_attempt"
            urls = urls.order_by(
                F("last_attempt").desc(nulls_last=True), "-pk"
            )

    page = Paginator(urls, 100).get_page(request.GET.get("page"))
    categories = GameURLCategory.objects.order_by("order", "title")

    return render(
        request,
        "curation/game_url_list.html",
        {
            "page": page,
            "urls": page.object_list,
            "q": q,
            "category_id": int(category_id) if category_id else "",
            "state": state,
            "sort": sort,
            "downloadable": downloadable,
            "attached": attached,
            "versions": versions,
            "categories": categories,
        },
    )


def game_file_detail(request, url_id):
    url = get_object_or_404(URL, pk=url_id)
    fetches = url.fetches.select_related("stored_file").order_by(
        "-last_fetch", "-pk"
    )
    game_urls = (
        GameURL.objects
        .filter(url=url)
        .select_related("game", "category")
        .order_by("category__order", "game__title", "pk")
    )

    return render(
        request,
        "curation/game_url_detail.html",
        {
            "url": url,
            "fetches": fetches,
            "game_urls": game_urls,
        },
    )


def game_file_fetch_now(request, url_id):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is supported.")

    url = get_object_or_404(URL, pk=url_id)
    if url.is_uploaded:
        messages.warning(
            request,
            "Файл загружен локально, загрузка по сети не требуется.",
        )
        return redirect("curation_game_file_detail", url_id=url.pk)

    result = fetch_url(url, timeout=30)
    if result.outcome == FetchOutcome.FAILED:
        messages.error(request, f"Ошибка загрузки: {result.error}")
    elif result.outcome == FetchOutcome.SKIPPED:
        messages.warning(request, f"Загрузка пропущена: {result.error}")
    elif result.outcome == FetchOutcome.UNCHANGED:
        messages.info(request, "Файл не изменился.")
    elif result.outcome == FetchOutcome.REUSED:
        sf_pk = result.stored_file.pk if result.stored_file else ""
        messages.success(
            request,
            f"Файл загружен (совпадает с существующим #{sf_pk}).",
        )
    elif result.outcome == FetchOutcome.CREATED:
        sf_path = result.stored_file.storage_path if result.stored_file else ""
        messages.success(
            request,
            f"Файл успешно сохранён: {sf_path}",
        )

    return redirect("curation_game_file_detail", url_id=url.pk)


def game_file_delete_fetch(
    request: HttpRequest, url_id: int, fetch_id: int
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is supported.")

    url = get_object_or_404(URL, pk=url_id)
    fetch = get_object_or_404(URLFetch, pk=fetch_id, url=url)
    fetch.delete()

    messages.success(request, f"Запись о загрузке #{fetch_id} удалена.")
    return redirect("curation_game_file_detail", url_id=url.pk)


def feed_list(request):
    q = request.GET.get("q", "").strip()
    state = request.GET.get("state", "")
    sort = request.GET.get("sort") or "last_attempt"
    latest_item = FeedCache.objects.filter(
        feed_id=OuterRef("feed_id")
    ).order_by("-date_discovered", "-pk")
    item_counts = (
        FeedCache.objects
        .filter(feed_id=OuterRef("feed_id"))
        .order_by()
        .values("feed_id")
        .annotate(count=Count("pk"))
        .values("count")
    )
    feeds = BlogFeed.objects.annotate(
        cached_count=Coalesce(
            Subquery(item_counts[:1], output_field=IntegerField()),
            0,
            output_field=IntegerField(),
        ),
        latest_item_title=Subquery(latest_item.values("title")[:1]),
        latest_item_url=Subquery(latest_item.values("url")[:1]),
        latest_item_published=Subquery(
            latest_item.values("date_published")[:1]
        ),
        latest_item_discovered=Subquery(
            latest_item.values("date_discovered")[:1]
        ),
    )

    if q:
        feeds = feeds.filter(
            Q(feed_id__icontains=q)
            | Q(title__icontains=q)
            | Q(url__icontains=q)
            | Q(rss__icontains=q)
            | Q(last_error__icontains=q)
        )
    if state == "failed":
        feeds = feeds.filter(
            Q(failing_since__isnull=False) | Q(last_error__gt="")
        )
    elif state == "disabled":
        feeds = feeds.filter(is_enabled=False)
    elif state == "ok":
        feeds = feeds.filter(
            is_enabled=True, failing_since__isnull=True
        ).filter(Q(last_error__isnull=True) | Q(last_error=""))
    else:
        state = ""

    match sort:
        case "last_success":
            feeds = feeds.order_by(
                F("last_success").desc(nulls_last=True), "feed_id"
            )
        case "failing_since":
            feeds = feeds.order_by(
                F("failing_since").desc(nulls_last=True), "feed_id"
            )
        case "latest_post":
            feeds = feeds.order_by(
                F("latest_item_discovered").desc(nulls_last=True), "feed_id"
            )
        case "count":
            feeds = feeds.order_by("-cached_count", "feed_id")
        case "title":
            feeds = feeds.order_by("title", "feed_id")
        case _:
            sort = "last_attempt"
            feeds = feeds.order_by(
                F("last_attempt").desc(nulls_last=True), "feed_id"
            )

    page = Paginator(feeds, 100).get_page(request.GET.get("page"))

    return render(
        request,
        "curation/feed_list.html",
        {
            "page": page,
            "feeds": page.object_list,
            "q": q,
            "state": state,
            "sort": sort,
        },
    )


def feed_detail(request, feed_id):
    feed = get_object_or_404(BlogFeed, feed_id=feed_id)
    posts = FeedCache.objects.filter(feed_id=feed.feed_id).order_by(
        "-date_discovered", "-pk"
    )
    page = Paginator(posts, 100).get_page(request.GET.get("page"))

    return render(
        request,
        "curation/feed_detail.html",
        {"feed": feed, "page": page, "posts": page.object_list},
    )


def source_detail(request, source_id):
    source = get_object_or_404(
        GameSource.objects.select_related("game"), pk=source_id
    )
    if request.method == "POST":
        source.keep_orphan = request.POST.get("keep_orphan") == "on"
        source.save(update_fields=["keep_orphan"])
        messages.success(request, "Настройки источника сохранены.")
        return redirect("curation_source_detail", source_id=source.pk)

    fetches = source.gamesourcefetch_set.order_by("-last_fetch", "-pk")

    return render(
        request,
        "curation/source_detail.html",
        {"source": source, "fetches": fetches},
    )


def source_fetch_now(request, source_id):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is supported.")

    source = get_object_or_404(GameSource, pk=source_id)
    fetch_sources.delay(limit=None, source_id=source.pk)
    messages.success(request, f"Источник #{source.pk} поставлен в очередь.")
    return redirect(
        request.POST.get("next") or "curation_source_detail",
        source_id=source.pk,
    )


def source_fetch_content(request, fetch_id, kind):
    fetch = get_object_or_404(GameSourceFetch, pk=fetch_id)
    if kind == "raw":
        content = fetch.raw_content
    else:
        content = fetch.canonical_text

    return HttpResponse(content, content_type="text/plain; charset=utf-8")


def history_source_add(request, game_id):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is supported.")

    game = get_object_or_404(Game, pk=game_id)
    source_id = (request.POST.get("source_id") or "").strip()
    if source_id:
        with transaction.atomic():
            source = get_object_or_404(
                GameSource.objects.select_for_update(), pk=source_id
            )
            if source.game_id is not None:
                return HttpResponseBadRequest("Source is already attached.")
            attach_source(game, source, request.user)
        return redirect("curation_history_detail", game_id=game.pk)

    url = request.POST.get("url", "").strip()
    with transaction.atomic():
        outcome, source = attach_url_source(game, url, request.user)
    if outcome == Outcome.UNKNOWN:
        messages.error(request, f"Не похоже на страницу источника: {url}")
    elif outcome == Outcome.EXISTS:
        messages.info(request, "Этот источник уже присоединён к игре.")
    elif outcome == Outcome.TAKEN:
        assert source is not None
        messages.error(
            request,
            format_html(
                'Это уже источник <a href="{}">игры #{}</a> — '
                '<a href="{}">объединить</a>?',
                reverse("curation_history_detail", args=[source.game_id]),
                source.game_id,
                reverse("curation_history_reconcile", args=[game.pk]),
            ),
        )
    return redirect("curation_history_detail", game_id=game.pk)


def sources_add(request):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is supported.")

    created, existing, unknown = [], [], []
    for url in dict.fromkeys(request.POST.get("urls", "").split()):
        outcome, source = add_orphan_source(url)
        if outcome == Outcome.UNKNOWN:
            unknown.append(url)
        elif outcome == Outcome.CREATED:
            created.append(source)
        else:
            existing.append(source)

    if created and request.POST.get("import") == "on":
        import_sources.delay([s.pk for s in created])
    messages.success(
        request,
        format_html(
            "Создано: {}, уже были: {}{}",
            len(created),
            len(existing),
            format_html_join(
                "",
                ' <a href="{}">#{}</a>',
                (
                    (reverse("curation_source_detail", args=[s.pk]), s.pk)
                    for s in existing
                ),
            ),
        ),
    )
    if unknown:
        messages.error(request, "Не распознаны: " + ", ".join(unknown))
    return redirect("curation_source_list")


def _detach_source(game, source, user, *, keep_orphan=False):
    GameHistoryAuditLog.record_source(
        game,
        user,
        GameHistoryAuditLog.AuditKind.SOURCE_DETACHED,
        source,
    )
    source.game = None
    source.keep_orphan = keep_orphan
    source.save(update_fields=["game", "keep_orphan"])


def history_sources_fetch_now(request, game_id):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is supported.")

    game = get_object_or_404(Game, pk=game_id)
    source_ids = list(
        GameSource.objects.filter(game=game).values_list("pk", flat=True)
    )
    for source_id in source_ids:
        fetch_sources.delay(limit=None, source_id=source_id)
    messages.success(
        request, f"Источники поставлены в очередь: {len(source_ids)}."
    )
    return redirect("curation_history_detail", game_id=game.pk)


# LLMModel fields synced from OpenRouter, compared to skip unchanged rows.
LLM_SYNC_FIELDS = [
    "context_length",
    "input_cost",
    "cached_input_cost",
    "cache_write_cost",
    "output_cost",
]


def llm_models(request):
    if request.method == "POST":
        return _llm_models_post(request)

    available = [openrouter.model_fields(e) for e in openrouter.fetch_models()]
    installed = list(LLMModel.objects.order_by("name"))
    installed_names = {model.name for model in installed}

    return render(
        request,
        "curation/llm_models.html",
        {
            "installed": installed,
            "available": available,
            "installed_names": installed_names,
        },
    )


def _llm_models_post(request):
    action = request.POST.get("action")
    fields_by_name = {
        entry["id"]: openrouter.model_fields(entry)
        for entry in openrouter.fetch_models()
    }

    if action == "update_all":
        for model in LLMModel.objects.all():
            fields = fields_by_name.get(model.name)
            if not fields or all(
                getattr(model, f) == fields[f] for f in LLM_SYNC_FIELDS
            ):
                continue
            for f in LLM_SYNC_FIELDS:
                setattr(model, f, fields[f])
            model.updated_at = now()
            model.save()
    elif action == "add":
        fields = fields_by_name.get(request.POST.get("name"))
        if fields:
            LLMModel.objects.create(**fields, updated_at=now())
    else:
        return HttpResponseBadRequest("Unknown action.")

    return redirect("curation_llm_models")


def history_source_detach(request, game_id, source_id):
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST is supported.")

    with transaction.atomic():
        game = get_object_or_404(Game, pk=game_id)
        source = get_object_or_404(
            GameSource.objects.select_for_update(),
            pk=source_id,
            game=game,
        )
        _detach_source(
            game,
            source,
            request.user,
            keep_orphan=request.POST.get("keep_orphan") == "on",
        )

    return redirect("curation_history_detail", game_id=game.pk)


def _sources_by_ids(ids):
    sources = GameSource.objects.filter(id__in=ids).select_related("game")
    by_id = {source.id: source for source in sources}
    return [by_id[id_] for id_ in ids if id_ in by_id]


def _source_clusters(clusters):
    return [_sources_by_ids(cluster) for cluster in clusters]


def discovery_detail(request, status_id):
    status = get_object_or_404(SourceDiscoveryStatus, pk=status_id)
    panels = [
        {
            "id": "new",
            "title": "Новые источники",
            "color": "green",
            "sources": _sources_by_ids(status.new_ids),
            "empty": "Новых источников нет.",
        },
        {
            "id": "newly-missing",
            "title": "Пропавшие",
            "color": "red",
            "sources": _sources_by_ids(status.newly_missing_ids),
            "empty": "Пропавших источников нет.",
        },
        {
            "id": "absent",
            "title": "Отсутствующие",
            "color": "yellow",
            "sources": _sources_by_ids(status.absent_ids),
            "empty": "Отсутствующих источников нет.",
        },
        {
            "id": "unused",
            "title": "Неиспользуемые",
            "color": "brown",
            "sources": _sources_by_ids(status.unused_ids),
            "empty": "Неиспользуемых источников нет.",
        },
        {
            "id": "existing",
            "title": "Существующие",
            "color": "purple",
            "sources": _sources_by_ids(status.existing_ids),
            "empty": "Существующих источников нет.",
        },
    ]

    return render(
        request,
        "curation/discovery_detail.html",
        {
            "status": status,
            "panels": panels,
            "duplicate_clusters": _source_clusters(
                status.duplicate_id_clusters
            ),
        },
    )


def history_detail(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    curation, _ = GameCuration.objects.get_or_create(game=game)
    sources = list(GameSource.objects.filter(game=game))
    for source in sources:
        source.shared_with = sorted({
            s.game_id
            for s in (matching_sources(source.url) or [])
            if s.game_id not in (None, game.pk)
        })
    check_compatibility = request.GET.get("check_compatibility") == "1"
    playable_files = _build_playable_files(game.pk, check_compatibility)

    timeline = []
    for source in sources:
        if source.created_at:
            timeline.append({
                "ts": source.created_at,
                "kind": "source",
                "color": "brown",
                "obj": source,
                "who": None,
            })

    fetches = GameSourceFetch.objects.filter(source__game=game).select_related(
        "source"
    )
    for fetch in fetches:
        timeline.append({
            "ts": fetch.first_fetch,
            "kind": "fetch",
            "color": "salad",
            "obj": fetch,
            "who": None,
            "label": "Новая версия у источника",
        })

    edits = list(
        GameRevision.objects
        .filter(game=game)
        .select_related("created_by", "published_by")
        .prefetch_related(
            Prefetch(
                "llmtrajectory_set",
                queryset=LlmTrajectory.objects.select_related(
                    "workflow", "model"
                ).order_by("created_at", "pk"),
                to_attr="llm_trajectories",
            )
        )
    )
    for edit in edits:
        edit.display_passes = _display_passes(edit.passes)
        timeline.append({
            "ts": edit.published_at or edit.created_at,
            "kind": "edit",
            "color": "green",
            "obj": edit,
            "who": edit.created_by,
        })

    for trajectory in LlmTrajectory.objects.filter(
        game=game, edit__isnull=True
    ).select_related("workflow", "model"):
        timeline.append({
            "ts": trajectory.created_at,
            "kind": "orphan_trajectory",
            "color": "green",
            "obj": trajectory,
            "who": None,
        })

    for log in GameHistoryAuditLog.objects.filter(game=game).select_related(
        "actor"
    ):
        timeline.append({
            "ts": log.created_at,
            "kind": "audit",
            "color": "yellow",
            "obj": log,
            "who": log.actor,
        })

    timeline.sort(key=lambda e: e["ts"])

    return render(
        request,
        "curation/history_detail.html",
        {
            "history": curation,
            "curation": curation,
            "game": game,
            "draft_url": (
                reverse(
                    "show_draft",
                    kwargs={"secret": encode_draft_token(game.pk)},
                )
                if game.state == Game.State.DRAFT
                else None
            ),
            "sources": sources,
            "link_source_candidates": _link_source_candidates(game),
            "playable_files": playable_files,
            "external_playables": list(
                Playable.objects.filter(
                    game_id=game.pk, template=EXTERNAL_TEMPLATE
                ).order_by("pk")
            ),
            "check_compatibility": check_compatibility,
            "timeline": timeline,
            "groups": _group_timeline(timeline),
            "auto_choices": GameCuration.AutoUpdate.choices,
            "state_choices": GameCuration.State.choices,
            "proposed_edit_status": GameRevision.Status.PROPOSED,
            "edit_pipelines": EditPipeline.objects.order_by("id"),
            "playable_base_domain": settings.PLAYABLE_BASE_DOMAIN,
            "include_overrides_display": format_overrides_for_display(
                curation.include_overrides
            ),
            "exclude_overrides_display": format_overrides_for_display(
                curation.exclude_overrides
            ),
            "include_overrides_yaml": format_overrides_yaml(
                curation.include_overrides
            ),
            "exclude_overrides_yaml": format_overrides_yaml(
                curation.exclude_overrides
            ),
        },
    )


def _link_source_candidates(game):
    """Game links that look like sources but aren't sources of this game."""
    candidates = {}
    for gu in game.gameurl_set.select_related("url", "category"):
        url = gu.url.original_url
        if url in candidates or not is_source_link(
            gu.category.symbolic_id, url
        ):
            continue
        matches = matching_sources(url) or []
        if any(s.game_id == game.pk for s in matches):
            continue
        candidates[url] = {
            "url": url,
            "taken": next((s for s in matches if s.game_id), None),
        }
    return list(candidates.values())


def history_run_edit(request, game_id):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required.")
    curation = get_object_or_404(GameCuration, pk=game_id)
    if curation.state == GameCuration.State.ABANDONED:
        messages.error(request, "Заброшенную админку нельзя обрабатывать.")
        return redirect("curation_history_detail", game_id=curation.pk)
    pipeline = _pipeline_from_post(request.POST)
    edit_sources.delay(
        game_id=curation.pk, pipeline_id=pipeline.pk, force=True
    )
    messages.success(request, "Задание на обработку админки запущено.")
    return redirect("curation_history_detail", game_id=curation.pk)


def history_playable_create(request, game_id: int):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required.")

    game = get_object_or_404(Game, pk=game_id)
    game_url_id = request.POST.get("game_url_id")
    game_url = get_object_or_404(GameURL, pk=game_url_id, game=game)

    blueprint_slug = request.POST.get("blueprint_slug")
    playable_filter = {"game_url": game_url}
    if blueprint_slug:
        playable_filter["template"] = blueprint_slug
    playable = (
        Playable.objects.filter(**playable_filter).order_by("-pk").first()
    )
    redirect_url = (
        f"{reverse('curation_history_detail', args=[game.pk])}"
        "?check_compatibility=1"
    )

    if playable and playable.state in (
        Playable.State.PENDING,
        Playable.State.BUILDING,
    ):
        messages.info(request, "Сайт для этого файла уже создаётся.")
        return redirect(redirect_url)

    blueprints = {b.name: b.blueprint for b in discover_blueprints()}

    if not blueprint_slug or blueprint_slug not in blueprints:
        path = game_url.url.get_local_file_path(must_exist=True)
        if not path:
            messages.error(request, "Локальная копия файла отсутствует.")
            return redirect(redirect_url)
        game_platforms = [
            t.name
            for t in game_url.game.tags.filter(
                category__symbolic_id="platform"
            )
        ]
        for slug, bp in blueprints.items():
            if check_compatibility(bp, path, tags=game_platforms):
                blueprint_slug = slug
                break
        else:
            messages.error(
                request, "Не найден совместимый проигрыватель для этого файла."
            )
            return redirect(redirect_url)

    blueprint = blueprints[blueprint_slug]
    spec = blueprint.get_spec()
    version = request.POST.get("version", "").strip()
    if not (version and version in spec.versions):
        version = spec.versions[-1] if spec.versions else ""

    domain_name = request.POST.get("domain_name", "").strip().lower()
    slug: str | None = None
    if domain_name:
        if not is_valid_domain_slug(domain_name):
            messages.error(
                request,
                "Некорректное доменное имя. Используйте только строчные "
                "латинские буквы, цифры и дефис.",
            )
            return redirect(redirect_url)
        busy, reason = is_domain_busy(domain_name)
        if busy:
            messages.error(
                request, f"Доменное имя '{domain_name}' уже занято: {reason}"
            )
            return redirect(redirect_url)
        slug = domain_name

    visible = (
        "visible" in request.POST
        if ("has_visible_field" in request.POST or "visible" in request.POST)
        else True
    )

    label = request.POST.get("label", "").strip()
    new_playable = Playable.objects.create(
        game=game,
        game_url=game_url,
        template=blueprint_slug,
        template_version=version,
        template_config={},
        config={},
        slug=slug,
        state=Playable.State.PENDING,
        visible=visible,
        label=label,
    )

    generate_playable.delay(new_playable.pk)
    messages.success(request, "Задание на создание сайта запущено.")
    return redirect(redirect_url)


def history_playable_delete(request, game_id, playable_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    game = get_object_or_404(Game, pk=game_id)
    playable = get_object_or_404(Playable, pk=playable_id, game=game)

    playable.delete()
    messages.success(request, f"Проигрыватель #{playable_id} удалён.")

    next_url = request.POST.get("next")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}
    ):
        return redirect(next_url)
    return redirect(
        f"{reverse('curation_history_detail', args=[game.pk])}"
        "?check_compatibility=1"
    )


def history_playable_rename(request, game_id, playable_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    game = get_object_or_404(Game, pk=game_id)
    playable = get_object_or_404(Playable, pk=playable_id, game=game)

    redirect_url = request.POST.get("next")
    if not (
        redirect_url
        and url_has_allowed_host_and_scheme(
            redirect_url, allowed_hosts={request.get_host()}
        )
    ):
        redirect_url = (
            f"{reverse('curation_history_detail', args=[game.pk])}"
            "?check_compatibility=1"
        )

    domain_name = request.POST.get("domain_name", "").strip().lower()
    if not domain_name:
        messages.error(request, "Укажите доменное имя.")
        return redirect(redirect_url)

    if not is_valid_domain_slug(domain_name):
        messages.error(
            request,
            "Некорректное доменное имя. Используйте только строчные "
            "латинские буквы, цифры и дефис.",
        )
        return redirect(redirect_url)

    busy, reason = is_domain_busy(domain_name, current_playable_pk=playable.pk)
    if busy:
        messages.error(
            request, f"Доменное имя '{domain_name}' уже занято: {reason}"
        )
        return redirect(redirect_url)

    slug_changed = playable.slug != domain_name
    config_changed = False
    player_name_changed = False
    label_changed = False
    if "label" in request.POST:
        new_label = request.POST.get("label", "").strip()
        if new_label != playable.label:
            playable.label = new_label
            label_changed = True
    if playable.is_external:
        if "upstream" in request.POST or "redirect" in request.POST:
            upstream = request.POST.get("upstream", "").strip()
            redirect_target = request.POST.get("redirect", "").strip()
            new_config = dict(playable.config)
            if upstream:
                new_config["upstream"] = upstream
                new_config.pop("redirect", None)
            elif redirect_target:
                new_config["redirect"] = redirect_target
                new_config.pop("upstream", None)
            else:
                new_config.pop("upstream", None)
                new_config.pop("redirect", None)
            if new_config != playable.config:
                playable.config = new_config
                config_changed = True

        if "player_name" in request.POST:
            new_player_name = (
                request.POST.get("player_name", "").strip() or None
            )
            if new_player_name != playable.player_name:
                playable.player_name = new_player_name
                player_name_changed = True

    if (
        not slug_changed
        and not config_changed
        and not player_name_changed
        and not label_changed
    ):
        messages.info(request, "Настройки сайта не изменились.")
        return redirect(redirect_url)

    update_fields = ["updated"]
    if slug_changed:
        playable.slug = domain_name
        update_fields.append("slug")
    if config_changed:
        update_fields.append("config")
    if player_name_changed:
        update_fields.append("player_name")
    if label_changed:
        update_fields.append("label")
    playable.save(update_fields=update_fields)

    if (
        (slug_changed or config_changed)
        and getattr(settings, "CADDY_ADMIN_URL", None)
        and playable.state == Playable.State.READY
    ):
        if not configure_caddy_playable(playable):
            messages.warning(
                request,
                f"Настройки сайта '{domain_name}' сохранены, но не удалось "
                "обновить маршрут в Caddy.",
            )
            return redirect(redirect_url)

    messages.success(
        request, f"Настройки сайта '{domain_name}' успешно сохранены."
    )
    return redirect(redirect_url)


def history_playable_create_external(
    request: HttpRequest, game_id: int
) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    game = get_object_or_404(Game, pk=game_id)

    redirect_url = request.POST.get("next")
    if not (
        redirect_url
        and url_has_allowed_host_and_scheme(
            redirect_url, allowed_hosts={request.get_host()}
        )
    ):
        redirect_url = (
            f"{reverse('curation_history_detail', args=[game.pk])}"
            "?check_compatibility=1"
        )

    domain_name = request.POST.get("domain_name", "").strip().lower()
    slug: str | None = None
    if domain_name:
        if not is_valid_domain_slug(domain_name):
            messages.error(
                request,
                "Некорректное доменное имя. Используйте только строчные "
                "латинские буквы, цифры и дефис.",
            )
            return redirect(redirect_url)
        busy, reason = is_domain_busy(domain_name)
        if busy:
            messages.error(
                request, f"Доменное имя '{domain_name}' уже занято: {reason}"
            )
            return redirect(redirect_url)
        slug = domain_name
    else:
        try:
            slug = generate_playable_domain(game)
        except Exception:
            messages.error(request, "Укажите доменное имя для сайта.")
            return redirect(redirect_url)

    upstream = request.POST.get("upstream", "").strip()
    redirect_target = request.POST.get("redirect", "").strip()
    player_name = request.POST.get("player_name", "").strip() or None
    label = request.POST.get("label", "").strip()

    config: dict[str, object] = {}
    if upstream:
        config["upstream"] = upstream
    elif redirect_target:
        config["redirect"] = redirect_target

    visible = (
        "visible" in request.POST
        if ("has_visible_field" in request.POST or "visible" in request.POST)
        else True
    )

    playable = Playable.objects.create(
        game=game,
        game_url=None,
        template=EXTERNAL_TEMPLATE,
        template_version="1",
        template_config={},
        config=config,
        slug=slug,
        state=Playable.State.READY,
        visible=visible,
        label=label,
        player_name=player_name,
    )

    if getattr(settings, "CADDY_ADMIN_URL", None) and config:
        if not configure_caddy_playable(playable):
            messages.warning(
                request,
                f"Сайт '{slug}' создан, но не удалось настроить "
                "маршрут в Caddy.",
            )
            return redirect(redirect_url)

    messages.success(
        request, f"Внешний сайт '{slug}' успешно привязан к игре."
    )
    return redirect(redirect_url)


def history_playable_regenerate(request, game_id, playable_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    game = get_object_or_404(Game, pk=game_id)
    playable = get_object_or_404(Playable, pk=playable_id, game=game)

    redirect_url = request.POST.get("next")
    if not (
        redirect_url
        and url_has_allowed_host_and_scheme(
            redirect_url, allowed_hosts={request.get_host()}
        )
    ):
        redirect_url = (
            f"{reverse('curation_history_detail', args=[game.pk])}"
            "?check_compatibility=1"
        )

    if playable.is_external:
        messages.error(request, "Внешний сайт нельзя пересоздать.")
        return redirect(redirect_url)

    if playable.state in (Playable.State.PENDING, Playable.State.BUILDING):
        messages.info(request, "Сайт для этого файла уже создаётся.")
        return redirect(redirect_url)

    domain_name = request.POST.get("domain_name", "").strip().lower()
    if domain_name:
        if not is_valid_domain_slug(domain_name):
            messages.error(
                request,
                "Некорректное доменное имя. Используйте только строчные "
                "латинские буквы, цифры и дефис.",
            )
            return redirect(redirect_url)
        busy, reason = is_domain_busy(
            domain_name, current_playable_pk=playable.pk
        )
        if busy:
            messages.error(
                request, f"Доменное имя '{domain_name}' уже занято: {reason}"
            )
            return redirect(redirect_url)
        playable.slug = domain_name

    blueprints = {b.name: b.blueprint for b in discover_blueprints()}
    if playable.template in blueprints:
        spec = blueprints[playable.template].get_spec()
        version = request.POST.get("version", "").strip()
        if version and version in spec.versions:
            playable.template_version = version
        elif spec.versions:
            playable.template_version = spec.versions[-1]

    destination = Path(settings.PLAYABLE_DIR) / str(playable.pk)
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)

    playable.state = Playable.State.PENDING
    playable.save(
        update_fields=["slug", "template_version", "state", "updated"]
    )

    generate_playable.delay(playable.pk)
    messages.success(request, "Задание на пересоздание сайта запущено.")
    return redirect(redirect_url)


def history_playable_visibility(request, game_id, playable_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    game = get_object_or_404(Game, pk=game_id)
    playable = get_object_or_404(Playable, pk=playable_id, game=game)

    redirect_url = request.POST.get("next")
    if not (
        redirect_url
        and url_has_allowed_host_and_scheme(
            redirect_url, allowed_hosts={request.get_host()}
        )
    ):
        redirect_url = (
            f"{reverse('curation_history_detail', args=[game.pk])}"
            "?check_compatibility=1"
        )

    new_visible = "visible" in request.POST
    if playable.visible != new_visible:
        playable.visible = new_visible
        playable.save(update_fields=["visible", "updated"])
        if new_visible:
            messages.success(request, "Проигрыватель теперь виден.")
        else:
            messages.success(request, "Проигрыватель скрыт.")
    else:
        messages.info(request, "Видимость проигрывателя не изменилась.")

    return redirect(redirect_url)


def edit_diff(request, edit_id):
    edit = get_object_or_404(
        GameRevision.objects.select_related(
            "game__curation", "created_by", "published_by"
        ).prefetch_related(
            Prefetch(
                "llmtrajectory_set",
                queryset=LlmTrajectory.objects.select_related(
                    "workflow", "model"
                ).order_by("created_at", "pk"),
                to_attr="llm_trajectories",
            )
        ),
        pk=edit_id,
    )
    curation = getattr(edit.game, "curation", None)
    before = _served_canonical(curation or edit.game)
    edit.display_passes = _display_passes(edit.passes)

    if request.method == "POST":
        action = request.POST.get("action")
        if action in {"rollback", "clone"}:
            with transaction.atomic():
                edit = GameRevision.objects.select_for_update().get(pk=edit.pk)
                edit = GameRevision.objects.select_related(
                    "game__curation"
                ).get(pk=edit.pk)
                try:
                    new_edit = _propose_from_settled_edit(
                        edit, request.user, request.POST
                    )
                except ValueError as e:
                    return HttpResponseBadRequest(str(e))
            return redirect("curation_edit_diff", edit_id=new_edit.pk)

        if action == "skip":
            if edit.status != GameRevision.Status.PROPOSED:
                return HttpResponseBadRequest(
                    "Only proposed edits can be skipped."
                )
            return _redirect_after_edit(
                request.POST.get("next"),
                edit,
                curation or edit.game,
                current_edit_id=edit.pk,
            )

        if action not in {
            "accept",
            "reject",
            "reject_canonical",
            "reject_repropose",
        }:
            return HttpResponseBadRequest("Unknown edit action.")
        if edit.status != GameRevision.Status.PROPOSED:
            return HttpResponseBadRequest(
                "Only proposed edits can be settled."
            )
        with transaction.atomic():
            edit = GameRevision.objects.select_for_update().get(pk=edit.pk)
            edit = GameRevision.objects.select_related("game__curation").get(
                pk=edit.pk
            )
            if edit.status != GameRevision.Status.PROPOSED:
                return HttpResponseBadRequest(
                    "Only proposed edits can be settled."
                )
            curation = getattr(edit.game, "curation", None)
            before = _served_canonical(curation or edit.game)
            final_edit = edit
            if action == "accept":
                if curation:
                    _update_auto_accept(curation, request)
                diff_before = (
                    edit.previous_canonical_text
                    if edit.previous_canonical_text is not None
                    else before
                )
                has_diff_checkboxes = "has_diff_checkboxes" in request.POST
                _accept_edit(edit, curation, before, request.user)

                if has_diff_checkboxes:
                    rows = build_diff(diff_before, edit.canonical_text)
                    has_row_params = any(
                        f"diff_row_{i}" in request.POST
                        for i in range(len(rows))
                    )
                    legacy_indices = (
                        {
                            int(x)
                            for x in request.POST.getlist("diff_row")
                            if x.isdigit()
                        }
                        if not has_row_params and "diff_row" in request.POST
                        else None
                    )

                    is_changed = False
                    chosen_lines: list[str] = []
                    for i, row in enumerate(rows):
                        default_val = (
                            "equal"
                            if row.tag == "equal"
                            else (
                                "right"
                                if row.tag in ("insert", "replace")
                                else None
                            )
                        )
                        if has_row_params:
                            val = request.POST.get(f"diff_row_{i}")
                        elif legacy_indices is not None:
                            if i in legacy_indices:
                                val = (
                                    "equal"
                                    if row.tag == "equal"
                                    else (
                                        "left"
                                        if row.tag == "delete"
                                        else "right"
                                    )
                                )
                            else:
                                val = None
                        else:
                            val = default_val

                        if (
                            i == len(rows) - 1
                            and row.tag == "equal"
                            and not row.right_text
                        ):
                            val = default_val
                        if val != default_val:
                            is_changed = True

                        if val in ("right", "equal"):
                            chosen_lines.append(row.right_text)
                        elif val == "left":
                            chosen_lines.append(row.left_text)
                        elif val is None or val == "":
                            pass
                        else:
                            return HttpResponseBadRequest(
                                f"Некорректное значение строки diff: {val}"
                            )

                    if is_changed:
                        new_canonical_text = "\n".join(chosen_lines)
                        if edit.canonical_text.endswith(
                            "\n"
                        ) and not new_canonical_text.endswith("\n"):
                            new_canonical_text += "\n"
                        try:
                            parse(new_canonical_text)
                        except Exception as e:
                            return HttpResponseBadRequest(
                                f"Некорректная правка: {e}"
                            )
                        correction = GameRevision(
                            game=edit.game,
                            created_at=now(),
                            created_by=request.user,
                            origin=GameRevision.Origin.CORRECTION,
                            previous_canonical_text=edit.canonical_text,
                            canonical_text=new_canonical_text,
                        )
                        edit.game.publish_revision(
                            correction,
                            actor=request.user,
                            previous_canonical_text=edit.canonical_text,
                        )
                        correction.used_sources.set(edit.used_sources.all())
                        if curation:
                            correction_before_info = parse(edit.canonical_text)
                            correction_after_info = parse(
                                correction.canonical_text
                            )
                            update_overrides_from_diff(
                                curation,
                                correction_before_info,
                                correction_after_info,
                            )
                            curation.save(
                                update_fields=[
                                    "include_overrides",
                                    "exclude_overrides",
                                ]
                            )
                        final_edit = correction
            elif action in {
                "reject",
                "reject_canonical",
                "reject_repropose",
            }:
                try:
                    _reject_edit(
                        edit,
                        curation,
                        before,
                        request.user,
                        update_overrides=action != "reject_repropose",
                    )
                except ValueError as exc:
                    transaction.set_rollback(True)
                    messages.error(request, str(exc))
                    return redirect("curation_edit_diff", edit_id=edit.pk)
        return _redirect_after_edit(
            request.POST.get("next"),
            final_edit,
            curation or edit.game,
            current_edit_id=edit.pk,
        )

    is_proposed = edit.status == GameRevision.Status.PROPOSED
    source_review = _description_source_review(edit)
    diff_before = _edit_before_canonical(edit)
    has_next_edit = (
        _get_next_unresolved_edit_id(edit.pk) is not None
        if is_proposed
        else False
    )
    return render(
        request,
        "curation/edit_diff.html",
        {
            "edit": edit,
            "game": edit.game,
            "history": curation,
            "curation": curation,
            "show_actions": is_proposed,
            "has_next_edit": has_next_edit,
            "settled_action": _settled_edit_action(
                edit, curation or edit.game
            ),
            "show_auto_accept": (
                curation is not None
                and curation.auto_updates != GameCuration.AutoUpdate.REJECT
            ),
            "show_require_review": (
                curation is not None
                and curation.auto_updates != GameCuration.AutoUpdate.REJECT
            ),
            "auto_accept_checked": (
                curation is not None
                and curation.auto_updates == GameCuration.AutoUpdate.ACCEPT
            ),
            "require_review_checked": False,
            "rows": build_diff(
                diff_before,
                edit.canonical_text,
            ),
            "edit_sources": _get_sources_for_edit(edit),
            "source_review": source_review,
        },
    )


def _description_source_review(edit: GameRevision) -> dict | None:
    snapshots = edit.source_snapshots
    if (
        edit.origin != GameRevision.Origin.AUTO_IMPORT
        or not isinstance(snapshots, dict)
        or "old" not in snapshots
        or "new" not in snapshots
        or not any(
            isinstance(item, dict)
            and item.get("name") == "llm_workflow"
            and item.get("workflow") == "update_description"
            for item in edit.passes
        )
    ):
        return None

    old_ids, new_ids = snapshots["old"], snapshots["new"]
    fetches = GameSourceFetch.objects.filter(
        pk__in=[*old_ids, *new_ids]
    ).select_related("source")
    by_id = {fetch.pk: fetch for fetch in fetches}
    old = [by_id.get(pk) for pk in old_ids]
    new = [by_id.get(pk) for pk in new_ids]
    old_sources = {fetch.source_id for fetch in old if fetch is not None}
    new_sources = {fetch.source_id for fetch in new if fetch is not None}
    old_text = merge_descriptions(fetch for fetch in old if fetch is not None)
    new_text = merge_descriptions(fetch for fetch in new if fetch is not None)
    return {
        "rows": build_diff(old_text, new_text),
        "old": [
            {
                "id": pk,
                "fetch": fetch,
                "disappeared": fetch is not None
                and fetch.source_id not in new_sources,
            }
            for pk, fetch in zip(old_ids, old, strict=True)
        ],
        "new": [
            {
                "id": pk,
                "fetch": fetch,
                "is_new": fetch is not None
                and fetch.source_id not in old_sources,
            }
            for pk, fetch in zip(new_ids, new, strict=True)
        ],
        "diff": description_diff(old_text, new_text),
    }


def _get_sources_for_edit(
    edit: GameRevision,
) -> list[dict[str, GameSource | GameSourceFetch | None]]:
    game_sources = list(
        GameSource.objects.filter(game=edit.game).order_by("type", "pk")
    )
    used_fetches = list(edit.used_sources.select_related("source").all())
    used_fetch_by_source = {f.source_id: f for f in used_fetches}

    seen_source_ids = {s.pk for s in game_sources}
    all_sources = list(game_sources)
    for f in used_fetches:
        if f.source_id not in seen_source_ids:
            all_sources.append(f.source)
            seen_source_ids.add(f.source_id)

    sources_needing_fetch = [
        s for s in all_sources if s.pk not in used_fetch_by_source
    ]
    fetch_by_source: dict[int, GameSourceFetch] = dict(used_fetch_by_source)
    if sources_needing_fetch:
        needed_ids = [s.pk for s in sources_needing_fetch]
        all_fetches = list(
            GameSourceFetch.objects.filter(source_id__in=needed_ids).order_by(
                "source_id", "-first_fetch", "-pk"
            )
        )
        fetches_by_source_id: dict[int, list[GameSourceFetch]] = defaultdict(
            list
        )
        for f in all_fetches:
            fetches_by_source_id[f.source_id].append(f)

        for s in sources_needing_fetch:
            s_fetches = fetches_by_source_id.get(s.pk, [])
            chosen_fetch = None
            if edit.created_at:
                for f in s_fetches:
                    if f.first_fetch <= edit.created_at:
                        chosen_fetch = f
                        break
            if not chosen_fetch and s_fetches:
                chosen_fetch = s_fetches[0]
            if chosen_fetch:
                fetch_by_source[s.pk] = chosen_fetch

    return [
        {"source": s, "fetch": fetch_by_source.get(s.pk)} for s in all_sources
    ]


def _edit_before_canonical(edit: GameRevision) -> str:
    if edit.previous_canonical_text is not None:
        return edit.previous_canonical_text
    if edit.status == GameRevision.Status.PROPOSED:
        curation = getattr(edit.game, "curation", None)
        return _served_canonical(curation or edit.game) or ""
    prev = GameRevision.objects.filter(
        game=edit.game,
        status=GameRevision.Status.ACCEPTED,
    ).exclude(pk=edit.pk)
    if edit.published_at:
        prev = prev.filter(
            Q(published_at__lt=edit.published_at)
            | Q(published_at=edit.published_at, pk__lt=edit.pk)
        )
    prev_rev = prev.order_by("-published_at", "-id").first()
    return prev_rev.canonical_text if prev_rev else ""


def edit_raw_canonical(
    request: HttpRequest, edit_id: int, version: str
) -> HttpResponse:
    if version not in ("before", "after"):
        raise Http404("Invalid version. Expected 'before' or 'after'.")
    edit = get_object_or_404(
        GameRevision.objects.select_related("game__curation"), pk=edit_id
    )
    if version == "before":
        content = _edit_before_canonical(edit)
    else:
        content = edit.canonical_text
    return HttpResponse(content, content_type="text/plain; charset=utf-8")


EDIT_FIELD_LABELS = {
    "title": "название",
    "release_date": "дата релиза",
    "authors": "авторы",
    "links": "ссылки",
    "tags": "свойства",
    "description": "описания",
    "sources": "источники",
}


def _settled_edit_action(edit, history):
    if edit.status == GameRevision.Status.ACCEPTED:
        if edit.previous_canonical_text is None:
            return None
        action = "rollback"
        button = "откатить"
        title = "Откатить правку"
        target = parse(edit.previous_canonical_text)
    elif edit.status == GameRevision.Status.REJECTED:
        action = "clone"
        button = "применить эту правку"
        title = "Применить эту правку"
        target = parse(edit.canonical_text)
    else:
        return None

    base = _served_gameinfo(history)
    changed = _changed_edit_fields(base, target)
    return {
        "action": action,
        "button": button,
        "title": title,
        "fields": [
            {"name": name, "label": label, "changed": name in changed}
            for name, label in EDIT_FIELD_LABELS.items()
        ],
    }


def _propose_from_settled_edit(edit, user, post):
    curation = getattr(edit.game, "curation", None)
    if curation:
        base = _served_gameinfo(curation)
    else:
        latest = _latest_applied_edit(edit.game)
        base = parse(latest.canonical_text) if latest else GameInfo()
    if edit.status == GameRevision.Status.ACCEPTED:
        if post.get("action") != "rollback":
            raise ValueError("Applied edits can only be rolled back.")
        if edit.previous_canonical_text is None:
            raise ValueError("This edit cannot be rolled back.")
        target = parse(edit.previous_canonical_text)
    elif edit.status == GameRevision.Status.REJECTED:
        if post.get("action") != "clone":
            raise ValueError("Rejected edits can only be cloned.")
        target = parse(edit.canonical_text)
    else:
        raise ValueError("Only applied or rejected edits can be reused.")

    changed = _changed_edit_fields(base, target)
    fields = {
        field
        for field in EDIT_FIELD_LABELS
        if post.get(f"include_{field}") == "on" and field in changed
    }
    if not fields:
        raise ValueError("No changed fields selected.")

    is_partial = fields != changed
    if edit.status == GameRevision.Status.ACCEPTED:
        origin = (
            GameRevision.Origin.PARTIAL_ROLLBACK
            if is_partial
            else GameRevision.Origin.ROLLBACK
        )
        source_edit = edit if is_partial else _previous_applied_edit(edit)
    else:
        origin = (
            GameRevision.Origin.PARTIAL_REAPPLY
            if is_partial
            else GameRevision.Origin.REAPPLICATION
        )
        source_edit = edit

    info = _mix_gameinfo(base, target, fields)
    new_edit = GameRevision.objects.create(
        game=edit.game,
        created_at=now(),
        created_by=user,
        origin=origin,
        status=GameRevision.Status.PROPOSED,
        canonical_text=info.to_canonical(),
    )
    if source_edit is not None:
        new_edit.used_sources.set(source_edit.used_sources.all())
    if curation is not None:
        curation.state = GameCuration.State.NEEDS_ATTENTION
        curation.save(update_fields=["state"])
    return new_edit


def _served_gameinfo(target):
    game = getattr(target, "game", target)
    edit = _latest_applied_edit(game)
    return parse(edit.canonical_text) if edit else GameInfo()


def _mix_gameinfo(base, target, fields):
    result = copy.deepcopy(base)
    if "title" in fields:
        result.name = target.name
    if "release_date" in fields:
        result.date = target.date
    if "authors" in fields:
        result.personalities = copy.deepcopy(target.personalities)
    if "links" in fields:
        result.urls = copy.deepcopy(target.urls)
    if "tags" in fields:
        result.tags = copy.deepcopy(target.tags)
    if "description" in fields:
        result.description = target.description
    if "sources" in fields:
        result.attributions = copy.deepcopy(target.attributions)
    return result


def _changed_edit_fields(base, target):
    changed = set()
    if base.name != target.name:
        changed.add("title")
    if base.date != target.date:
        changed.add("release_date")
    if base.personalities != target.personalities:
        changed.add("authors")
    if base.urls != target.urls:
        changed.add("links")
    if base.tags != target.tags:
        changed.add("tags")
    if base.description != target.description:
        changed.add("description")
    if base.attributions != target.attributions:
        changed.add("sources")
    return changed


def _previous_applied_edit(edit):
    previous = None
    for candidate in edit.game.gamerevision_set.filter(
        status=GameRevision.Status.ACCEPTED
    ).order_by("published_at", "created_at", "id"):
        if candidate.pk == edit.pk:
            return previous
        previous = candidate
    return previous


def _get_next_unresolved_edit_id(current_edit_id: int) -> int | None:
    unresolved = GameRevision.objects.filter(
        status=GameRevision.Status.PROPOSED
    ).exclude(pk=current_edit_id)
    next_id = (
        unresolved
        .filter(pk__lt=current_edit_id)
        .order_by("-pk")
        .values_list("pk", flat=True)
        .first()
    )
    if next_id is not None:
        return next_id
    return unresolved.order_by("-pk").values_list("pk", flat=True).first()


def _redirect_after_edit(
    next_page: str | None,
    edit: GameRevision,
    target: GameCuration | Game,
    current_edit_id: int | None = None,
) -> HttpResponse:
    game = getattr(target, "game", target)
    if next_page == "next_edit":
        ref_id = current_edit_id if current_edit_id is not None else edit.pk
        next_id = _get_next_unresolved_edit_id(ref_id)
        if next_id is not None:
            return redirect("curation_edit_diff", edit_id=next_id)
        return redirect("curation_history_list")
    if next_page == "edit_game" and game.state == Game.State.PUBLISHED:
        return redirect("edit_game", game_id=game.pk)
    if next_page == "game" and game.state == Game.State.PUBLISHED:
        return redirect("show_game", game_id=game.pk)
    if next_page == "history":
        return redirect("curation_history_detail", game_id=game.pk)
    if next_page == "stay":
        return redirect("curation_edit_diff", edit_id=edit.pk)
    return redirect("curation_history_list")


def _served_canonical(target):
    game = getattr(target, "game", target)
    edit = _latest_applied_edit(game)
    return edit.canonical_text if edit else ""


def _update_auto_accept(curation, request):
    if curation.auto_updates == GameCuration.AutoUpdate.REJECT:
        return
    if "auto_accept" in request.POST:
        new = (
            GameCuration.AutoUpdate.ACCEPT
            if request.POST.get("auto_accept") == "on"
            else GameCuration.AutoUpdate.PROPOSE
        )
    else:
        new = (
            GameCuration.AutoUpdate.PROPOSE
            if request.POST.get("require_review") == "on"
            else GameCuration.AutoUpdate.ACCEPT
        )
    if curation.auto_updates == new:
        return
    GameHistoryAuditLog.record_change(
        curation.game,
        request.user,
        GameHistoryAuditLog.AuditField.AUTO_UPDATES,
        curation.auto_updates,
        new,
    )
    curation.auto_updates = new


def _accept_edit(edit, curation, before, user):
    game = curation.game if curation else edit.game
    was_draft = game.state == Game.State.DRAFT
    if was_draft and edit.created_by and not game.added_by:
        game.added_by = edit.created_by
        game.save(update_fields=["added_by"])
    game.publish_revision(edit, actor=user, previous_canonical_text=before)
    if curation:
        curation.state = GameCuration.State.SETTLED
        old_note = curation.note
        curation.note = None
        GameHistoryAuditLog.record_note_change(
            game, user, old_note, curation.note
        )
        before_info = parse(before) if before else GameInfo()
        after_info = parse(edit.canonical_text)
        update_overrides_from_diff(curation, before_info, after_info)
        fields = [
            "auto_updates",
            "state",
            "note",
            "include_overrides",
            "exclude_overrides",
        ]
        curation.save(update_fields=fields)
    if was_draft:
        PostNewGameToDiscord(game.id)


def _reject_edit(
    edit,
    curation,
    before,
    user,
    *,
    update_overrides: bool = True,
):
    edit.status = GameRevision.Status.REJECTED
    edit.published_at = now()
    edit.published_by = user
    edit.previous_canonical_text = before
    edit.save(
        update_fields=[
            "status",
            "published_at",
            "published_by",
            "previous_canonical_text",
        ]
    )
    game = curation.game if curation else edit.game
    if curation:
        old_note = curation.note
        curation.note = None
        GameHistoryAuditLog.record_note_change(
            game, user, old_note, curation.note
        )
        if game.state == Game.State.DRAFT:
            curation.save(update_fields=["note"])
            game.abandon(user)
            return
        curation.state = GameCuration.State.SETTLED
        update_fields = ["state", "note"]
        if update_overrides:
            before_info = parse(before) if before else GameInfo()
            after_info = (
                parse(edit.canonical_text)
                if edit.canonical_text
                else GameInfo()
            )
            update_overrides_from_diff(curation, after_info, before_info)
            update_fields.extend(["include_overrides", "exclude_overrides"])
        curation.save(update_fields=update_fields)
    elif game.state == Game.State.DRAFT:
        game.abandon(user)


def history_edit(request, game_id):
    curation = get_object_or_404(GameCuration, pk=game_id)
    if request.method == "POST":
        changed = False
        for field, (choices, audit_field) in EDITABLE_FIELDS.items():
            value = request.POST.get(field)
            old = getattr(curation, field)
            if value in choices.values and old != value:
                GameHistoryAuditLog.record_change(
                    curation.game, request.user, audit_field, old, value
                )
                setattr(curation, field, value)
                if field == "state" and value == GameCuration.State.SETTLED:
                    old_note = curation.note
                    curation.note = None
                    GameHistoryAuditLog.record_note_change(
                        curation.game, request.user, old_note, curation.note
                    )
                changed = True
        if changed:
            curation.save()

    return redirect("curation_history_detail", game_id=curation.pk)


def history_merge(request, game_id):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required.")
    curation = get_object_or_404(
        GameCuration.objects.select_related("game"), pk=game_id
    )

    source_game_id = _positive_int(
        request.POST.get("source_game_id"), default=None
    )
    if source_game_id is None:
        messages.error(request, "Укажите id игры, которую нужно присоединить.")
        return redirect("curation_history_detail", game_id=curation.pk)

    source_game = get_object_or_404(Game, pk=source_game_id)
    remap_contests = request.POST.get("remap_contests") == "on"
    usage = contest_related_usage(source_game)
    if usage and not remap_contests:
        related = ", ".join(f"{item.label}: {item.count}" for item in usage)
        messages.error(
            request,
            "У присоединяемой игры есть конкурсные ссылки. "
            f"Подтвердите переназначение чекбоксом: {related}.",
        )
        return redirect("curation_history_detail", game_id=curation.pk)

    try:
        merge_game_into_game(
            target_game=curation.game,
            source_game=source_game,
            actor=request.user,
            remap_contests=remap_contests,
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Игры объединены.")
    return redirect("curation_history_detail", game_id=curation.pk)


def history_delete(request, game_id):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required.")

    keep_orphans = request.POST.get("keep_orphans") == "on"
    with transaction.atomic():
        game = get_object_or_404(
            Game.objects.select_for_update(),
            pk=game_id,
        )
        if game.playable_set.exists():
            messages.error(
                request,
                f"Игру #{game.id} нельзя удалить: "
                "у неё есть онлайн-версии (Playables). "
                "Сначала удалите или переместите их.",
            )
            return redirect("curation_history_detail", game_id=game.pk)
        if usage := contest_related_usage(game):
            related = ", ".join(
                f"{item.label}: {item.count}" for item in usage
            )
            messages.error(
                request,
                f"Игру #{game.id} нельзя удалить: "
                f"есть конкурсные ссылки ({related}).",
            )
            return redirect("curation_history_detail", game_id=game.pk)

        game.abandon(request.user, keep_orphan=keep_orphans)

    messages.success(request, "Игра удалена, админка заброшена.")
    return redirect("curation_history_detail", game_id=game.pk)


def history_reconcile(request, game_id):
    curation, _ = GameCuration.objects.select_related("game").get_or_create(
        game_id=game_id
    )
    if request.method == "POST":
        try:
            data = json.loads(request.body.decode() or "{}")
            pipelines_by_client_id = _pipelines_from_reconcile_payload(data)
            result = save_reconcile_payload(data, request.user)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception(
                "Unexpected error saving reconcile payload for game %s",
                game_id,
            )
            return JsonResponse(
                {"error": f"Ошибка сервера: {exc}"}, status=500
            )
        started = 0
        for client_id, pipeline in pipelines_by_client_id.items():
            target = result.histories_by_client_id.get(client_id)
            if target is None or target.state == GameCuration.State.ABANDONED:
                continue
            edit_sources.delay(
                game_id=target.pk, pipeline_id=pipeline.pk, force=True
            )
            started += 1
        if started:
            messages.success(
                request, f"Игры сверены, обработок запущено: {started}."
            )
        else:
            messages.success(request, "Игры сверены.")
        return JsonResponse({
            "redirect": reverse(
                "curation_history_detail", args=[result.redirect_history.pk]
            )
        })

    payload = initial_payload(curation)
    payload["edit_pipelines"] = [
        {"id": pipeline.pk, "name": pipeline.name}
        for pipeline in EditPipeline.objects.order_by("id")
    ]
    return render(
        request,
        "curation/history_reconcile.html",
        {
            "history": curation,
            "curation": curation,
            "payload": payload,
        },
    )


def reconcile_game_json(request, game_id):
    game = get_object_or_404(Game, pk=game_id)
    return JsonResponse(column_for_game(game))


def _format_duration(seconds: float | int) -> str:
    total_secs = max(0, int(round(seconds)))
    hours = total_secs // 3600
    minutes = (total_secs % 3600) // 60
    secs = total_secs % 60
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    if minutes > 0:
        return f"{minutes:02d}:{secs:02d}"
    return f":{secs:02d}"


def _get_segment_duration(segment: PlaySegment) -> float:
    if (
        segment.state == PlaySegment.State.ACTIVE
        and segment.active_seconds > 0
    ):
        return float(segment.active_seconds)
    elapsed = (segment.last_seen_at - segment.started_at).total_seconds()
    return max(0.0, elapsed)


def _parse_cursor_timestamp(val: str) -> datetime | None:
    if not val:
        return None
    val = val.strip()
    try:
        ts_float = float(val)
        return datetime.fromtimestamp(ts_float, tz=timezone.utc)
    except (ValueError, TypeError, OverflowError):
        pass
    parsed = parse_datetime(val)
    if parsed is not None:
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed)
        return parsed
    return None


def session_list(request: HttpRequest) -> HttpResponse:
    q = request.GET.get("q", "").strip()

    if "hide_empty" in request.GET:
        hide_empty = request.GET.get("hide_empty") in ("1", "true", "True")
    elif "filtered" in request.GET:
        hide_empty = False
    else:
        hide_empty = True

    if "hide_admins" in request.GET:
        hide_admins = request.GET.get("hide_admins") in ("1", "true", "True")
    elif "filtered" in request.GET:
        hide_admins = False
    else:
        hide_admins = True

    user_type = request.GET.get("user_type", "").strip().lower()
    if user_type not in ("logged_in", "anonymous"):
        user_type = "all"

    cursor_ts_raw = (
        request.GET.get("before") or request.GET.get("timestamp") or ""
    ).strip()
    cursor_ts = _parse_cursor_timestamp(cursor_ts_raw)
    cursor_id_raw = request.GET.get("before_id", "").strip()
    cursor_id = int(cursor_id_raw) if cursor_id_raw.isdigit() else None

    sessions_qs = PlaySession.objects.select_related(
        "playable", "playable__game"
    ).prefetch_related(
        Prefetch(
            "segments",
            queryset=PlaySegment.objects.select_related("user").order_by(
                "started_at", "id"
            ),
        )
    )
    if q:
        sessions_qs = sessions_qs.filter(
            Q(playable__slug__icontains=q)
            | Q(playable__game__title__icontains=q)
            | Q(segments__user__username__icontains=q)
            | Q(segments__ip_addr__icontains=q)
        ).distinct()

    if hide_empty:
        sessions_qs = sessions_qs.filter(
            last_seen_at__gte=F("started_at") + timedelta(seconds=1)
        )

    if hide_admins:
        sessions_qs = sessions_qs.filter(
            ~Exists(
                PlaySegment.objects.filter(
                    play_session=OuterRef("pk"), user__is_superuser=True
                )
            )
        )

    if user_type == "logged_in":
        sessions_qs = sessions_qs.filter(
            Exists(
                PlaySegment.objects.filter(
                    play_session=OuterRef("pk"), user__isnull=False
                )
            )
        )
    elif user_type == "anonymous":
        sessions_qs = sessions_qs.filter(
            ~Exists(
                PlaySegment.objects.filter(
                    play_session=OuterRef("pk"), user__isnull=False
                )
            )
        )

    if cursor_ts is not None:
        if cursor_id is not None:
            sessions_qs = sessions_qs.filter(
                Q(last_seen_at__lt=cursor_ts)
                | Q(last_seen_at=cursor_ts, id__lte=cursor_id)
            )
        else:
            sessions_qs = sessions_qs.filter(last_seen_at__lte=cursor_ts)

    sessions_qs = sessions_qs.order_by("-last_seen_at", "-id")

    fetched_sessions = list(sessions_qs[:101])
    has_next = len(fetched_sessions) > 100
    if has_next:
        page_sessions = fetched_sessions[:100]
        next_session = fetched_sessions[100]
        next_before = next_session.last_seen_at.isoformat()
        next_before_id = next_session.id
    else:
        page_sessions = fetched_sessions
        next_before = None
        next_before_id = None

    state_display_map = {
        PlaySegment.State.ACTIVE: "Играли",
        PlaySegment.State.IDLE: "Бездействовали",
        PlaySegment.State.BACKGROUND: "Неактивно",
    }
    base_domain = getattr(
        settings, "PLAYABLE_BASE_DOMAIN", "play.crem.xyz"
    ).strip()

    sessions_data: list[dict[str, object]] = []
    for session in page_sessions:
        playable = session.playable
        slug = playable.slug if playable.slug else f"playable-{playable.pk}"
        playable_url = f"{slug}.{base_domain}"

        segments = list(session.segments.all())

        last_user = None
        last_ip = None
        for seg in segments:
            if seg.user:
                last_user = seg.user.username or str(seg.user)
            if seg.ip_addr:
                last_ip = seg.ip_addr

        if last_user:
            user_or_ip = last_user
            has_user = True
        elif last_ip:
            user_or_ip = last_ip
            has_user = False
        else:
            user_or_ip = "—"
            has_user = False

        active_total = 0.0
        idle_total = 0.0
        background_total = 0.0

        segment_items: list[dict[str, object]] = []
        for seg in segments:
            seg_dur = _get_segment_duration(seg)
            if seg.state == PlaySegment.State.ACTIVE:
                active_total += seg_dur
            elif seg.state == PlaySegment.State.IDLE:
                idle_total += seg_dur
            elif seg.state == PlaySegment.State.BACKGROUND:
                background_total += seg_dur
            else:
                active_total += seg_dur

            user_str = seg.user.username if seg.user else None
            if seg.started_at.date() == seg.last_seen_at.date():
                time_display = (
                    f"{seg.started_at.strftime('%H:%M:%S')} – "
                    f"{seg.last_seen_at.strftime('%H:%M:%S')}"
                )
            else:
                time_display = (
                    f"{seg.started_at.strftime('%Y-%m-%d %H:%M:%S')} – "
                    f"{seg.last_seen_at.strftime('%H:%M:%S')}"
                )

            segment_items.append({
                "pk": seg.pk,
                "state": seg.state,
                "state_display": state_display_map.get(seg.state, seg.state),
                "started_at": seg.started_at,
                "last_seen_at": seg.last_seen_at,
                "time_display": time_display,
                "duration_str": _format_duration(seg_dur),
                "is_zero": round(seg_dur) == 0,
                "user": user_str,
                "ip_addr": seg.ip_addr,
            })

        sessions_data.append({
            "session": session,
            "playable": playable,
            "playable_url": playable_url,
            "game": playable.game,
            "user_or_ip": user_or_ip,
            "last_ip": last_ip if has_user else None,
            "has_user": has_user,
            "active_secs": round(active_total),
            "idle_secs": round(idle_total),
            "background_secs": round(background_total),
            "active_duration": _format_duration(active_total),
            "idle_duration": _format_duration(idle_total),
            "background_duration": _format_duration(background_total),
            "segments": segment_items,
        })

    filter_params: dict[str, str] = {}
    if (
        "filtered" in request.GET
        or not hide_empty
        or not hide_admins
        or user_type != "all"
    ):
        filter_params["filtered"] = "1"
    if q:
        filter_params["q"] = q
    if hide_empty:
        filter_params["hide_empty"] = "1"
    else:
        filter_params["hide_empty"] = "0"
    if hide_admins:
        filter_params["hide_admins"] = "1"
    else:
        filter_params["hide_admins"] = "0"
    if user_type != "all":
        filter_params["user_type"] = user_type

    first_page_query = urlencode(filter_params)

    next_page_query = ""
    if has_next and next_before:
        next_params = dict(filter_params)
        next_params["before"] = next_before
        if next_before_id is not None:
            next_params["before_id"] = str(next_before_id)
        next_page_query = urlencode(next_params)

    has_custom_filters = bool(
        q
        or not hide_empty
        or not hide_admins
        or user_type != "all"
        or cursor_ts is not None
    )

    return render(
        request,
        "curation/session_list.html",
        {
            "sessions": sessions_data,
            "q": q,
            "hide_empty": hide_empty,
            "hide_admins": hide_admins,
            "user_type": user_type,
            "has_next": has_next,
            "has_before": cursor_ts is not None,
            "first_page_query": first_page_query,
            "next_page_query": next_page_query,
            "has_custom_filters": has_custom_filters,
        },
    )
