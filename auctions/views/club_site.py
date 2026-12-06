"""A club's own website: the pages it serves on its own host, sign-in across to it, and the editor.

How a host is matched and why the rest of this site sits under ``/a/`` there is in
``auctions/club_sites.py``. The public views here run only on a club host (``request.club_site``);
the editor and the sign-in hand-off run on this site.
"""

from __future__ import annotations

import csv
import json
import secrets
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from auctions import club_domains, club_mail, club_sites, site_forms, site_import
from auctions.client_ip import rate_limit_address
from auctions.club_site_forms import (
    ClubSiteForm,
    SiteFormFieldFormSet,
    SiteFormForm,
    SiteMenuLinkForm,
    SiteOfficerForm,
    SitePageForm,
    SitePostForm,
    SponsorLogoForm,
)
from auctions.models import (
    ClubMember,
    ClubSiteDomain,
    DonationVendor,
    SiteForm,
    SiteFormSubmission,
    SiteMenuLink,
    SiteOfficer,
    SitePage,
    SitePageRevision,
    SitePost,
)
from auctions.services import club_managed_auctions_for, csv_cell, needs_email_reverification
from auctions.views.base import (
    ClubViewMixin,
    _get_or_create_membership_invoice,
    _membership_renewal_state,
    safe_next_url,
)

__all__ = [
    "ClubSiteDomainsView",
    "ClubSiteEnableView",
    "ClubSiteImportView",
    "ClubSiteFormAnswersView",
    "ClubSiteFormView",
    "ClubSiteMenuLinkView",
    "ClubSiteOfficerView",
    "ClubSitePostView",
    "ClubSiteSponsorLogoView",
    "ClubSitePageHistoryView",
    "ClubSitePageView",
    "ClubSiteView",
    "ClubSiteBoardShowView",
    "ClubSiteInlineSaveView",
    "ClubSiteOrderView",
    "club_site_authorize",
    "club_site_logout",
    "club_site_confirm",
    "club_site_page",
    "club_site_robots",
    "club_site_sso_callback",
    "club_site_sso_start",
    "club_site_to_main_site",
]

_SSO_SESSION_KEY = "club_site_sso"
#: Set when someone signs out of a club's site, so the quiet check doesn't sign them straight back in.
_SIGNED_OUT_COOKIE = "club_site_signed_out"


def _club_site_or_404(request):
    site = getattr(request, "club_site", None)
    if site is None:
        raise Http404
    return site


# ------------------------------------------------------------------------------------------ public


def club_site_page(request, path=""):
    """One page of a club's site, or the redirect left where a page used to be."""
    site = _club_site_or_404(request)
    path = (path or "").strip("/")
    page, moved_to = club_sites.page_at(site, path)
    if page is None and moved_to is None:
        post = club_sites.post_at(site, path)
        if post is not None:
            return _post(request, site, post)
        event, events_page = club_sites.event_at(site, path)
        if event is not None:
            return _event(request, site, event, events_page)
    if page is None and moved_to is not None and _may_see(request, site, moved_to):
        return HttpResponseRedirect(club_sites.page_url(moved_to.path))
    if page is None and path and _this_site_has(request.path):
        # A link written as a bare path somewhere in this site's own pages; the club has nothing there.
        target = "/a" + request.get_full_path()
        return HttpResponseRedirect(target, status=302 if request.method in ("GET", "HEAD") else 307)
    can_edit = club_sites.can_edit(request.user, site.club)
    if page is None or (not page.published and not can_edit):
        raise Http404
    if page.members_only and not (can_edit or club_sites.is_member(site.club, request.user)):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('account_login')}?{urlencode({'next': request.get_full_path()})}")
        raise Http404
    canonical = club_sites.page_url(page.path)
    if request.path != canonical:
        query = request.META.get("QUERY_STRING")
        return HttpResponseRedirect(canonical + (f"?{query}" if query else ""))
    site_form = page.form if page.form_id and page.form.site_id == site.pk else None
    visitor = None
    if site_form is not None:
        visitor = site_forms.build(site_form, request.POST if request.method == "POST" else None, request.user)
        if request.method == "POST":
            response = _send_form(request, site, page, site_form, visitor)
            if response is not None:
                return response
    elif request.method == "POST":
        return HttpResponseNotAllowed(["GET"])
    context = {
        **_chrome(request, site, can_edit),
        "page": page,
        # Sanitised again on the way out, so a tighter rule reaches pages saved before it.
        "body": club_sites.clean_body(page.body),
        **club_sites.section(page, request.user),
        "edit_url": _editor_url("club_site_page_edit", site, page.pk),
        "inline_url": reverse("club_site_page_inline", kwargs={"slug": site.club.slug, "pk": page.pk})
        if can_edit
        else "",
        "announcements": club_sites.home_announcements(site) if not page.path else [],
        **_form_context(request, site_form, visitor),
    }
    return render(request, "auctions/club_site/page.html", context)


def _form_context(request, site_form, visitor):
    if site_form is None:
        return {}
    closed = ""
    if not site_form.is_open:
        closed = "This form is closed."
    elif site_form.kind == SiteForm.KIND_EVENT and site_forms.spaces_left(site_form) == 0:
        closed = "It's full."
    sent = request.GET.get("sent") == str(site_form.pk)
    return {
        "site_form": site_form,
        "visitor_form": visitor,
        "form_closed": closed,
        "form_sent": sent,
        "form_thanks": site_form.thanks
        or ("Check your email to confirm." if site_form.kind == SiteForm.KIND_MAILING else "Thanks, it's sent."),
        "needs_sign_in": site_form.kind == SiteForm.KIND_JOIN and not request.user.is_authenticated,
        "sign_in_url": f"{reverse('account_login')}?{urlencode({'next': request.path})}",
        "honeypot": site_forms.HONEYPOT,
        "pays_online": bool(site_form.price) and site_forms.takes_payment(site_form.site.club),
    }


def _send_form(request, site, page, site_form, visitor):
    """Take a visitor's answer: ``None`` to show the page again with the problem, else where to go next."""
    if not visitor.is_valid():
        return None
    if visitor.is_spam:
        # Looks sent, to the bot.
        return HttpResponseRedirect(f"{club_sites.page_url(page.path)}?sent={site_form.pk}")
    if site_forms.too_many(site, rate_limit_address(request)):
        visitor.add_error(None, "That's a lot of sends. Try again in an hour.")
        return None
    if site_form.kind == SiteForm.KIND_JOIN and request.user.is_authenticated:
        live = club_managed_auctions_for(site.club).filter(Q(date_end__isnull=True) | Q(date_end__gte=timezone.now()))
        if needs_email_reverification(request.user) and live.exists():
            # Joining puts them in the club's live auctions too, so the email has to be confirmed first.
            return redirect(f"{reverse('reverify_email')}?{urlencode({'next': request.path})}")
    try:
        submission = site_forms.submit(site_form, visitor, request.user)
    except site_forms.Refused as refused:
        visitor.add_error(None, str(refused))
        return None
    if submission.invoice_id:
        return redirect(reverse("invoice_no_login", kwargs={"uuid": submission.invoice.no_login_link}))
    member = submission.member
    club = site.club
    if site_form.kind == SiteForm.KIND_JOIN and member is not None:
        _, _, should_pay, _ = _membership_renewal_state(club, member)
        if should_pay:
            invoice = _get_or_create_membership_invoice(club, member)
            return redirect(reverse("invoice_no_login", kwargs={"uuid": invoice.no_login_link}))
    return HttpResponseRedirect(f"{club_sites.page_url(page.path)}?sent={site_form.pk}")


def _chrome(request, site, can_edit):
    """What every page of a club's site draws around its content."""
    slug = site.club.slug
    editing = {}
    if can_edit:
        # The editor's own pages live on this site; reordering the menu is posted on the club's host, where
        # this visitor's session is, through ``/a/``.
        editing = {
            "add_page_url": club_sites.main_site_url(
                reverse("club_site_page_add", kwargs={"slug": slug}, urlconf=settings.ROOT_URLCONF)
            ),
            "settings_url": club_sites.main_site_url(
                reverse("club_site", kwargs={"slug": slug}, urlconf=settings.ROOT_URLCONF)
            ),
            "menu_order_url": reverse("club_site_order", kwargs={"slug": slug, "what": "menu"}),
        }
    return {
        "site": site,
        "club": site.club,
        "menu": club_sites.menu(site, request.user),
        "can_edit": can_edit,
        "on_primary": club_sites.text_on(site.primary_color),
        "on_accent": club_sites.text_on(site.accent_color),
        "account_url": club_sites.main_site_url(reverse("account", urlconf=settings.ROOT_URLCONF)),
        "silent_sign_in_url": _silent_sign_in_url(request),
        **editing,
    }


def _silent_sign_in_url(request) -> str:
    """Where club_site.js quietly checks, once a visit, whether this visitor is signed in on this site.

    Only for someone not signed in here, on a host that can sign in at all.
    """
    if request.user.is_authenticated or request.COOKIES.get(_SIGNED_OUT_COOKIE):
        return ""
    if not club_sites.signs_in_here(club_sites.host_of(request)):
        return ""
    return f"{reverse('account_login')}?{urlencode({'next': request.get_full_path(), 'silent': '1'})}"


def _editor_url(name, site, pk):
    return club_sites.main_site_url(
        reverse(name, kwargs={"slug": site.club.slug, "pk": pk}, urlconf=settings.ROOT_URLCONF)
    )


def _post(request, site, post):
    can_edit = club_sites.can_edit(request.user, site.club)
    if not post.published and not can_edit:
        raise Http404
    if post.members_only and not (can_edit or club_sites.is_member(site.club, request.user)):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('account_login')}?{urlencode({'next': request.get_full_path()})}")
        raise Http404
    canonical = club_sites.post_url(post)
    if request.path != canonical:
        return HttpResponseRedirect(canonical)
    context = {
        **_chrome(request, site, can_edit),
        "post": post,
        "body": club_sites.clean_body(post.body),
        "edit_url": _editor_url("club_site_post_edit", site, post.pk),
    }
    return render(request, "auctions/club_site/post.html", context)


def _event(request, site, event, events_page):
    """One of the club's events, on its own site and in its own look, under the events page that lists it."""
    if not _may_see(request, site, events_page):
        raise Http404
    canonical = f"{club_sites.page_url(events_page.path)}{event.pk}/"
    if request.path != canonical:
        return HttpResponseRedirect(canonical)
    auction = event.related_auction
    context = {
        **_chrome(request, site, club_sites.can_edit(request.user, site.club)),
        "event": event,
        "events_page": events_page,
        "back_url": club_sites.page_url(events_page.path),
        "auction_url": auction.get_absolute_url() if auction else "",
    }
    return render(request, "auctions/club_site/event.html", context)


def _may_see(request, site, page) -> bool:
    if club_sites.can_edit(request.user, site.club):
        return True
    return page.published and (not page.members_only or club_sites.is_member(site.club, request.user))


def club_site_confirm(request, token):
    """A mailing-list sign-up's confirmation link: a button, so a mail scanner opening it confirms nothing."""
    site = _club_site_or_404(request)
    done = False
    if request.method == "POST":
        submission = site_forms.confirm(token)
        if submission is None or submission.form.site_id != site.pk:
            raise Http404
        done = True
    context = {**_chrome(request, site, False), "done": done}
    return render(request, "auctions/club_site/confirm.html", context)


def club_site_logout(request):
    """Signing out of a club's site, in the club's own look. Only this host's session ends."""
    site = _club_site_or_404(request)
    if request.method == "POST":
        logout(request)
        response = HttpResponseRedirect("/")
        response.set_cookie(
            _SIGNED_OUT_COOKIE, "1", max_age=365 * 86400, secure=not settings.DEBUG, httponly=True, samesite="Lax"
        )
        return response
    if not request.user.is_authenticated:
        return HttpResponseRedirect("/")
    return render(request, "auctions/club_site/logout.html", _chrome(request, site, False))


def club_site_to_main_site(request, rest):
    """An account, admin or OAuth page asked for on a club host: it lives on this site only."""
    _club_site_or_404(request)
    if request.method not in ("GET", "HEAD"):
        raise Http404
    query = request.META.get("QUERY_STRING")
    target = club_sites.main_site_url(f"/{rest}") + (f"?{query}" if query else "")
    if url_has_allowed_host_and_scheme(target, allowed_hosts={club_sites.site_domain()}):
        return HttpResponseRedirect(target)
    raise Http404


def _this_site_has(path: str) -> bool:
    if path.strip("/").split("/")[0] not in club_sites.APP_SEGMENTS:
        return False
    try:
        resolve(path, urlconf=settings.ROOT_URLCONF)
    except Resolver404:
        return False
    return True


def club_site_robots(request):
    _club_site_or_404(request)
    return HttpResponse("User-agent: *\nDisallow: /a/\nDisallow: /sso/\n", content_type="text/plain")


def club_site_sso_start(request):
    """``/a/login/`` on a club host: sign in on this site, which hands back a one-time code."""
    _club_site_or_404(request)
    host = club_sites.host_of(request)
    if not club_sites.signs_in_here(host):
        raise Http404
    next_url = safe_next_url(request, "/")
    if request.user.is_authenticated:
        return HttpResponseRedirect(next_url)
    silent = request.GET.get("silent") == "1"
    state = secrets.token_urlsafe(24)
    request.session[_SSO_SESSION_KEY] = {"state": state, "next": next_url, "silent": silent}
    query = {"host": host, "state": state}
    if silent:
        query["silent"] = "1"
    query = urlencode(query)
    return HttpResponseRedirect(
        club_sites.main_site_url(reverse("club_site_authorize", urlconf=settings.ROOT_URLCONF)) + f"?{query}"
    )


def club_site_sso_callback(request):
    """Back on the club host with a code: start this host's own session for the account it names."""
    _club_site_or_404(request)
    pending = request.session.get(_SSO_SESSION_KEY) or {}
    matched = bool(pending.get("state")) and secrets.compare_digest(
        str(pending.get("state", "")), str(request.GET.get("state", ""))
    )
    if matched:
        # Only the sign-in this answers is used up: another tab's, started since, keeps its own.
        request.session.pop(_SSO_SESSION_KEY, None)
    next_url = (pending.get("next") if matched else "") or "/"
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = "/"
    if request.GET.get("signed_in") == "0":
        # A quiet check found nobody signed in on this site: carry on to the page, still signed out.
        return HttpResponseRedirect(next_url)
    if not matched:
        if pending.get("silent"):
            # Two tabs checked at once and this one's turn was taken: show a page, not an error.
            return HttpResponseRedirect(next_url)
        return HttpResponseBadRequest("That sign-in link has expired. Try signing in again.")
    user = club_sites.redeem_code(
        request.GET.get("code", ""), club_sites.host_of(request), request.GET.get("state", "")
    )
    if user is None:
        if pending.get("silent"):
            return HttpResponseRedirect(next_url)
        return HttpResponseBadRequest("That sign-in link has expired. Try signing in again.")
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    response = HttpResponseRedirect(next_url)
    response.delete_cookie(_SIGNED_OUT_COOKIE)
    return response


def club_site_authorize(request):
    """On this site: send a signed-in account back to the club host that asked, with a one-time code.

    Only a host that serves an enabled club site gets one, so this never redirects anywhere else. A
    ``silent`` check from someone not signed in here goes back with no code rather than to the sign-in
    page, so visiting a club's site never asks anyone to sign in.
    """
    host = (request.GET.get("host") or "").strip().lower()
    state = request.GET.get("state") or ""
    if not club_sites.signs_in_here(host) or not state or len(state) > 100:
        raise Http404
    scheme = "http" if settings.DEBUG else "https"
    if not request.user.is_authenticated:
        if request.GET.get("silent") != "1":
            return redirect_to_login(request.get_full_path())
        target = f"{scheme}://{host}/sso/callback/?{urlencode({'signed_in': '0', 'state': state})}"
    else:
        code = club_sites.issue_code(request.user, host, state)
        target = f"{scheme}://{host}/sso/callback/?{urlencode({'code': code, 'state': state})}"
    # Only to a host the club's site is stored under, not merely one that looked it up.
    site = club_sites.site_for_host(host)
    homes = set()
    if site:
        homes = {f"{site.subdomain}.{club_sites.site_domain()}"}
        homes |= set(site.domains.filter(verified=True).values_list("hostname", flat=True))
    if url_has_allowed_host_and_scheme(target, allowed_hosts=homes, require_https=not settings.DEBUG):
        return HttpResponseRedirect(target)
    raise Http404


# ------------------------------------------------------------------------------------------ editor


class _SiteEditorMixin(LoginRequiredMixin, ClubViewMixin):
    """Its settings editors, once the club's website is turned on."""

    active_tab = "site"
    # Address, domains, mail, imports and visitors' answers stay with the club's own editors.
    club_editors_only = False

    def dispatch(self, request, *args, **kwargs):
        self.get_club(kwargs.get("slug", ""))
        if request.user.is_authenticated:
            if not self.club.site_enabled:
                raise Http404
            allowed = club_sites.can_manage if self.club_editors_only else club_sites.can_edit
            if not allowed(request.user, self.club):
                raise PermissionDenied
            self.site = club_sites.site_for_club(self.club)
        return super().dispatch(request, *args, **kwargs)

    def _context(self, **extra):
        return {"club": self.club, "site": self.site, "view": self, **extra}


class ClubSiteView(_SiteEditorMixin, View):
    """The club's website: its address, colours and pages."""

    def get(self, request, slug):
        return render(
            request,
            "auctions/club_site/settings.html",
            self._page_context(ClubSiteForm(instance=self.site, can_manage=self._can_manage())),
        )

    def post(self, request, slug):
        form = ClubSiteForm(request.POST, instance=self.site, can_manage=self._can_manage())
        if not form.is_valid():
            return render(request, "auctions/club_site/settings.html", self._page_context(form))
        old = club_sites.site_for_club(self.club, create=False)
        club_sites.forget_site(old)
        form.save()
        club_sites.forget_site(self.site)
        messages.success(request, "Saved.")
        return redirect("club_site", slug=self.club.slug)

    def _can_manage(self):
        return club_sites.can_manage(self.request.user, self.club)

    def _page_context(self, form):
        return self._context(
            can_manage=self._can_manage(),
            form=form,
            pages=self.site.pages.all(),
            posts=self.site.posts.all()[:50],
            officers=self.site.officers.all(),
            links=self.site.menu_links.all(),
            site_forms=self.site.forms.all(),
            sponsors=club_sites.sponsors(self.club),
            site_url=club_sites.site_url(self.site),
            menu=self._menu(),
            board_candidates=club_sites.board_candidates(self.site),
        )

    def _menu(self):
        """Everything in the menu, pages and links, in its order, for dragging into a new one."""
        items = [(page.menu_order, page.title, f"page-{page.pk}") for page in self.site.pages.filter(show_in_menu=True)]
        items += [(link.menu_order, link.label, f"link-{link.pk}") for link in self.site.menu_links.all()]
        items.sort(key=lambda item: (item[0], item[1].lower()))
        return [{"label": label, "key": key} for _order, label, key in items]


class ClubSitePageView(_SiteEditorMixin, View):
    """Add, change or delete one page."""

    def _page(self, pk):
        return get_object_or_404(SitePage, site=self.site, pk=pk) if pk else None

    def get(self, request, slug, pk=None):
        page = self._page(pk)
        form = SitePageForm(instance=page, site=self.site)
        return render(request, "auctions/club_site/page_form.html", self._context(form=form, page=page))

    def post(self, request, slug, pk=None):
        page = self._page(pk)
        if page and request.POST.get("action") == "delete":
            page.delete()
            messages.success(request, f"Deleted {page.title}.")
            return redirect("club_site", slug=self.club.slug)
        form = SitePageForm(request.POST, instance=page or SitePage(site=self.site), site=self.site)
        if not form.is_valid():
            return render(request, "auctions/club_site/page_form.html", self._context(form=form, page=page))
        data = form.cleaned_data
        try:
            saved = self._save(request, page, data)
        except club_sites.PathTaken as taken:
            form.add_error("path", str(taken))
            return render(request, "auctions/club_site/page_form.html", self._context(form=form, page=page))
        messages.success(request, f"Saved {saved.title}.")
        return redirect("club_site", slug=self.club.slug)

    def _save(self, request, page, data):
        return club_sites.save_page(
            self.site,
            request.user,
            page=page,
            title=data["title"],
            path=data["path"],
            body=data["body"],
            published=data["published"],
            members_only=data["members_only"],
            show_in_menu=data["show_in_menu"],
            menu_order=None if page else club_sites.next_menu_position(self.site),
            kind=data["kind"],
            form=data.get("form"),
        )


class ClubSitePageHistoryView(_SiteEditorMixin, View):
    """A page's earlier versions, and putting one back."""

    def get(self, request, slug, pk):
        page = get_object_or_404(SitePage, site=self.site, pk=pk)
        return render(
            request,
            "auctions/club_site/page_history.html",
            self._context(page=page, revisions=page.revisions.select_related("saved_by")),
        )

    def post(self, request, slug, pk):
        page = get_object_or_404(SitePage, site=self.site, pk=pk)
        revision = get_object_or_404(SitePageRevision, page=page, pk=request.POST.get("revision") or 0)
        club_sites.restore_revision(revision, request.user)
        messages.success(request, f"Restored {page.title}.")
        return redirect("club_site_page_history", slug=self.club.slug, pk=page.pk)


class ClubSiteEnableView(LoginRequiredMixin, ClubViewMixin, View):
    """A superuser turning a club's website on or off."""

    def post(self, request, slug):
        self.get_club(slug)
        if not request.user.is_superuser:
            raise PermissionDenied
        club_sites.set_enabled(self.club, request.POST.get("enabled") == "1")
        messages.success(request, f"Website {'on' if self.club.site_enabled else 'off'}.")
        return redirect("club_detail", slug=self.club.slug)


class _SiteItemView(_SiteEditorMixin, View):
    """Add, change or delete one post, board member or menu link: one form, one model, one template."""

    model = None
    form_class = None
    noun = ""

    def _item(self, pk):
        return get_object_or_404(self.model, site=self.site, pk=pk) if pk else None

    def _render(self, request, form, item):
        return render(request, "auctions/club_site/item_form.html", self._context(form=form, item=item, noun=self.noun))

    def get(self, request, slug, pk=None):
        item = self._item(pk)
        return self._render(request, self.form_class(instance=item, site=self.site), item)

    def post(self, request, slug, pk=None):
        item = self._item(pk)
        if item and request.POST.get("action") == "delete":
            item.delete()
            messages.success(request, f"Deleted the {self.noun}.")
            return redirect("club_site", slug=self.club.slug)
        form = self.form_class(request.POST, request.FILES, instance=item or self.model(site=self.site), site=self.site)
        if not form.is_valid():
            return self._render(request, form, item)
        try:
            self.save(form)
        except club_sites.PathTaken as taken:
            form.add_error(None, str(taken))
            return self._render(request, form, item)
        messages.success(request, "Saved.")
        return redirect("club_site", slug=self.club.slug)

    def save(self, form):
        form.save()


class ClubSitePostView(_SiteItemView):
    model = SitePost
    form_class = SitePostForm
    noun = "post"

    def save(self, form):
        data = form.cleaned_data
        club_sites.save_post(
            self.site,
            post=form.instance if form.instance.pk else None,
            title=data["title"],
            body=data["body"],
            published_on=data["published_on"],
            published=data["published"],
            members_only=data["members_only"],
        )


class ClubSiteOfficerView(_SiteItemView):
    model = SiteOfficer
    form_class = SiteOfficerForm
    noun = "board member"

    def save(self, form):
        if not form.instance.pk:
            last = self.site.officers.order_by("-order").values_list("order", flat=True).first() or 0
            form.instance.order = last + 1
        form.save()


class ClubSiteOrderView(_SiteEditorMixin, View):
    """A new order for the menu or the board, dragged into place: JSON ``{"items": [...]}``."""

    def post(self, request, slug, what):
        if what not in ("menu", "board"):
            raise Http404
        try:
            keys = json.loads(request.body or b"{}").get("items") or []
        except (ValueError, AttributeError):
            return JsonResponse({"error": "That order couldn't be read."}, status=400)
        if not isinstance(keys, list) or len(keys) > 500:
            return JsonResponse({"error": "That order couldn't be read."}, status=400)
        if what == "menu":
            moved = club_sites.reorder_menu(self.site, keys)
        else:
            moved = club_sites.reorder_board(self.site, keys)
        return JsonResponse({"moved": moved})


class ClubSiteBoardShowView(_SiteEditorMixin, View):
    """Put a member who has a club permission on the board page, or take them off."""

    def post(self, request, slug, member):
        member = get_object_or_404(ClubMember, club=self.club, pk=member, is_deleted=False)
        shown = request.POST.get("shown") == "1"
        if shown and not club_sites.holds_a_permission(member):
            # Only the members the list offers: otherwise any member's name could be put on the public
            # page by number, by someone who may not see the member list.
            raise Http404
        club_sites.show_on_board(self.site, member, shown)
        return redirect(f"{reverse('club_site', kwargs={'slug': self.club.slug})}#board")


class ClubSiteInlineSaveView(_SiteEditorMixin, View):
    """A page's title and text, changed in place on the club's own site: JSON ``{"title", "body"}``."""

    def post(self, request, slug, pk):
        page = get_object_or_404(SitePage, site=self.site, pk=pk)
        try:
            data = json.loads(request.body or b"{}")
        except ValueError:
            return JsonResponse({"error": "That couldn't be read."}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({"error": "That couldn't be read."}, status=400)
        title = str(data.get("title") if data.get("title") is not None else page.title).strip()[:255]
        if not title:
            return JsonResponse({"error": "The page needs a title."}, status=400)
        body = data.get("body")
        body = page.body if body is None else str(body)
        club_sites.save_page(self.site, request.user, page=page, title=title, path=page.path, body=body)
        return JsonResponse({"saved": True})


class ClubSiteMenuLinkView(_SiteItemView):
    model = SiteMenuLink
    form_class = SiteMenuLinkForm
    noun = "menu link"

    def save(self, form):
        if not form.instance.pk:
            form.instance.menu_order = club_sites.next_menu_position(self.site)
        form.save()


class ClubSiteSponsorLogoView(_SiteEditorMixin, View):
    """A sponsor's logo, for the website's sponsors page."""

    def post(self, request, slug, pk):
        vendor = get_object_or_404(DonationVendor, club=self.club, pk=pk, is_deleted=False)
        form = SponsorLogoForm(request.POST, request.FILES, instance=vendor)
        if form.is_valid():
            form.save()
            messages.success(request, f"Saved {vendor.name}'s logo.")
        else:
            messages.error(request, "That logo couldn't be used. Try a PNG or JPEG.")
        return redirect("club_site", slug=self.club.slug)


class ClubSiteFormView(_SiteEditorMixin, View):
    """Add, change or delete one website form and its questions."""

    def _form(self, pk):
        return get_object_or_404(SiteForm, site=self.site, pk=pk) if pk else None

    def _render(self, request, form, questions, item):
        # What a visitor sees, as saved, so the questions can be checked without leaving the editor.
        preview = site_forms.build(item) if item else None
        context = self._context(
            form=form, questions=questions, item=item, preview=preview, honeypot=site_forms.HONEYPOT
        )
        return render(request, "auctions/club_site/form_form.html", context)

    def get(self, request, slug, pk=None):
        item = self._form(pk)
        form = SiteFormForm(instance=item, site=self.site)
        return self._render(request, form, SiteFormFieldFormSet(instance=item or SiteForm(site=self.site)), item)

    def post(self, request, slug, pk=None):
        item = self._form(pk)
        if item and request.POST.get("action") == "delete":
            item.delete()
            messages.success(request, f"Deleted {item.title} and its answers.")
            return redirect("club_site", slug=self.club.slug)
        form = SiteFormForm(request.POST, instance=item or SiteForm(site=self.site), site=self.site)
        questions = SiteFormFieldFormSet(request.POST, instance=form.instance)
        if not (form.is_valid() and questions.is_valid()):
            return self._render(request, form, questions, item)
        with transaction.atomic():
            saved = form.save()
            questions.instance = saved
            questions.save()
        messages.success(request, f"Saved {saved.title}.")
        return redirect("club_site_form_edit", slug=self.club.slug, pk=saved.pk)


class ClubSiteFormAnswersView(_SiteEditorMixin, View):
    """What people sent through one form, as a list or a spreadsheet, and deleting one answer."""

    club_editors_only = True

    shown = 200

    def get(self, request, slug, pk):
        site_form = get_object_or_404(SiteForm, site=self.site, pk=pk)
        answers = site_form.submissions.select_related("invoice")
        if request.GET.get("download"):
            return self._csv(site_form, answers)
        rows = [(answer, site_forms.paid_label(answer)) for answer in answers[: self.shown]]
        context = self._context(site_form=site_form, rows=rows, total=answers.count(), keep_days=site_forms.KEEP_DAYS)
        return render(request, "auctions/club_site/form_answers.html", context)

    def post(self, request, slug, pk):
        site_form = get_object_or_404(SiteForm, site=self.site, pk=pk)
        if request.POST.get("action") == "delete":
            get_object_or_404(SiteFormSubmission, form=site_form, pk=request.POST.get("answer") or 0).delete()
            messages.success(request, "Deleted.")
        return redirect("club_site_form_answers", slug=self.club.slug, pk=site_form.pk)

    def _csv(self, site_form, answers):
        # Columns by label and how many times it came before, so two questions both called Notes stay two.
        columns = []

        def keyed(rows):
            seen = {}
            for row in rows:
                label = row.get("label") or ""
                seen[label] = seen.get(label, 0) + 1
                yield (label, seen[label]), row.get("value", "")

        for key, _value in keyed({"label": field.label} for field in site_form.fields.all()):
            columns.append(key)
        for answer in answers:
            for key, _value in keyed(answer.answers):
                if key not in columns:
                    columns.append(key)
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="form-{site_form.pk}.csv"'
        writer = csv.writer(response)
        header = ["Sent", "Name", "Email", *(label for label, _nth in columns), "Payment"]
        writer.writerow([csv_cell(cell) for cell in header])
        for answer in answers:
            values = dict(keyed(answer.answers))
            cells = [answer.created_on.isoformat(), answer.name, answer.email]
            cells += [values.get(column, "") for column in columns]
            cells.append(site_forms.paid_label(answer))
            writer.writerow([csv_cell(cell) for cell in cells])
        return response


class ClubSiteImportView(_SiteEditorMixin, View):
    """Bring the club's old WordPress site over, and how the last import went."""

    club_editors_only = True

    def get(self, request, slug):
        site_import.resume_copying(self.site)
        report = site_import.last_report(self.site)
        if not isinstance(report, dict):
            report = None
        source = request.GET.get("from") or (report or {}).get("source") or ""
        context = self._context(report=report, source=source)
        return render(request, "auctions/club_site/import.html", context)

    def post(self, request, slug):
        problem = site_import.start(self.site, request.POST.get("source"), request.user)
        if problem:
            messages.error(request, problem)
        else:
            messages.success(request, "Importing. This page shows how it went.")
        return redirect("club_site_import", slug=self.club.slug)


class ClubSiteDomainsView(_SiteEditorMixin, View):
    """The club's own domains: add one, see what to set at its DNS host, check it, make it the main one."""

    club_editors_only = True

    def get(self, request, slug):
        domains = list(self.site.domains.order_by("-is_primary", "pk"))
        for domain in domains:
            if not domain.verified and club_domains.enabled():
                domain.steps = club_domains.steps(self.site, domain.hostname)
                domain.steps_text = club_domains.steps_text(domain.hostname, domain.steps)
            if domain.forward_email and not domain.mail_ready:
                domain.mail_steps = club_mail.steps(domain)
        context = self._context(
            domains=domains,
            ready=club_domains.enabled(),
            mail_ready=club_mail.enabled(),
            subdomain_url=f"{self.site.subdomain}.{club_sites.site_domain()}",
        )
        return render(request, "auctions/club_site/domains.html", context)

    def post(self, request, slug):
        action = request.POST.get("action")
        if action == "add":
            domain, problem = club_domains.add(self.site, request.POST.get("hostname"))
            if problem:
                messages.error(request, problem)
            elif club_domains.check(domain) == "ok":
                messages.success(request, f"{domain.hostname} works.")
            return redirect("club_site_domains", slug=self.club.slug)
        try:
            pk = int(request.POST.get("domain") or 0)
        except ValueError:
            raise Http404 from None
        domain = get_object_or_404(ClubSiteDomain, site=self.site, pk=pk)
        if action == "remove":
            club_domains.remove(domain)
            messages.success(request, f"Removed {domain.hostname}.")
        elif action == "primary":
            club_domains.make_primary(domain)
        elif action == "forward":
            problem = club_mail.start(domain, request.POST.get("forward_to"))
            if problem:
                messages.error(request, problem)
        elif action == "stop_forward":
            club_mail.stop(domain)
        else:
            if domain.forward_email:
                club_mail.check(domain)
            outcome = club_domains.check(domain)
            if outcome == "ok":
                messages.success(request, f"{domain.hostname} works.")
            elif outcome == "unknown":
                messages.error(request, "Couldn't check just now. Try again in a minute.")
        return redirect("club_site_domains", slug=self.club.slug)
