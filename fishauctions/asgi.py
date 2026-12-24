# isort: skip_file
# ruff: noqa: E402
import os

from django.core.asgi import get_asgi_application
from django.urls import re_path

# Fetch Django ASGI application early to ensure AppRegistry is populated
# before importing consumers and AuthMiddlewareStack that may import ORM
# models.
# ruff: noqa: E402
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fishauctions.settings")
django_asgi_app = get_asgi_application()

from auctions import uptime  # noqa: E402

# The workers' checks read when this container started from the cache (auctions/agent_checks.py).
uptime.record_start("web")

import logging  # noqa: E402

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import AllowedHostsOriginValidator

from auctions.consumers import (  # noqa: E402
    AuctionConsumer,
    BuyingConsumer,
    ClientDisconnected,
    LotConsumer,
    UserConsumer,
)

websocket_error_logger = logging.getLogger("auctions.websocket")


class LogWebsocketExceptions:
    """Email admins on unhandled exceptions in the websocket app.

    ASGI exceptions otherwise only reach uvicorn's own logger and never Django's AdminEmailHandler, so a
    crashing consumer -- the channel-layer read timeout that silently broke in-person bidding, for one
    -- failed invisibly. This logs with a traceback to the ``auctions.websocket`` logger, which is wired
    to mail_admins, then re-raises, so connection behavior is unchanged. Only ``Exception`` is caught,
    so task cancellation passes through untouched, and ``ClientDisconnected`` (a closed tab) is re-raised
    at INFO.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            return await self.app(scope, receive, send)
        except ClientDisconnected:
            # A closed tab is routine: not worth an email.
            websocket_error_logger.info("Websocket client went away (path=%s)", scope.get("path"))
            raise
        except Exception:
            websocket_error_logger.exception("Unhandled exception in websocket ASGI app (path=%s)", scope.get("path"))
            raise


class ClubSiteOriginValidator:
    """``AllowedHostsOriginValidator``, plus a club website's own host (``auctions/club_sites.py``).

    A page on a club's host opens its websocket on that same host, which is in no setting: it is let
    through when the Origin is exactly the host it connected to and that host serves an enabled site.
    """

    def __init__(self, app):
        self.app = app
        self.fallback = AllowedHostsOriginValidator(app)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "websocket" and await self._club_host_origin(scope):
            return await self.app(scope, receive, send)
        return await self.fallback(scope, receive, send)

    @staticmethod
    async def _club_host_origin(scope):
        from urllib.parse import urlsplit

        from channels.db import database_sync_to_async

        from auctions import club_sites

        headers = dict(scope.get("headers") or [])
        origin = urlsplit(headers.get(b"origin", b"").decode("latin1")).hostname or ""
        host = headers.get(b"host", b"").decode("latin1").strip().lower().rsplit(":", 1)[0]
        if not origin or origin != host:
            return False
        return await database_sync_to_async(club_sites.site_for_host)(host) is not None


application = ProtocolTypeRouter(
    {
        # Django's ASGI application to handle traditional HTTP requests
        "http": django_asgi_app,
        # WebSocket chat handler
        "websocket": ClubSiteOriginValidator(
            AuthMiddlewareStack(
                LogWebsocketExceptions(
                    URLRouter(
                        [
                            # \d+, not \w+: these are all primary keys, and a word reaching
                            # objects.get(pk=...) is a ValueError inside the consumer.
                            re_path(r"ws/lots/(?P<lot_number>\d+)/$", LotConsumer.as_asgi()),
                            re_path(r"ws/users/(?P<user_pk>\d+)/$", UserConsumer.as_asgi()),
                            re_path(r"ws/auctions/(?P<auction_pk>\d+)/$", AuctionConsumer.as_asgi()),
                            re_path(r"ws/buying/$", BuyingConsumer.as_asgi()),
                        ]
                    )
                )
            )
        ),
    }
)
