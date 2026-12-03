"""The URLconf a club website's host is answered with (``ClubSiteHostMiddleware`` picks it).

The club owns every path except the few in ``club_sites.RESERVED_SEGMENTS``; this whole site is
under ``/a/``. Sign-in is the one thing on ``/a/`` answered differently: it goes across to this site
(``club_sites`` explains why), and these two names are found first because they come first.
"""

from django.urls import include, path, re_path

from auctions.views import club_site

urlpatterns = [
    path("a/login/", club_site.club_site_sso_start, name="account_login"),
    path("a/signup/", club_site.club_site_sso_start, name="account_signup"),
    path("a/", include("fishauctions.urls")),
    path("sso/callback/", club_site.club_site_sso_callback, name="club_site_sso_callback"),
    path("robots.txt", club_site.club_site_robots, name="club_site_robots"),
    path("", club_site.club_site_page, name="club_site_home"),
    re_path(r"^(?P<path>.+)$", club_site.club_site_page, name="club_site_page"),
]

handler403 = "auctions.error_views.error_403"
handler404 = "auctions.error_views.error_404"
handler500 = "auctions.error_views.error_500"
