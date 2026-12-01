"""Where people get stuck: one row per rejected form submission.

The *failure* half of the usability campaign's three measurements (USABILITY.md). Reach is
``PageView``; adoption is ``AuctionHistory.changed_fields``. Neither can see a page somebody
reaches, tries and gives up on, which looks like success in every reach metric and leaves no trace
in a changelog, because nothing was saved.

Four columns: ``form_name`` (the form class, since one form is reached from several URLs);
``field_errors`` (which field and why, as Django's error **codes** -- never the message, never the
value, because a code groups); ``attempt`` (how many times this person has been bounced without
getting through); and ``resolved`` (whether they finished -- the column the table is for).

**Two kinds of failure, and the second is the common one here.** A rejection is only visible when a
validator refuses something, and this site is built so it usually doesn't: nearly every field is
optional and the rest are filled in on save. A form whose validator never complains still gets
abandoned, and nothing on the server sees it.

So ``kind="abandoned"`` rows come from the page: ``unsaved_changes.js`` knows which fields changed
(it has to, to draw the unsaved-changes bar) and beacons that on the way out. ``field_errors`` there
is the set of field names edited and not saved, and ``seconds_on_page`` is how long they spent.

:class:`AbandonedBid` is the same idea on the lot page, where the form is one box and a button: a bid
somebody started and didn't place.

:class:`Blocker` is everything else that stops somebody: a "no" the site flashed at them, a 403, a
browser script that broke on our page, a message sent through the support form. Written by
:mod:`auctions.blockers`, read by the admin connector's ``user_blockers``.

Here rather than in ``models.py`` for the same reason as :mod:`auctions.moderation_models`.
:mod:`auctions.form_friction` holds the view mixin that writes these rows.

**Nothing a user typed is stored** in ``FormFailure``: only field names, from the code, and error codes,
from the validators. ``Blocker.message`` is the exception, and only for what the person wrote to us
(the support form) or what the site said to them, which can carry a name the view put in it.
"""

from django.db import models

KIND_CHOICES = (
    # The server said no. Rare here by design, which is why it can't be the only thing recorded.
    ("rejected", "Submitted and rejected"),
    # Edited and left without saving: the common shape of giving up, and invisible to the server.
    ("abandoned", "Edited and left without saving"),
)


class FormFailure(models.Model):
    """One submission the server rejected, or one form somebody edited and walked away from."""

    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default="rejected", db_index=True)
    form_name = models.CharField(max_length=100, db_index=True)
    form_name.help_text = "The form class that rejected the submission"
    url = models.CharField(max_length=600, blank=True, default="")
    url.help_text = "Site-relative path, the same shape as PageView.url"
    user = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL)
    session_id = models.CharField(max_length=100, blank=True, default="", db_index=True)
    session_id.help_text = "Who to join attempts up by when there is no user, as in PageView"
    field_errors = models.JSONField(default=dict, blank=True)
    field_errors.help_text = "{field name: [error code, ...]} -- codes only, never messages or values"
    attempt = models.PositiveSmallIntegerField(default=1)
    attempt.help_text = "How many consecutive rejections this person has had on this form"
    seconds_on_page = models.PositiveIntegerField(null=True, blank=True)
    seconds_on_page.help_text = "Abandonments only: how long they spent before leaving"
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    resolved = models.BooleanField(default=False)
    resolved.help_text = "Set when the same person later submits the same form successfully"
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [
            # The two queries the report makes: this form's bounces over a window, and the
            # unresolved ones.
            models.Index(fields=["form_name", "resolved"]),
            models.Index(fields=["kind", "timestamp"]),
        ]

    def __str__(self):
        fields = ", ".join(self.field_errors) if self.field_errors else "no field"
        if self.kind == "abandoned":
            return f"{self.form_name} abandoned after editing {fields}"
        return f"{self.form_name} rejected on {fields} (attempt {self.attempt})"


#: How far a person got before giving up, least to most far.
BID_STAGES = (
    ("typed", "Typed an amount and left"),
    ("blocked", "Pressed Place bid and was told they can't bid"),
    ("confirm", "Opened the confirmation and cancelled"),
)
BID_STAGE_ORDER = [stage for stage, _label in BID_STAGES]


class AbandonedBid(models.Model):
    """A bid somebody started on a lot page and didn't place. One row per person per lot, at the furthest stage
    they reached; whether they bid later is read off ``Bid``. Posted by the lot page as it goes away.
    """

    lot = models.ForeignKey("auctions.Lot", on_delete=models.CASCADE, related_name="abandoned_bids")
    user = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    stage = models.CharField(max_length=10, choices=BID_STAGES)
    createdon = models.DateTimeField(auto_now_add=True)
    updatedon = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["lot", "user"], name="abandoned_bid_one_per_lot")]
        indexes = [models.Index(fields=["updatedon"], name="abandonedbid_updatedon")]

    def __str__(self):
        return f"{self.user} on lot {self.lot_id}: {self.get_stage_display()}"


BLOCKER_KINDS = (
    # messages.error(): the site told somebody no, or that something failed.
    ("refusal", "The site said no"),
    # Any 403 response, PermissionDenied and CSRF failures included.
    ("forbidden", "403"),
    # window.onerror / unhandledrejection from a script on our own pages.
    ("script", "Browser script error"),
    # A message sent through /support/, which is somebody stuck enough to write.
    ("support", "Support message"),
)


class Blocker(models.Model):
    """One time somebody hit a wall that no other table records. See :mod:`auctions.blockers`."""

    kind = models.CharField(max_length=20, choices=BLOCKER_KINDS)
    key = models.CharField(max_length=200, blank=True, default="")
    key.help_text = "What groups these: the line of code that said no, the 403's reason, the script and line"
    url = models.CharField(max_length=600, blank=True, default="")
    url.help_text = "Site-relative path, the same shape as PageView.url"
    message = models.TextField(blank=True, default="")
    message.help_text = "What the site showed, the script's error, or what somebody wrote to support"
    user = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL)
    session_id = models.CharField(max_length=100, blank=True, default="")
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [models.Index(fields=["timestamp", "kind"])]

    def __str__(self):
        return f"{self.get_kind_display()} at {self.url}: {self.key}"
