"""A club's own website: the pages it serves on its own host, sign-in across to it, and the editor.

How a host is matched and why the rest of this site sits under ``/a/`` there is in
``auctions/club_sites.py``. The public views here run only on a club host (``request.club_site``);
the editor and the sign-in hand-off run on this site.
"""

from __future__ import annotations

import secrets
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from auctions import club_sites
from auctions.club_site_forms import (
    ClubSiteForm,
    SiteMenuLinkForm,
    SiteOfficerForm,
    SitePageForm,
    SitePostForm,
    SponsorLogoForm,
)
from auctions.models import DonationVendor, SiteMenuLink, SiteOfficer, SitePage, SitePageRevision, SitePost
from auctions.views.base import ClubViewMixin, safe_next_url

__all__ = [
    "ClubSiteEnableView",
    "ClubSiteMenuLinkView",
    "ClubSiteOfficerView",
    "ClubSitePostView",
    "ClubSiteSponsorLogoView",
    "ClubSitePageHistoryView",
    "ClubSitePageView",
    "ClubSiteView",
    "club_site_authorize",
    "club_site_page",
    "club_site_robots",
    "club_site_sso_callback",
    "club_site_sso_start",
    "club_site_to_main_site",
]

_SSO_SESSION_KEY = "club_site_sso"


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
    context = {
        **_chrome(request, site, can_edit),
        "page": page,
        # Sanitised again on the way out, so a tighter rule reaches pages saved before it.
        "body": club_sites.clean_body(page.body),
        **club_sites.section(page, request.user),
        "edit_url": _editor_url("club_site_page_edit", site, page.pk),
    }
    return render(request, "auctions/club_site/page.html", context)


def _chrome(request, site, can_edit):
    """What every page of a club's site draws around its content."""
    return {
        "site": site,
        "club": site.club,
        "menu": club_sites.menu(site, request.user),
        "can_edit": can_edit,
        "on_primary": club_sites.text_on(site.primary_color),
        "on_accent": club_sites.text_on(site.accent_color),
    }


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


def _may_see(request, site, page) -> bool:
    if club_sites.can_edit(request.user, site.club):
        return True
    return page.published and (not page.members_only or club_sites.is_member(site.club, request.user))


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
    state = secrets.token_urlsafe(24)
    request.session[_SSO_SESSION_KEY] = {"state": state, "next": next_url}
    query = urlencode({"host": host, "state": state})
    return HttpResponseRedirect(
        club_sites.main_site_url(reverse("club_site_authorize", urlconf=settings.ROOT_URLCONF)) + f"?{query}"
    )


def club_site_sso_callback(request):
    """Back on the club host with a code: start this host's own session for the account it names."""
    _club_site_or_404(request)
    pending = request.session.pop(_SSO_SESSION_KEY, None) or {}
    user = club_sites.redeem_code(
        request.GET.get("code", ""), club_sites.host_of(request), request.GET.get("state", "")
    )
    if user is None or not pending.get("state"):
        return HttpResponseBadRequest("That sign-in link has expired. Try signing in again.")
    if not secrets.compare_digest(str(pending["state"]), str(request.GET.get("state", ""))):
        return HttpResponseBadRequest("That sign-in link has expired. Try signing in again.")
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    next_url = pending.get("next") or "/"
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = "/"
    return HttpResponseRedirect(next_url)


@login_required
def club_site_authorize(request):
    """On this site: send a signed-in account back to the club host that asked, with a one-time code.

    Only a host that serves an enabled club site gets one, so this never redirects anywhere else.
    """
    host = (request.GET.get("host") or "").strip().lower()
    state = request.GET.get("state") or ""
    if not club_sites.signs_in_here(host) or not state or len(state) > 100:
        raise Http404
    code = club_sites.issue_code(request.user, host, state)
    scheme = "http" if settings.DEBUG else "https"
    target = f"{scheme}://{host}/sso/callback/?{urlencode({'code': code, 'state': state})}"
    # Only to the host the club's site is stored under, not merely one that looked it up.
    site = club_sites.site_for_host(host)
    home = f"{site.subdomain}.{club_sites.site_domain()}" if site else ""
    if url_has_allowed_host_and_scheme(target, allowed_hosts={home}, require_https=not settings.DEBUG):
        return HttpResponseRedirect(target)
    raise Http404


# ------------------------------------------------------------------------------------------ editor


class _SiteEditorMixin(LoginRequiredMixin, ClubViewMixin):
    """Its settings editors, once the club's website is turned on."""

    active_tab = "site"

    def dispatch(self, request, *args, **kwargs):
        self.get_club(kwargs.get("slug", ""))
        if request.user.is_authenticated:
            if not self.club.site_enabled:
                raise Http404
            if not club_sites.can_edit(request.user, self.club):
                raise PermissionDenied
            self.site = club_sites.site_for_club(self.club)
        return super().dispatch(request, *args, **kwargs)

    def _context(self, **extra):
        return {"club": self.club, "site": self.site, "view": self, **extra}


class ClubSiteView(_SiteEditorMixin, View):
    """The club's website: its address, colours and pages."""

    def get(self, request, slug):
        return render(request, "auctions/club_site/settings.html", self._page_context(ClubSiteForm(instance=self.site)))

    def post(self, request, slug):
        form = ClubSiteForm(request.POST, instance=self.site)
        if not form.is_valid():
            return render(request, "auctions/club_site/settings.html", self._page_context(form))
        old = club_sites.site_for_club(self.club, create=False)
        club_sites.forget_site(old)
        form.save()
        club_sites.forget_site(self.site)
        messages.success(request, "Saved.")
        return redirect("club_site", slug=self.club.slug)

    def _page_context(self, form):
        return self._context(
            form=form,
            pages=self.site.pages.all(),
            posts=self.site.posts.all()[:50],
            officers=self.site.officers.all(),
            links=self.site.menu_links.all(),
            sponsors=club_sites.sponsors(self.club),
            site_url=club_sites.site_url(self.site),
        )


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
            menu_order=data["menu_order"],
            kind=data["kind"],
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


class ClubSiteMenuLinkView(_SiteItemView):
    model = SiteMenuLink
    form_class = SiteMenuLinkForm
    noun = "menu link"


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
