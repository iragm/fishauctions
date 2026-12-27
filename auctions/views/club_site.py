"""A club's own website: the pages it serves on its own host, sign-in across to it, and the editor.

How a host is matched and why the rest of this site sits under ``/a/`` there is in
``auctions/club_sites.py``. The public views here run only on a club host (``request.club_site``);
the editor and the sign-in hand-off run on this site.
"""

from __future__ import annotations

import csv
import json
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from dal import autocomplete
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Q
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
from django.utils.text import slugify
from django.views import View

from auctions import club_discord, club_domains, club_events, club_mail, club_sites, site_forms, site_import
from auctions.client_ip import rate_limit_address
from auctions.club_site_forms import (
    ClubSiteForm,
    FooterForm,
    SiteFormFieldFormSet,
    SiteFormForm,
    SiteMenuLinkForm,
    SiteOfficerForm,
    SitePageForm,
    SitePostForm,
    SponsorForm,
    SponsorLogoForm,
)
from auctions.history import record_club_history
from auctions.models import (
    ClubEvent,
    ClubMember,
    ClubSite,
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
    check_club_permission,
    club_from_url,
    remembering_club_members,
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
    "ClubSiteThemeView",
    "ClubSitePagesView",
    "ClubSitePostsView",
    "ClubSiteSponsorsView",
    "ClubSiteLogoView",
    "ClubSiteInlineSaveView",
    "ClubSiteOrderView",
    "ClubSiteDialogView",
    "ClubSiteFormsView",
    "ClubEventAutocomplete",
    "ClubSiteSponsorView",
    "ClubSiteImportProgressView",
    "ClubSiteAddressCheckView",
    "club_current_auction",
    "club_next_event",
    "ClubSitePictureView",
    "club_site_authorize",
    "club_site_logout",
    "club_site_confirm",
    "club_site_page",
    "club_site_robots",
    "club_site_sitemap",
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
    if request.method in ("GET", "HEAD"):
        # A page view asks "is this visitor a member, an editor, an officer?" six to ten times; one lookup.
        with remembering_club_members():
            return _club_site_page(request, path)
    return _club_site_page(request, path)


def _club_site_page(request, path=""):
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
    if page is None and not path and moved_to is None:
        # No home page yet: the club's own one, with its events, auction and announcements and no words.
        page = SitePage(site=site, path="", title=site.club.name, body=site.club.description or "", published=True)
    if page is None or (not page.published and not can_edit):
        raise Http404
    if page.members_only and not (can_edit or club_sites.is_member(site.club, request.user)):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('account_login')}?{urlencode({'next': request.get_full_path()})}")
        return _members_only(request, site)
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
        **(club_sites.event_actions(site.club, request.user) if page.kind == "events" else {}),
        "edit_url": _editor_url("club_site_page_edit", site, page.pk) if page.pk else "",
        "inline_url": reverse("club_site_page_inline", kwargs={"slug": site.club.slug, "pk": page.pk})
        if can_edit and page.pk
        else "",
        "announcements": club_sites.home_announcements(site) if not page.path else [],
        "seo": club_sites.seo(
            site,
            request,
            title=page.title if page.path else site.club.name,
            html_body=page.body or (site.club.description if not page.path else ""),
            path=canonical,
            noindex=page.members_only or not page.published,
            structured=[club_sites.organization_ld(site)] if not page.path else [],
        ),
        "discord_banner": club_discord.banner_for(request, site.club),
        **(club_sites.home_extras(site, request.user) if not page.path else {}),
        # Arrived from "Edit" on the editor's list of pages: start in edit mode.
        "start_editing": can_edit and request.GET.get("edit") == "1",
        **_form_context(request, site_form, visitor),
    }
    return _counted(request, site, page.path, render(request, "auctions/club_site/page.html", context))


def _counted(request, site, path, response):
    """``response``, with the visit counted (``club_sites.count_visit``)."""
    if club_sites.count_visit(request, site, path):
        tomorrow = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        response.set_cookie(
            club_sites.VISITOR_COOKIE,
            timezone.localdate().isoformat(),
            expires=tomorrow,
            secure=not settings.DEBUG,
            httponly=True,
            samesite="Lax",
        )
    return response


def _form_context(request, site_form, visitor):
    if site_form is None:
        return {}
    club = site_form.site.club
    closed = ""
    membership = _join_membership(request, site_form)
    if not site_form.is_open:
        closed = "This form is closed."
    elif site_form.kind == SiteForm.KIND_EVENT and site_forms.spaces_left(site_form) == 0:
        closed = "It's full."
    elif site_form.kind == SiteForm.KIND_JOIN and not membership and not club.allow_joining:
        closed = "This club isn't taking new members here right now."
    sent = request.GET.get("sent") == str(site_form.pk)
    return {
        "membership": membership,
        "site_form": site_form,
        "visitor_form": visitor,
        "form_closed": closed,
        "form_sent": sent,
        "form_thanks": _thanks(request, site_form, membership),
        "needs_sign_in": site_form.kind == SiteForm.KIND_JOIN and not request.user.is_authenticated,
        "sign_in_url": f"{reverse('account_login')}?{urlencode({'next': request.path})}",
        "signed_out": not request.user.is_authenticated,
        "honeypot": site_forms.HONEYPOT,
        "accounts_host": club_sites.site_domain(),
        "pays_online": bool(site_form.price) and site_forms.takes_payment(site_form.site.club),
    }


def _thanks(request, site_form, membership) -> str:
    if site_form.kind == SiteForm.KIND_JOIN and not request.user.is_authenticated:
        return "Check your email for the link that finishes joining."
    if site_form.kind == SiteForm.KIND_JOIN and membership:
        # Shown in place of the form from now on, so the thanks says what happened.
        return site_form.thanks or "Welcome to the club!"
    if site_form.thanks:
        return site_form.thanks
    if site_form.kind == SiteForm.KIND_MAILING:
        # Set only for the signed-in owner of an address already confirmed (_send_form): telling anyone who
        # typed an address that it's on the list would say who is.
        return "You're on the list." if request.GET.get("listed") == "1" else "Check your email to confirm."
    return "Thanks, it's sent."


def _join_membership(request, site_form) -> dict:
    """For someone already in the club looking at its join form: until when, where their card is, and
    where to renew if it's due. Empty for everyone else."""
    if site_form.kind != SiteForm.KIND_JOIN or not request.user.is_authenticated:
        return {}
    club = site_form.site.club
    member = (
        ClubMember.objects.filter(club=club, user=request.user, is_deleted=False)
        .select_related("club", "membership_carried_by__club")
        .order_by("-pk")
        .first()
    )
    if member is None:
        return {}
    _, _, should_pay, _ = _membership_renewal_state(club, member)
    paid = member.renews_through.is_paid_member
    return {
        # Dues not paid (never, or lapsed): they're on the list, but not "a member until" anything.
        "current": paid or not club.charges_dues,
        "until": member.renews_through.membership_expiration_date if paid else None,
        "card_url": reverse("club_member_by_uuid", kwargs={"slug": club.slug, "uuid": member.uuid}),
        "renew_url": reverse("club_membership_pay", kwargs={"slug": club.slug}) if should_pay else "",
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
    listed = (
        site_form.kind == SiteForm.KIND_MAILING
        and submission.confirmed_on is not None
        and request.user.is_authenticated
        and _owns_verified_email(request.user, submission.email)
    )
    return HttpResponseRedirect(f"{club_sites.page_url(page.path)}?sent={site_form.pk}{'&listed=1' if listed else ''}")


def _owns_verified_email(user, email) -> bool:
    from allauth.account.models import EmailAddress

    return bool(email) and EmailAddress.objects.filter(user=user, email__iexact=email, verified=True).exists()


def _chrome(request, site, can_edit):
    """What every page of a club's site draws around its content (``club_sites.chrome``)."""
    data = club_sites.chrome(request, site, can_edit)
    return {**data, "chrome": data, "silent_sign_in_url": _silent_sign_in_url(request)}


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
    """An editor's page for this page or post, on this same host through /a/, so the editor stays here."""
    return reverse(name, kwargs={"slug": site.club.slug, "pk": pk})


def _post(request, site, post):
    can_edit = club_sites.can_edit(request.user, site.club)
    if not post.published and not can_edit:
        raise Http404
    if post.members_only and not (can_edit or club_sites.is_member(site.club, request.user)):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('account_login')}?{urlencode({'next': request.get_full_path()})}")
        return _members_only(request, site)
    canonical = club_sites.post_url(post)
    if request.path != canonical:
        return HttpResponseRedirect(canonical)
    context = {
        **_chrome(request, site, can_edit),
        "post": post,
        "body": club_sites.clean_body(post.body),
        "edit_url": _editor_url("club_site_post_edit", site, post.pk),
        "seo": club_sites.seo(
            site,
            request,
            title=post.title,
            html_body=post.body,
            path=canonical,
            noindex=post.members_only or not post.published,
            kind="article",
        ),
    }
    return _counted(request, site, canonical, render(request, "auctions/club_site/post.html", context))


def _event(request, site, event, events_page):
    """One of the club's events, on its own site and in its own look, under the events page that lists it."""
    if not _may_see(request, site, events_page):
        raise Http404
    auction = event.related_auction
    if auction is not None:
        # The auction's own page says everything this one would, the club's words for it included.
        return HttpResponseRedirect(auction.get_absolute_url())
    canonical = club_sites.event_path(events_page, event)
    if request.path != canonical:
        return HttpResponseRedirect(canonical)
    image = request.build_absolute_uri(event.image.url) if event.image else ""
    context = {
        **_chrome(request, site, club_sites.can_edit(request.user, site.club)),
        "event": event,
        "events_page": events_page,
        "back_url": club_sites.page_url(events_page.path),
        "calendar": club_sites.calendar_links(site, footer=False),
        "share_url": club_sites.absolute_url(site, canonical),
        "seo": club_sites.seo(
            site,
            request,
            title=event.title,
            html_body=event.description,
            path=canonical,
            image=image or None,
            noindex=events_page.members_only or not events_page.published,
            structured=[club_sites.event_ld(site, event, canonical, image or club_sites.logo_url(site))],
        ),
    }
    return _counted(request, site, canonical, render(request, "auctions/club_site/event.html", context))


def _members_only(request, site):
    """A signed-in visitor who isn't a member, or whose membership lapsed: where to sort that out, not a 404."""
    context = {**_chrome(request, site, False), "analytics_id": ""}
    return render(request, "auctions/club_site/members_only.html", context, status=403)


def _may_see(request, site, page) -> bool:
    if club_sites.can_edit(request.user, site.club):
        return True
    return page.published and (not page.members_only or club_sites.is_member(site.club, request.user))


def club_site_confirm(request, token):
    """A mailing-list sign-up's, or a join's, confirmation link: a button, so a mail scanner opening it
    confirms nothing. A join's button signs the person in (making the account if there isn't one) and
    joins them, then on to their dues as the join form itself would."""
    from auctions import login_code

    site = _club_site_or_404(request)
    done = used = elsewhere = refused = False
    if request.method == "POST":
        found = site_forms.link_for(token)
        if found is not None and found.form.site_id != site.pk:
            raise Http404
        joining = found is not None and found.form.kind == SiteForm.KIND_JOIN
        if joining and not club_sites.signs_in_here(club_sites.host_of(request)):
            raise Http404
        signed_in = request.user.is_authenticated
        if joining and signed_in and not login_code.counts_for(request.user, found.email):
            # Signed in as somebody else: never swap accounts on a link that could be anyone's.
            elsewhere = True
            expired = False
        else:
            submission = site_forms.confirm(token) if found is not None else None
            # An old or mangled link: say so, rather than a page that isn't there.
            expired = submission is None
            done = not expired
            if done and joining:
                if not submission.confirmed_now and signed_in:
                    # A second tap, by the person the first one signed in.
                    return _joined(site, submission, request.user)
                response = _finish_join(request, site, submission) if submission.confirmed_now else None
                if response is not None:
                    return response
                done = False
                used = not submission.confirmed_now
                refused = submission.confirmed_now
                if refused:
                    # Nobody was signed in or joined, so the link still works once that's sorted out.
                    SiteFormSubmission.objects.filter(pk=submission.pk).update(confirmed_on=None)
    else:
        expired = False
    # No analytics here: the address holds the token.
    context = {
        **_chrome(request, site, False),
        "done": done,
        "expired": expired,
        "used": used,
        "elsewhere": elsewhere,
        "refused": refused,
        "sign_in_url": f"{reverse('account_login')}?{urlencode({'next': '/'})}",
        "analytics_id": "",
    }
    return render(request, "auctions/club_site/confirm.html", context)


def _finish_join(request, site, submission):
    """A join link's first click: signed in and joined, then ``_joined``. None when its address can't
    sign in here (they sign in the usual way instead)."""
    user = site_forms.finish_join(request, submission)
    if user is None:
        return None
    return _joined(site, submission, user)


def _joined(site, submission, user):
    """After joining by link: on to the dues if they're owed, else the join page saying they're in."""
    club = site.club
    member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    if member is not None:
        _, _, should_pay, _ = _membership_renewal_state(club, member)
        if should_pay:
            invoice = _get_or_create_membership_invoice(club, member)
            response = redirect(reverse("invoice_no_login", kwargs={"uuid": invoice.no_login_link}))
            response.delete_cookie(_SIGNED_OUT_COOKIE)
            return response
    page = site.pages.filter(form=submission.form, published=True).order_by("menu_order", "pk").first()
    where = f"{club_sites.page_url(page.path)}?sent={submission.form_id}" if page else "/"
    response = HttpResponseRedirect(where)
    response.delete_cookie(_SIGNED_OUT_COOKIE)
    return response


def club_site_logout(request):
    """Signing out of a club's site: the menu's button posts here and the visitor stays where they were.
    Only this host's session ends. A plain visit signs nobody out."""
    _club_site_or_404(request)
    back = safe_next_url(request, "/")
    if request.method != "POST":
        return HttpResponseRedirect(back)
    logout(request)
    response = HttpResponseRedirect(back)
    response.set_cookie(
        _SIGNED_OUT_COOKIE, "1", max_age=365 * 86400, secure=not settings.DEBUG, httponly=True, samesite="Lax"
    )
    return response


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
    site = _club_site_or_404(request)
    sitemap = f"{club_sites.site_url(site)}sitemap.xml"
    return HttpResponse(
        f"User-agent: *\nAllow: /a/auctions/\nAllow: /a/lots/\nDisallow: /a/\nDisallow: /sso/\nSitemap: {sitemap}\n",
        content_type="text/plain",
    )


def club_site_sitemap(request):
    """``/sitemap.xml``: the public pages, news posts and events of this club's site, on its primary host."""
    site = _club_site_or_404(request)
    return HttpResponse(club_sites.sitemap_xml(site), content_type="application/xml")


def club_site_sso_start(request):
    """``/a/login/`` on a club host: sign in on this site, which hands back a one-time code."""
    site = _club_site_or_404(request)
    host = club_sites.host_of(request)
    if not club_sites.signs_in_here(host):
        # A club domain whose DNS doesn't (or no longer) point only here: sign in on the club's own
        # address with us instead, which always can, rather than a page that isn't there.
        if request.GET.get("silent") == "1":
            # Only the quiet check: the visitor stays on the club's domain, still signed out.
            return HttpResponseRedirect(safe_next_url(request, "/"))
        fallback = f"{site.subdomain}.{club_sites.site_domain()}"
        if fallback == host or not club_sites.signs_in_here(fallback):
            raise Http404
        scheme = "http" if settings.DEBUG else "https"
        return HttpResponseRedirect(f"{scheme}://{fallback}{request.get_full_path()}")
    next_url = safe_next_url(request, "/")
    if request.user.is_authenticated:
        return HttpResponseRedirect(next_url)
    silent = request.GET.get("silent") == "1"
    if not silent and request.GET.get("go") != "1":
        # Say where they're going first: a club's site handing over to another site's sign-in page,
        # unannounced, looks like phishing.
        query = request.GET.copy()
        query["go"] = "1"
        context = {
            **_chrome(request, request.club_site, False),
            "continue_url": f"{request.path}?{query.urlencode()}",
            "back_url": next_url,
            "accounts_host": club_sites.site_domain(),
            "analytics_id": "",
        }
        return render(request, "auctions/club_site/sign_in.html", context)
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
        return _sign_in_again(request, next_url)
    user = club_sites.redeem_code(
        request.GET.get("code", ""), club_sites.host_of(request), request.GET.get("state", "")
    )
    if user is None:
        if pending.get("silent"):
            return HttpResponseRedirect(next_url)
        return _sign_in_again(request, next_url)
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    response = HttpResponseRedirect(next_url)
    response.delete_cookie(_SIGNED_OUT_COOKIE)
    return response


def _sign_in_again(request, next_url):
    """A used, stale or other tab's sign-in coming back: start it over (one click), not an error page.

    With no session cookie at all the browser isn't keeping one here, and starting over would only loop.
    """
    if not request.COOKIES.get(settings.SESSION_COOKIE_NAME):
        return HttpResponseBadRequest("Turn on cookies for this site to sign in.")
    return HttpResponseRedirect(f"{reverse('account_login')}?{urlencode({'next': next_url})}")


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
    """The club's website settings, as rows like club Setup, with a note for each page most sites want."""

    def get(self, request, slug):
        can_manage = club_sites.can_manage(request.user, self.club)
        site_url = club_sites.site_url(self.site).rstrip("/")
        board = self.site.pages.filter(kind=SitePage.KIND_BOARD).first()
        if board:
            board.edit_url = f"{site_url}{club_sites.page_url(board.path)}?edit=1"
        imported = bool(site_import.last_report(self.site)) or self.site.media.exclude(source_url="").exists()
        context = self._context(
            can_manage=can_manage,
            board_page=board,
            page_count=self.site.pages.count(),
            missing=club_sites.missing_pages(self.site),
            site_url=site_url + "/",
            site_address=f"{self.site.subdomain}.{club_sites.site_domain()}",
            own_domain=club_sites.primary_host(self.site),
            imported=imported,
            # The numbers are on the club's stats page, which asks for permission_view too.
            may_see_visits=can_manage and check_club_permission(request.user, self.club, "permission_view"),
        )
        return render(request, "auctions/club_site/settings.html", context)


class ClubSiteThemeView(_SiteEditorMixin, View):
    """How every page looks, the address here, how much news and how many events the pages show, and
    the club's own Google Analytics."""

    def _form(self, data=None):
        return ClubSiteForm(data, instance=self.site, can_manage=club_sites.can_manage(self.request.user, self.club))

    def get(self, request, slug):
        return render(request, "auctions/club_site/theme.html", self._context(form=self._form()))

    def post(self, request, slug):
        form = self._form(request.POST)
        if not form.is_valid():
            return render(request, "auctions/club_site/theme.html", self._context(form=form))
        old = club_sites.site_for_club(self.club, create=False)
        old_host = f"{old.subdomain}.{club_sites.site_domain()}" if old else ""
        club_sites.forget_site(old)
        form.save()
        club_sites.forget_site(self.site)
        club_sites.sync_homepage(self.site, moved_from={old_host})
        if form.has_changed():
            record_club_history(self.club, "SETTINGS", "Changed the website's", request.user, form)
        messages.success(request, "Saved.")
        return redirect("club_site", slug=self.club.slug)


class ClubSitePagesView(_SiteEditorMixin, View):
    """Every page of the website, each opening on the website ready to edit, and the deleted ones, which
    POST restores."""

    def get(self, request, slug):
        site_url = club_sites.site_url(self.site).rstrip("/")
        pages = list(self.site.pages.all())
        for page in pages:
            page.edit_url = f"{site_url}{club_sites.page_url(page.path)}?edit=1"
        context = self._context(pages=pages, deleted_pages=club_sites.deleted_pages(self.site))
        return render(request, "auctions/club_site/pages.html", context)

    def post(self, request, slug):
        pk = request.POST.get("restore") or ""
        if not pk.isdecimal():
            raise Http404
        page = get_object_or_404(club_sites.deleted_pages(self.site), pk=int(pk))
        note = club_sites.restore_page(page)
        _history(self.club, request.user, f"Restored the website page {page.title}")
        messages.success(request, f"Restored {page.title}. {note}".strip())
        return redirect("club_site_pages", slug=self.club.slug)


class ClubSitePostsView(_SiteEditorMixin, View):
    """The website's news posts."""

    def get(self, request, slug):
        return render(request, "auctions/club_site/posts.html", self._context(posts=self.site.posts.all()))


class ClubSiteSponsorsView(_SiteEditorMixin, View):
    """The sponsors the website thanks: donors marked received, and any added by hand, each with a logo."""

    def get(self, request, slug):
        context = self._context(
            sponsors=club_sites.sponsors(self.club),
            may_add_sponsors=may_add_sponsors(request.user, self.club),
            # Donation tracking's settings are for the club's own editors.
            can_manage=club_sites.can_manage(request.user, self.club),
        )
        return render(request, "auctions/club_site/sponsors.html", context)


class ClubSiteLogoView(_SiteEditorMixin, View):
    """The logo's height in the header, dragged in edit mode: JSON ``{"height": pixels}``."""

    def post(self, request, slug):
        try:
            height = int(json.loads(request.body or b"{}").get("height"))
        except (ValueError, TypeError, AttributeError, OverflowError):
            return JsonResponse({"error": "That couldn't be read."}, status=400)
        self.site.logo_height = max(club_sites.LOGO_MIN, min(club_sites.LOGO_MAX, height))
        self.site.save(update_fields=["logo_height"])
        club_sites.forget_site(self.site)
        _history(self.club, request.user, f"Set the website's logo to {self.site.logo_height} pixels tall")
        return JsonResponse({"height": self.site.logo_height})


class ClubSitePageView(_SiteEditorMixin, View):
    """Add, change or delete one page."""

    def _page(self, pk):
        return get_object_or_404(SitePage, site=self.site, pk=pk) if pk else None

    def get(self, request, slug, pk=None):
        page = self._page(pk)
        initial = {}
        if page is None and request.GET.get("kind") == "home":
            initial = {"title": "Home", "path": ""}
        elif page is None and (request.GET.get("form") or "").isdecimal():
            # "Put it on a new page", from a form that isn't on one yet.
            site_form = SiteForm.objects.filter(site=self.site, pk=int(request.GET["form"])).first()
            if site_form is not None:
                initial = {"title": site_form.title, "path": slugify(site_form.title), "form": site_form}
        elif page is None and request.GET.get("kind") in dict(SitePage.KIND_CHOICES):
            initial = {"kind": request.GET["kind"], "title": dict(SitePage.KIND_CHOICES)[request.GET["kind"]]}
            if initial["kind"] == SitePage.KIND_PAGE:
                initial = {}
        form = SitePageForm(instance=page, site=self.site, initial=initial)
        return render(request, "auctions/club_site/page_form.html", self._context(form=form, page=page))

    def post(self, request, slug, pk=None):
        page = self._page(pk)
        if page and request.POST.get("action") == "delete":
            club_sites.delete_page(page)
            _history(self.club, request.user, f"Deleted the website page {page.title}")
            messages.success(request, f"Deleted {page.title}.")
            return redirect("club_site_pages", slug=self.club.slug)
        form = SitePageForm(request.POST, instance=page or SitePage(site=self.site), site=self.site)
        if not form.is_valid():
            return render(request, "auctions/club_site/page_form.html", self._context(form=form, page=page))
        data = form.cleaned_data
        try:
            saved = self._save(request, page, data)
        except club_sites.PathTaken as taken:
            form.add_error("path", str(taken))
            return render(request, "auctions/club_site/page_form.html", self._context(form=form, page=page))
        _history(self.club, request.user, f"{'Changed' if page else 'Added'} the website page {saved.title}")
        if page is None:
            # A new page is written on the page itself, in the editor there.
            site_url = club_sites.site_url(self.site).rstrip("/")
            return redirect(f"{site_url}{club_sites.page_url(saved.path)}?edit=1")
        messages.success(request, f"Saved {saved.title}.")
        return redirect("club_site_pages", slug=self.club.slug)

    def _save(self, request, page, data):
        return club_sites.save_page(
            self.site,
            request.user,
            page=page,
            title=data["title"],
            path=data["path"],
            body=page.body if page else "",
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
        pk = request.POST.get("revision") or ""
        if not pk.isdecimal():
            raise Http404
        revision = get_object_or_404(SitePageRevision, page=page, pk=int(pk))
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
        _history(self.club, request.user, f"Turned the website {'on' if self.club.site_enabled else 'off'}")
        messages.success(request, f"Website {'on' if self.club.site_enabled else 'off'}.")
        return redirect("club_detail", slug=self.club.slug)


class _SiteItemView(_SiteEditorMixin, View):
    """Add, change or delete one post, board member or menu link: one form, one model, one template."""

    model = None
    form_class = None
    noun = ""
    #: The list it goes back to.
    back = "club_site"

    def _item(self, pk):
        return get_object_or_404(self.model, site=self.site, pk=pk) if pk else None

    def _render(self, request, form, item):
        back_url = reverse(self.back, kwargs={"slug": self.club.slug})
        context = self._context(form=form, item=item, noun=self.noun, back_url=back_url)
        return render(request, "auctions/club_site/item_form.html", context)

    def get(self, request, slug, pk=None):
        item = self._item(pk)
        return self._render(request, self.form_class(instance=item, site=self.site), item)

    def post(self, request, slug, pk=None):
        item = self._item(pk)
        if item and request.POST.get("action") == "delete":
            item.delete()
            _history(self.club, request.user, f"Deleted a website {self.noun}: {_label(item)}")
            messages.success(request, f"Deleted the {self.noun}.")
            return redirect(self.back, slug=self.club.slug)
        form = self.form_class(request.POST, request.FILES, instance=item or self.model(site=self.site), site=self.site)
        if not form.is_valid():
            return self._render(request, form, item)
        try:
            self.save(form)
        except club_sites.PathTaken as taken:
            form.add_error(None, str(taken))
            return self._render(request, form, item)
        _history(
            self.club, request.user, f"{'Changed' if item else 'Added'} a website {self.noun}: {_label(form.instance)}"
        )
        messages.success(request, "Saved.")
        return redirect(self.back, slug=self.club.slug)

    def save(self, form):
        form.save()


class ClubSitePostView(_SiteItemView):
    back = "club_site_posts"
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
        if what not in ("menu", "board", "footer"):
            raise Http404
        try:
            keys = json.loads(request.body or b"{}").get("items") or []
        except (ValueError, AttributeError):
            return JsonResponse({"error": "That order couldn't be read."}, status=400)
        if not isinstance(keys, list) or len(keys) > 500:
            return JsonResponse({"error": "That order couldn't be read."}, status=400)
        if what == "menu":
            moved = club_sites.reorder_menu(self.site, keys)
        elif what == "footer":
            moved = club_sites.reorder_footer(self.site, keys)
        else:
            moved = club_sites.reorder_board(self.site, keys)
        if moved:
            _history(self.club, request.user, f"Rearranged the website's {what}")
        return JsonResponse({"moved": moved})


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


class ClubSiteDialogView(_SiteEditorMixin, View):
    """The small forms edit mode opens on the club's own site: a menu or footer link, someone on the board,
    the footer, a page's settings, or a new page. GET is the form; POST answers JSON when it saved, or the
    form again with its problems."""

    kinds = ("link", "officer", "footer", "page", "newpage")
    nouns = {"link": "link", "officer": "board member", "footer": "footer", "page": "page", "newpage": "page"}

    def dispatch(self, request, *args, **kwargs):
        if kwargs.get("what") not in self.kinds:
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def _item(self, what, pk):
        model = {"link": SiteMenuLink, "officer": SiteOfficer, "page": SitePage}.get(what)
        if model is None:
            return None
        if what == "page" and not pk:
            raise Http404
        return get_object_or_404(model, site=self.site, pk=pk) if pk else None

    def _form(self, what, item, data=None, files=None):
        if what == "link":
            return SiteMenuLinkForm(data, instance=item or SiteMenuLink(site=self.site), site=self.site)
        if what == "officer":
            return SiteOfficerForm(data, files, instance=item or SiteOfficer(site=self.site), site=self.site)
        if what == "footer":
            return FooterForm(data, site=self.site, can_manage=club_sites.can_manage(self.request.user, self.club))
        form = SitePageForm(data, instance=item or SitePage(site=self.site), site=self.site)
        if what == "newpage":
            # A new page starts with a title and an address; everything else is on the page itself.
            for name in ("form", "published", "members_only", "show_in_menu"):
                form.fields.pop(name, None)
            form.fields["kind"].initial = request_kind(self.request)
            if self.site.pages.filter(path="").exists():
                form.fields["path"].widget.attrs["data-suggest"] = "1"
        return form

    def _render(self, request, what, item, form, status=200):
        place = request.GET.get("place") or (item.place if what == "link" and item else "menu")
        headings = {
            "link": (
                "Change the link"
                if item
                else ("Add a link to the footer" if place == "footer" else "Add a link to the menu")
            ),
            "officer": "Change their details" if item else "Add someone to the board",
            "footer": "Edit footer",
            "page": "Page settings",
            "newpage": "Add a page",
        }
        query = f"?place={place}" if what == "link" and not item else ""
        context = {
            "form": form,
            "heading": headings[what],
            "action": request.path + query,
            "can_delete": bool(item),
            "delete_label": {"link": "Delete this link", "officer": "Take them off", "page": "Delete this page"}.get(
                what, ""
            ),
            "page_addresses": [
                *[(page.title, club_sites.page_url(page.path)) for page in self.site.pages.filter(published=True)],
                ("Current auction", club_sites.current_auction_address(self.club)),
            ]
            if what == "link"
            else [],
        }
        return render(request, "auctions/club_site/dialog.html", context, status=status)

    def get(self, request, slug, what, pk=None):
        item = self._item(what, pk)
        return self._render(request, what, item, self._form(what, item))

    def post(self, request, slug, what, pk=None):
        item = self._item(what, pk)
        if item is not None and request.POST.get("action") == "delete":
            if what == "page":
                club_sites.delete_page(item)
            else:
                item.delete()
            _history(self.club, request.user, f"Deleted a website {self.nouns[what]}: {_label(item)}")
            return JsonResponse({"saved": True, "go": "/" if what == "page" else ""})
        form = self._form(what, item, request.POST, request.FILES)
        if not form.is_valid():
            return self._render(request, what, item, form, status=400)
        try:
            go = self._save(request, what, item, form)
        except club_sites.PathTaken as taken:
            form.add_error("path", str(taken))
            return self._render(request, what, item, form, status=400)
        if what != "footer":
            label = form.cleaned_data.get("title") or _label(form.instance)
            _history(self.club, request.user, f"{'Changed' if item else 'Added'} a website {self.nouns[what]}: {label}")
        return JsonResponse({"saved": True, "go": go})

    def _save(self, request, what, item, form):
        if what == "link":
            if not item:
                place = "footer" if request.GET.get("place") == "footer" else "menu"
                form.instance.place = place
                form.instance.menu_order = (
                    club_sites.next_footer_position(self.site)
                    if place == "footer"
                    else club_sites.next_menu_position(self.site)
                )
            form.save()
            return ""
        if what == "officer":
            if not item:
                last = self.site.officers.order_by("-order").values_list("order", flat=True).first() or 0
                form.instance.order = last + 1
            form.save()
            return ""
        if what == "footer":
            form.save()
            if form.has_changed():
                record_club_history(self.club, "SETTINGS", "Changed the website footer's", request.user, form)
            return ""
        data = form.cleaned_data
        if what == "newpage":
            page = club_sites.save_page(
                self.site,
                request.user,
                title=data["title"],
                path=data["path"],
                body="",
                kind=data["kind"],
                menu_order=club_sites.next_menu_position(self.site),
            )
            return f"{club_sites.page_url(page.path)}?edit=1"
        # As stored: the form's is_valid() has already written the new address onto ``item``.
        old_path = SitePage.objects.filter(pk=item.pk).values_list("path", flat=True).first()
        page = club_sites.save_page(
            self.site,
            request.user,
            page=item,
            title=data["title"],
            path=data["path"],
            body=item.body,
            kind=data["kind"],
            form=data.get("form"),
            published=data["published"],
            members_only=data["members_only"],
            show_in_menu=data["show_in_menu"],
        )
        return club_sites.page_url(page.path) if page.path != old_path else ""


def request_kind(request) -> str:
    kind = request.GET.get("kind") or SitePage.KIND_PAGE
    return kind if kind in dict(SitePage.KIND_CHOICES) else SitePage.KIND_PAGE


class ClubSitePictureView(_SiteEditorMixin, View):
    """A picture put on a page in edit mode: shrunk, kept as the site's own file, and its address returned."""

    def post(self, request, slug):
        url, problem = club_sites.save_picture(self.site, request.FILES.get("picture"))
        if problem:
            return JsonResponse({"error": problem}, status=400)
        return JsonResponse({"url": url})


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
        # Only the sponsors the page lists: a website editor doesn't otherwise touch donation records.
        vendor = get_object_or_404(club_sites.sponsors(self.club), pk=pk)
        form = SponsorLogoForm(request.POST, request.FILES, instance=vendor)
        if form.is_valid():
            form.save()
            _history(self.club, request.user, f"Changed {vendor.name}'s logo on the website")
            messages.success(request, f"Saved {vendor.name}'s logo.")
        else:
            messages.error(request, "That logo couldn't be used. Try a PNG or JPEG.")
        return redirect("club_site_sponsors", slug=self.club.slug)


class ClubSiteFormView(_SiteEditorMixin, View):
    """Add, change or delete one website form and its questions."""

    def _form(self, pk):
        return get_object_or_404(SiteForm, site=self.site, pk=pk) if pk else None

    def _render(self, request, form, questions, item):
        # What a visitor sees, as saved, so the questions can be checked without leaving the editor.
        preview = site_forms.build(item) if item else None
        context = self._context(
            form=form,
            questions=questions,
            item=item,
            preview=preview,
            honeypot=site_forms.HONEYPOT,
            warnings=site_forms.warnings(item) if item else [],
            # Answers, and the club settings a warning links to, are for the club's own editors.
            can_manage=club_sites.can_manage(request.user, self.club),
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
            _history(self.club, request.user, f"Deleted the website form {item.title} and its answers")
            messages.success(request, f"Deleted {item.title} and its answers.")
            return redirect("club_site_forms", slug=self.club.slug)
        form = SiteFormForm(request.POST, instance=item or SiteForm(site=self.site), site=self.site)
        questions = SiteFormFieldFormSet(request.POST, instance=form.instance)
        if not (form.is_valid() and questions.is_valid()):
            return self._render(request, form, questions, item)
        with transaction.atomic():
            saved = form.save()
            questions.instance = saved
            questions.save()
        _history(self.club, request.user, f"{'Changed' if item else 'Added'} the website form {saved.title}")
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
        context = self._context(
            site_form=site_form,
            rows=rows,
            total=answers.count(),
            people=site_forms.people_signed_up(site_form) if site_form.kind == SiteForm.KIND_EVENT else None,
            keep_days=site_forms.KEEP_DAYS,
        )
        return render(request, "auctions/club_site/form_answers.html", context)

    def post(self, request, slug, pk):
        site_form = get_object_or_404(SiteForm, site=self.site, pk=pk)
        if request.POST.get("action") == "delete":
            pk = request.POST.get("answer") or ""
            if not pk.isdecimal():
                raise Http404
            get_object_or_404(SiteFormSubmission, form=site_form, pk=int(pk)).delete()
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
        # Each answer's JSON read once, for both the columns and its row.
        read = [(answer, dict(keyed(answer.answers))) for answer in answers]
        known = set(columns)
        for _answer, values in read:
            for key in values:
                if key not in known:
                    known.add(key)
                    columns.append(key)
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="form-{site_form.pk}.csv"'
        writer = csv.writer(response)
        event = site_form.kind == SiteForm.KIND_EVENT
        header = [
            "Sent",
            "Name",
            "Email",
            *(["People"] if event else []),
            *(label for label, _nth in columns),
            "Payment",
        ]
        writer.writerow([csv_cell(cell) for cell in header])
        for answer, values in read:
            cells = [answer.created_on.isoformat(), answer.name, answer.email, *([answer.people] if event else [])]
            cells += [values.get(column, "") for column in columns]
            cells.append(site_forms.paid_label(answer))
            writer.writerow([csv_cell(cell) for cell in cells])
        return response


class ClubSiteImportView(_SiteEditorMixin, View):
    """Bring the club's old website over, and how the last import went."""

    club_editors_only = True

    def get(self, request, slug):
        site_import.resume_copying(self.site)
        report = site_import.last_report(self.site)
        if not isinstance(report, dict):
            report = None
        homepage = self.club.homepage or ""
        host = (urlsplit(homepage if "//" in homepage else f"//{homepage}").hostname or "").lower()
        if host in club_sites.own_hosts(self.site):
            homepage = ""
        source = request.GET.get("from") or (report or {}).get("source") or homepage
        failed = site_import.failed_files(self.site) if report and report.get("state") in ("done", "copying") else []
        context = self._context(report=report, source=source, failed_files=failed)
        return render(request, "auctions/club_site/import.html", context)

    def post(self, request, slug):
        problem = site_import.start(self.site, request.POST.get("source"), request.user)
        if problem:
            messages.error(request, problem)
        else:
            _history(
                self.club, request.user, f"Started importing a website from {request.POST.get('source', '')[:300]}"
            )
        return redirect("club_site_import", slug=self.club.slug)


class ClubSiteDomainsView(_SiteEditorMixin, View):
    """Domain and email, under Setup: the club's own domains for its website or only its email, what to
    set at the DNS host, and where email to each address goes."""

    club_editors_only = True
    active_tab = "domain"

    def get(self, request, slug):
        domains = list(self.site.domains.order_by("-is_primary", "pk"))
        for domain in domains:
            domain.usable = club_mail.usable(domain)
            # The badge already says a domain isn't pointed here yet.
            domain.show_problem = "" if domain.problem.endswith("doesn't point here yet.") else domain.problem
            domain.forget_note = club_domains.forget_note(domain)
            if not domain.usable and (club_domains.enabled() or domain.mail_only):
                domain.steps = club_domains.steps(self.site, domain.hostname, domain.mail_only)
                domain.steps_text = club_domains.steps_text(domain.hostname, domain.steps, domain.mail_only)
        context = self._context(
            domains=domains,
            ready=club_domains.enabled(),
            mail_ready=club_mail.enabled(),
            subdomain_url=f"{self.site.subdomain}.{club_sites.site_domain()}",
            site_url=club_sites.site_url(self.site),
            site_has_pages=self.site.pages.filter(published=True).exists(),
        )
        return render(request, "auctions/club_site/domains.html", context)

    def post(self, request, slug):
        action = request.POST.get("action")
        user = request.user
        if action == "add":
            domain, problem = club_domains.add(
                self.site, request.POST.get("hostname"), mail_only=request.POST.get("mail_only") == "1"
            )
            if problem:
                messages.error(request, problem)
            else:
                _history(
                    self.club, user, f"Added the domain {domain.hostname}{' for email' if domain.mail_only else ''}"
                )
                # Cloudflare and DNS can take 20 s; the card says how it stands once the check is back.
                from auctions.tasks import check_club_domain

                transaction.on_commit(lambda pk=domain.pk: check_club_domain.delay(pk))
            return self._back(request)
        try:
            pk = int(request.POST.get("domain") or 0)
        except ValueError:
            raise Http404 from None
        domain = get_object_or_404(ClubSiteDomain, site=self.site, pk=pk)
        if action == "remove":
            club_domains.remove(domain)
            _history(self.club, user, f"Removed the domain {domain.hostname}")
            messages.success(request, f"Removed {domain.hostname}.")
            return self._back(request, moved_from={domain.hostname})
        elif action == "primary":
            club_domains.make_primary(domain)
            _history(self.club, user, f"Made {domain.hostname} the website's main domain")
        elif action == "forward":
            problem = club_mail.start(domain, request.POST.get("forward_to"))
            if problem:
                messages.error(request, problem)
            else:
                _history(self.club, user, f"Turned on email for {domain.hostname}, to {domain.forward_to}")
        elif action == "stop_forward":
            club_mail.stop(domain)
            _history(self.club, user, f"Turned off email for {domain.hostname}")
        elif action == "route_add":
            problem = club_mail.add_route(domain, request.POST.get("local_part"), request.POST.get("member"))
            if problem:
                messages.error(request, problem)
            else:
                local = (request.POST.get("local_part") or "").strip().lower().split("@")[0]
                route = domain.mail_routes.filter(local_part=local).select_related("member").first()
                if route is not None:
                    who = route.member.name or "a club member"
                    _history(self.club, user, f"{route.local_part}@{domain.mail_hostname} now goes to {who}")
        elif action == "route_remove":
            route = request.POST.get("route") or ""
            if route.isdigit():
                gone = domain.mail_routes.filter(pk=int(route)).first()
                if gone is not None:
                    gone.delete()
                    _history(self.club, user, f"{gone.local_part}@{domain.mail_hostname} no longer has its own person")
        else:
            if domain.forward_email:
                club_mail.check(domain)
            outcome = club_domains.check(domain)
            if outcome == "ok":
                messages.success(request, f"{domain.hostname} works.")
            elif outcome == "unknown":
                messages.error(request, "Couldn't check just now. Try again in a minute.")
        return self._back(request)

    def _back(self, request, moved_from=()):
        """Back where the button was: this page, or the club's Emails page (``next=emails``)."""
        club_sites.sync_homepage(self.site, moved_from=moved_from)
        if request.POST.get("next") == "emails":
            return redirect(f"{reverse('club_email_settings', kwargs={'slug': self.club.slug})}#domain-email")
        return redirect("club_site_domains", slug=self.club.slug)


_history = club_sites.history


def _label(item) -> str:
    """What a website item is called, for its history line."""
    return getattr(item, "label", "") or getattr(item, "title", "") or getattr(item, "name", "") or "untitled"


class ClubEventAutocomplete(LoginRequiredMixin, autocomplete.Select2QuerySetView):
    """The club's events, newest first, for a website form's event picker; its website editors only."""

    def get_queryset(self):
        club = club_from_url(self.forwarded.get("club_slug", ""))
        if club is None or not club.site_enabled or not club_sites.can_edit(self.request.user, club):
            return ClubEvent.objects.none()
        events = ClubEvent.objects.filter(club=club, is_deleted=False).order_by("-date_start")
        if self.q:
            events = events.filter(title__icontains=self.q)
        return events


def club_current_auction(request, slug):
    """A link that stays good from one auction to the next: the club's auction running now, or its next."""
    club = club_from_url(slug)
    if club is None:
        raise Http404
    auction = club_sites.current_auction(club)
    if auction is None:
        return redirect("club_detail", slug=club.slug)
    return HttpResponseRedirect(auction.get_absolute_url())


def club_next_event(request, slug):
    """A link that stays good from one event to the next: the club's next event (an auction's page for an
    auction), or the club page when nothing is coming up."""
    club = club_from_url(slug)
    if club is None:
        raise Http404
    event = club_events.next_member_facing_event(club)
    if event is None:
        return redirect("club_detail", slug=club.slug)
    return HttpResponseRedirect(event.get_absolute_url())


class ClubSiteFormsView(_SiteEditorMixin, View):
    """The website's forms in one place: what each is for, where it shows, and its answers."""

    def get(self, request, slug):
        rows = []
        # One query for the forms, their club (each warning reads it) and their answer counts, one for the pages.
        found = self.site.forms.select_related("site__club").prefetch_related("pages")
        for site_form in found.annotate(answer_count=Count("submissions")):
            rows.append(
                {
                    "form": site_form,
                    "pages": [(page.title, club_sites.page_url(page.path)) for page in site_form.pages.all()],
                    "answers": site_form.answer_count,
                    "warnings": site_forms.warnings(site_form),
                }
            )
        context = self._context(
            rows=rows,
            can_manage=club_sites.can_manage(request.user, self.club),
            site_url=club_sites.site_url(self.site),
        )
        return render(request, "auctions/club_site/forms.html", context)


def may_add_sponsors(user, club) -> bool:
    return club_sites.can_manage(user, club) or check_club_permission(user, club, "permission_manage_donations")


class ClubSiteSponsorView(_SiteEditorMixin, View):
    """A sponsor added by hand, for a club that doesn't track its donations here. It is a donation record,
    so it is for the club's settings editors and whoever looks after its donations."""

    def _check(self, request):
        if not may_add_sponsors(request.user, self.club):
            raise PermissionDenied

    def get(self, request, slug):
        self._check(request)
        return self._render(request, SponsorForm(site=self.site))

    def post(self, request, slug):
        self._check(request)
        form = SponsorForm(request.POST, request.FILES, instance=DonationVendor(club=self.club), site=self.site)
        if not form.is_valid():
            return self._render(request, form)
        vendor = form.save()
        _history(self.club, request.user, f"Added {vendor.name} as a sponsor on the website")
        messages.success(request, f"Added {vendor.name}.")
        return redirect("club_site_sponsors", slug=self.club.slug)

    def _render(self, request, form):
        back_url = reverse("club_site_sponsors", kwargs={"slug": self.club.slug})
        context = self._context(form=form, item=None, noun="sponsor", back_url=back_url)
        return render(request, "auctions/club_site/item_form.html", context)


class ClubSiteImportProgressView(_SiteEditorMixin, View):
    """How the running import is going, for the import page to show as it happens."""

    club_editors_only = True

    def get(self, request, slug):
        report = site_import.last_report(self.site)
        if not isinstance(report, dict):
            report = {}
        return JsonResponse(
            {
                "state": report.get("state", ""),
                "source": report.get("source", ""),
                "done": report.get("state") in ("done", "failed"),
                "steps": report.get("steps", [])[-200:],
                "files": report.get("files", 0),
                "failed": site_import.failed_files(self.site),
                "error": report.get("error", ""),
            }
        )


class ClubSiteAddressCheckView(_SiteEditorMixin, View):
    """Whether an address under this site is free, as it's typed."""

    def get(self, request, slug):
        label, problem = club_sites.normalize_subdomain(request.GET.get("subdomain"))
        if not problem and ClubSite.objects.filter(subdomain=label).exclude(pk=self.site.pk).exists():
            problem = "Another club has that one."
        return JsonResponse({"ok": not problem, "problem": problem, "address": f"{label}.{club_sites.site_domain()}"})
