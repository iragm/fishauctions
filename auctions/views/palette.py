"""The command palette's views (ask, execute, cancel, report), ``/ai/`` (asking the site's own model,
:mod:`auctions.ai_page`) and ``/ai/connect/``, the API keys and OAuth connections behind it. The action
catalogue is :mod:`auctions.palette_actions`.
"""

import asyncio
import json
import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.db.models import (
    Count,
    Max,
    Min,
    Q,
    Sum,
)
from django.db.models.base import Model as Model
from django.http import (
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.generic import TemplateView, View

from auctions import speaker_duplicates
from auctions.models import (
    AgentProposal,
    CommandPaletteSearch,
    LLMUsage,
    UserAPIKey,
)

from .base import AdminOnlyViewMixin

logger = logging.getLogger(__name__)


class AIPageView(LoginRequiredMixin, TemplateView):
    """``/ai/``: a question box, prefilled from ``?q=`` but never sent on its own, the conversation so
    far, and today's allowance as a bar. The palette's searches link here with what was typed.
    """

    template_name = "ai/page.html"

    def get_context_data(self, **kwargs):
        from auctions import ai_page

        context = super().get_context_data(**kwargs)
        context["prefill"] = self.request.GET.get("q", "")[: ai_page.MAX_QUESTION_CHARS]
        context["came_from"] = ai_page.came_from(self.request.GET.get("from", ""))
        context["conversation"] = ai_page.new_conversation()
        context["usage"] = ai_page.usage(self.request.user)
        context["enabled"] = ai_page.enabled(self.request.user)
        return context


class AIAskView(LoginRequiredMixin, View):
    """One question from ``/ai/``, answered into the page by htmx, with the bar redrawn beside it."""

    def post(self, request, *args, **kwargs):
        from auctions import ai_page

        question = request.POST.get("q", "").strip()[: ai_page.MAX_QUESTION_CHARS]
        outcome = ai_page.ask(request, request.POST.get("conversation", ""), question, request.POST.get("from", ""))
        context = {
            "question": question,
            "reply": ai_page.answer_html(outcome["reply"], request, outcome["links"]) if "reply" in outcome else "",
            "error": outcome.get("error", ""),
            "pages": outcome.get("pages") or [],
            "usage_id": outcome.get("usage_id"),
            "usage": ai_page.usage(request.user),
        }
        return render(request, "ai/_turn.html", context)


class UserAPIKeyView(View):
    """/ai/connect/: how to connect an AI agent, and the keys for doing it. The page itself is the AI agents help
    guide now (``help_tags.ai_connections`` draws this person's connections and keys there), so a GET
    redirects to it. The forms there still post here.

    Signing in (OAuth) is how Claude, Grok and ChatGPT connect; keys are for scripts and fixed-header
    connectors. Either way tools re-check the owner's permissions on every call, and ``allow_writes``
    or the ``write`` scope is only a ceiling. See :mod:`auctions.mcp.auth`.

    A key's secret is shown once and only a salted hash is stored, like :class:`ClubAPIKeyCreateView`.
    Open to everyone signed in, with or without ``use_llm_search`` or a site LLM key.
    """

    def get(self, request, *args, **kwargs):
        from auctions import help_guides

        return redirect(help_guides.GUIDES["ai-agents"].url + "#connect")

    def post(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        disconnect = request.POST.get("disconnect")
        if disconnect:
            from auctions.mcp import auth as mcp_auth

            pk = int(disconnect) if disconnect.isascii() and disconnect.isdigit() else 0
            if mcp_auth.disconnect_app(request.user, pk, admin=request.POST.get("endpoint") == "admin"):
                messages.info(request, "Disconnected. It will ask you to sign in again if you reconnect it.")
            else:
                messages.info(request, "That was already disconnected.")
            return redirect(reverse("user_api_keys"))
        revoke = request.POST.get("revoke", "").strip()
        if revoke:
            # Revoked, not deleted, so last use stays visible. ``isdigit``: a non-numeric pk would raise.
            # ``isascii`` too: "²".isdigit() is True and still isn't a number.
            pk = int(revoke) if revoke.isascii() and revoke.isdigit() else 0
            UserAPIKey.objects.filter(pk=pk, user=request.user).update(is_active=False)
            messages.info(request, "That key has been revoked and will stop working immediately.")
            return redirect(reverse("user_api_keys"))
        name = request.POST.get("name", "").strip()
        if not name:
            messages.error(request, "Give the key a name so you can tell it apart later.")
            return redirect(reverse("user_api_keys"))
        for_admin = request.POST.get("for_admin") == "on" and request.user.is_superuser
        raw_key, prefix, key_hash = UserAPIKey.generate()
        # Blank means never expires, except for an admin key, which always expires.
        expiry_days = {"30": 30, "90": 90, "365": 365}.get(request.POST.get("expires_in", ""))
        if for_admin and not expiry_days:
            messages.error(request, "A key for the admin connection has to expire: pick 30, 90 or 365 days.")
            return redirect(reverse("user_api_keys"))
        expires_at = timezone.now() + timedelta(days=expiry_days) if expiry_days else None
        UserAPIKey.objects.create(
            user=request.user,
            name=name[:100],
            prefix=prefix,
            key_hash=key_hash,
            # An admin key is a superuser's, and read-only: it can never also write.
            allow_writes=request.POST.get("allow_writes") == "on" and not for_admin,
            for_admin=for_admin,
            expires_at=expires_at,
        )
        # In the session, so refreshing doesn't show the secret again.
        request.session["new_user_api_key"] = raw_key
        return redirect(reverse("user_api_keys"))


class CommandPaletteView(View):
    """JSON results for the command palette: GET ?q=, or the default items with no query. Never cached."""

    def get(self, request, *args, **kwargs):
        from auctions import command_palette
        from auctions.mcp.auth import ordinary_user

        request.user = ordinary_user(request.user)  # a site admin has no more reach here than any member
        q = request.GET.get("q", "")
        path = request.GET.get("path", "")
        groups = command_palette.with_ask_ai(command_palette.search(request, q, path=path), q, request.user, path)
        response = JsonResponse({"groups": groups})
        response["Cache-Control"] = "private, no-store"
        response["Pragma"] = "no-cache"
        return response


class CommandPaletteLogView(View):
    """Upsert the user's current palette search row from form-encoded POST (fetch or sendBeacon).

    Fields: id, search, result, result_type, result_url, result_object_id. Returns {"id": <pk>}.
    """

    def post(self, request, *args, **kwargs):
        from auctions import command_palette

        def _int(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        search_id = command_palette.log_search(
            request.user,
            search_id=_int(request.POST.get("id")),
            search=request.POST.get("search", ""),
            result=request.POST.get("result"),
            result_type=request.POST.get("result_type", ""),
            result_url=request.POST.get("result_url", ""),
            result_object_id=_int(request.POST.get("result_object_id")),
        )
        return JsonResponse({"id": search_id})


class CommandPaletteAssistBase(View):
    """Shared JSON parsing and throttling for the natural-language endpoints, throttled before any work."""

    def load_json(self, request):
        """Parse the request body as JSON. Returns ``{}`` for anything unparseable."""
        try:
            data = json.loads((request.body or b"").decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def throttled_response(self, request):
        """A 429 with a message, or ``None`` when under the limit."""
        from auctions import palette_assist

        message = palette_assist.check_cooldown(request.user)
        if message:
            return JsonResponse({"kind": "error", "message": message}, status=429)
        return None


#: Returned instead of raising ``StopIteration``, which can't cross the sync/async boundary.
STREAM_DONE = object()


def next_or_done(iterator):
    """One item from a sync iterator, or :data:`STREAM_DONE` when it's exhausted."""
    return next(iterator, STREAM_DONE)


class CommandPaletteAssistView(CommandPaletteAssistBase):
    """Turn a natural-language palette query into results, a navigation, or an action.

    POST JSON ``{"q": "...", "context": [...], "path": "...", "box": false}``. Streams NDJSON: progress objects,
    then one final response. NDJSON over fetch because this is a POST with a CSRF token.

    The body must be an async generator, or ASGI buffers the whole stream. ``assist_stream`` is sync,
    so each event goes through ``sync_to_async``. Nothing is written here; confirm-tier actions come
    back as a countdown for the execute endpoint.

    A progress event may carry ``wait_seconds`` -- the queue holding this request back while the site
    is busy. It is awaited **here**, not slept through in the generator: Django gives each request its
    own single-thread executor, so sleeping in there pins that thread and the database connection on
    it for the whole wait, at exactly the load the wait exists to manage.
    """

    def post(self, request, *args, **kwargs):
        from auctions import palette_assist
        from auctions.mcp.auth import ordinary_user

        throttled = self.throttled_response(request)
        if throttled:
            return throttled
        request.user = ordinary_user(request.user)  # a site admin has no more reach here than any member
        data = self.load_json(request)
        query = data.get("q", "")
        context = data.get("context")
        path = data.get("path", "")
        # Typed into an AI box on an admin page, not the palette: see palette_assist.writes_locked.
        box = data.get("box") is True

        if not data.get("stream", True):
            return JsonResponse(palette_assist.assist(request, query, context, path, box))

        events = palette_assist.assist_stream(request, query, context, path, box)

        async def lines():
            while True:
                try:
                    event = await sync_to_async(next_or_done)(events)
                except Exception:
                    # The status line is sent, so end with a usable final object.
                    logger.exception("Command palette assist stream failed")
                    yield json.dumps({"kind": "error", "message": "Something went wrong working that out."}) + "\n"
                    return
                if event is STREAM_DONE:
                    return
                yield json.dumps(event, default=str) + "\n"
                # The line is on screen before the wait it announces, and the wait costs no thread.
                held = palette_assist.wait_between_events(event) if isinstance(event, dict) else 0.0
                if held:
                    await asyncio.sleep(held)

        response = StreamingHttpResponse(lines(), content_type="application/x-ndjson")
        response["Cache-Control"] = "private, no-store"
        # Without this nginx buffers the whole response.
        response["X-Accel-Buffering"] = "no"
        return response


class CommandPaletteExecuteView(CommandPaletteAssistBase):
    """Run a confirm-tier action once the countdown has elapsed.

    POST JSON ``{"action": "...", "params": {...}}``. Re-runs the resolver, so permissions are checked
    again here.
    """

    def post(self, request, *args, **kwargs):
        from auctions import palette_assist
        from auctions.mcp.auth import ordinary_user

        throttled = self.throttled_response(request)
        if throttled:
            return throttled
        request.user = ordinary_user(request.user)  # a site admin has no more reach here than any member
        data = self.load_json(request)
        response = palette_assist.execute(
            request, data.get("action", ""), data.get("params"), data.get("path", ""), data.get("box") is True
        )
        return JsonResponse(response)


class CommandPaletteCancelView(View):
    """Record that the user cancelled a confirm-tier countdown. POST JSON or sendBeacon ``{"usage_id": <int>}``."""

    def post(self, request, *args, **kwargs):
        from auctions import palette_assist, palette_routes
        from auctions.mcp.auth import ordinary_user

        request.user = ordinary_user(request.user)
        try:
            data = json.loads((request.body or b"").decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            data = {}
        # A JSON list or number parses too.
        if not isinstance(data, dict):
            data = {}
        # The page's auction keys the trust window.
        request.palette_page = palette_routes.page_context_from_path(request.user, data.get("path") or "")
        recorded = palette_assist.mark_cancelled(
            request.user,
            data.get("usage_id"),
            request=request,
            action_name=str(data.get("action") or "")[:50],
            params=data.get("params"),
        )
        return JsonResponse({"recorded": recorded})


class CommandPaletteReportView(View):
    """Record that the user reported a palette command didn't work. POST JSON ``{"usage_id": <int>}``."""

    def post(self, request, *args, **kwargs):
        from auctions import palette_assist

        try:
            data = json.loads((request.body or b"").decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        recorded = palette_assist.mark_reported(request.user, data.get("usage_id"))
        return JsonResponse({"recorded": recorded})


def _argument_text(value):
    """A proposal argument as a person reads it: a list as a comma-separated line, never JSON."""
    if isinstance(value, list):
        return ", ".join(_argument_text(item) for item in value)
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        return json.dumps(value)
    return str(value)


class AgentProposalsView(AdminOnlyViewMixin, TemplateView):
    """Changes an agent on ``/mcp/admin/`` proposed, each waiting for Approve or Reject.

    Approving runs the steps here, as the person who pressed it (``mcp.admin.apply_proposal``). Step
    arguments were written by a model and are displayed escaped. Approve all runs the waiting ones the
    page showed, oldest first, since a later proposal may undo or redo an earlier one's change; one that
    fails doesn't stop the rest. Decided proposals are shown only with ``?history=1``.
    """

    template_name = "agent_proposals.html"

    #: Decided proposals shown with ``?history=1``.
    RECENT = 30

    def _claim(self, request, pk):
        """The proposal, claimed for ``request.user``, or ``None`` if it was already decided.

        Claimed before anything runs, so a double click or a second tab can't apply it twice."""
        claimed = AgentProposal.objects.filter(
            pk=pk, status=AgentProposal.STATUS_PENDING, decided_on__isnull=True
        ).update(decided_on=timezone.now(), decided_by=request.user)
        return AgentProposal.objects.get(pk=pk) if claimed else None

    @staticmethod
    def _apply(proposal, request):
        """Run it; anything that escapes the steps' own guard rails still leaves it decided, not stuck."""
        from auctions.mcp.admin import apply_proposal

        try:
            apply_proposal(proposal, request)
        except Exception:
            logger.exception("Approving proposal %s failed", proposal.pk)
            proposal.status = AgentProposal.STATUS_FAILED
            proposal.results = [{"tool": "", "ok": False, "said": "Something went wrong running it."}]
            proposal.save(update_fields=["status", "results"])

    @staticmethod
    def _failure(proposal):
        said = next((result.get("said") for result in proposal.results if not result.get("ok")), "")
        return f"“{proposal.summary}” stopped on an error{f': {said}' if said else ''}."

    def post(self, request, *args, **kwargs):
        decision = request.POST.get("decision", "")
        if decision == "approve_all":
            return self._approve_all(request)
        pk = request.POST.get("pk", "")
        if decision not in ("approve", "reject") or not (pk.isascii() and pk.isdigit()):
            return redirect(reverse("agent_proposals"))
        proposal = self._claim(request, int(pk))
        if proposal is None:
            messages.info(request, "That proposal was already decided.")
            return redirect(reverse("agent_proposals"))
        if decision == "reject":
            proposal.status = AgentProposal.STATUS_REJECTED
            proposal.save(update_fields=["status"])
            speaker_duplicates.decline_rejected_claims(proposal)
            messages.success(request, f"Rejected “{proposal.summary}”.")
        else:
            self._apply(proposal, request)
            if proposal.status == AgentProposal.STATUS_APPLIED:
                messages.success(request, f"Done: “{proposal.summary}”.")
            else:
                messages.error(request, self._failure(proposal))
        return redirect(reverse("agent_proposals"))

    def _approve_all(self, request):
        """Every waiting proposal the page listed (never one that arrived since), oldest first."""
        shown = {int(pk) for pk in request.POST.getlist("pks") if pk.isascii() and pk.isdigit()}
        order = AgentProposal.objects.filter(pk__in=shown, status=AgentProposal.STATUS_PENDING).order_by(
            "createdon", "pk"
        )
        done = 0
        # A speaker page goes to a stranger only on its own Approve, never in bulk.
        for pk in [row.pk for row in order if not speaker_duplicates.is_claim_proposal(row)]:
            proposal = self._claim(request, pk)
            if proposal is None:
                continue
            self._apply(proposal, request)
            if proposal.status == AgentProposal.STATUS_APPLIED:
                done += 1
            else:
                messages.error(request, self._failure(proposal))
        if done:
            messages.success(request, f"Done: {done} proposal{'s' if done != 1 else ''}.")
        return redirect(reverse("agent_proposals"))

    def get_context_data(self, **kwargs):
        from auctions.mcp.admin import argument_names, describe_step, step_action

        context = super().get_context_data(**kwargs)
        rows = AgentProposal.objects.select_related("proposed_by", "decided_by")
        context["pending"] = list(rows.filter(status=AgentProposal.STATUS_PENDING).order_by("createdon", "pk"))
        context["history"] = self.request.GET.get("history") == "1"
        if context["history"]:
            context["decided"] = list(rows.exclude(status=AgentProposal.STATUS_PENDING)[: self.RECENT])
        for proposal in context["pending"]:
            proposal.step_rows = []
            for step in proposal.steps:
                action = step_action(step.get("tool"))
                arguments = step.get("arguments") or {}
                # Names, not row numbers, for the species list's and the request queue's steps.
                description = describe_step(action.name, arguments) if action else None
                names = argument_names(action.name, arguments) if action and not description else {}
                proposal.step_rows.append(
                    {
                        "label": (action.confirm_template if action else "") or step.get("tool"),
                        "description": description,
                        # A row's name in place of its number; the number stays in the tooltip.
                        "arguments": [
                            (
                                key.replace("_", " "),
                                names.get(key, _argument_text(value)),
                                _argument_text(value) if key in names else "",
                            )
                            for key, value in arguments.items()
                        ],
                    }
                )
        return context


class CommandPaletteAnalyticsView(AdminOnlyViewMixin, TemplateView):
    """Palette searches and the assistant's exchanges, read by agents through ``read_admin_page``.

    No URL: ``mcp.admin.MCP_ONLY_PAGES`` renders it. ``add_palette_shortcut`` proposals add shortcuts.
    """

    template_name = "command_palette_analytics.html"

    def get_context_data(self, **kwargs):
        from auctions import palette_assist

        context = super().get_context_data(**kwargs)
        base = CommandPaletteSearch.objects.exclude(search="")

        def top(qs):
            return list(
                qs.values("search")
                .annotate(count=Count("id"), clicks=Count("id", filter=Q(result="clicked")))
                .order_by("-count")[:20]
            )

        context["top_searches"] = top(base)
        context["top_bounces"] = top(base.filter(result="bounce"))
        context["total_searches"] = base.count()
        context["total_bounces"] = base.filter(result="bounce").count()
        usage = LLMUsage.objects.all()
        totals = usage.aggregate(
            calls=Count("id"),
            prompt=Sum("prompt_tokens"),
            cached=Sum("cached_prompt_tokens"),
            completion=Sum("completion_tokens"),
            total=Sum("total_tokens"),
        )
        context["llm_calls"] = totals["calls"] or 0
        context["llm_prompt_tokens"] = totals["prompt"] or 0
        context["llm_cached_prompt_tokens"] = totals["cached"] or 0
        context["llm_completion_tokens"] = totals["completion"] or 0
        context["llm_total_tokens"] = totals["total"] or 0
        # Cached prompt tokens bill at a fraction of the input rate.
        context["llm_uncached_prompt_tokens"] = context["llm_prompt_tokens"] - context["llm_cached_prompt_tokens"]
        context["llm_cached_percent"] = (
            round(100 * context["llm_cached_prompt_tokens"] / context["llm_prompt_tokens"])
            if context["llm_prompt_tokens"]
            else 0
        )
        # Rounds per request multiply everything above. Counted over ``request_id``, not over the
        # text: by query string, two people asking the same thing were one query and the average was
        # whatever the duplicates made it.
        requests = usage.exclude(request_id="").values("request_id").distinct().count()
        context["llm_requests"] = requests
        context["llm_rounds_per_query"] = round(usage.exclude(request_id="").count() / requests, 2) if requests else 0
        slowest = usage.exclude(request_id="").order_by("-elapsed_ms").values_list("elapsed_ms", flat=True).first()
        context["llm_slowest_ms"] = slowest or 0
        context["llm_variants"] = list(
            usage.exclude(variant="")
            .values("variant")
            .annotate(
                count=Count("id"),
                requests=Count("request_id", distinct=True),
                failures=Count("id", filter=Q(success=False)),
                cancelled=Count("id", filter=Q(cancelled=True)),
                reported=Count("id", filter=Q(reported=True)),
                tokens=Sum("total_tokens"),
                first_seen=Min("createdon"),
                last_seen=Max("createdon"),
            )
            .order_by("-last_seen")[:6]
        )
        context["llm_transcript"] = self._transcript(usage)
        context["llm_failures"] = usage.filter(success=False).count()
        # Told to wait by the provider rather than failing: the site's own ceiling is set too high.
        context["llm_busy"] = usage.filter(response_kind=palette_assist.FAIL_BUSY).count()
        context["llm_load_percent"] = round(100 * palette_assist.site_load())
        context["llm_tokens_per_minute"] = palette_assist._tokens_per_minute()
        # Whether the breaker is open right now. Load and the held-back count were already here; "the
        # model is resting" was the one state of the three that showed up only as slow answers.
        context["llm_provider_resting"] = palette_assist.provider_is_resting()
        # A turn handed fewer tools than it asked for, and a turn whose auction the server read out of
        # the sentence rather than the model naming it: both change the answer, neither was visible.
        context["llm_writes_withheld"] = usage.exclude(tools_offered__in=["", palette_assist.TOOLS_ALL]).count()
        context["llm_read_the_query"] = usage.filter(read_the_query=True).count()
        context["llm_by_action"] = list(
            usage.exclude(action="")
            .values("action")
            .annotate(count=Count("id"), tokens=Sum("total_tokens"))
            .order_by("-count")[:10]
        )
        # Queries the assistant couldn't answer, most repeated first.
        context["llm_gave_up"] = list(
            usage.filter(response_kind__in=palette_assist.FAILURE_KINDS)
            .exclude(query="")
            .values("query", "response_kind")
            .annotate(count=Count("id"), reports=Count("id", filter=Q(reported=True)))
            .order_by("-reports", "-count")[:15]
        )
        # Failures a user reported.
        reported = usage.filter(reported=True).exclude(query="")
        context["llm_reported"] = reported.count()
        context["llm_reported_queries"] = list(
            reported.values("query", "action", "response_kind").annotate(count=Count("id")).order_by("-count")[:15]
        )
        # Countdowns the user stopped: understood confidently and wrongly.
        cancelled = usage.filter(cancelled=True)
        context["llm_cancelled"] = cancelled.count()
        context["llm_cancelled_percent"] = (
            round(100 * context["llm_cancelled"] / usage.filter(response_kind=palette_assist.KIND_COUNTDOWN).count())
            if usage.filter(response_kind=palette_assist.KIND_COUNTDOWN).exists()
            else 0
        )
        context["llm_cancelled_queries"] = list(
            cancelled.exclude(query="")
            .values("query", "action", "subject")
            .annotate(count=Count("id"))
            .order_by("-count")[:15]
        )
        return context

    #: Requests shown in full. A handful of people use this, so the useful view is every exchange in
    #: order, not a percentage of a hundred: a rate over five users is one person's afternoon.
    TRANSCRIPT_LIMIT = 40

    def _transcript(self, usage):
        """The last few requests, each with its rounds in the order they happened.

        One row per model call is what the table holds; one story per thing somebody typed is what
        makes it readable, and ``request_id`` is what turns the first into the second.
        """
        rows = list(
            usage.exclude(request_id="")
            .select_related("user")
            .order_by("-createdon", "-pk")[: self.TRANSCRIPT_LIMIT * 4]
        )
        requests = {}
        for row in rows:
            request = requests.setdefault(
                row.request_id,
                {
                    "request_id": row.request_id,
                    "user": row.user,
                    "query": row.query,
                    "when": row.createdon,
                    "rounds": [],
                    "elapsed_ms": 0,
                    "tokens": 0,
                    "cancelled": False,
                    "reported": False,
                    "variant": row.variant,
                    "subject": "",
                    "tools_offered": row.tools_offered,
                    "read_the_query": False,
                },
            )
            # Rows arrive newest first; each request's rounds read oldest first.
            request["rounds"].insert(0, row)
            request["query"] = request["query"] or row.query
            request["when"] = min(request["when"], row.createdon)
            request["elapsed_ms"] = max(request["elapsed_ms"], row.elapsed_ms)
            request["tokens"] += row.total_tokens
            request["cancelled"] = request["cancelled"] or row.cancelled
            request["reported"] = request["reported"] or row.reported
            # The last round that knew what it was acting on names the request: a lookup that only
            # turned a name into a bidder number has nothing to say here, and the write after it does.
            request["subject"] = row.subject or request["subject"]
            request["read_the_query"] = request["read_the_query"] or row.read_the_query
        ordered = sorted(requests.values(), key=lambda request: request["when"], reverse=True)
        for request in ordered:
            last = request["rounds"][-1]
            # What the person was left looking at, which is the only part of a request that "worked".
            request["outcome"] = last.response_kind
            request["action"] = last.action
            request["failed"] = not last.success
        return ordered[: self.TRANSCRIPT_LIMIT]
