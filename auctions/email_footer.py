"""The identification block every email this site sends has to carry.

US bulk commercial email (CAN-SPAM) needs a physical postal address and a working opt-out. Canada's
CASL is stricter and covers most of the traffic here: it wants the sender named, with a postal
address and a way to reach them, in *every* commercial message, and it exempts less than CAN-SPAM
does -- a "your lot didn't sell, relist it" nudge is a commercial message even though the recipient
asked for the account it belongs to.

So the footer goes on every templated email rather than on the ones somebody classified as
marketing, and the opt-out line appears wherever the send site put an ``unsubscribe`` token in the
context. That is the whole rule: :func:`auctions.templatetags.email_tags.email_footer` reads it off
the context, so a template carries the footer and a send site decides whether it offers the opt-out.

:data:`UNSET_MAILING_ADDRESS` is what ``settings.MAILING_ADDRESS`` says when nobody filled it in.
Printing that string in a footer is worse than printing nothing -- it reads as a bug to a member and
as an evasion to a regulator -- so :func:`mailing_address` returns an empty string instead, and the
admin setup checklist is what tells the owner to fix it.
"""

import re

from django.conf import settings

#: settings.py's default for MAILING_ADDRESS. Also the placeholder ``.env.example`` ships.
UNSET_MAILING_ADDRESS = "No address configured"

#: The placeholder in `.env.example`, which a new deployment copies and may never edit. The admin
#: setup checklist prints the same line with different capitalization, so both are matched caselessly.
EXAMPLE_MAILING_ADDRESS = "123 your street, Anytown, USA"

_PLACEHOLDERS = frozenset({UNSET_MAILING_ADDRESS.casefold(), EXAMPLE_MAILING_ADDRESS.casefold()})


def mailing_address():
    """``settings.MAILING_ADDRESS`` if it is a real address, else an empty string."""
    address = (getattr(settings, "MAILING_ADDRESS", "") or "").strip()
    if address.casefold() in _PLACEHOLDERS:
        return ""
    return address


#: The site-wide opt-out link the footer prints (``/unsubscribe/<token>/``, or ``/a/unsubscribe/...``
#: on a club's website). Not a donation vendor's ``/donations/unsubscribe/<uuid>/``.
_UNSUBSCRIBE_TOKEN = re.compile(r"(?<!donations)/unsubscribe/([A-Za-z0-9-]+)/")


def one_click_unsubscribe_headers(*bodies):
    """RFC 8058 headers for an email whose body carries the footer's opt-out link, else ``{}``.

    Mail clients show their own Unsubscribe button off these and POST to the URL with no cookies, which
    ``UnsubscribeView`` accepts. Always this site's domain: a club website's ``/a/`` proxy is for pages.
    """
    for body in bodies:
        match = _UNSUBSCRIBE_TOKEN.search(body or "")
        if match:
            from django.contrib.sites.models import Site

            url = f"https://{Site.objects.get_current().domain}/unsubscribe/{match.group(1)}/"
            return {"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return {}
