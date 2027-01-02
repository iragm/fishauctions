<!-- GENERATED FILE -- do not edit by hand.
     Regenerate with: python3 auctions/module_map.py --write
     Every line below comes from a module's own docstring and top-level names, so this file cannot
     drift from the code; auctions/test_module_map.py fails the build if it has. Why it works this
     way is explained in auctions/module_map.py. -->

# Module map

One line per Python module: its first docstring line, and the top-level names it defines. This is
the "which file do I open" index. It is not documentation -- the docstring in the module is, and
this only quotes its opening sentence.


## `./`

- **`gunicorn.conf.py`** (15 lines)
  Gunicorn configuration for the ASGI (uvicorn) worker.
- **`locustfile.py`** (35 lines)
  `QuickstartUser`
- **`manage.py`** (24 lines)
  Django's command-line utility for administrative tasks.
  `main`

## `auctions/`

- **`account_adapter.py`** (51 lines)
  Site-specific allauth account adapter: which address its rate limits count against, and who its
  `FishAuctionsAccountAdapter`
- **`account_deletion.py`** (464 lines)
  Account deletion: what "delete my account" means here, and the machinery for it.
  `deletion_due_date`, `blacklist_refresh_tokens`, `request_deletion`, `cancel_deletion`, `deletion_summary`, `delete_account`, `process_due_deletions`
- **`account_export.py`** (311 lines)
  "Download my data": everything this site holds about one person, as one JSON file.
  `export`, `filename`
- **`account_merge.py`** (430 lines)
  Merging two accounts one person owns: what moves, what is dropped, and the request that gates it.
  `MergeRefused`, `find_user`, `pending_request`, `pending_against`, `request_merge`, `cancel_request`, `decline_request`, `merge_summary`, `accept_merge`, `merge_accounts`
- **`account_nav.py`** (201 lines)
  The **Account setup** menu: which pages are in it, which one you're on, and where /account/setup/ lands.
  `Row`, `Group`, `active_page`, `remember`, `landing_url`, `groups_for`
- **`admin.py`** (1703 lines)
  The Django admin: staff-only, and the few jobs that only live here.
- **`admin_paginator.py`** (50 lines)
  Paginate the admin's biggest changelists without counting the whole table.
  `EstimatedCountPaginator`
- **`admin_performance.py`** (157 lines)
  Two rules that keep an admin change page from querying once per row it shows.
  `FlatInline`, `every_admin`, `use_lookup_widgets`
- **`ads_admin.py`** (122 lines)
  The advertising admin: campaign groups, the campaigns in one, and what they cost to show.
  `AdCampaignResponseInline`, `AdCampaignInline`, `AdCampaignAdmin`, `AdCampaignGroupAdmin`
- **`agent_checks.py`** (674 lines)
  What the owner's hourly agent is told: the "is there anything to do?" half of every scheduled routine.
- **`ai_page.py`** (389 lines)
  ``/ai/``: ask the site anything, answered by its cheapest model with the tools ``/mcp/`` serves.
- **`announcements.py`** (414 lines)
  Club announcements: one message, sent to the places a club's members look.
- **`app_crashes.py`** (143 lines)
  Crashes the mobile app reports about itself: storing them, grouping them into bugs, and reading them back.
  `error_type`, `fingerprint`, `record`, `recent_count`, `groups`
- **`app_links.py`** (127 lines)
  The two files that let a site link open in the mobile app instead of a browser.
  `assetlinks`, `apple_app_site_association`
- **`apple_notifications.py`** (391 lines)
  Sign in with Apple server-to-server notifications.
  `AppleNotificationError`, `notifications_configured`, `verify_notification`, `parse_events`, `handle_event`, `process_notification`, `AppleServerNotificationView`
- **`apple_signin.py`** (194 lines)
  Sign in with Apple: redeeming the authorization code, and revoking the grant on deletion.
  `revocation_configured`, `redeem_authorization_code`, `store_tokens`, `revoke_account`, `revoke_all_for_user`
- **`apple_wallet.py`** (333 lines)
  Apple Wallet (PassKit): .pkpass generation and pass-update pushes.
  `is_configured`, `ensure_apple_pass_auth_token`, `generate_pkpass_for_member`, `send_pass_update_notification`
- **`apps.py`** (49 lines)
  `AuctionsConfig`
- **`aquarium_species.py`** (326 lines)
  The curated aquarium-trade species list (plants, invertebrates, live food, cultivars), and the
  `Row`, `Result`, `read_rows`, `kind_hints`, `load`
- **`ar_mapping.py`** (961 lines)
  AR lot-location solver: bearing-dominant 2D bundle adjustment.
  `solve_positions`, `update_positions_for_auction`
- **`auction_form_layout.py`** (226 lines)
  The layout of ``AuctionEditForm``: what an organizer sees first, and what is behind *Advanced*.
  `build_layout`, `advanced_fields_in_use`
- **`auction_listing.py`** (65 lines)
  Which auctions show up in a user's lists and pickers.
  `roster_only_q`, `is_roster_only`, `officer_club_ids`, `listed_rows`, `listed_q`
- **`auction_nav.py`** (235 lines)
  The auction admin menu: the ribbon's tabs, and the page its **More** tab opens.
  `Row`, `Group`, `groups_for`
- **`auction_survey.py`** (212 lines)
  The post-auction survey: "How was <auction>?", two buttons, and a box for anything else.
- **`authentication.py`** (79 lines)
  `APIKeyAuthentication`, `OptionalAPIKeyAuthentication`, `ApiKeyThrottle`
- **`backups.py`** (318 lines)
  Weekly offsite backup of the core tables: dumped, gzipped, encrypted with ``age``, uploaded to R2.
- **`bidding.py`** (441 lines)
  Bidding logic for lots.
  `check_bidding_permissions`, `reset_lot_end_time`, `bid_on_lot`, `place_bid_and_broadcast`
- **`blockers.py`** (306 lines)
  Record every wall a person hits that no other table sees, so the weekly blocker review can act on it.
- **`brevo.py`** (573 lines)
  One-way Django -> Brevo sync for clubs, built like auctions/mailchimp.py.
- **`cares.py`** (349 lines)
  The CARES conservation-priority list, kept in step with aquaristspecies.net.
  `CaresError`, `enabled`, `classification`, `fetch`, `Claimed`, `find_species`, `apply`, `sync`
- **`client_ip.py`** (138 lines)
  Where a request came from, for the things that count per address.
  `client_ip`, `rate_limit_address`, `address_bucket`, `visitor_coordinates`
- **`cloudflare_cache.py`** (70 lines)
  Purging a file out of Cloudflare's edge cache.
  `enabled`, `purge_urls`
- **`cloudflare_images.py`** (154 lines)
  Cloudflare Images integration.
  `CloudflareImagesError`, `enabled`, `delivery_url`, `image_url`, `upload`, `delete`, `sync_variants`
- **`club_discord.py`** (236 lines)
  Send a visitor to a club's Discord server, straight in if they have already joined.
- **`club_domains.py`** (710 lines)
  A club website on the club's own domain: Cloudflare for SaaS, the DNS steps, and the checks that it still points here.
- **`club_emails.py`** (516 lines)
  Five emails to clubs that already use the site, each once per club ever.
- **`club_events.py`** (528 lines)
  Keeps a club's event list, its Google Calendar, and its Discord events in step.
- **`club_health.py`** (390 lines)
  Whether a club is still running auctions here, judged against its own cadence.
- **`club_import.py`** (298 lines)
  Getting a list of aquarium clubs onto this site from a curated CSV.
  `ImportedClub`, `IngestReport`, `domain_of`, `path_of`, `is_a_club_host`, `read_csv`, `match_candidates`, `find_existing`, `ingest`
- **`club_mail.py`** (275 lines)
  Email to a club's own domain, forwarded to one address the club picks: a catch-all, for clubs with no mailbox.
- **`club_matching.py`** (321 lines)
  Which club does this belong to? Name normalisation, initialisms, and the auction backlog.
  `normalize`, `initials`, `derived_abbreviation`, `similarity`, `is_hand_written`, `best_match`, `Suggestion`, `suggest_clubs`
- **`club_onboarding.py`** (137 lines)
  Putting a club on the site: the checks an admin's ``add_club`` proposal and a member's own "add your
  `web_address`, `club_fields`, `waiting_for`, `add_my_club`
- **`club_site_forms.py`** (622 lines)
  Forms for a club's website: its settings and its pages. The rules live in ``club_sites``.
- **`club_site_urls.py`** (35 lines)
  The URLconf a club website's host is answered with (``ClubSiteHostMiddleware`` picks it).
- **`club_sites.py`** (2022 lines)
  Club websites: a club's own site, served by this app on the club's domain.
- **`command_palette.py`** (1746 lines)
  Shared logic for the command palette, behind the JSON views.
  `resolve_page`, `app_destinations_for_prompt`, `app_deep_link_by_name`, `page_verb_items`, `default_items`, `search`, `with_ask_ai`, `log_search`
- **`consumers.py`** (513 lines)
  The websocket half of the site: live bidding, chat, and "somebody else just bid".
  `check_chat_permissions`, `check_all_permissions`, `post_chat_message`, `broadcast_bid_result`, `LotConsumer`, `UserConsumer`, `BuyingConsumer`, `AuctionConsumer`
- **`context_processors.py`** (450 lines)
  Values every template needs and no view should have to pass.
- **`crawlers.py`** (136 lines)
  Telling a crawler from a visitor by its User-Agent.
  `is_crawler`, `current_chrome_major`, `is_automated_browser`, `parse_networks`, `scraper_networks`, `is_scraper_network`, `is_bot_page_view`
- **`deploy_window.py`** (135 lines)
  Whether now is a quiet time to deploy production: traffic against its usual lows, and auctions in play.
  `hourly_views`, `quietest_hour`, `auctions_in_play`, `deploy_window`, `summary`
- **`discord_events.py`** (399 lines)
  Discord scheduled events for clubs.
  `send_channel_message`, `delete_channel_message`, `create_scheduled_event`, `cancel_scheduled_event`, `sync_club_events`, `sync_one_event`, `sync_auction_events`, `auction_image`, `discord_link`, `auction_location`
- **`dmca.py`** (252 lines)
  The DMCA designated agent, the takedown, and the repeat-infringer policy.
  `agent`, `is_configured`, `agent_email`, `strike_count`, `record_strike`, `take_down`, `terminate`
- **`donation_views.py`** (318 lines)
  Donation tracking views: the vendor table, the vendor panel and the CSV import.
  `DonationPermissionMixin`, `ClubDonationVendorsView`, `ClubDonationSettingsView`, `DonationVendorPanelView`, `DonationVendorImportView`, `DonationVendorDeleteView`, `DonationEmailPreviewView`, `DonationUnsubscribeView`
- **`donations.py`** (733 lines)
  Donation tracking: the record of who a club has asked for a donation, and what they said.
- **`duplicate_accounts.py`** (271 lines)
  Finding people who seem to have two accounts, and telling each account once that merging exists.
  `likely_duplicate_pairs`, `accounts_to_email`, `send_merge_suggestions`
- **`email_footer.py`** (76 lines)
  The identification block every email this site sends has to carry.
  `mailing_address`, `one_click_unsubscribe_headers`
- **`email_routing.py`** (145 lines)
  `email_routing_enabled`, `email_routing_domain`, `build_routed_sender_address`, `sender_with_display_name`, `admin_routing_email`, `resolve_routing_info`, `resolve_routed_recipient`
- **`error_views.py`** (87 lines)
  Error handlers that surface otherwise-swallowed tracebacks.
  `wants_page`, `error_404`, `error_500`, `error_403`, `csrf_failure`
- **`feature_emails.py`** (517 lines)
  Telling people about a part of the site they aren't using, once per feature, a few times a year at most.
  `Kind`, `add_src`, `start_date`, `daily_cap`, `takes_cards`, `quiet_people`, `already_said`, `paused`, `check_reactions`, `send_feature_emails`
- **`field_adoption.py`** (230 lines)
  Which settings has anybody ever changed, reconstructed from the rows rather than a changelog.
  `FieldAdoption`, `model_field_default`, `form_field_names`, `history_edit_counts`, `field_adoption`, `auction_field_adoption`
- **`filters.py`** (2135 lines)
  The search and filter boxes above every table.
- **`fish_usernames.py`** (307 lines)
  The username a new account starts with when nobody chose one: ``adjective-noun-1234``.
  `fish_username`, `unique_fish_username`
- **`fishbase.py`** (60 lines)
  Where the species list comes from.
  `parquet_url`, `available_versions`
- **`form_friction.py`** (177 lines)
  The view mixin that writes :class:`auctions.friction_models.FormFailure` rows.
  `error_codes`, `abandon_token`, `read_abandon_token`, `record_form_failure`, `FormFrictionMixin`
- **`forms.py`** (6908 lines)
  Every form on the site.
- **`free_text_usage.py`** (212 lines)
  What clubs type into invoice adjustment notes and custom lot fields, grouped by common terms.
  `Row`, `Group`, `phrase`, `terms`, `group_by_term`, `top_terms`, `section`, `adjustments`, `custom_fields`
- **`friction_models.py`** (144 lines)
  Where people get stuck: one row per rejected form submission.
  `FormFailure`, `AbandonedBid`, `Blocker`
- **`geocoding.py`** (67 lines)
  Turning a typed address into a point on the map.
  `configured`, `geocode`
- **`google_calendar.py`** (693 lines)
  Two-way Google Calendar sync for clubs.
- **`google_wallet.py`** (302 lines)
  Helpers for the Google Wallet REST API.
  `is_configured`, `get_access_token`, `member_text_modules`, `update_generic_object_for_member`, `expire_generic_object_for_member`, `create_generic_class`
- **`help_guides.py`** (1023 lines)
  The help guides at /help/: which guides exist, how they're grouped, and what each one has to cover.
- **`help_stats.py`** (1225 lines)
  The numbers the help guides quote: facts from every auction on the site, and from the reader's own.
- **`helper_functions.py`** (210 lines)
  Small helpers with no home of their own: email scrubbing, currency symbols, histogram bins, cookies, fixed HTML.
  `static_html`, `scrub_emails`, `known_timezones`, `placed_timezone`, `cookie_coordinates`, `get_currency_symbol`, `bin_data`
- **`history.py`** (148 lines)
  What an edit changed, in a form a query can answer.
  `is_secret_field`, `jsonable`, `truncate`, `changed_field_summary`, `record_club_history`, `field_label`
- **`host_status.py`** (161 lines)
  A warning before the hosting company restarts the server.
  `watch`
- **`html_sanitize.py`** (245 lines)
  Sanitizing the rich text people paste into Summernote.
  `sanitize_summernote_html`, `remove_html_color_tags`
- **`image_links.py`** (200 lines)
  A picture added by link is fetched once, here, to see that it really comes back as a picture.
  `public_address`, `public_host`, `problem`
- **`lifecycle.py`** (547 lines)
  Phase 9: measuring buyers, sellers and people with no account (``docs/phase_9.md``).
- **`llm.py`** (763 lines)
  Provider abstraction for everything on this site that talks to a language model.
- **`log_context.py`** (111 lines)
  Who a log line was written for: a short request id and user pk, or the Celery task, on every record.
  `current`, `ContextFilter`, `set_user`, `RequestContextMiddleware`, `UserContextMiddleware`, `connect_celery`
- **`login_code.py`** (700 lines)
  Sign in with an emailed code: no password, no username, and the code is the verification.
- **`logistics.py`** (375 lines)
  After an online auction: who comes to which pickup, and how far along the club is.
- **`lot_feedback.py`** (98 lines)
  Every change to a lot's feedback goes through here, so each one lands in the auction's history.
  `FeedbackRefused`, `clean_source`, `record_change`, `set_feedback`
- **`mailchimp.py`** (656 lines)
  One-way Django -> Mailchimp sync for clubs.
- **`middleware.py`** (332 lines)
  Custom middleware for the auctions application.
  `ContentSecurityPolicyMiddleware`, `ShortAnonymousSessionMiddleware`, `CrawlerSessionMiddleware`, `BlockedUserAgentMiddleware`, `PrivatePageMiddleware`, `MobileAppMiddleware`, `SlowRequestMiddleware`, `ClubSiteHostMiddleware`
- **`model_caching.py`** (79 lines)
  ``@cached_property`` on a model, and the invalidation that makes it safe.
  `InvalidatesRelatedCache`, `CachedPropertiesMixin`
- **`models.py`** (17131 lines)
  The database: 80 models, mostly in one file because 29 of them form a single dependency cycle
- **`moderation_admin.py`** (175 lines)
  The Django admin for the moderation queue: reports, copyright notices, strikes, and library documents.
  `ContentReportAdmin`, `CopyrightNoticeAdmin`, `CopyrightStrikeAdmin`, `DocumentAdmin`, `DocumentFeedbackAdmin`
- **`moderation_forms.py`** (158 lines)
  The two forms behind the report button and the copyright notice page.
  `ReportContentForm`, `CopyrightNoticeForm`
- **`moderation_models.py`** (208 lines)
  Reports about content, copyright notices, and the strikes that come out of them.
  `ContentReport`, `CopyrightNotice`, `CopyrightStrike`
- **`module_map.py`** (181 lines)
  The map of this repository: which module does what, generated from the modules themselves.
  `Module`, `iter_modules`, `render`, `rule_violations`, `main`
- **`next_auction.py`** (292 lines)
  Asking an auction's creator to run the next one, automatically, at about the time it would be due.
  `title_stem`, `expected_gap`, `next_auction_due`, `should_skip`, `next_auction_candidates`, `send_next_auction_emails`, `anniversary_candidates`, `has_successor`, `had_one_just_before`, `send_anniversary_emails`
- **`notifications.py`** (386 lines)
  Email to mobile-push routing.
  `push_configured`, `user_prefers_push`, `user_has_app_push`, `notify_user`, `hold_emails`, `held_emails_already_went`, `settle_held_emails`, `notify_running_total`, `send_fcm_message`, `send_fcm_data_message`
- **`palette_actions.py`** (19549 lines)
  The things the command palette's assist, and ``/mcp/``, are allowed to do.
- **`palette_assist.py`** (2319 lines)
  Natural-language orchestration for the command palette.
- **`palette_routes.py`** (2234 lines)
  Every named URL, as a :class:`Route` the palette assistant can reach or an :data:`EXCLUDED` entry
- **`passkit_views.py`** (198 lines)
  Apple PassKit web service: the endpoints installed Wallet passes talk to.
  `PassKitRegistrationView`, `PassKitDeviceRegistrationsView`, `PassKitPassView`, `PassKitLogView`
- **`printer_drafts.py`** (220 lines)
  Turn a characterized :class:`~auctions.models.ObservedPrinter` into a draft printer profile.
  `DraftError`, `profile_matches_observation`, `pick_gatt_ids`, `draft_slug`, `draft_profile_from_observation`
- **`printer_programs.py`** (675 lines)
  Validation and seed data for :class:`ThermalPrinterProfile` command programs.
  `ProgramValidationError`, `validate_program`, `validate_match_patterns`, `validate_profile_programs`, `serialize_profile`
- **`printing.py`** (327 lines)
  Shared label-printing helpers.
  `text_width_pt`, `split_label_tags`, `wrapped_lines`, `plan_label`, `inches_per_unit`, `deterministic_warnings`, `label_prefs_warnings`, `warning_matrix`
- **`queryset_annotations.py`** (243 lines)
  Queryset builders that answer a question about many rows at once.
  `nearby_auctions`, `add_tos_info`, `add_tos_distance_info`
- **`rate_limit.py`** (52 lines)
  Per-address limits on the public forms and beacons, counted in Redis.
  `over_the_limit`
- **`recurrence.py`** (151 lines)
  Repeating club events.
  `clean_lines`, `to_text`, `from_text`, `current_or_next`, `with_exdate`, `describe`
- **`routing.py`** (9 lines)
- **`sales.py`** (109 lines)
  Recording a lot's sale: the one code path for the set-winners page, the palette and the app's offline sync.
  `AlreadySold`, `is_sold`, `locked_lot`, `record_sale`, `check_in_winner`
- **`sample_auction.py`** (125 lines)
  Fill an empty test auction with invented people and lots, so an admin can see the site working.
  `SampleResult`, `load_fixture`, `auction_has_lots`, `offer_sample_data`, `scaled_price`, `load_sample_data`
- **`serializers.py`** (871 lines)
  DRF serializers for the club API.
- **`services.py`** (2022 lines)
  Operations that are the same whoever asks: web page, API, app or assistant.
- **`session_store.py`** (54 lines)
  ``cached_db`` sessions that fall back to the database on a Redis stall and leave Redis after two weeks idle.
  `SessionStore`
- **`sign_in_forms.py`** (106 lines)
  The sign-in system's fields: what each box is called and what a browser may fill in or remember.
  `email_box`, `password_box`, `SignInLoginForm`, `SignInConfirmCodeForm`, `SignInChangePasswordForm`, `SignInSetPasswordForm`, `SignInResetPasswordKeyForm`, `SignInAddEmailForm`
- **`signals.py`** (1282 lines)
  Signal handlers for the auctions app.
- **`site_checks.py`** (259 lines)
  Checks for the site quietly not doing its job, which no error line would show. Read by ``site_health``.
  `connect_celery`, `task_outcome`, `periodic_tasks`, `rates`, `invariants`
- **`site_forms.py`** (632 lines)
  Forms on a club's website (``SiteForm``): building one for a visitor, taking what they send, and forgetting it.
- **`site_import.py`** (1375 lines)
  Bring a club's old website over to its ``ClubSite``, as it was: WordPress in full, anything else page by page.
- **`site_setup.py`** (146 lines)
  `single_club_mode_enabled`, `single_club_name`, `site_paypal_configured`, `get_server_public_ip`, `get_single_club`, `ensure_single_club_membership_for_user`
- **`social_adapter.py`** (57 lines)
  Site-specific allauth socialaccount adapter.
  `FishAuctionsSocialAccountAdapter`
- **`source_code.py`** (449 lines)
  This site's own source code, read out of the public repository it is published from.
- **`speaker_duplicates.py`** (329 lines)
  Duplicate speakers in the directory: finding them, and folding one into another.
  `name_key`, `possible_matches`, `duplicate_groups`, `suggested_keep`, `merge_problem`, `merge_speakers`, `link_speaker_to_account`, `is_claim_proposal`, `propose_open_claims`, `decline_rejected_claims`
- **`speaker_library_emails.py`** (219 lines)
  Three emails about the speaker directory and the library, each once per person ever.
  `enabled`, `start_date`, `organizers`, `name_matches`, `send_speaker_library_emails`
- **`speaker_topics.py`** (200 lines)
  The speaker directory's fixed topic vocabulary.
  `canonical_topic_name`, `topic_needs_review`, `ensure_speaker_topics`
- **`species_admin.py`** (998 lines)
  The species list's upkeep: every superuser decision about it, written once.
- **`species_categories.py`** (421 lines)
  Turn a species' taxonomy into one of the site's :class:`~auctions.models.Category` rows.
  `normalize_category_name`, `CategoryResolver`, `hint_for`, `assign_categories`
- **`species_flags.py`** (176 lines)
  Readers flagging a lot's scientific name as wrong, and the seller's answer.
- **`species_images.py`** (183 lines)
  A picture for a lot that has none: another lot's, of the same species.
  `source_image`, `wanted`, `add_to_lot`, `add_to_lot_safely`, `drop_borrowed`, `release_borrowers`, `release_borrowers_of_user`, `step_aside`
- **`species_matching.py`** (1333 lines)
  Turn a typed lot name into a short list of species to pick from, or nothing.
- **`species_stats.py`** (324 lines)
  What the site's own sales say about one species, for its public page (``/species/<pk>/``).
  `public_lots`, `lots_for`, `price_guide`, `trend`, `popularity_rank`, `representative_photo`, `species_stats`, `varieties_with_lots`
- **`species_synonyms.py`** (207 lines)
  Scientific names a species used to have: recording them, and reading them back.
  `record`, `follow_rename`, `newer_names`, `current_name`, `synonym_rows`, `import_fishbase_synonyms`, `renamed_duplicates`, `keep_apart`, `current_species`
- **`square_offsite.py`** (338 lines)
  Square payments taken in a connected account without this site: a club's own Payment Link or register.
  `square_time`, `order_source`, `record_payment`, `purge`, `record_refund`, `next_dues_payment`, `resolve_dues_payment`, `invoice_payment_hint`
- **`structured_data.py`** (147 lines)
  schema.org Event data (JSON-LD) for the auction page and the club page, so a search engine can show
  `script_tag`, `club_url`, `auction_summary`, `auction_description`, `auction_event`, `club_events`
- **`tables.py`** (1836 lines)
  The ``django_tables2`` tables behind every list on the site.
- **`tasks.py`** (2303 lines)
  Celery tasks for the auctions app. Many wrap the management command of the same name.
- **`template_a11y.py`** (93 lines)
  Two accessibility rules a template cannot break twice, checked against template source.
  `check_text`, `check_templates`, `main`
- **`template_lint.py`** (153 lines)
  Catches two silent template mistakes: no error, no warning, just a wrong page.
  `iter_template_files`, `check_text`, `check_modal_container`, `check_templates`, `main`
- **`test_account_deletion.py`** (708 lines)
  Tests for account deletion.
- **`test_account_export.py`** (143 lines)
  Download my data: what the file contains, what it must never contain, and who may ask for it.
  `ExportContentsTests`, `ExportExcludesCredentialsTests`, `ExportAccessTests`, `FilenameTests`, `MenuTests`
- **`test_account_linking.py`** (125 lines)
  Participant rows link to their person's account when written, so "mine" is ``user`` alone.
  `AccountLinkingTests`
- **`test_account_merge.py`** (245 lines)
  Merging two accounts: the two-sided request, what moves, and what a stranger can't do with it.
  `AccountMergeCoverageTests`, `MergeTestCase`, `MergeRequestTests`, `MergeConfirmationTests`, `MergeTests`
- **`test_account_nav.py`** (304 lines)
  The Account setup menu: `auctions/account_nav.py`, its sidebar, and /account/setup/.
  `SidebarReachTests`, `LandingTests`, `PaymentRowTests`, `NavbarTests`, `SettingsSplitTests`
- **`test_admin_paginator.py`** (79 lines)
  ``EstimatedCountPaginator``: what it counts exactly and what it guesses at.
  `EstimatedCountPaginatorTests`, `PageViewChangelistTests`
- **`test_admin_performance.py`** (342 lines)
  The admin's own query counts: no dropdown over an unbounded table, and no query per inline row.
  `NoDropdownOverAnUnboundedTableTests`, `AdminChangePageGrowthTests`
- **`test_agent_checks.py`** (397 lines)
  The hourly agent check: what the Celery side stores, what ``agent_checks`` hands over, and the email.
  `store`, `StoringTests`, `WeeklyTests`, `run`, `run_row`, `GitHubTests`, `ReadTests`, `MuteTests`, `WatchdogTests`
- **`test_ai_page.py`** (419 lines)
  ``/ai/`` (auctions/ai_page.py): the question box, the reads-only tool loop, the daily allowance.
  `answer`, `lookup`, `AIPageTests`, `AIPageLinkTests`, `LibraryAllowanceTests`, `AskWhereSearchFailsTests`
- **`test_android_testers.py`** (135 lines)
  `AndroidTestersTests`, `AndroidTestersInviteTests`
- **`test_app_crashes.py`** (132 lines)
  The mobile app's own crash reports: ``POST /api/mobile/crashes/``, grouping, and ``list_app_crashes``.
  `crash`, `FingerprintTests`, `CrashEndpointTests`, `ListAppCrashesTests`
- **`test_app_links.py`** (154 lines)
  Part LINKS — the two files that make a site link open in the app.
  `AppLinkFilesTests`, `AppLinksUnconfiguredTests`
- **`test_app_store_nudge.py`** (72 lines)
  The app-store nudge on a lot opened from a label's QR code (issue 957).
  `AppStoreNudgeTests`
- **`test_apple_notifications.py`** (640 lines)
  Tests for Sign in with Apple server-to-server notifications.
  `AppleNotificationTestCase`, `AppleNotificationVerificationTests`, `AppleNotificationForgeryTests`, `AppleNotificationEventParsingTests`, `AppleConsentRevokedTests`, `AppleAccountDeleteTests`, `AppleEmailForwardingTests`, `AppleNotificationRetryTests`, `AppleNotificationErrorTypeTests`, `AppleNotificationChecklistTests`
- **`test_ar.py`** (1714 lines)
  Tests for AR lot scanning and location mapping.
- **`test_assistant_context.py`** (626 lines)
  What the assistant does when nobody is looking at a page.
- **`test_auction_admin_views.py`** (858 lines)
  Regression tests for auction-admin and lot-management views with thin coverage: the add-to-calendar
- **`test_auction_links.py`** (690 lines)
  Auction join links, the lot list's behaviour, and the Cloudflare image pipeline.
  `AuctionJoinLinksUserTests`, `AuctionTOSEmailChangeGuardTests`, `LinkAccountsCommandTests`, `LotListUXTests`, `CloudflareImagesTests`
- **`test_auction_listing.py`** (211 lines)
  Club-managed auctions: a roster row alone lists the auction only once it's promoted (auction_listing).
  `RosterOnlyListingTests`
- **`test_auction_misc.py`** (603 lines)
  Tests for the smaller auction surfaces: pickup locations, stats, bulk pages, watching, images.
- **`test_auction_nav.py`** (182 lines)
  `AuctionNavTests`, `ClubSidebarMembersLinkTests`
- **`test_auction_promos.py`** (496 lines)
  ``auction_promos``: when a promoted auction is announced, to whom, by which channel, and the sent log.
  `AuctionPromosTestCase`, `WindowTests`, `SendHourTests`, `AudienceTests`, `PushTests`, `SentLogTests`
- **`test_auction_props.py`** (1299 lines)
  Tests for ``Auction`` computed properties.
  `AuctionPropertyTests`, `LotPropertyTests`, `LotInvoicePropertyTests`, `SellerInvoiceRemovedLotTests`, `BuyNowSellerCreditTests`, `AuctionListClubFilterTests`
- **`test_auction_survey.py`** (341 lines)
  The post-auction survey: answering by link, the free-text box, the admin page, the emails.
  `render`, `SurveyPageTests`, `SurveyResultsTests`, `SurveyEmailTests`, `SendSurveyEmailsTests`, `SurveyInThePaletteTests`, `SurveyOnTheInvoicePageTests`
- **`test_auction_views.py`** (839 lines)
  Auction pages an admin edits: permissions, the edit form, custom fields and cloning.
  `AuctionViewPermissionTests`, `AuctionEditViewTests`, `AuctionCustomFieldsViewTests`, `AuctionCloneCustomFieldsTests`, `PayPalFormFieldVisibilityTests`, `LotListViewTests`, `MyLotsViewTests`, `AuctionUsersViewTests`, `MovingAnOnlineAuctionsEndTests`, `PromoteFromBannerTests`
- **`test_auctiontos.py`** (797 lines)
  ``AuctionTOS``: the admin filter over it, feedback, and merging two participants.
  `LotAdminFilterTests`, `FeedbackTestCase`, `AuctionHistoryTestCase`, `MergeAuctionTOSTests`, `AuctionTOSMergeViewTests`, `LetWaitingSellersSellTests`
- **`test_backups.py`** (235 lines)
  Tests for the nightly offsite backup (auctions/backups.py).
  `TableSplitTests`, `KeysTests`, `RunTests`, `AdminToolTests`, `DumpTests`, `UploadTests`
- **`test_bap_lots.py`** (1409 lines)
  The breeder award program: which lots are eligible, and the pages that award points.
- **`test_bid_recorder_accuracy.py`** (35 lines)
  `SalesRecordedTests`, `LotAdminPriceEditTests`
- **`test_bidding.py`** (1157 lines)
  Tests for bid values, bidding permissions, and the bid dialog.
  `LotPricesTests`, `DecimalBidValidationTests`, `BiddingPermissionsHardeningTests`, `AuctionEditFormMinimumBidTests`, `IntegerMoneyColumnRepairTests`, `CreateLotFormWholeDollarValidationTests`, `LotRefundDialogTests`, `BidDialogTests`, `WholeDollarBidBoxTests`
- **`test_blank_email.py`** (49 lines)
  An account with no email address matches nobody by email.
  `BlankEmailTests`
- **`test_blocked_user_agents.py`** (109 lines)
  BlockedUserAgent's 403, and the page view beacon on a club website for another club's auction.
  `BlockedUserAgentTests`, `ClubHostPageViewTests`
- **`test_blockers.py`** (327 lines)
  Every wall a person hits is recorded (:mod:`auctions.blockers`) and read back by ``user_blockers``.
  `NeedsAName`, `BlockerTestCase`, `RefusalTests`, `ForbiddenTests`, `FormRejectTests`, `SupportTests`, `ScriptErrorTests`, `RefusalReasonTests`, `ReportTests`, `CapAndRetentionTests`
- **`test_bulk_add_lots.py`** (1271 lines)
  The bulk add-lots table, its per-row save, and the CSV import view.
  `BulkAddLotsAutoTests`, `UpdateAuctionStatsCommandTestCase`, `LotsByUserViewTest`, `ImportLotsFromCSVViewTests`
- **`test_bulk_import_views.py`** (657 lines)
  Gaps in the bulk-import and export views: the per-row lot save (closed submission, bad input), the
- **`test_buying.py`** (562 lines)
  The buying dashboard: which lots it lists, the status badge, its keywords, and the one note above it.
  `BuyingDashboardTests`, `BuyingDashboardBiddingTests`, `FakeLayer`, `BuyingConsumerTests`, `BuyingDashboardPushNoteTests`
- **`test_cache_hygiene.py`** (132 lines)
  Guards against tests that clear a cache shared with every other parallel worker.
  `find_test_modules`, `check_source`, `CachesAreNotSharedBetweenWorkersTests`, `CacheHygieneCheckerTests`
- **`test_camera_scanner.py`** (211 lines)
  Guards the iPhone code path through the camera barcode scanner.
  `CameraScannerSourceTests`, `ScannerTemplateTests`, `QuickCheckoutCameraStartsOffTests`, `CameraScannerReadingTests`, `LotQueuePreviewTests`, `ZxingSourceIsNamedByTheTagTests`
- **`test_cares.py`** (471 lines)
  The CARES list: the weekly sync from aquaristspecies.net, and where a CARES species shows.
  `record`, `FakeResponse`, `FakeSession`, `page`, `CaresSyncTests`, `CaresSpeciesTests`, `CaresLotTests`, `CaresBapTests`
- **`test_celery_tasks.py`** (1241 lines)
  Tests that Celery tasks call their corresponding management commands.
- **`test_checkin.py`** (640 lines)
  Tests for Part 6 — proximity check-in & welcome (mobile ping/join/set-location).
- **`test_club_announcements.py`** (1143 lines)
  Tests for club announcements, the website-integration snippets, and the embeds.
- **`test_club_api_read.py`** (1462 lines)
  The club REST API's read side: members, BAP lots, auctions and lots.
  `ClubAPITests`, `ClubAPIKeyMemberPermissionTests`, `ClubBapLotAPITests`, `ClubAuctionReadAPITests`, `ParseBoolEnvTests`, `RequireSecureProdSecretsTests`, `ClubAuctionIntegrationTests`
- **`test_club_discord_link.py`** (174 lines)
  The club Discord link: straight into the server for a visitor who has joined, the invite otherwise.
  `ClubDiscordTests`, `ClubDiscordAcrossHostsTests`, `ClubDiscordCrawlerTests`
- **`test_club_emails.py`** (530 lines)
  The club emails (``auctions/club_emails.py``), the page that takes a club's
- **`test_club_events.py`** (3173 lines)
  Tests for club events, Google Calendar sync, and Discord events.
- **`test_club_finder.py`** (327 lines)
  Tests for the public club finder: what it lists, and what it refuses to say about a club.
  `map_payload`, `ClubFinderTests`, `ClubAddTests`
- **`test_club_health.py`** (554 lines)
  Tests for the club lifecycle rollup and the outreach queue.
- **`test_club_import.py`** (220 lines)
  Phase 8: importing a curated club list, and never publishing anything by accident.
  `csv_text`, `HostTests`, `ReadCsvTests`, `FindExistingTests`, `IngestTests`
- **`test_club_integration_views.py`** (759 lines)
  The views a club uses to plug in outside services, and two of its HTMx admin dialogs.
- **`test_club_interests.py`** (111 lines)
  Clubs that keep something other than fish: what their interests change.
  `ClubInterestTests`
- **`test_club_ledger.py`** (1294 lines)
  The club ledger on a cash basis: what a paid invoice freezes, and how dues reverse.
  `ClubMoneyLedgerCashBasisTests`, `PaidInvoiceFreezeTests`, `InvoiceAbsorbLedgerTests`, `ClubMembershipDuesReversalTests`, `MakeClubAdminAssignsAuctionsTests`, `BapTop10ChartTests`, `BapPastYearsTests`, `ClubTreasurerReportViewTests`, `ClubTreasurerReportPromptTests`, `ClubTreasurerOutstandingInvoiceTests`
- **`test_club_linking.py`** (602 lines)
  The gate before creating an auction, and the repair queue for the auctions created before it.
  `MissingContactInfoTests`, `AuctionCreationGateTests`, `ClubNameMatchingTests`, `SuggestClubsTests`, `UnlinkedAuctionsPageTests`, `MakeClubAdminButtonTests`, `SuggestionShapeTests`
- **`test_club_managed_switch.py`** (275 lines)
  Switching a copied club auction from copying people to managing them through the club, club-managed
  `make_auction`, `ClubManagedSwitchTests`, `SeveralLocationsTests`, `JoinCardTests`, `ManageThroughClubMessageTests`
- **`test_club_member_history.py`** (72 lines)
  `ClubMemberHistoryTests`
- **`test_club_money.py`** (782 lines)
  Money into and out of a club: PayPal without OAuth, invoices, profit and seller splits.
  `NonOAuthPayPalTests`, `ClubMoneyInvoiceHistoryTests`, `ClubProfitTests`, `TotalToSellersPercentToClubTests`, `AuctionGrossTests`
- **`test_club_permissions.py`** (960 lines)
  Club permissions in the awkward cases: wildcards, dialogs, Discord admin, view-only.
  `ClubPermissionWildcardTests`, `ClubPermissionsDialogTests`, `ClubMemberDiscordAdminViewTests`, `ClubMemberManagementViewTests`, `ClubViewOnlyAccessTests`, `ClubMembershipInvoiceTests`, `ClubMembershipSettingsFormFieldsTests`, `PaymentSellerClubLinkTests`
- **`test_club_settings.py`** (743 lines)
  A club's own settings pages: BAP, general settings and email routing.
  `ClubBapSettingsViewTests`, `ClubSettingsViewTests`, `ClubEmailRoutingTests`, `RoutedSenderDisplayNameTests`, `SesSendsTheMessagesOwnFromAddressTests`, `InboundEmailRoutingAPITests`, `AuctionSlugSanitizationTests`, `AuctionEmailSenderTests`, `ClubEmailSettingsFormTests`, `ClubContactEmailPrivacyTests`
- **`test_club_sites.py`** (4754 lines)
  Club websites (``auctions/club_sites.py``): routing by host, sign-in across, the editor and its skills.
- **`test_club_users.py`** (1492 lines)
  Managing people through a club rather than through an auction, and the bid API.
  `ManageUsersThroughClubTests`, `PlaceBidApiTests`
- **`test_clubs.py`** (1394 lines)
  Clubs: the model, the pages, and who is allowed to do what inside one.
  `ClubModelTests`, `ClubViewTests`, `ClubPermissionTests`, `ClubMemberUpdateTests`, `ClosedToNewMembersLineTests`
- **`test_crawler_sessions.py`** (334 lines)
  Bots kept out of sessions and page views, and a Redis outage that must not cost a visitor a session.
  `IsCrawlerTests`, `desktop_chrome`, `AutomatedBrowserTests`, `ScraperNetworkTests`, `CrawlerSessionTests`, `SessionCacheOutageTests`, `SessionCacheLifetimeTests`
- **`test_csv_import.py`** (1053 lines)
  Importing lots and users from a CSV or a club's Google Drive sheet.
  `AuctionHistoryTests`, `CSVImportTests`, `CSVImportBiddingPermissionTests`, `EnableBiddingForAllUsersTests`, `CSVImportPreviewTests`, `GoogleDriveImportTests`
- **`test_custom_random.py`** (364 lines)
  The custom random field: an auction's option list that each lot is dealt from, and nobody edits.
  `CustomRandomTestCase`, `DealingTests`, `RerollOnEditTests`, `NobodyEditsItTests`, `ShownPrintedAndSearchedTests`, `OptionsAPITests`, `OptionsOverMCPTests`
- **`test_data_leak_penetration.py`** (259 lines)
  Penetration tests: no data leaks from public endpoints, as an unauthenticated user or a non-admin.
  `DataLeakPenetrationTests`
- **`test_data_migrations.py`** (148 lines)
  Data migrations meet prod's rows, not a fresh database's, and one that raises stops the deploy
  `DoubledRowsTests`, `PrintReminderLinkTests`, `RetiredBlogEmailTests`, `RetiredBlogEditedTemplateTests`, `ReencryptPlaintextSecretsTests`
- **`test_deploy.py`** (408 lines)
  Deploys: the poller refusing what it should, update.sh asking first, and the deploy window.
  `PollerVerifyTests`, `PollerPollTests`, `UpdateScriptPromptTests`, `UpdateScriptNginxImageTests`, `ImagePinTests`, `DeployWindowTests`
- **`test_direct_sales_off.py`** (109 lines)
  Selling outside an auction, switched off by ``ALLOW_USERS_TO_CREATE_LOTS``: nothing user facing offers it,
  `DirectSalesOffTests`
- **`test_dmca.py`** (479 lines)
  What the DMCA safe harbour needs to be true, checked.
  `AgentConfigurationTests`, `DmcaPageTests`, `NoticeIntakeTests`, `NoticeRoutingTests`, `ReportContentTests`, `StrikeTests`, `TakedownRemovesTheMaterialTests`, `MobileConfigTests`, `ImageSourceLabelTests`, `AccountDeletionTests`
- **`test_documents.py`** (1794 lines)
  The library (``auctions/documents/``): reading files, passages, tags, search, who sees what, the pages,
- **`test_donations.py`** (2063 lines)
  Tests for donation tracking: the vendor page, the settings, the MCP tools that record mail, and the CSV import.
- **`test_duplicate_accounts.py`** (204 lines)
  Likely duplicate accounts and the one-time email telling them merging exists (``auctions/duplicate_accounts.py``).
  `DuplicateAccountTests`
- **`test_email_compliance.py`** (154 lines)
  The parts of an outgoing email that anti-spam law requires, and the donation opt-out.
  `render`, `EveryEmailTemplateCarriesTheFooterTests`, `FooterContentsTests`, `UnconfiguredAddressTests`, `DonationRequestNeedsAnAddressTests`
- **`test_email_layout.py`** (222 lines)
  The HTML email layout: every seeded template and allauth's mail render on it, greet the same way,
  `render`, `LayoutTests`, `ClubHeaderTests`, `AllauthEmailTests`, `AllauthFlowTests`
- **`test_email_review_fixes.py`** (268 lines)
  Fixes from the December 2026 review of every email: nothing sent twice, nothing at the wrong moment, and
  `MembershipReminderTests`, `AuctionEmailClaimTests`, `JoinReminderKeyTests`, `NextAuctionSpacingTests`, `CoveredByTests`, `FeatureEmailTemplateTests`, `PushFallbackTests`, `BannedUserEmailTests`
- **`test_email_send_sites.py`** (386 lines)
  Every templated email, sent through post_office with real model objects, the way the site sends it.
  `SendSiteTests`, `SuiteMailBackendTests`
- **`test_endauctions.py`** (960 lines)
  Tests for the ``endauctions`` command and the websocket consumers.
  `LotEndauctionsMethodsTests`, `WebsocketClientDisconnectTests`, `WebSocketConsumerTests`, `HasEverGrantedPermissionTests`
- **`test_error_pages.py`** (35 lines)
  `SubresourceNotFoundTests`
- **`test_feature_emails.py`** (319 lines)
  Feature emails (``auctions/feature_emails.py``), the outreach queue and ``record_outreach`` on
  `Helpers`, `CapTests`, `SendTests`, `OutreachQueueTests`, `ResultsTests`
- **`test_feature_requests_page.py`** (76 lines)
  /requests/: the web form for bug reports and feature requests, writing the same queue as request_feature.
  `FeatureRequestsPageTests`
- **`test_fish_usernames.py`** (50 lines)
  The made-up username a new account starts with: adjective-noun-1234.
  `FishUsernameTests`
- **`test_form_filter_fixes.py`** (413 lines)
  Regression tests for a batch of form and filter fixes: edit locks and limits on lot forms, the posted
  `BulkAddFormsetEditLockTests`, `CreateLotFormAuctionMoveTests`, `ManageUsersThroughClubPermissionTests`, `EditLotUsesItsOwnAuctionTests`, `PickupLocationFormAuctionTests`, `NumericLimitTests`, `LotFilterTests`, `NumericLookingSearchTests`, `AuctionTOSKeywordBoundaryTests`, `GetClubsTests`
- **`test_form_friction.py`** (542 lines)
  Tests for the friction instrument: which form, which field, how many attempts, did they finish.
- **`test_free_text_usage.py`** (46 lines)
  `FreeTextUsageTests`
- **`test_help.py`** (1153 lines)
  The help guides: that they cover every page and rule, that they are public, and that they talk about your auction.
- **`test_helpers.py`** (1403 lines)
  Tests for helper functions, model utilities, template tags and context processors.
  `HelperFunctionsTestCase`, `ModelUtilityFunctionsTestCase`, `FormsUtilityTestCase`, `TemplateTagsTestCase`, `ContextProcessorsTestCase`, `FooterIconTests`, `SignInEmailFieldTests`, `SiteWebmanifestTests`, `GoogleLoginTemplateVisibilityTests`, `AdminSetupChecklistViewTests`
- **`test_history_tools.py`** (108 lines)
  ``recent_changes`` and ``club_history``: the filters, and a superuser reading every auction or club.
  `HistoryToolTests`
- **`test_holiday_effects.py`** (49 lines)
  `HolidayEffectsOnOurPagesTests`, `HolidayEffectsOnClubSitesTests`
- **`test_host_status.py`** (175 lines)
  The warning before the hosting company restarts the server: which announcements earn an email, and only once.
  `incident`, `page`, `WatchTests`, `FetchTests`
- **`test_image_links.py`** (208 lines)
  A picture added by link is fetched once and refused unless it comes back as one (:mod:`auctions.image_links`).
  `answer`, `ImageLinkTests`, `PinnedConnectionTests`, `UnchangedLinkTests`
- **`test_invoice_adjustments.py`** (101 lines)
  Adjustments on the invoice page save one row at a time: a new row, a change, a delete, a blank row,
  `InvoiceAdjustmentSaveTests`, `InvoicePageAdjustmentTests`
- **`test_invoice_models.py`** (254 lines)
  Invoice models: what an invoice contains, when it is created, and when it notifies.
  `InvoiceModelTests`, `InvoiceCreateViewTests`, `InvoiceNotificationDueTests`, `InvoiceNotificationNoteTests`
- **`test_join_reminder.py`** (82 lines)
  The "you looked but didn't join" reminder in ``auctiontos_notifications``: an unknown distance stops an
  `JoinReminderTests`
- **`test_label_layout.py`** (331 lines)
  Every lot label preset, rendered with worst-case lots and held to the layout rules.
  `PlacedText`, `laid_out_text`, `squeezed`, `LabelLayoutTests`, `LabelUnitTests`, `LabelMeasurementTests`
- **`test_leave_auction.py`** (268 lines)
  The X next to Join: undoing your own join, and the cases that send you to the organizer.
  `LeaveAuctionTests`
- **`test_leave_club.py`** (268 lines)
  A member leaving their club from the club page: who may, and what happens to the auction rows.
  `LeaveClubTests`
- **`test_lifecycle.py`** (404 lines)
  Tests for phase 9: milestones, lapsing definition, session replay and cohorts.
  `ClubHistoryFixture`, `LapsingTests`, `CohortTests`, `SignInStitchTests`, `SessionTimelineTests`, `MedianMemberTests`, `UnreachedShareTests`, `MilestoneReachTests`, `SessionReplayPageTests`
- **`test_llm_anthropic.py`** (355 lines)
  Claude as the site's model: what :class:`auctions.llm.AnthropicProvider` sends and how it reads replies.
  `reply`, `tool_use`, `AnthropicProviderTests`, `ProviderChoiceTests`
- **`test_location_check.py`** (174 lines)
  The far-from-pickup location check, its "yes, my location is accurate" box, and the setup box for experienced creators.
  `LocationCheckTests`, `ConfirmBoxTests`, `SetupBoxTests`
- **`test_login_code.py`** (655 lines)
  Sign in with an emailed code (auctions/login_code.py): existing accounts, new ones, club-added people,
  `LoginCodeTests`, `AppLoginCodeTests`, `NameAndReminderTests`
- **`test_login_required_dispatch.py`** (43 lines)
  Signed-out visitors are turned away, not handed a 500, by views that override ``dispatch``.
  `AnonymousDispatchTests`
- **`test_lot_create.py`** (544 lines)
  Creating a lot, and the invoice lists a seller and buyer see afterwards.
  `LotCreateViewTests`, `InvoiceViewTests`, `MyInvoicesListTests`
- **`test_lot_images.py`** (784 lines)
  Lot images: uploading, ordering, rotating and deleting them; plus signup forms.
  `LotImageManagementTests`, `ImageSourceOnThePageTests`, `ChangeUsernameFormTest`, `CustomSignupFormTest`, `AdminUserSignupsJSONTests`, `ImageUploadFormTests`
- **`test_lot_models.py`** (964 lines)
  Lot and auction model behaviour, and the chat subscriptions hanging off a lot.
  `ViewLotTest`, `AuctionModelTests`, `LotModelTests`, `LotModelConcurrencyTests`, `ChatSubscriptionTests`, `EmailUnseenChatsTests`
- **`test_lot_money_fixes.py`** (502 lines)
  Regression tests for taking a lot away from a winner, and the money and 500s around it.
- **`test_lot_page_fixes.py`** (367 lines)
  The lot page and label fixes: the SOLD stamp, online labels only once sold, pasted images, the upload
  `image_bytes`, `SoldStampTests`, `OnlineLabelsOnlyOnceSoldTests`, `PastedImageTests`, `UploadTooLargeTests`, `CopiedLotTests`, `WatchNoteTests`, `ShareOutbidAndWinBurstTests`, `WinnerBroadcastAnonymityTests`, `SellerBapLevelBadgeTests`
- **`test_lot_page_views.py`** (377 lines)
  The two page-view history modals: one lot's, and every lot on the selling dashboard.
  `PageViewHistoryHelperTests`, `LotPageViewHistoryViewTests`, `SellingDashboardPageViewHistoryTests`
- **`test_lot_views.py`** (1326 lines)
  The lot pages an auction is actually run from: labels, push, set-winner and the queue.
  `LotLabelViewTestCase`, `UpdateLotPushNotificationsViewTestCase`, `LotPushTestNotificationViewTestCase`, `ViewLotSimpleTestCase`, `DynamicSetLotWinnerViewTestCase`, `LotQueueViewTestCase`, `AlternativeSplitLabelTests`
- **`test_markdown_admin.py`** (37 lines)
  The markdown editor on the admin's FAQ pages.
  `MarkdownAdminEditorTests`
- **`test_marketing.py`** (856 lines)
  Mailchimp and Brevo: syncing members, webhooks, self-service and what gets redacted.
- **`test_marketing_sync_and_tasks.py`** (763 lines)
  Gaps left by test_marketing.py and test_celery_tasks.py: the per-member Mailchimp and Brevo sync
- **`test_mcp.py`** (1730 lines)
  Tests for the MCP tool catalogue.
- **`test_mcp_admin.py`** (3058 lines)
  The superusers' read-only endpoint, ``/mcp/admin/``, and the proposals that are its only way to change
- **`test_mcp_admin_reports.py`** (779 lines)
  The growth reports on ``/mcp/admin/`` (:mod:`auctions.mcp.admin_reports`), the 404 page's title they
- **`test_mcp_admin_usage.py`** (193 lines)
  ``usage_stats`` on ``/mcp/admin/`` (:mod:`auctions.mcp.admin_usage`).
  `UsageStatsTests`
- **`test_mcp_permissions.py`** (724 lines)
  Every tool on ``/mcp/``, run against somebody else's club and auction.
  `secrets`, `CrossTenantTestCase`, `NobodyElsesDataTests`, `NobodyElsesRowsTests`, `NothingCrashesInsteadOfRefusingTests`, `PrintLabelsByPrimaryKeyTests`, `AuctionSetupBelongsToTheAuctionTests`, `ClubSetupBelongsToTheClubTests`
- **`test_mcp_problems.py`** (232 lines)
  The server's own list of tool problems (``auctions/mcp/problems.py``): what counts, the weekly
  `SignalTests`, `MismatchTests`, `CollectTests`, `UsageFitsTests`, `ShapeTests`
- **`test_mcp_reliability.py`** (248 lines)
  Connector regressions: honest navigation, safe oversized writes, search diagnostics and client evals.
  `ResultContractTests`, `DiagnosticsTests`, `EvaluationTests`
- **`test_mcp_resources.py`** (351 lines)
  The addressable reads and the recipes: ``resources/templates/list``, ``prompts/*``, completions.
  `ResourceCatalogueTests`, `ResourceEndpointTests`, `PromptTests`, `PromptEndpointTests`
- **`test_mcp_tool_bugs.py`** (231 lines)
  Tools that said they did one thing and did another, each one found in an agent's workaround notes.
  `ToolBugTestCase`, `FindLotByNumberTests`, `EditLotAuctionTests`, `SetMyAuctionHoldsTests`, `UpdatePersonBidderNumberTests`, `EventNamedAsAnAuctionTests`, `PinStaysWithTheAssistantTests`
- **`test_mcp_usage.py`** (327 lines)
  What agents ask ``/mcp/`` for (:mod:`auctions.mcp.usage`), ``mcp_usage`` on ``/mcp/admin/``, and the
  `RecordingTests`, `ChatGPTTextTests`, `UsageReportTests`
- **`test_mcp_widgets.py`** (197 lines)
  Tests for the MCP-app widgets: the ``ui://`` resources a host renders instead of the JSON.
  `BundleTests`, `CatalogueTests`, `DocumentTests`, `ResourceEndpointTests`
- **`test_member_privacy.py`** (191 lines)
  Pages keyed on a member's UUID or membership number stay out of search, caches and Google's scripts,
  `MemberPagePrivacyTests`, `ClubInvoiceSquarePrefillTests`, `SuccessRedirectTests`, `EmailedKeyPagesArePrivateTests`
- **`test_membership_flow.py`** (1702 lines)
  Tests for club membership money: invoices, discounts, renewals and confirmation emails.
  `InvoiceStatusButtonTests`, `ClubMembershipRenewalFlowTests`, `PayPalSubscriptionWebhookTests`, `ClubMemberDiscountTests`, `ClubMoneyRenewalConsistencyTests`, `ClubMembershipEmailTaskTests`, `ClubBarcodeViewTests`, `QuickCheckoutHTMXTests`, `CarriedMembershipTests`, `WelcomeLetterTests`
- **`test_merges.py`** (419 lines)
  What a merge carries over: everything that points at the participant, club member or account it closes.
  `relations_to`, `MergeCoverageTests`, `ParticipantMergeTests`, `MemberMergeTests`
- **`test_mobile_features.py`** (2734 lines)
  Tests for the mobile-app web-side features.
- **`test_mobile_last_used.py`** (156 lines)
  Tests for GET /api/mobile/auctions/last-used/ — the command palette's AR-gating lookup.
  `MobileLastUsedAuctionTests`
- **`test_mobile_menu.py`** (323 lines)
  The app's navigation drawer: /api/mobile/config/ -> "menu".
  `MenuPayloadTests`, `RowSanitizerTests`, `NavbarDriftTests`, `ConfigEndpointTests`
- **`test_mobile_offline.py`** (599 lines)
  Tests for the mobile offline-mode backend (in-person sale).
  `MobileOfflineSnapshotTests`, `MobileOfflineSyncTests`
- **`test_mobile_payments.py`** (673 lines)
  Tap to Pay from inside the app: confirming a payment, and which Square seller it routes to.
  `MobilePaymentConfirmTests`, `MobilePaymentEndpointTests`, `SquareSellerRoutingTests`, `SquareTokenHandoutAuditTests`
- **`test_mobile_social_auth.py`** (852 lines)
  Tests for native social sign-in (Apple, Google, Facebook).
- **`test_models_misc.py`** (905 lines)
  Model methods, signal behaviour, and the management commands that email people.
  `EmailAddressCheckingTests`, `ModelMethodsTestCase`, `SignalLogicTestCase`, `DuplicateAuctionTOSTests`, `AuctionNoShowURLEncodingTest`, `AuctionTOSNotificationsCommandTests`
- **`test_module_map.py`** (151 lines)
  Guards the module map against drift and verifies module docstring rules are enforced.
  `ModuleMapIsCurrentTests`, `ModuleRulesTests`, `RuleCheckerTests`, `SummaryTests`, `ViewsPackageStaysAcyclicTests`
- **`test_money_views.py`** (593 lines)
  The views that move money or decide who owes it: bulk invoice status changes (ready, paid), the lot
  `MarkInvoicesReadyTests`, `MarkInvoicesPaidTests`, `LotRefundDialogTests`, `BulkSetLotsWonTests`, `InvoiceViewTests`, `InvoiceCreateViewTests`, `BidDeleteTests`, `DynamicSetLotWinnerTests`, `LotEndUnsoldTests`
- **`test_next_auction.py`** (272 lines)
  The emails that ask an auction's creator to run the next one (``auctions/next_auction.py``), the ended
  `Helpers`, `StemTests`, `NextAuctionDueTests`, `SendNextAuctionTests`, `AnniversaryTests`, `NextClubAuctionTests`, `ShareMyLotsTests`
- **`test_offline_web.py`** (334 lines)
  Tests for the emergency page: /offline/, its service worker, and the session-signed sync behind it.
  `OfflinePageTests`, `OfflineSnapshotWebTests`, `OfflineSyncWebTests`, `OfflineCopyContextTests`
- **`test_openai_apps.py`** (226 lines)
  What a plugin directory asks of this server, beyond what an MCP client already asks.
  `with_oidc`, `without_oidc`, `DomainVerificationTests`, `WidgetPointerTests`, `OpenIDTests`
- **`test_paddles.py`** (227 lines)
  Printed bidder paddles: who a batch is for, what makes a printed one out of date, and the PDF.
  `page_texts`, `page_count`, `PaddleTestCase`, `WhatIsPrintedTests`, `OutOfDateTests`, `PlainPaperTests`, `PageTests`, `LayoutTests`, `CrossLinkTests`
- **`test_page_view_beacon.py`** (158 lines)
  One view per page, recorded on every page, with no timer in front of it.
  `BeaconSourceTests`, `WhatCountsAsViewingAnAuctionTests`, `OneViewPerPageTests`, `RowsFromTheBeaconTests`
- **`test_page_view_history_is_kept.py`** (47 lines)
  Repeat views of a page are history, not duplicates.
  `RepeatViewsAreKeptTests`
- **`test_page_view_sources.py`** (237 lines)
  Where visitors came from, and the address the browser is left showing.
  `SourceLabelTests`, `SellerLotIdsTests`, `JoinSourcesStatTests`, `AddressBarTests`, `DiscordLinkTests`
- **`test_page_view_url.py`** (116 lines)
  The shape of ``PageView.url``: a site-relative path, on the way in and on the rows already there.
  `PageViewPathTests`, `MigrationHostListTests`, `PageViewCreateStoresAPathTests`
- **`test_palette_account.py`** (947 lines)
  The rest of the account, and the auction and club setup pages behind it.
- **`test_palette_assist.py`** (5626 lines)
  Tests for the command palette's natural-language assist.
- **`test_palette_core.py`** (1303 lines)
  The command palette itself, and the mobile surfaces that call into it.
  `CommandPaletteTests`, `MobileCommandPaletteTests`, `MobileMyClubsTests`, `MobileLabelTests`, `MobileConfigTests`, `FirebaseClientConfigParsingTests`, `SingleLotLabelPngTests`, `MobileEmailLoginTests`, `MobileWebSessionTests`, `ExampleSuggestionTests`
- **`test_palette_mic.py`** (101 lines)
  Guards for the command palette's microphone, which no other test can reach.
  `mic_branches`, `PaletteMicSourceTests`
- **`test_palette_routes.py`** (164 lines)
  Tests for the palette's page catalog.
  `RouteAuditTests`, `RouteMatchingTests`, `PageContextTests`
- **`test_palette_skills.py`** (3539 lines)
  Tests for what the command palette assistant can *do*.
- **`test_palette_sweep_fixes.py`** (457 lines)
  Regression tests for one sweep over ``palette_actions``' writes.
  `SweepTestCase`, `ClubSweepTestCase`, `KilometrePreferenceTests`, `AwardPointsTrackTests`, `UndoRestoresBlanksTests`, `HistoryLineTests`, `LocalTimeTests`, `FalseIsFalseTests`, `FencingSpotChecks`
- **`test_payment_views.py`** (943 lines)
  The PayPal and Square connect/callback views, PayPal checkout (order creation and capture), the
- **`test_paypal.py`** (1180 lines)
  PayPal: the webhooks, their event handlers, refund idempotency and the CSV export.
  `PayPalWebhookViewTests`, `PayPalWebhookEventHandlerTests`, `RefundWebhookIdempotencyTests`, `SquarePaymentUpdatedRefundResurrectionTests`, `PayPalCSVExportTests`, `PayPalLotRefundTests`
- **`test_pickup_logistics.py`** (523 lines)
  Online auction pickups: holding lots for the second pickup, the day-before email, the logistics page,
  `PickupTestCase`, `HoldForSecondPickupTests`, `PickupPlanTests`, `PickupTomorrowEmailTests`, `LogisticsPageTests`, `PostAuctionBannerTests`, `CheckInTests`, `UsersFilterTests`, `LocationFilterTests`, `CreatedAheadChartTests`
- **`test_printable_lot_list.py`** (148 lines)
  The printable lot list: every lot on one page, with the columns its labels print.
  `PrintableLotListTests`, `NaturalSortKeyTests`
- **`test_promo.py`** (149 lines)
  The promo page: where it shows, that every feature on it links to a real help section, and its photo strip.
  `PromoPageTests`, `PromoPhotoTests`
- **`test_promo_nearby.py`** (141 lines)
  Auctions near a visitor with no location of their own, placed by Cloudflare's location headers: when the
  `FakeRequest`, `VisitorCoordinatesTests`, `PromoNearbyTests`
- **`test_query_counts.py`** (684 lines)
  Query-count guards for the N+1s that were fixed.
- **`test_remote_print.py`** (540 lines)
  Printing from a computer to the phone's Bluetooth label printer.
- **`test_removed_lots.py`** (152 lines)
  Removing a lot ends it; putting it back reopens it unless it is finished or its auction is pretty much over.
  `RemovedLotsEndTests`
- **`test_reverify_email.py`** (263 lines)
  A recent bounce holds back joining until the address is verified again.
  `ReverifyEmailTests`, `MobileJoinBounceTests`, `TrustedBounceTopicTests`
- **`test_review_2026_12_accounts.py`** (109 lines)
  Regression tests for the December 2026 review of the site and account pages (slice F_accounts).
  `SitePagesReviewTests`, `MembershipFeeRowTests`, `DeletedAuctionNotificationTests`
- **`test_review_2026_12_auctions.py`** (147 lines)
  Regression tests for the December 2026 review of the auction pages (slice A_auctions).
  `AuctionPagesReviewTests`, `LocationCSVReviewTests`, `BulkSellReviewTests`, `ChatSubscriptionsReviewTests`, `LotTableReviewTests`, `AuctionTOSAdminSlugReviewTests`, `TosMemoReviewTests`, `FilterInputReviewTests`
- **`test_review_2026_12_background.py`** (126 lines)
  Regression tests for the 2026-12-25 review of the background jobs, management commands and the admin.
  `EndauctionsSoftLimitTests`, `EmailUnseenChatsQueriesTests`, `UpdateUserInterestTests`, `AdminFixesTests`
- **`test_review_2026_12_clubs.py`** (142 lines)
  Regression tests for the December 2026 review of the club pages (slice D_clubs).
  `ClubReviewBase`, `SignedOutGoesToSignInTests`, `ImportMembersLinkTests`, `PostOnlyPagesAnswerAGetTests`, `CadenceAnswerTests`, `MemberValidationTokenTests`
- **`test_review_2026_12_clubsites.py`** (63 lines)
  Regression tests for the club-website fixes from the December 2026 review (slice E_clubsites).
  `RenamedThroughAFormTests`, `NotANumberTests`
- **`test_review_2026_12_lots.py`** (308 lines)
  Regression tests for the December 2026 review of the lot pages and lot forms (slice B_lots).
- **`test_review_2026_12_mcp.py`** (101 lines)
  Regression tests from the 2026-12 review of the MCP, palette and library slice.
  `PeopleSearchStaysWithinWhoRunsTheAuctionTests`, `OAuthTokenLookupTests`, `LibrarySearchWithNoMatchesTests`, `ConnectFormTakesOnlyNumbersTests`
- **`test_review_2026_12_models.py`** (203 lines)
  Regression tests for the December 2026 review of models.py and queryset_annotations.py.
  `AddTosInfoTests`, `NearbyAuctionsTests`, `AuctionAdminsTests`, `CanSubmitLotsTests`, `MedianLotPriceTests`, `SyncClubMoneyLockTests`, `LotNullUserLookupTests`, `InvoiceContactEmailTests`, `ClubHistoryTruncationTests`
- **`test_review_2026_12_money.py`** (196 lines)
  Regression tests for the December 2026 review of invoices, payments and their webhooks.
  `PayPalReturnPageTests`, `PayPalWebhookClubInvoiceTests`, `SquareRefundWithoutReasonTests`, `QuickCheckoutInTheAppTests`, `PrintedInvoiceTests`
- **`test_review_2026_12_palette.py`** (242 lines)
  Regression tests for the December 2026 review of ``auctions/palette_actions.py``.
  `AliasedTests`, `AliasReachesTheResolverTests`, `StartingPriceByNumberTests`, `MembershipNumberTests`, `ResendCardTests`, `CreateAuctionContactGateTests`, `ClubSitePrivacyTests`, `SiteFormAnswersFencedTests`, `QueueLotByNumberTests`, `PinnedLeaveAuctionTests`
- **`test_review_2026_12_species_mobile.py`** (115 lines)
  Regression tests for the 2026-12-25 review of the species pages, the speaker directory and the mobile API.
  `SpeakerContactHeadingTests`, `SpeakerNoAccessWordingTests`, `MobileLabelPermissionMemoTests`, `SpeciesDuplicatePairsQueryTests`
- **`test_review_fixes_batch.py`** (111 lines)
  Fixes from the adversarial review of the queued batch: paging, the one-reach rule, and small leaks.
  `rows`, `PagingTests`, `OrdinaryUserTests`, `PaletteEntryPointsTests`, `TemplateHygieneTests`, `ContactMessageAdminTests`
- **`test_review_fixes_club_tools.py`** (189 lines)
  Club management, access requests and the AI agent banner: the review fixes that save an admin a trip.
  `AccessRequestTests`, `ClubSidebarAuctionBlockTests`, `ClubSetupListTests`, `NewClubMembersPageTests`, `AIAgentBannerTests`
- **`test_review_fixes_emails.py`** (181 lines)
  Automatic emails, review fixes: bounced creators, feature-email spacing for the next-auction email, club
  `Helpers`, `NextAuctionEmailTests`, `ClubEmailRecipientTests`, `QuietSpellTests`, `MergeSuggestionCapTests`
- **`test_review_fixes_frontend.py`** (65 lines)
  Frontend fixes from the review: one management form on bulk add, a join anchor on the lot list,
  `BulkAddUsersFrontendTests`, `LotListFrontendTests`
- **`test_review_fixes_library_speakers.py`** (135 lines)
  Review fixes for the library list and the speaker directory: the library's default list, its Mine,
  `make_document`, `LibraryListFixesTests`, `SpeakerDirectoryFixesTests`
- **`test_review_fixes_money.py`** (226 lines)
  WP2 regression tests: Square refund amounts and keys, refund webhook redelivery, the PAID total freeze,
  `SquareRefundAmountTests`, `SquareRefundWebhookTests`, `InvoiceRecalculateFreezeTests`, `JoinAuctionOnceTests`, `ClubMemberListPagingTests`, `SwitchToClubManagedWelcomeTests`
- **`test_review_fixes_onboarding.py`** (124 lines)
  Getting started, sellers and bidders: the create bounce, the join form, the email settings mailing address.
  `OnboardingTests`
- **`test_review_fixes_round2.py`** (85 lines)
  Round 2 review fixes: an invoice adjustment is refused once the invoice is no longer open, under the
  `InvoiceAdjustmentLockTests`, `MarkPaidFreezesAdjustedTotalTests`, `SoldBannerAccountWinnerTests`, `CadenceAnswerRefusedTests`
- **`test_review_fixes_sanitizer.py`** (44 lines)
  Review fixes for the Summernote sanitizer and the custom-dropdown options API.
  `SummernoteSanitizerReviewTests`, `AuctionDropdownOptionsGetReviewTests`
- **`test_sales.py`** (184 lines)
  Recording a sale: the one code path behind the set-winners page, the palette and the app's offline sync.
  `RecordSaleTests`, `SetWinnerWebTests`, `OfflineSaleTests`
- **`test_sample_auction.py`** (139 lines)
  Tests for the sample data offered on a test auction (``auctions.sample_auction``).
  `SampleAuctionTests`
- **`test_security.py`** (616 lines)
  Tests that AuctionTOS and user data are protected: unauthenticated and non-admin users can't reach
  `AuctionTOSSecurityTestCase`, `LotOrderCookieTestCase`, `AttachmentFilenameTestCase`, `ExportFilenameTestCase`, `CsvCellTestCase`, `ContentSecurityPolicyTestCase`, `ClientIpTestCase`, `TableCellMarkupTests`, `SummernoteSanitizerTests`
- **`test_sign_in_forms.py`** (78 lines)
  What each sign-in box tells a browser to fill in or remember (auctions/sign_in_forms.py).
  `inputs`, `SignInAutocompleteTests`
- **`test_signup_links.py`** (177 lines)
  Sign-in links, the one-tap claim on an invoice, and the shortcuts on the selling, buying, lots and new-lot pages.
  `SocialButtonNextTests`, `InvoiceClaimTests`, `SellingAddLotTests`, `EndedAuctionLinksCurrentTests`, `NewLotJoinsSilentlyTests`
- **`test_site_account_fixes.py`** (668 lines)
  Regression tests for a sweep of site and account fixes.
- **`test_site_checks.py`** (256 lines)
  The checks for the site quietly not doing its job (:mod:`auctions.site_checks`), and the log context
  `PeriodicTaskTests`, `RateTests`, `InvariantTests`, `LogContextTests`, `SetupCeleryBeatTests`
- **`test_site_config.py`** (782 lines)
  Site-wide configuration: currency, email fields, locations, demo data and defaults.
  `CurrencyCustomizationTests`, `AuctionEmailFieldsTest`, `UserLocationUpdateTests`, `LoadDemoDataTests`, `EnsureSiteDefaultsCommandTests`, `AdminReadonlyFieldsTests`
- **`test_site_patterns.py`** (367 lines)
  The help's site-wide tables and charts, and the two things collected for the auction stats page: invoice
  `ago`, `SiteCountsTests`, `GuidesQuoteTheCountsTests`, `AbandonedBidTests`, `InvoiceOpenedTests`, `RefreshGuardTests`
- **`test_source_code.py`** (331 lines)
  The source code reader: what it can serve, and -- much more to the point -- what it cannot.
  `FakeResponse`, `fake_get`, `SourceTestCase`, `RepositorySettingTests`, `TheArchiveIsTheAllowlistTests`, `ReadingTests`, `ContentSearchTests`, `ReadSourceToolTests`
- **`test_speaker_library_emails.py`** (282 lines)
  The speaker directory and library emails (``auctions/speaker_library_emails.py``), the admin stamp they
  `Helpers`, `SwitchTests`, `OrganizerTests`, `NameMatchTests`, `WordingTests`, `SpeakerDuplicateFlagTests`
- **`test_speaker_public.py`** (981 lines)
  The public speaker directory: adding yourself, "This is me" claims, what search engines see, and
- **`test_speakers.py`** (1570 lines)
  Tests for the speaker directory: the NEC WordPress import, visibility, the list and map view,
- **`test_species.py`** (5452 lines)
  Tests for scientific names on lots: matching, the picker, labels, and genus BAP points.
- **`test_species_flags.py`** (520 lines)
  Readers flagging a lot's species (``auctions/species_flags.py``), and the batch of feature requests built
- **`test_species_images.py`** (218 lines)
  A lot with no picture borrows another lot's of the same species (:mod:`auctions.species_images`).
  `SpeciesImageTests`
- **`test_species_page.py`** (132 lines)
  The public species page and the numbers behind it (``auctions/species_stats.py``).
  `SpeciesPageTests`
- **`test_species_search.py`** (188 lines)
  Lot searches that know species by every name, and the lot form's one-click add of a missing species.
  `LotSearchBySpeciesTests`, `SpeciesQuickCreateTests`
- **`test_species_synonyms.py`** (485 lines)
  Old scientific names: the FishBase import, matching by them, the "formerly" window and the duplicate read.
  `SynonymImportTests`, `RenameInPlaceTests`, `UnattendedImportTests`, `MatchingByOldNameTests`, `FormerlyDisplayTests`, `RenamedDuplicatesReadTests`
- **`test_square.py`** (1311 lines)
  Square: taking a payment, refunding one, the OAuth grant, and webhook signatures.
  `SquarePaymentTests`, `SquareRefundFormTests`, `SquarePaymentSuccessViewTests`, `SquareOAuthRevocationTests`, `SquareWebhookSignatureValidationTests`, `SquareOffsitePaymentTests`, `SquareOffsiteSuggestionTests`
- **`test_static_files.py`** (165 lines)
  `/static/`: content-hashed names, and the nginx rule that caches them for a year.
  `TemplatesNameRealFilesTests`, `HashedNamesReachTheYearLongCacheTests`, `MissingManifestEntriesDoNotRaiseTests`, `DebugSkipsHashingTests`
- **`test_static_html.py`** (85 lines)
  ``format_html`` is never called with nothing to format, and ``static_html`` only ever takes a literal.
  `misuses`, `StaticHtmlTests`, `StaticHtmlCheckerTests`
- **`test_stats.py`** (1309 lines)
  The numbers on an auction's stats page, and the invoice wording that quotes them.
- **`test_stats_and_browse_views.py`** (469 lines)
  Regression tests for the lot-browsing endpoints, the superuser dashboards and the per-user and per-lot admin
  `RecommendedLotsTests`, `NoLotAuctionsTests`, `AuctionNotificationsTests`, `LotListViewTests`, `RenderAdTests`, `ClubMemberMergeAutocompleteTests`, `SiteAdminDashboardTests`, `UserAndLotChartTests`
- **`test_structured_data.py`** (63 lines)
  The auction page's schema.org Event (``auctions/structured_data.py``): the fields Google asks for.
  `AuctionEventTests`
- **`test_struggles.py`** (261 lines)
  ``organizer_struggles`` and ``buyer_struggles`` (:mod:`auctions.mcp.admin_struggles`), and refused bids as blockers.
  `StruggleTestCase`, `OrganizerTests`, `BuyerTests`, `RefusedBidTests`
- **`test_support.py`** (57 lines)
  Support code shared by the test modules. Holds no tests of its own.
  `isolated_cache`, `mcp_only_page`
- **`test_support_page.py`** (370 lines)
  /support/, and a way to reach a human that works with no account.
  `SupportUrlWorksSignedOutTests`, `SupportPageIsTheHelpPageTests`, `OldContactUrlStillWorksTests`, `VideoEmbedFitsItsContainerTests`, `SupportFormDeliveryTests`, `SupportFormSignedInTests`
- **`test_sweep_decisions.py`** (310 lines)
  The code sweep's product decisions (September 2026): each test pins one decision as it was made.
  `AuctionPageActionTests`, `HideCategoryTests`, `ForcedDonationTests`, `OneInvoicePerParticipantTests`, `ClubNumberTests`, `SessionMemberAPIPointsTests`, `RetractWhichAnnouncementTests`, `UpemailReachesAuctionRowsTests`, `PurgeBotUsersTests`, `DiscordSettingsNoteTests`
- **`test_sweep_round_three.py`** (117 lines)
  Round three of the sweep: writes that clobbered live rows, and who may grant auction admin.
  `InvoiceOpenedTests`, `MaxBidPeekTests`, `RefundDialogTests`, `GrantingAuctionAdminTests`, `SellToOnlineHighBidderTests`, `BulkInvoiceStatusTests`
- **`test_sweep_round_two.py`** (632 lines)
  Regression tests for the second review sweep: club member merge roles, BAP award lots, the API-key member
- **`test_tap_to_pay.py`** (1191 lines)
  Tests for the Tap to Pay on iPhone review-guide work (TTP-1..4).
- **`test_template_a11y.py`** (129 lines)
  Guards the two accessibility rules in auctions/template_a11y.py.
  `TemplatesAreAccessibleTests`, `CheckerBehaviourTests`, `HtmxAnnouncementTests`, `SkipLinkAndLandmarkTests`
- **`test_template_hygiene.py`** (141 lines)
  Guards against the template mistakes that produce a wrong page without an error.
  `TemplateTagsAreParseableTests`, `TemplateLintTests`, `OneModalContainerPerPageTests`
- **`test_tenancy.py`** (418 lines)
  Three guards that hold whether or not anyone remembered.
  `RouteAuthorizationTests`, `TenancyInvariantTests`, `BidderNumberTests`
- **`test_timezones.py`** (85 lines)
  A saved or cookie timezone of UTC is a browser that didn't know where it was, and must not stick.
  `TimezoneTests`
- **`test_triage_2026_12_ab.py`** (504 lines)
  Regression tests for the 2026-12-25 triage fixes in the auctions (A) and lots (B) slices.
- **`test_triage_2026_12_cj.py`** (368 lines)
  Regression tests for the December 2026 triage, slices C (money) and J (background jobs).
- **`test_triage_2026_12_de.py`** (291 lines)
  Regression tests for slices D (clubs) and E (club websites) of the 2026-12-25 fix list.
- **`test_triage_2026_12_fg.py`** (333 lines)
  Regression tests for the December 2026 fix list, slices F (accounts and site pages) and G (palette).
  `ConfirmEmailOnButtonTests`, `UnsubscribeOnButtonTests`, `InvoiceToastWindowTests`, `LotSearchHistoryTests`, `CrashGroupQueriesTests`, `BinDataEmptyTests`, `OwnPointsChartTests`, `PaletteFixTests`, `SourceArchiveCapTests`, `TOSValidationLoggingTests`
- **`test_triage_2026_12_hi.py`** (353 lines)
  Regression tests for slices H and I of the 2026-12-25 fix list (MCP and AI; species, speakers, mobile).
- **`test_triage_2026_12_k.py`** (326 lines)
  Regression tests for slice K of the 2026-12-25 fix list (models.py and its two helper modules).
- **`test_untrusted_text.py`** (114 lines)
  Text somebody typed reaches the page as text, and ``?next=`` never leaves the site.
  `LiteralHTMLTests`, `BulkSellQueryTests`, `InvoiceRenewalToggleTests`, `SafeNextUrlTests`, `ChatTests`, `MissingObjectTests`
- **`test_usability_instruments.py`** (423 lines)
  Tests for the measurement half of the usability campaign: what an edit changed, and who has ever
  `JsonableTests`, `SecretFieldTests`, `ChangedFieldSummaryTests`, `AuctionHistoryChangedFieldsTests`, `ClubHistoryChangedFieldsTests`, `FieldAdoptionTests`, `AuctionEditFormLayoutTests`
- **`test_usability_report.py`** (306 lines)
  Tests for the usability dashboard's three panels, and for the URL classifier behind the first.
  `RouteNameTests`, `ReachTests`, `FrictionReportTests`, `BuyerFunnelTests`, `DashboardTests`
- **`test_user_features.py`** (507 lines)
  Tests for preferences that change what a user sees: distance units, exports, and trust.
  `DistanceUnitTests`, `PayPalInfoViewTests`, `UserExportTests`, `UserTrustSystemTests`, `WatchOrUnwatchViewTests`, `AdFetchTests`
- **`test_userdata.py`** (290 lines)
  ``UserData`` and ``AuctionTOS`` properties, and merging one user into another.
  `AuctionTOSPropertyTests`, `UserDataPropertyTests`, `UserDataMergeIntoTests`
- **`test_voice.py`** (907 lines)
  Voice-driven set winners.
- **`test_voice_interpreter.py`** (427 lines)
  Reading what an auctioneer said as a sale (``auctions.voice_interpreter``).
  `vocabulary`, `read`, `said`, `NumberTests`, `CloseTests`, `WaitingTests`, `NotASaleTests`, `AfterASaleTests`, `MissedTests`, `RecordedAuctionTests`
- **`test_volunteers.py`** (269 lines)
  Tests for Part 7 — recruit volunteers (web feature).
  `VolunteerBase`, `VolunteerPageGatingTests`, `VolunteerHelperCountTests`, `VolunteerCreateTests`, `VolunteerSignupTests`, `VolunteerPageWarningTests`
- **`test_wallet_passes.py`** (1113 lines)
  Membership cards: Google Wallet, Apple Wallet, PassKit and the numbers on them.
  `DiscordJoinModalNameTests`, `DiscordJoinButtonTests`, `ClubMemberNameModelTests`, `ClubMemberIngestNameTests`, `GoogleWalletClassCreateTests`, `MembershipNumberUniquenessTests`, `AppleWalletPassTests`, `PassKitWebServiceTests`, `MembershipNumberModeTests`, `ClubIconWalletTests`
- **`test_wallet_status.py`** (1405 lines)
  Wallet status text, error-page logging, and the label-printing surfaces in the app.
- **`tests.py`** (329 lines)
  Shared test fixture and helpers every other test module builds on: StandardTestCase, WritableMediaRoot, patch_views.
  `patch_views`, `WritableMediaRoot`, `give_contact_info`, `CsvImportTestMixin`, `StandardTestCase`, `SuiteStaysFastTests`, `EveryTestStartsInTheSiteTimezoneTests`
- **`tests_selenium.py`** (1804 lines)
  Selenium browser tests for client-side JavaScript, HTMx and websockets.
- **`uptime.py`** (148 lines)
  When the server and each container last started, and the longest stretch with no page views.
  `host_booted`, `container_started`, `record_start`, `longest_quiet`, `uptime`
- **`urls.py`** (1429 lines)
  Every URL on the site, and the one place a new one has to be declared.
- **`usability_report.py`** (276 lines)
  The usability measurements for the dashboard.
  `route_name`, `reach_by_route`, `friction_by_form`, `abandoned_durations`, `worst_fields`, `buyer_funnel`, `funnel_referrers`
- **`validators.py`** (19 lines)
  `validate_username_no_at_symbol`
- **`voice.py`** (354 lines)
  Voice-driven set winners: the grammar, the set-winners page's settings, and the OpenAI session.
- **`voice_interpreter.py`** (1534 lines)
  Voice set-winners: what the auctioneer said, read as a sale.

## `auctions/documents/`

The library: documents people upload, read into text, and searched from ``/library/`` and ``/mcp/``.

- **`extract.py`** (408 lines)
  A file, as Markdown: ``markitdown`` for the formats, the site's vision model for the pictures.
  `parser_version`, `document_model`, `ExtractionError`, `NeedsTranscribing`, `server_reads_pictures`, `Extraction`, `Reader`, `as_jpeg`, `frames_as_jpeg`, `extract`
- **`forms.py`** (439 lines)
  The library's forms: upload, adding pages to a batch, edit, and a reader's report. ``update_document``
  `natural_key`, `space_used`, `add_pages`, `DocumentUploadForm`, `BatchPagesForm`, `DocumentEditForm`, `DocumentFeedbackForm`
- **`index.py`** (597 lines)
  Read a document, cut it into passages, embed them and tag it -- each stage only when it is stale.
- **`models.py`** (348 lines)
  The library's tables: documents, their chunks, image transcriptions, pictures and readers' reports.
- **`pictures.py`** (118 lines)
  Pictures on a document: the photographs and drawings an article printed, cropped out and kept.
  `upload_link`, `signer_of`, `add_pictures`
- **`render.py`** (58 lines)
  A document's Markdown as the HTML its page shows, with its own pictures placed where the text puts them.
  `to_html`
- **`search.py`** (338 lines)
  Who sees which document, the ranked passages for a question, and the web page's written answer.
- **`stitch.py`** (478 lines)
  Put a pile of page pictures back together into articles.
  `paragraphs`, `read_page`, `put_in_order`, `number_new_pages`, `stitch_window`, `build_documents`, `process`, `queue`, `requeue_stuck`
- **`transcribe.py`** (239 lines)
  Articles waiting for a person's AI agent to transcribe them, and saving what it read.

## `auctions/management/`


## `auctions/management/commands/`

- **`android_testers_invite.py`** (138 lines)
  Invite Android users to the Google Play closed test, once.
  `eligible_users`, `invited_addresses`, `Command`
- **`auction_emails.py`** (423 lines)
  The welcome, invoices-ready and thank-you messages to each auction's creator, and the Discord posts.
  `Command`
- **`auction_promos.py`** (335 lines)
  Tell nearby users about a promoted auction, once each: by email, or by push for app users who chose push.
  `promotion_window`, `auctions_to_promote`, `user_timezone`, `is_last_chance`, `is_send_time`, `recipients`, `is_quiet`, `was_in_the_weekly_email`, `when_text`, `Command`
- **`auctiontos_notifications.py`** (344 lines)
  The participant emails that follow joining an auction, run every few minutes by cron: welcome,
  `send_tos_notification`, `Command`
- **`backfill_lot_species.py`** (391 lines)
  Attach a species to lots that predate the species list.
  `Command`
- **`backup_database.py`** (34 lines)
  Back up the core tables to R2 now, or print which tables would be dumped. See auctions/backups.py.
  `Command`
- **`cares_checkbox_auctions.py`** (49 lines)
  Who uses the custom checkbox for CARES: ``manage.py cares_checkbox_auctions``.
  `Command`
- **`change_assistant.py`** (29 lines)
  `Command`
- **`change_paypal.py`** (28 lines)
  `Command`
- **`change_square.py`** (28 lines)
  `Command`
- **`change_standalone_lots.py`** (28 lines)
  `Command`
- **`change_voice_cloud.py`** (25 lines)
  `Command`
- **`chatgpt_reviewer.py`** (158 lines)
  Make the account OpenAI's reviewer signs in with, and the auction its test cases name.
  `Command`
- **`chatgpt_submission.py`** (456 lines)
  Write ``chatgpt-app-submission.json``, the file OpenAI's plugin form imports.
  `behaviour`, `justifications`, `build`, `Command`
- **`check_apple_wallet.py`** (91 lines)
  Diagnose the Apple Wallet signing setup end to end.
  `Command`
- **`deduplicate_user_interest.py`** (29 lines)
  `Command`
- **`delete_pending_accounts.py`** (18 lines)
  Delete accounts whose deletion grace period has expired.
  `Command`
- **`deploy_window.py`** (19 lines)
  Print whether now is a quiet time to deploy production. Advice only; see auctions/deploy_window.py.
  `Command`
- **`email_unseen_chats.py`** (65 lines)
  `Command`
- **`endauctions.py`** (184 lines)
  `declare_winners_on_lots`, `deactivate_pretty_much_over_lots`, `Command`
- **`ensure_site_defaults.py`** (71 lines)
  `Command`
- **`ensure_speaker_topics.py`** (20 lines)
  Create the speaker directory's fixed topic vocabulary.
  `Command`
- **`geocode_speakers.py`** (195 lines)
  Backfill speaker locations that the NEC WordPress export didn't carry.
  `Command`
- **`import_clubs.py`** (63 lines)
  Import a curated CSV of aquarium clubs.  See auctions/club_import.py for why this is a CSV.
  `Command`
- **`import_fishbase.py`** (635 lines)
  Load the species picklist from a pinned FishBase snapshot, plus the curated aquarium list.
  `loaded_snapshot`, `Command`
- **`import_nec_speakers.py`** (415 lines)
  Import the Northeast Council's speaker database from a WordPress WXR export.
  `clean_text`, `Command`
- **`link_accounts.py`** (98 lines)
  Link every participant row to its person's account, once, for rows written before saving did it.
  `Command`
- **`load_demo_data.py`** (86 lines)
  Management command to load demo data for development environments.
  `Command`
- **`mcp_eval.py`** (31 lines)
  Export MCP selection scenarios or score recorded, independently observed client runs.
  `Command`
- **`migrate_to_cloudflare_images.py`** (140 lines)
  Move locally stored images to Cloudflare Images.
  `Command`
- **`purge_bot_users.py`** (30 lines)
  `Command`
- **`refresh_scraper_networks.py`** (57 lines)
  Rewrite ``auctions/data/scraper_networks.txt`` from the networks each scraper cloud announces today.
  `announced`, `Command`
- **`register_discord_commands.py`** (138 lines)
  `Command`
- **`reindex_documents.py`** (60 lines)
  Bring the library up to date after a parser, chunker or embedding-model change.
  `Command`
- **`sendnotifications.py`** (83 lines)
  `Command`
- **`set_user_location.py`** (192 lines)
  `Command`
- **`setup_celery_beat.py`** (130 lines)
  Create the PeriodicTask rows django-celery-beat reads, from the beat_schedule in
  `Command`
- **`split_speaker_talks.py`** (174 lines)
  Recover the individual talk titles from an imported speaker's run-on "Programs:" list.
  `normalize`, `split_is_faithful`, `Command`
- **`suggest_account_merges.py`** (25 lines)
  Tell each account that seems to share an owner with another one, once, that accounts can be merged.
  `Command`
- **`sync_cares_species.py`** (20 lines)
  Run the weekly CARES species sync now: ``manage.py sync_cares_species``.
  `Command`
- **`sync_google_wallet_classes.py`** (104 lines)
  `Command`
- **`tap_to_pay_launch_announcement.py`** (158 lines)
  The Tap to Pay on iPhone launch announcement (Apple marketing requirements 6.1 and 6.3).
  `Command`
- **`update_ar_positions.py`** (49 lines)
  Re-solve AR lot positions for auctions with fresh sightings, and prune the observation buffer.
  `Command`
- **`update_auction_stats.py`** (30 lines)
  `Command`
- **`update_breederboard.py`** (90 lines)
  `Command`
- **`update_user_interest.py`** (38 lines)
  `updateInterest`, `Command`
- **`webpush_notifications_deduplicate.py`** (19 lines)
  `Command`

## `auctions/mcp/`

The site's Model Context Protocol server, and the tool catalogue behind it.

- **`admin.py`** (4533 lines)
  ``/mcp/admin/``: the site as its superusers' agents read it, and the changes they may only propose.
- **`admin_checks.py`** (173 lines)
  ``agent_checks`` on ``/mcp/admin/``: the one read the owner's hourly agent makes, and muting an item.
  `read_agent_checks`, `mute_agent_check`
- **`admin_reports.py`** (2212 lines)
  Nineteen reports on ``/mcp/admin/`` that each settle one growth decision, read-only and with nobody named.
- **`admin_species.py`** (1328 lines)
  The species list's upkeep on ``/mcp/admin/``: five reads, and nine changes only a proposal makes.
- **`admin_struggles.py`** (716 lines)
  Where people struggle, read out of what auctions already record: two reads on ``/mcp/admin/``.
  `organizer_struggles`, `buyer_struggles`
- **`admin_usage.py`** (655 lines)
  ``usage_stats`` on ``/mcp/admin/``: what people actually use, to decide what to make simpler.
  `ai_section`, `commands_section`, `mobile_section`, `auctions_section`, `usage_stats`
- **`auth.py`** (486 lines)
  Who is calling ``/mcp/``, and what they may do.
- **`cimd.py`** (75 lines)
  Client ID Metadata Document handling for the clients that actually turn up.
  `supported_grant_types`, `narrow_grant_types`, `narrow_auth_method`, `ClientMetadataFetcher`
- **`consent.py`** (61 lines)
  The OAuth consent screen, with one rule the toolkit can't know: a connection to ``/mcp/admin/``.
  `ConsentView`
- **`evaluation.py`** (82 lines)
  Export a labeled MCP prompt set and score recorded client runs without executing any tools.
  `cases`, `score`
- **`icons.py`** (100 lines)
  Icons for the tools, the prompts, the resources and the server itself.
  `domain`, `absolute`, `icons`, `for_action`, `for_prompt`, `for_uri`, `server`
- **`oidc.py`** (118 lines)
  OpenID Connect on top of the OAuth 2.1 server, for the one thing OAuth alone can't say: who.
  `Validator`, `sign_with_rs256`
- **`problems.py`** (352 lines)
  The server's own list of where its tools let agents down, built weekly from :class:`MCPCall` rows.
  `mismatch`, `shape`, `signals`, `collect`, `tool_problems`
- **`prompts.py`** (501 lines)
  Prompts: multi-step recipes offered to the *person* to pick off a menu, not to the model.
  `Argument`, `Prompt`, `descriptors`, `prompt_list`, `render`, `complete`, `completes`
- **`protocol.py`** (276 lines)
  JSON-RPC 2.0 and the MCP methods, with no HTTP in it.
  `Caller`, `error`, `is_notification`, `negotiate`, `handle`
- **`resources.py`** (379 lines)
  Addressable reads: the read-only tools' answers, reachable by URI.
  `Template`, `offered_to`, `template_descriptors`, `fixed_descriptors`, `match`, `read`, `links_for`
- **`tools.py`** (593 lines)
  The action registry, as MCP tools.
- **`transport.py`** (173 lines)
  The HTTP end of the MCP server: one view, at ``/mcp/``. Nothing here knows what a tool is.
  `MCPEndpointView`, `AdminMCPEndpointView`
- **`usage.py`** (488 lines)
  Recording what agents ask ``/mcp/`` for, and reading it back for ``mcp_usage`` on ``/mcp/admin/``.
  `catalog_version`, `result_metadata`, `outcome_of`, `loggable_arguments`, `record`, `report`, `admin_report`
- **`verification.py`** (28 lines)
  Proving to a plugin directory that this host is ours.
  `openai_apps_challenge`
- **`widgets.py`** (173 lines)
  Interactive views this server publishes as MCP-app widgets.
  `resource_descriptors`, `read_resource`, `tool_meta`

## `auctions/mobile/`

- **`authentication.py`** (43 lines)
  Authentication classes for mobile endpoints.
  `OptionalJWTAuthentication`
- **`menu.py`** (182 lines)
  The app's navigation drawer, built here and served in /api/mobile/config/.
  `menu_for`
- **`permissions.py`** (17 lines)
  `IsMobileAuthenticated`
- **`renderers.py`** (49 lines)
  DRF renderers for mobile endpoints that return raw bytes.
  `BinaryRenderer`, `PdfRenderer`, `PngRenderer`
- **`serializers.py`** (562 lines)
  Request and response shapes for the mobile app's API under ``/api/mobile/``.
- **`urls.py`** (141 lines)
- **`views.py`** (1572 lines)
  Mobile API views: everything under /api/mobile/.

## `auctions/mobile/services/`

- **`ar.py`** (423 lines)
  AR lot scanning: overlay and card metadata, observation ingestion, and position payloads.
  `ar_dirty_key`, `mark_auction_dirty`, `drain_dirty_auction_pks`, `locatable_auction_pks`, `build_lot_metadata`, `ingest_observations`, `record_ar_events`, `positions_payload`, `clear_positions`
- **`auth.py`** (59 lines)
  `MobileAuthService`
- **`checkin.py`** (302 lines)
  Proximity check-in and welcome.
  `evaluate_ping`, `join_auction`, `set_auction_location`
- **`devices.py`** (89 lines)
  `DeviceService`
- **`label_pdf.py`** (72 lines)
  Single-lot label PDF for the mobile ``fishauctions://print/<pk>`` deep link.
  `build_label_view`, `render_view_pdf`, `render_single_lot_pdf`
- **`label_raster.py`** (140 lines)
  Rasterize the label PDF, so the Bluetooth PNG *is* the PDF.
  `rasterize_pdf`, `render_lot_label_png`, `render_lot_labels_png`
- **`label_renderers.py`** (177 lines)
  Fallback label rendering for the mobile app.
  `LabelRenderer`, `PngLabelRenderer`, `get_renderer`, `supported_formats`
- **`labels.py`** (109 lines)
  `LabelService`
- **`offline.py`** (542 lines)
  Offline mode for the app's in-person sale screens.
  `get_last_admin_auction`, `build_snapshot`, `apply_ops`
- **`payments.py`** (647 lines)
  Taking a card payment in the room, through the app's Tap to Pay.
  `PaymentVerificationError`, `PaymentAlreadyChargedError`, `TapToPayAttemptOpen`, `SquareReconnectRequired`, `PaymentService`
- **`printers.py`** (138 lines)
  Recording which Bluetooth printers users actually pair, and how they were identified.
  `record_observation`
- **`remote_print.py`** (147 lines)
  Printing from a computer to the phone's Bluetooth label printer.
  `heartbeat`, `wants_print_from_computer`, `create_job`, `dispatch`, `start`, `job_state`
- **`social_auth.py`** (364 lines)
  Native social sign-in for the mobile app: verify a provider credential, then let allauth decide.
  `SocialAuthError`, `build_sociallogin`, `PendingSocialLogin`, `resolve_completed_user`
- **`voice.py`** (97 lines)
  The vocabulary the app matches spoken words against, for one auction.
  `lot_numbers`, `bidder_numbers`, `build_vocabulary`
- **`web_session.py`** (81 lines)
  `mark_session_opened_by_app`, `session_opened_by_app`, `WebSessionService`

## `auctions/templatetags/`

- **`auction_nav_tags.py`** (55 lines)
  `auction_nav_groups`, `ai_agent_banner`, `club_auction_banner`
- **`bap_filters.py`** (9 lines)
  `get_attr`
- **`club_nav_tags.py`** (129 lines)
  `club_sidebar_shown`, `club_sidebar`
- **`currency_filters.py`** (38 lines)
  `currency_symbol`, `format_price`
- **`distance_filters.py`** (56 lines)
  `convert_distance`, `distance_display`
- **`email_tags.py`** (271 lines)
  Tags for emailed templates: the footer, the club header, the button and the greeting's first name.
- **`help_tags.py`** (459 lines)
  Tags for writing help guides (``auctions/templates/help/guides/``).
- **`membership_tags.py`** (115 lines)
  `membership_barcode`, `google_wallet_save_url`
- **`seo_tags.py`** (58 lines)
  Template tags for what a search engine or a link preview reads: absolute URLs, a plain-text excerpt,
  `absolute_uri`, `plain_excerpt`, `auction_summary`, `auction_json_ld`, `club_json_ld`
- **`sign_in_tags.py`** (27 lines)
  The email box in ``account/partials/sign_in_choices.html``, on the sign-in and sign-up pages alike.
  `login_code_form`
- **`species_tags.py`** (11 lines)
  `fishbase_citation`

## `auctions/views/`

Every view on the site, split by the part of it the view belongs to.

- **`account.py`** (736 lines)
  The reader's own account: profile, username, preferences, notifications, deletion.
- **`admin_checklist.py`** (1053 lines)
  The admin setup checklist: the one page that says what a new site still needs.
  `AdminSetupChecklistView`
- **`ajax.py`** (897 lines)
  The small endpoints pages call: POST targets, HTMx fragments and moderation actions.
- **`auction_admin.py`** (1298 lines)
  Setting an auction up and running the room: pickup locations, users, check-in.
- **`auction_extras.py`** (768 lines)
  The rest of an auction's admin surface: label config, bulk printing, no-shows, chat.
- **`auction_pages.py`** (1282 lines)
  The auction as a thing you join: the TOS, creating one, and the auction's own page.
  `AuctionTOSDelete`, `AuctionTOSAdmin`, `AuctionConfirmView`, `AuctionCreateView`, `AuctionPageAction`, `creator_club_admin_offer`, `AuctionInfo`, `AuctionLeave`, `AuctionSurvey`
- **`bap.py`** (638 lines)
  The breeder award program: settings, overrides, awards and the lots behind them.
- **`base.py`** (1405 lines)
  Shared view machinery: the mixins that decide who may see a page.
- **`browse.py`** (1028 lines)
  The lot lists people browse, and what they do to a lot without opening it.
- **`bulk_actions.py`** (514 lines)
  The bulk buttons on the auction admin pages: mark paid, set won, enable bidding.
  `GetClubs`, `BulkSetLotsWon`, `InvoiceBulkUpdateStatus`, `MarkInvoicesReady`, `MarkInvoicesPaid`, `EnableBiddingForAllUsers`, `LotRefundDialog`
- **`bulk_add.py`** (916 lines)
  Bulk-adding people: bulk add users, and a club's shared spreadsheet.
  `CSVContactImportMixin`, `BulkAddUsers`, `ImportFromGoogleDrive`
- **`bulk_add_lots.py`** (956 lines)
  Getting lots in at once: the bulk table, the quick-add page, and the CSV importer.
  `BulkAddLots`, `BulkAddLotsAuto`, `SaveLotAjax`, `ImportLotsFromCSV`
- **`club_admin.py`** (1095 lines)
  Setting a club up: its details, membership settings, payment accounts, email.
- **`club_api.py`** (1219 lines)
  The club REST API: ``/api/v1/clubs/<slug>/…``.
- **`club_api_keys.py`** (407 lines)
  Club API keys, and the page that documents the API they open.
  `ClubAPIKeyListView`, `ClubAPIKeyCreateView`, `club_api_documentation_context`, `ClubAPIKeyDetailView`, `ClubAPIKeyRevokeView`, `ClubAPIKeyFieldMapCreateView`, `ClubAPIKeyFieldMapDeleteView`, `ClubMemberMapView`, `SelfServeContactLinkView`
- **`club_finder.py`** (233 lines)
  The public club finder: a map of clubs, and the same clubs as a filtered list.
  `ClubFinderView`, `ClubAddView`
- **`club_integrations.py`** (1342 lines)
  The outside accounts a club connects: Mailchimp, Brevo, Google Calendar, Square links.
- **`club_members.py`** (1112 lines)
  The club's list of people: joining, renewing, permissions, cards.
- **`club_pages.py`** (726 lines)
  A club's public page, the two links that identify a member on it, and the answer link in a club email.
  `ClubDetailView`, `ClubLeave`, `club_website`, `ClubMemberByUUIDView`, `ClubMemberByNumberView`, `ClubAdminView`, `ClubCadenceAnswerView`
- **`club_reports.py`** (882 lines)
  What a club's officers read: history, stats, the treasurer's report, money in and out.
  `ClubHistoryView`, `ClubStatsView`, `ClubTreasurerReportView`, `ClubTreasurerReportExportView`, `ClubMoneyCreateView`, `ClubMoneyBalanceView`, `ClubMemberCSVImportView`, `ClubMemberCSVExportView`
- **`club_site.py`** (1614 lines)
  A club's own website: the pages it serves on its own host, sign-in across to it, and the editor.
- **`discord.py`** (990 lines)
  Discord: verifying signatures, answering interactions, and syncing roles.
  `InboundEmailRoutingView`, `verify_discord_signature`, `assign_discord_role`, `DiscordInteractionsView`, `LotBapPointsView`, `ClubDiscordConfigView`, `ClubDiscordFetchRolesView`, `ClubDiscordEditRoleView`, `ClubDiscordSetDefaultRoleView`, `ClubDiscordSendJoinMessageView`
- **`documents.py`** (654 lines)
  The library: the list of your own and your clubs' documents (``/library/``), adding them
- **`embeds.py`** (780 lines)
  The snippets a club puts on its own website, and the pages behind them.
- **`exports.py`** (1041 lines)
  Taking data back out: the CSV exports, the reports, and the mailing list.
- **`help.py`** (138 lines)
  The public help at /help/: the index, one guide, and the sitemap that lets search engines find them.
  `HelpIndexView`, `HelpGuideView`, `AuctionHelp`, `SitemapView`
- **`invoices.py`** (475 lines)
  Invoices as a person reads them: the list, one invoice, and the no-login link.
  `Invoices`, `InvoiceCreateView`, `InvoiceAdjustmentSave`, `InvoiceView`, `InvoiceNoLoginView`, `SquarePaymentSuccessView`
- **`logistics.py`** (95 lines)
  Online auctions after bidding: the logistics page, its tap to cross a name off, its scanner, and the admin's
  `AuctionLogistics`, `AuctionLogisticsMark`, `AuctionLogisticsScan`, `AuctionPostEndBanner`
- **`lot_pages.py`** (1495 lines)
  One lot: its page, its photos, and creating or editing it.
- **`moderation.py`** (224 lines)
  The copyright policy page, the notice form, and the report button on a lot.
  `DmcaPolicyView`, `CopyrightNoticeCreate`, `ReportContentCreate`
- **`offline.py`** (189 lines)
  The emergency page at /offline/: set lot winners, add users and lots with the site down.
  `worker_version`, `OfflinePageView`, `OfflineCloudflarePageView`, `OfflineWorkerView`, `OfflineSnapshotView`, `OfflineSyncView`
- **`paddles.py`** (251 lines)
  Bidder paddles: a sheet of paper per person, with their number on both halves, folded so it stands up.
  `paper_for`, `needs_paper_check`, `font_path`, `width_in_ems`, `barcode_svg`, `lay_out`, `PaddleViewMixin`, `AuctionPaddles`, `AuctionPaddlesPDF`
- **`palette.py`** (651 lines)
  The command palette's views (ask, execute, cancel, report), ``/ai/`` (asking the site's own model,
- **`payments.py`** (1232 lines)
  Connecting PayPal and Square accounts and taking payments through them.
- **`printing.py`** (535 lines)
  Labels: what gets drawn on them, and getting them to a printer.
  `LotLabelView`, `UnprintedLotLabelsView`, `SingleLotLabelView`, `RemotePrintJobMixin`, `RemotePrintJobStatusView`, `RemotePrintJobRetryView`, `RemotePrintJobCancelView`
- **`selling.py`** (1180 lines)
  Auction night: setting winners, the lot queue, and volunteers.
- **`site_admin.py`** (516 lines)
  The superuser's dashboard: traffic, signups, referrers, the user map.
- **`site_pages.py`** (886 lines)
  Pages that belong to the site rather than to an auction or club: the FAQ, support, requests, the promo site,
- **`speakers.py`** (835 lines)
  The speaker directory: who will come and talk to a club, and what about.
- **`species.py`** (560 lines)
  Adding species and common names, the superuser's cleanup queue, and each species' public page.
- **`usability.py`** (197 lines)
  The usability reports, and linking auctions to clubs.
  `AdminUsability`, `recent_club_links`, `UnlinkedAuctions`, `LinkAuctionsToClub`, `AdminFreeTextUsage`, `AdminSessionReplay`
- **`voice.py`** (188 lines)
  Voice on set lot winners: reading what was heard, opening the page's OpenAI session, and the log.
  `VoiceCommandLogView`, `VoiceInterpretView`, `VoiceCloudSessionView`
- **`webhooks.py`** (1056 lines)
  Webhooks from PayPal, Square and the email provider: unauthenticated POSTs verified by signature.
  `PayPalWebhookView`, `PayPalSubscriptionWebhookView`, `SquareWebhookView`, `QuickCheckout`, `QuickCheckoutHTMX`

## `deploy/`

- **`poller.py`** (293 lines)
  The production server's half of a deploy: picks up a signed request from GitHub and runs update.sh.
  `Rejected`, `signature`, `make_payload`, `verify`, `load_handled`, `remember`, `run_update`, `poll`, `main`

## `fishauctions/`

This will make sure the app is always imported when

- **`_env.py`** (74 lines)
  Helpers for parsing environment variables in settings.
  `parse_bool_env`, `require_secure_prod_secrets`, `env_has_real_value`
- **`asgi.py`** (117 lines)
  `LogWebsocketExceptions`, `ClubSiteOriginValidator`
- **`celery.py`** (365 lines)
  Celery configuration: the app, its beat schedule, and the self-scheduling tasks started at boot.
  `use_django_logging`, `start_auction_stats_task`, `record_container_start`, `debug_task`
- **`custom_scheduler.py`** (53 lines)
  Celery Beat scheduler working around a django-celery-beat 2.8.1 bug.
  `FixedDatabaseScheduler`
- **`firebase_config.py`** (88 lines)
  Parse the public Firebase client-config files that ship with the mobile build.
  `load_android_config`, `load_ios_config`, `load_firebase_client_config`
- **`retired_models.py`** (23 lines)
  OpenAI's retired model ids and the replacements it names, so a .env naming an old model keeps working.
  `current_openai_model`
- **`settings.py`** (1389 lines)
  Django settings for fishauctions. Reads .env; variables are documented in .env.example.
- **`static_storage.py`** (52 lines)
  Content-hashed names for `/static/`, tolerant of the two things that would break a deploy.
  `CacheBustedStaticFilesStorage`
- **`test_runner.py`** (112 lines)
  The test runner: the cheap password hasher, mail kept in memory, and the timezone reset between tests.
  `test_settings`, `reset_timezone_between_tests`, `apply_test_settings`, `FastParallelTestSuite`, `FastTestRunner`
- **`urls.py`** (100 lines)
- **`uvicorn_worker.py`** (15 lines)
  Custom gunicorn worker that runs uvicorn on the stdlib asyncio loop.
  `AsyncioUvicornWorker`
- **`wsgi.py`** (16 lines)
  WSGI config for fishauctions project.
