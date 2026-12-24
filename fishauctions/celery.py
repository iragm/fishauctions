"""Celery configuration: the app, its beat schedule, and the self-scheduling tasks started at boot."""

import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import beat_init, setup_logging, worker_ready

# Constants
WORKER_READY_TASK_DELAY_SECONDS = 5  # Delay before starting self-scheduling tasks after worker is ready

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fishauctions.settings")

app = Celery("fishauctions")

# A string, so the worker doesn't serialize the config to child processes; the CELERY namespace
# means every setting is prefixed CELERY_.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Load task modules from all registered Django apps.
app.autodiscover_tasks()

# The library reads files on its own worker (the celery_documents service): parsing a big upload can
# take an hour and a lot of memory, and must never hold up endauctions or take the main worker down.
DOCUMENTS_QUEUE = "documents"
# A message a worker took but hasn't acknowledged goes back on the queue after this long. Only acks_late tasks
# (import_fishbase) wait that long to acknowledge, so it is set past their hard time limit: a run that is still
# alive is never handed to a second worker, and one killed by a deploy runs again within two hours.
app.conf.broker_transport_options = {"visibility_timeout": 2 * 60 * 60}

app.conf.task_routes = {
    "auctions.tasks.index_document": {"queue": DOCUMENTS_QUEUE},
    "auctions.tasks.process_document_batch": {"queue": DOCUMENTS_QUEUE},
    # Minutes long; on the main worker's two slots it would hold up endauctions.
    "auctions.tasks.backup_database": {"queue": DOCUMENTS_QUEUE},
    "auctions.tasks.import_fishbase": {"queue": DOCUMENTS_QUEUE},
}


def _is_documents_worker():
    """The documents worker skips the bootstrapping below; the main worker does it once."""
    return os.environ.get("CELERY_WORKER_QUEUES") == DOCUMENTS_QUEUE


# Configure Celery Beat schedule for periodic tasks
app.conf.beat_schedule = {
    # End auctions and declare winners - every minute
    "endauctions": {
        "task": "auctions.tasks.endauctions",
        "schedule": 60.0,  # Run every minute
    },
    # Send notifications about watched items - every 15 minutes
    "sendnotifications": {
        "task": "auctions.tasks.sendnotifications",
        "schedule": 900.0,  # Run every 15 minutes
    },
    # Fuse AR sightings into a 2D map and prune the observation buffer.
    "update_ar_positions": {
        "task": "auctions.tasks.update_ar_positions",
        "schedule": 60.0,  # Run every minute
    },
    # Welcome and print reminder emails - every 15 minutes
    "auctiontos_notifications": {
        "task": "auctions.tasks.auctiontos_notifications",
        "schedule": 900.0,  # Run every 15 minutes
    },
    # One-shot: delete page views bots wrote before the beacon refused them. Disables itself when done.
    "delete_bot_page_views": {
        "task": "auctions.tasks.delete_bot_page_views",
        "schedule": 60.0,  # Run every minute
    },
    # One-shot: fill in PageView.auction on lot views written before the beacon sent it, so the
    # `auction_id OR lot.auction_id` in Auction.page_views can go. Disables its own row when done.
    "backfill_page_view_auctions": {
        "task": "auctions.tasks.backfill_page_view_auctions",
        "schedule": 900.0,  # Run every 15 minutes
    },
    # Buyers' names and emails from off-site Square payments are kept only a few weeks.
    "purge_square_offsite_payments": {
        "task": "auctions.tasks.purge_square_offsite_payments",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Club websites' own domains: re-checked weekly, nudged, dropped (auctions/club_domains.py).
    "watch_club_domains": {
        "task": "auctions.tasks.watch_club_domains",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Answers sent through club website forms (auctions/site_forms.py) past retention, and deleted website pages.
    "purge_site_form_answers": {
        "task": "auctions.tasks.purge_site_form_answers",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Blocker rows (auctions/blockers.py) past retention.
    "purge_blockers": {
        "task": "auctions.tasks.purge_blockers",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Club lifecycle rollup and the outreach queue; nothing it measures moves faster than daily.
    "refresh_club_health": {
        "task": "auctions.tasks.refresh_club_health",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Send queued mail (post_office), retrying failures.
    "send_queued_mail": {
        "task": "post_office.tasks.send_queued_mail",
        "schedule": 600.0,  # Run every 10 minutes
    },
    # Two-way Google Calendar sync and Discord events for club events.
    "sync_club_calendars": {
        "task": "auctions.tasks.sync_club_calendars",
        "schedule": 900.0,  # Run every 15 minutes
    },
    # The backstop for club announcements: the view queues a countdown task for the exact moment
    # (announcements.GRACE_SECONDS), so a lost one costs a short delay. One indexed lookup.
    "send_scheduled_announcements": {
        "task": "auctions.tasks.send_scheduled_announcements",
        "schedule": 60.0,  # Run every minute
    },
    # Send auction emails - every 4 minutes
    "auction_emails": {
        "task": "auctions.tasks.auction_emails",
        "schedule": 240.0,  # Run every 4 minutes
    },
    # Offsite backup of the core tables (auctions/backups.py), Sundays at 3:30 AM, near the traffic low.
    "backup_database": {
        "task": "auctions.tasks.backup_database",
        "schedule": crontab(day_of_week=0, hour=3, minute=30),
    },
    # The species list from the newest FishBase snapshot and the curated list, monthly (owner, 2026-12-23).
    "import_fishbase": {
        "task": "auctions.tasks.import_fishbase",
        "schedule": crontab(day_of_month=2, hour=4, minute=40),
    },
    # Where the MCP tools let agents down this week (auctions/mcp/problems.py), Mondays at 5:30 AM,
    # before the weekly blocker review reads tool_problems.
    "mcp_tool_problems": {
        "task": "auctions.tasks.mcp_tool_problems",
        "schedule": crontab(day_of_week=1, hour=5, minute=30),
    },
    # CARES species from aquaristspecies.net (auctions/cares.py), Saturdays at 4:20 AM.
    "sync_cares_species": {
        "task": "auctions.tasks.sync_cares_species",
        "schedule": crontab(day_of_week=6, hour=4, minute=20),
    },
    # What the owner's hourly agent should hear about (auctions/agent_checks.py), and the email when it
    # stops reading. GitHub's checks are their own entry, so a slow GitHub can't hold up the rest.
    "agent_checks": {
        "task": "auctions.tasks.agent_checks",
        "schedule": 1800.0,  # Run every 30 minutes
    },
    "agent_checks_github": {
        "task": "auctions.tasks.agent_checks_github",
        "schedule": 3600.0,  # Run every hour
    },
    # Send notifications about unread chats - every 24 hours
    "email_unseen_chats": {
        "task": "auctions.tasks.email_unseen_chats",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # One email or push per promoted auction to each nearby user; hourly, so each user's is sent at
    # 10 AM their time.
    "auction_promos": {
        "task": "auctions.tasks.auction_promos",
        "schedule": 3600.0,  # Run every hour
    },
    # The site-wide numbers the help guides quote, which no page counts itself
    "refresh_help_stats": {
        "task": "auctions.tasks.refresh_help_stats",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # The post-auction survey, for auctions that ask by separate email
    "send_auction_surveys": {
        "task": "auctions.tasks.send_auction_surveys",
        "schedule": 3600.0,  # Run every hour
    },
    # "Ready for your next auction?" and the yearly copy prompt, to auction creators
    "next_auction_emails": {
        "task": "auctions.tasks.next_auction_emails",
        "schedule": 3600.0,  # Run every hour
    },
    # Feature emails: once a day, so the daily cap is one batch (auctions/feature_emails.py)
    "feature_emails": {
        "task": "auctions.tasks.feature_emails",
        "schedule": crontab(hour=10, minute=10),  # CELERY_TIMEZONE is Eastern
    },
    # Speaker directory and library emails, once per person; off unless SPEAKER_LIBRARY_EMAILS
    "speaker_library_emails": {
        "task": "auctions.tasks.speaker_library_emails",
        "schedule": crontab(hour=10, minute=25),
    },
    # "This is me" claims on speaker pages, each put up for approval once
    "propose_speaker_claims": {
        "task": "auctions.tasks.propose_speaker_claims",
        "schedule": crontab(hour=7, minute=15),
    },
    # Once per club: monthly auctions after a big one, then the club tools (auctions/club_emails.py)
    "club_emails": {
        "task": "auctions.tasks.club_emails",
        "schedule": crontab(hour=10, minute=40),
    },
    # "More than one account?", once per account, to likely duplicates
    "suggest_account_merges": {
        "task": "auctions.tasks.suggest_account_merges",
        "schedule": crontab(day_of_week=2, hour=15, minute=10),
    },
    # Set user locations - every 2 hours
    "set_user_location": {
        "task": "auctions.tasks.set_user_location",
        "schedule": 7200.0,  # Run every 2 hours
    },
    # Deduplicate webpush notifications - every 24 hours
    "webpush_notifications_deduplicate": {
        "task": "auctions.tasks.webpush_notifications_deduplicate",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Merge duplicate user interest categories from request races.
    "deduplicate_user_interest": {
        "task": "auctions.tasks.deduplicate_user_interest",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Clean up old invoice notification tasks - every 24 hours
    "cleanup_old_invoice_notification_tasks": {
        "task": "auctions.tasks.cleanup_old_invoice_notification_tasks",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Discord roles for expired or renewed memberships.
    #
    # The four entries below were part of this task until they were split out: run in one body under
    # the soft time limit, a slow Discord sync silently skipped everything after it.
    "update_expired_membership_discord_roles": {
        "task": "auctions.tasks.update_expired_membership_discord_roles",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Zero the year-to-date award counters at the start of each year; a no-op on 364 days, and it
    # catches up whenever it runs.
    "reset_yearly_bap_counters": {
        "task": "auctions.tasks.reset_yearly_bap_counters",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Welcome letters for members who joined more than 24 hours ago.
    "send_club_member_welcome_emails": {
        "task": "auctions.tasks.send_club_member_welcome_emails",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # "Your membership expires in 30 days" and "expires tomorrow".
    "send_membership_expiration_reminders": {
        "task": "auctions.tasks.send_membership_expiration_reminders",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Nightly Mailchimp/Brevo catch-up so lifecycle tags stay accurate.
    "backfill_marketing_contacts": {
        "task": "auctions.tasks.backfill_marketing_contacts",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Refresh Google Wallet passes for recently expired members.
    "refresh_google_wallet_membership_status": {
        "task": "auctions.tasks.refresh_google_wallet_membership_status",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # The same for Apple Wallet: push updates to registered devices.
    "refresh_apple_wallet_membership_status": {
        "task": "auctions.tasks.refresh_apple_wallet_membership_status",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Flush expired JWT blacklist and outstanding tokens (mobile rotation writes one per refresh).
    "flush_expired_tokens": {
        "task": "auctions.tasks.flush_expired_tokens",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Delete accounts whose deletion grace period has expired.
    "delete_pending_accounts": {
        "task": "auctions.tasks.delete_pending_accounts",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Delete sent mail older than settings.MAIL_RETENTION_DAYS.
    # Delete expired sessions. Without it django_session only grows: one row per anonymous
    # visitor, and /api/pageview/ writes one per unauthenticated beacon.
    "clearsessions": {
        "task": "auctions.tasks.clearsessions",
        "schedule": 86400.0,  # Run every 24 hours
    },
    "cleanup_mail": {
        "task": "auctions.tasks.cleanup_mail",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # Move one local image to Cloudflare Images; a no-op unless CLOUDFLARE_IMAGES_* is set.
    "migrate_to_cloudflare_images": {
        "task": "auctions.tasks.migrate_to_cloudflare_images",
        "schedule": 60.0,  # Run every minute
    },
    # Expired OAuth tokens and stale clients from the MCP authorization server.
    "cleanup_oauth_tokens": {
        "task": "auctions.tasks.cleanup_oauth_tokens",
        "schedule": 86400.0,  # Run every 24 hours
    },
    # update_auction_stats is not here: it is self-scheduling, starting on worker_ready. This is the
    # watchdog for that chain, since a run killed by the hard time limit never re-arms itself.
    "ensure_auction_stats_task_scheduled": {
        "task": "auctions.tasks.ensure_auction_stats_task_scheduled",
        "schedule": 900.0,  # Run every 15 minutes
    },
    # Library documents whose index_document was never queued (redis down at commit) or whose worker died.
    "requeue_stuck_documents": {
        "task": "auctions.tasks.requeue_stuck_documents",
        "schedule": 900.0,  # Run every 15 minutes
    },
    # Library documents read or filed by an older model, or with an older parser, re-done a few at a time.
    "tidy_library": {
        "task": "auctions.tasks.tidy_library",
        "schedule": 86400.0,  # Run every 24 hours
    },
}


@setup_logging.connect
def use_django_logging(**kwargs):
    """Keep settings.LOGGING in workers and beat. Without a receiver Celery replaces the root logger's
    handlers with its own stderr one, so root-celery.log, root-documents.log and root-beat.log never
    got a line and a task's success or failure was readable nowhere but ``docker logs``. Levels come from
    LOG_LEVEL, not ``--loglevel``. The worker's two children share one file, as gunicorn's workers do."""
    from logging.config import dictConfig

    from django.conf import settings

    dictConfig(settings.LOGGING)


@worker_ready.connect
def start_auction_stats_task(sender, **kwargs):
    """Start the self-scheduling auction stats task once the worker is ready; it reschedules itself."""
    if _is_documents_worker():
        return
    # Schedule the task to run shortly after worker is fully ready
    from datetime import timedelta

    from django.utils import timezone

    from auctions.tasks import schedule_auction_stats_update

    schedule_auction_stats_update(timezone.now() + timedelta(seconds=WORKER_READY_TASK_DELAY_SECONDS))


@worker_ready.connect
def start_bap_recalculation_tasks(sender, **kwargs):
    """Bootstrap the self-scheduling BAP recalculation tasks when the worker is ready."""
    if _is_documents_worker():
        return
    from datetime import timedelta

    from django.utils import timezone

    from auctions.tasks import bootstrap_bap_recalculation_tasks

    bootstrap_bap_recalculation_tasks(timezone.now() + timedelta(seconds=WORKER_READY_TASK_DELAY_SECONDS))


@worker_ready.connect
@beat_init.connect
def record_container_start(sender, **kwargs):
    """Tell site_health when this container started; the web container can't see it otherwise."""
    from auctions import uptime

    uptime.record_start(os.environ.get("LOG_SERVICE_NAME") or "celery")


@app.task(bind=True, ignore_result=True)
def debug_task(self):
    """Debug task for testing Celery configuration."""
    import logging

    logger = logging.getLogger(__name__)
    logger.info("Request: %s", self.request)
