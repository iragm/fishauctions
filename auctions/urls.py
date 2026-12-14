"""Every URL on the site, and the one place a new one has to be declared.

Ordinary Django routing with one local rule: **a new named URL or POST view costs two entries.** It
must be catalogued as an ``Action`` in :mod:`auctions.palette_actions` -- which puts it in the
palette and on the MCP endpoint, since both read one registry -- or excused in
``palette_actions.NOT_A_SKILL`` with a reason about the capability. ``test_palette_skills`` fails
the build otherwise.

``/mcp`` is matched with and without its trailing slash: ``APPEND_SLASH`` drops a POST body.
"""

from allauth.socialaccount import views as socialaccount_views
from django.contrib.auth.decorators import login_required
from django.urls import include, path, re_path
from django.views.generic.base import RedirectView, TemplateView
from django_ses.views import SESEventWebhookView

from . import app_links, apple_notifications, donation_views, passkit_views, views
from .mcp import verification
from .mcp.transport import AdminMCPEndpointView, MCPEndpointView

urlpatterns = [
    # App-association files. The paths are fixed by Google and Apple (Apple's really has no .json
    # extension) and neither follows a redirect, so they're matched exactly rather than anywhere
    # APPEND_SLASH could fire. Public: the fetch comes from Google and Apple, not a signed-in user.
    path(".well-known/assetlinks.json", app_links.assetlinks, name="android_assetlinks"),
    path(
        ".well-known/apple-app-site-association",
        app_links.apple_app_site_association,
        name="apple_app_site_association",
    ),
    # Domain verification for OpenAI's plugin directory (auctions/mcp/verification.py). Same three
    # constraints as the two files above -- exact path, no redirect, no sign-in -- and the body is
    # the token and nothing else.
    path(
        ".well-known/openai-apps-challenge",
        verification.openai_apps_challenge,
        name="openai_apps_challenge",
    ),
    # allauth mounts these under /3rdparty/, but the app's WebView allowlist is built around
    # /social/... (AllauthWebScreen). Same views, second path; the names stay allauth's so reverse()
    # is unaffected.
    path("social/signup/", socialaccount_views.signup, name="mobile_socialaccount_signup"),
    path("social/connections/", socialaccount_views.connections, name="mobile_socialaccount_connections"),
    # Sign in with Apple server-to-server notifications (auctions/apple_notifications.py); allauth
    # has no view for these. The path was registered in Apple's portal and matches with or without a
    # trailing slash, since APPEND_SLASH's redirect would drop the POST body.
    re_path(
        r"^apple/notifications/?$",
        apple_notifications.AppleServerNotificationView.as_view(),
        name="apple_server_notifications",
    ),
    # Apple PassKit web service (auctions/passkit_views.py). The paths are fixed by Apple's spec and
    # have no trailing slash: iOS sends none, and POSTs can't follow the APPEND_SLASH redirect.
    path(
        "passkit/v1/devices/<str:device_library_id>/registrations/<str:pass_type_id>/<str:serial_number>",
        passkit_views.PassKitRegistrationView.as_view(),
        name="passkit_registration",
    ),
    path(
        "passkit/v1/devices/<str:device_library_id>/registrations/<str:pass_type_id>",
        passkit_views.PassKitDeviceRegistrationsView.as_view(),
        name="passkit_device_registrations",
    ),
    path(
        "passkit/v1/passes/<str:pass_type_id>/<str:serial_number>",
        passkit_views.PassKitPassView.as_view(),
        name="passkit_pass",
    ),
    path("passkit/v1/log", passkit_views.PassKitLogView.as_view(), name="passkit_log"),
    path(
        "api/auctiontos-autocomplete/",
        views.AuctionTOSAutocomplete.as_view(),
        name="auctiontos-autocomplete",
    ),
    path(
        "api/lot-autocomplete/",
        views.LotAutocomplete.as_view(),
        name="lot-autocomplete",
    ),
    path(
        "api/auction-autocomplete/",
        views.AuctionAutocomplete.as_view(),
        name="auction-autocomplete",
    ),
    path(
        "api/club-event-autocomplete/",
        views.ClubEventAutocomplete.as_view(),
        name="club-event-autocomplete",
    ),
    path(
        "api/club-member-autocomplete/",
        views.ClubMemberAutocomplete.as_view(),
        name="club-member-autocomplete",
    ),
    path(
        "api/club-member-merge-autocomplete/",
        views.ClubMemberMergeAutocomplete.as_view(),
        name="club-member-merge-autocomplete",
    ),
    path(
        "api/category-autocomplete/",
        views.CategoryAutocomplete.as_view(),
        name="category-autocomplete",
    ),
    path(
        "api/species-autocomplete/",
        views.SpeciesAutocomplete.as_view(),
        name="species-autocomplete",
    ),
    path("ads/fetch/", views.RenderAd.as_view(), name="get_ad"),
    path("ads/<str:uuid>/", views.ClickAd.as_view(), name="click_ad"),
    path("api/payinvoice/<int:pk>/<str:status>", views.InvoicePaid.as_view()),
    path("api/watchitem/<int:pk>/", views.WatchOrUnwatch.as_view()),
    path("api/clubs/", views.GetClubs.as_view()),
    path("api/lots/deactivate/<int:pk>/", views.LotDeactivate.as_view()),
    path("api/lots/<int:pk>/bid/", views.PlaceBid.as_view(), name="lot_bid"),
    path("api/images/rotate/", views.ImagesRotate.as_view()),
    path("api/images/primary/", views.ImagesPrimary.as_view()),
    path("api/lots/get_recommended/", views.RecommendedLots.as_view()),
    path("api/pageview/", views.PageViewCreate.as_view(), name="pageview"),
    path("api/form-abandoned/", views.FormAbandonedBeacon.as_view(), name="form_abandoned"),
    path("api/script-error/", views.ScriptErrorBeacon.as_view(), name="script_error"),
    path("api/lots/<int:pk>/bid-abandoned/", views.AbandonedBidBeacon.as_view(), name="lot_bid_abandoned"),
    path("api/feedback/<int:pk>/<str:leave_as>/", views.Feedback.as_view()),
    path("api/users/ban/<int:pk>/", views.CreateUserBan.as_view()),
    path("api/users/unban/<int:pk>/", views.UserUnban.as_view()),
    path("api/users/location/", views.SetCoordinates.as_view()),
    path("api/users/enable-notifications", views.UpdateLotPushNotificationsView.as_view(), name="enable_notifications"),
    path("api/lots/<int:pk>/test-notification/", views.LotPushTestNotificationView.as_view(), name="lot_push_test"),
    path("api/users/test-notification/", views.PushTestNotificationView.as_view(), name="push_test"),
    path("api/users/lot_notifications/", views.LotNotifications.as_view()),
    path("api/users/auction_notifications/", views.AuctionNotifications.as_view()),
    path("api/check-username/", views.CheckUsernameAvailability.as_view(), name="check_username"),
    path("api/lots/new_lot_last_auction/", views.NoLotAuctions.as_view()),
    path("api/chart/lots/<int:pk>/", views.LotChartView.as_view()),
    path("api/chart/users/<int:pk>/", views.UserChartView.as_view()),
    path("api/get_category/", views.CategoryFinder.as_view(), name="guess_category"),
    path("api/get_auction_info/", views.AuctionFinder.as_view(), name="get_auction_info"),
    path("api/lot/<int:pk>/", views.LotAdmin.as_view(), name="auctionlotadmin"),
    path("api/lot/<int:pk>/bap/", views.LotBapPointsView.as_view(), name="lot_bap_points"),
    path(
        "api/lot/<int:pk>/page-views/",
        views.LotPageViewHistoryView.as_view(),
        name="lot_page_view_history",
    ),
    path(
        "api/selling/page-views/",
        views.MyLotsPageViewHistoryView.as_view(),
        name="my_lots_page_view_history",
    ),
    path(
        "api/auctions/<slug:slug>/custom-dropdown-options/",
        views.AuctionDropdownOptionsAPI.as_view(),
        name="auction_custom_dropdown_options",
    ),
    path(
        "api/auctions/<slug:slug>/custom-random-options/",
        views.AuctionRandomOptionsAPI.as_view(),
        name="auction_custom_random_options",
    ),
    path(
        "api/lot/chat_subscribe",
        views.LotChatSubscribe.as_view(),
        name="lot_chat_subscribe",
    ),
    path(
        "api/auctiontos/<str:pk>/",
        views.AuctionTOSAdmin.as_view(),
        name="auctiontosadmin",
    ),
    path(
        "api/auctiontos/<str:pk>/delete",
        views.AuctionTOSDelete.as_view(),
        name="auctiontosdelete",
    ),
    path(
        "api/auctiontos/<str:pk>/memo",
        views.AddTosMemo.as_view(),
        name="auctiontosmemo",
    ),
    path(
        "api/auctiontos/<int:pk>/checkin/",
        views.AuctionCheckIn.as_view(),
        name="auction_check_in",
    ),
    path(
        "api/auctiontos/<int:pk>/add-to-club/",
        views.AddSingleAuctionTOSToClub.as_view(),
        name="add_single_auctiontos_to_club",
    ),
    path(
        "api/userignorecategory/create/<int:pk>/",
        views.CreateUserIgnoreCategory.as_view(),
    ),
    path(
        "api/userignorecategory/delete/<int:pk>/",
        views.DeleteUserIgnoreCategory.as_view(),
    ),
    path("api/userignorecategory/", views.GetUserIgnoreCategory.as_view()),
    path("api/ignore_auction/", views.IgnoreAuction.as_view()),
    path(
        "api/<slug:slug>/lots/<slug:custom_lot_number>/",
        views.ViewLotSimple.as_view(),
        name="htmx_lot",
    ),
    path(
        "api/chat/delete/<int:pk>/",
        views.AuctionChatDeleteUndelete.as_view(),
        name="delete_auction_chat",
    ),
    path("leaderboard/", views.Leaderboard.as_view(), name="leaderboard"),
    path("clubs/", views.ClubFinderView.as_view(), name="clubs"),
    path("clubs/add/", views.ClubAddView.as_view(), name="club_add"),
    path("admin-usermap/", views.UserMap.as_view(), name="admin_user_map"),
    path("admin-dashboard/", views.AdminDashboard.as_view(), name="admin_dashboard"),
    path(
        "admin-dashboard/species-gaps/",
        views.SpeciesGapsView.as_view(),
        name="species_gaps",
    ),
    path("admin-dashboard/proposals/", views.AgentProposalsView.as_view(), name="agent_proposals"),
    path("species/new/", views.SpeciesCreateView.as_view(), name="species_create"),
    path("species/name/", views.SpeciesCommonNameCreateView.as_view(), name="species_name_create"),
    path("species/<int:pk>/", views.SpeciesDetailView.as_view(), name="species_detail"),
    path("species/<int:pk>/<slug:slug>/", views.SpeciesDetailView.as_view(), name="species_detail_slug"),
    path("api/species/quick-add/", views.SpeciesQuickCreate.as_view(), name="species_quick_create"),
    path(
        "admin-dashboard/species-gaps/forget/<int:pk>/",
        views.SpeciesSearchCacheForgetView.as_view(),
        name="species_cache_forget",
    ),
    path(
        "admin-dashboard/species-gaps/assign/",
        views.SpeciesGapAssignView.as_view(),
        name="species_gap_assign",
    ),
    path(
        "admin-dashboard/species-gaps/not-a-species/",
        views.SpeciesGapNotASpeciesView.as_view(),
        name="species_gap_not_a_species",
    ),
    path(
        "admin-dashboard/species-gaps/approve/<int:pk>/",
        views.SpeciesApproveView.as_view(),
        name="species_approve",
    ),
    path(
        "admin-dashboard/species-gaps/allow-again/<int:pk>/",
        views.SpeciesNameRejectionDeleteView.as_view(),
        name="species_rejection_delete",
    ),
    path(
        "admin-dashboard/species-gaps/not-a-duplicate/<int:pk>/",
        views.SpeciesDuplicateDismissView.as_view(),
        name="species_duplicate_dismiss",
    ),
    path(
        "admin-dashboard/species-gaps/merge/<int:pk>/",
        views.SpeciesMergeView.as_view(),
        name="species_merge",
    ),
    path("admin-traffic/", views.AdminTraffic.as_view(), name="admin_traffic"),
    path("admin-traffic-data/", views.AdminTrafficJSON.as_view(), name="admin_traffic_json"),
    path(
        "admin-traffic-time-of-day-data/",
        views.AdminTrafficTimeOfDayJSON.as_view(),
        name="admin_traffic_time_of_day_json",
    ),
    path("admin-referrers/", views.AdminReferrers.as_view(), name="admin_referrers"),
    path("admin-unlinked-auctions/", views.UnlinkedAuctions.as_view(), name="admin_unlinked_auctions"),
    path("admin-unlinked-auctions/link/", views.LinkAuctionsToClub.as_view(), name="link_auctions_to_club"),
    path("admin-error/", views.AdminErrorPage.as_view(), name="admin_error"),
    path("user-signups/", views.AdminUserSignups.as_view(), name="admin_user_signups"),
    path("user-signups-data/", views.AdminUserSignupsJSON.as_view(), name="admin_user_signups_json"),
    path("tos/", views.UserAgreement.as_view(), name="tos"),
    path("android-testers/", views.AndroidTesters.as_view(), name="android_testers"),
    path(
        "robots.txt",
        TemplateView.as_view(template_name="robots.txt", content_type="text/plain"),
    ),
    # Unnamed, like robots.txt: it is for crawlers, not a page anybody navigates to.
    path("sitemap.xml", views.SitemapView.as_view()),
    path(
        "ads.txt",
        TemplateView.as_view(template_name="ads.txt", content_type="text/plain"),
    ),
    path("site.webmanifest", views.site_webmanifest, name="site_webmanifest"),
    path("offline-worker.js", views.OfflineWorkerView.as_view(), name="offline_worker"),
    path("offline/", views.OfflinePageView.as_view(), name="offline"),
    path("offline/cloudflare/", views.OfflineCloudflarePageView.as_view(), name="offline_cloudflare"),
    path("offline/snapshot/", views.OfflineSnapshotView.as_view(), name="offline_snapshot"),
    path("offline/sync/", views.OfflineSyncView.as_view(), name="offline_sync"),
    path("lots/recommended/", views.AllRecommendedLots.as_view()),
    path("lots/my-last-auction/", views.MyLastAuctionLots.as_view(), name="my_last_auction_lots"),
    path("lots/", views.AllLots.as_view(), name="allLots"),
    path("qr/<int:pk>/", views.LotQRView.as_view(), name="lot_by_pk_qr"),
    path("lots/<int:pk>/", views.ViewLot.as_view(), name="lot_by_pk"),
    path("lots/<int:pk>/report/", views.ReportContentCreate.as_view(), name="report_lot"),
    path("lots/<int:pk>/species-flag/", views.LotSpeciesFlagView.as_view(), name="lot_species_flag"),
    path(
        "lots/edit/<int:pk>/",
        login_required(views.LotUpdate.as_view()),
        name="edit_lot",
    ),
    path("lots/delete/<int:pk>/", views.LotDelete.as_view(), name="delete_lot"),
    path("lots/new/", login_required(views.LotCreateView.as_view()), name="new_lot"),
    path("lots/watched/", views.BuyingRedirect.as_view(keyword="watched"), name="watched"),
    path("lots/won/", views.BuyingRedirect.as_view(keyword="won"), name="won_lots"),
    path(
        "lots/print/<int:pk>/",
        login_required(views.SingleLotLabelView.as_view()),
        name="single_lot_label",
    ),
    path("selling/", login_required(views.MyLots.as_view()), name="selling"),
    path("buying/", login_required(views.BuyingDashboard.as_view()), name="buying"),
    path("lots/all/", views.AllLots.as_view(), name="allLots"),
    path("lots/user/", views.LotsByUser.as_view(), name="user_lots"),
    path("lots/<int:pk>/<slug:slug>/", views.ViewLot.as_view(), name="lot_by_pk_and_slug"),
    path("bids/", views.BuyingRedirect.as_view(keyword="bids"), name="my_bids"),
    path("bids/delete/<int:pk>/", views.BidDelete.as_view(), name="delete_bid"),
    path("command-palette/", login_required(views.CommandPaletteView.as_view()), name="command_palette"),
    path("command-palette/log/", login_required(views.CommandPaletteLogView.as_view()), name="command_palette_log"),
    path(
        "command-palette/assist/",
        login_required(views.CommandPaletteAssistView.as_view()),
        name="command_palette_assist",
    ),
    path(
        "command-palette/execute/",
        login_required(views.CommandPaletteExecuteView.as_view()),
        name="command_palette_execute",
    ),
    path(
        "command-palette/cancel/",
        login_required(views.CommandPaletteCancelView.as_view()),
        name="command_palette_cancel",
    ),
    path(
        "command-palette/report/",
        login_required(views.CommandPaletteReportView.as_view()),
        name="command_palette_report",
    ),
    # The Model Context Protocol endpoint. Not login_required and deliberately CSRF-exempt: it
    # authenticates with a bearer token and refuses session cookies, which is what makes that safe.
    # See auctions/mcp/auth.py. Matched with and without the trailing slash, since APPEND_SLASH
    # drops a POST body and the RFC 9728 metadata names the resource without one.
    re_path(r"^mcp/?$", MCPEndpointView.as_view(), name="mcp"),
    # Superusers only, read-only, advertised nowhere: auctions/mcp/admin.py.
    re_path(r"^mcp/admin/?$", AdminMCPEndpointView.as_view(), name="mcp_admin"),
    path("", views.ToDefaultLandingPage.as_view(), name="home"),
    path("about/", views.PromoSite.as_view(), name="promo"),
    path("about/nearby/", views.PromoNearby.as_view(), name="promo_nearby"),
    path("upload-too-large/", views.UploadTooLarge.as_view(), name="upload_too_large"),
    path("account/", views.MyAccount.as_view(), name="account"),
    path("account/setup/", views.AccountSetupRedirect.as_view(), name="account_setup"),
    path("invoices/", login_required(views.Invoices.as_view()), name="my_invoices"),
    path(
        "invoices/<int:pk>/",
        login_required(views.InvoiceView.as_view()),
        name="invoice_by_pk",
    ),
    path(
        "api/invoice/<int:pk>/adjustment/",
        views.InvoiceAdjustmentSave.as_view(),
        name="invoice_adjustment_save",
    ),
    path("invoices/<uuid:uuid>/", views.InvoiceNoLoginView.as_view(), name="invoice_no_login"),
    path(
        "invoices/square-success/<uuid:uuid>/",
        views.SquarePaymentSuccessView.as_view(),
        name="square_payment_success",
    ),
    path(
        "invoices/create/<int:pk>/",
        login_required(views.InvoiceCreateView.as_view()),
        name="create_invoice",
    ),
    path(
        "images/add_image/<int:lot>/",
        login_required(views.ImageCreateView.as_view()),
        name="add_image",
    ),
    path("paypal/connect/", views.PayPalConnectView.as_view(), name="paypal_connect"),
    path("paypal/onboard/success/", views.PayPalCallbackView.as_view(), name="paypal_callback"),
    path("square/connect/", views.SquareConnectView.as_view(), name="square_connect"),
    path("square/onboard/success/", views.SquareCallbackView.as_view(), name="square_callback"),
    path("mailchimp/connect/<slug:slug>/", views.MailchimpConnectView.as_view(), name="mailchimp_connect"),
    path("mailchimp/callback/", views.MailchimpCallbackView.as_view(), name="mailchimp_callback"),
    path(
        "google-calendar/connect/<slug:slug>/",
        views.GoogleCalendarConnectView.as_view(),
        name="google_calendar_connect",
    ),
    path(
        "google-calendar/callback/",
        views.GoogleCalendarCallbackView.as_view(),
        name="google_calendar_callback",
    ),
    path(
        "mailchimp/webhook/<slug:slug>/<str:secret>/",
        views.MailchimpWebhookView.as_view(),
        name="mailchimp_webhook",
    ),
    path(
        "brevo/webhook/<slug:slug>/<str:secret>/",
        views.BrevoWebhookView.as_view(),
        name="brevo_webhook",
    ),
    path("api/invoices/<uuid:uuid>/paypal/", views.CreatePayPalOrderView.as_view(), name="create_paypal_order"),
    path(
        "api/invoices/<uuid:uuid>/square/",
        views.CreateSquarePaymentLinkView.as_view(),
        name="create_square_payment_link",
    ),
    path(
        "auctions/<slug:slug>/quick-add-images/<path:bidder_number>",
        login_required(views.QuickBulkAddImages.as_view()),
        name="bulk_add_image",
    ),
    path("images/<int:pk>/delete/", views.ImageDelete.as_view(), name="delete_image"),
    path("images/<int:pk>/edit", views.ImageUpdateView.as_view(), name="edit_image"),
    path("auctions/", views.AllAuctions.as_view(), name="auctions"),
    path("auctions/all/", views.AllAuctions.as_view(), name="all_auctions"),
    path("auctions/confirm/", login_required(views.AuctionConfirmView.as_view()), name="auction_confirm"),
    # path('auctions/new/', views.createAuction, name='createAuction'),
    path("auctions/new/", login_required(views.AuctionCreateView.as_view()), name="create_auction"),
    path("auctions/<slug:slug>/edit/", views.AuctionUpdate.as_view(), name="edit_auction"),
    path(
        "auctions/<slug:slug>/custom-fields/",
        views.AuctionCustomFieldsUpdate.as_view(),
        name="edit_auction_custom_fields",
    ),
    path("auctions/<slug:slug>/invoices/", login_required(views.AuctionUsers.as_view()), name="auction_invoices"),
    path(
        "auctions/<slug:slug>/invoice/",
        login_required(views.InvoiceView.as_view()),
        name="my_auction_invoice",
    ),
    path(
        "auctions/<slug:slug>/print-my-labels/",
        login_required(views.LotLabelView.as_view()),
        name="print_my_labels",
    ),
    path(
        "auctions/<slug:slug>/print-my-unprinted-labels/",
        login_required(views.UnprintedLotLabelsView.as_view()),
        name="print_my_unprinted_labels",
    ),
    path(
        "auctions/<slug:slug>/print/user/<str:username>/",
        login_required(views.LotLabelView.as_view()),
        name="my_labels_by_username",
    ),
    # Before the <path:> route below, which would otherwise swallow "14/unprinted" as a bidder number.
    path(
        "auctions/<slug:slug>/print/bidder/<str:bidder_number>/unprinted/",
        login_required(views.UnprintedLotLabelsView.as_view()),
        name="print_unprinted_labels_by_bidder_number",
    ),
    path(
        "auctions/<slug:slug>/print/bidder/<path:bidder_number>/",
        login_required(views.LotLabelView.as_view()),
        name="print_labels_by_bidder_number",
    ),
    path(
        "auctions/<slug:slug>/users/",
        login_required(views.AuctionUsers.as_view()),
        name="auction_tos_list",
    ),
    path(
        "auctions/<slug:slug>/logistics/",
        login_required(views.AuctionLogistics.as_view()),
        name="auction_logistics",
    ),
    path(
        "auctions/<slug:slug>/logistics/scan/",
        login_required(views.AuctionLogisticsScan.as_view()),
        name="auction_logistics_scan",
    ),
    path(
        "auctions/<slug:slug>/logistics/<int:pk>/<int:which>/",
        login_required(views.AuctionLogisticsMark.as_view()),
        name="auction_logistics_mark",
    ),
    path(
        "auctions/<slug:slug>/post-end-banner/",
        login_required(views.AuctionPostEndBanner.as_view()),
        name="auction_post_end_banner",
    ),
    path(
        "auctions/<slug:slug>/sample-data/",
        login_required(views.AuctionSampleData.as_view()),
        name="auction_sample_data",
    ),
    path(
        "auctions/<slug:slug>/users/disable-bidding/",
        login_required(views.AuctionDisableBidding.as_view()),
        name="auction_disable_bidding",
    ),
    path(
        "auctions/<slug:slug>/door-prizes/",
        login_required(views.AuctionDoorPrizes.as_view()),
        name="auction_door_prizes",
    ),
    path(
        "auctions/<slug:slug>/help/",
        views.AuctionHelp.as_view(),
        name="auction_help",
    ),
    path(
        "auctions/<slug:slug>/users/bulk-add/",
        login_required(views.BulkAddUsers.as_view()),
        name="bulk_add_users",
    ),
    path(
        "auctions/<slug:slug>/users/import-google-drive/",
        login_required(views.ImportFromGoogleDrive.as_view()),
        name="import_from_google_drive",
    ),
    path(
        "auctions/<slug:slug>/users/sync-google-drive/",
        login_required(views.ImportFromGoogleDrive.as_view()),
        name="sync_google_drive",
    ),
    path(
        "auctions/<slug:slug>/users/<str:bidder_number>/",
        login_required(views.BulkAddLots.as_view()),
        name="bulk_add_lots",
    ),
    path(
        "auctions/<slug:slug>/lots/bulk-add/",
        login_required(views.BulkAddLots.as_view()),
        name="bulk_add_lots_for_myself",
    ),
    path(
        "auctions/<slug:slug>/users/<str:bidder_number>/bulk-add-auto/",
        login_required(views.BulkAddLotsAuto.as_view()),
        name="bulk_add_lots_auto",
    ),
    path(
        "auctions/<slug:slug>/lots/bulk-add-auto/",
        login_required(views.BulkAddLotsAuto.as_view()),
        name="bulk_add_lots_auto_for_myself",
    ),
    path(
        "api/auctions/<slug:slug>/lots/save-lot/",
        views.SaveLotAjax.as_view(),
        name="save_lot_ajax",
    ),
    path(
        "auctions/<slug:slug>/lots/import-csv/",
        views.ImportLotsFromCSV.as_view(),
        name="import_lots_from_csv",
    ),
    path(
        "auctions/<slug:slug>/lots/set-winners/",
        views.DynamicSetLotWinner.as_view(),
        name="auction_lot_winners_dynamic",
    ),
    path(
        "auctions/<slug:slug>/lots/set-winners/undo/",
        views.AuctionUnsellLot.as_view(),
        name="auction_unsell_lot",
    ),
    path(
        "auctions/<slug:slug>/lots/set-winners/voice-log/",
        views.VoiceCommandLogView.as_view(),
        name="auction_voice_command_log",
    ),
    path(
        "auctions/<slug:slug>/lots/set-winners/voice/",
        views.VoiceInterpretView.as_view(),
        name="auction_voice_interpret",
    ),
    path(
        "auctions/<slug:slug>/lots/set-winners/voice/openai/",
        views.VoiceCloudSessionView.as_view(),
        name="auction_voice_cloud_session",
    ),
    path(
        "auctions/<slug:slug>/queue/",
        views.LotQueueView.as_view(),
        name="auction_lot_queue",
    ),
    path(
        "auctions/<slug:slug>/queue/fullscreen/",
        views.LotQueueFullscreenView.as_view(),
        name="auction_lot_queue_fullscreen",
    ),
    path(
        "auctions/<slug:slug>/queue/current-lot/",
        views.LotQueueCurrentLotView.as_view(),
        name="auction_lot_queue_current_lot",
    ),
    path(
        "auctions/<slug:slug>/volunteers/",
        views.AuctionVolunteers.as_view(),
        name="auction_volunteers",
    ),
    path(
        "auctions/<slug:slug>/volunteers/<int:job_pk>/",
        views.VolunteerJobAccept.as_view(),
        name="auction_volunteer_job",
    ),
    path(
        "auctions/<slug:slug>/checkout",
        views.QuickCheckout.as_view(),
        name="auction_quick_checkout",
    ),
    path(
        "auctions/<slug:slug>/quick-check-in/",
        views.QuickCheckInUsers.as_view(),
        name="auction_quick_check_in",
    ),
    path(
        "auctions/<slug:slug>/self-check-in/",
        views.AuctionSelfCheckIn.as_view(),
        name="auction_self_check_in",
    ),
    path(
        "api/auctions/<slug:slug>/barcode/",
        views.AuctionBarcodeScan.as_view(),
        name="auction_barcode_scan",
    ),
    path(
        "api/auctions/<slug:slug>/checkout/<path:filter>/",
        views.QuickCheckoutHTMX.as_view(),
        name="auction_quick_checkout_htmx",
    ),
    path(
        "api/auctions/<slug:slug>/validate-tos/",
        views.AuctionTOSValidation.as_view(),
        name="auctiontos_validation",
    ),
    path("auctions/<slug:slug>/lots/<slug:custom_lot_number>/", views.ViewLot.as_view(), name="lot_in_auction"),
    path(
        "auctions/<slug:slug>/lots/<slug:custom_lot_number>/<slug:lot_slug>/",
        views.ViewLot.as_view(),
        name="lot_in_auction_with_slug",
    ),
    path(
        "auctions/<slug:slug>/lots/",
        views.AuctionLots.as_view(),
        name="auction_lot_list",
    ),
    path("auctions/<slug:slug>/stats/", views.AuctionStats.as_view(), name="auction_stats"),
    path("auctions/<slug:slug>/survey/", views.AuctionSurvey.as_view(), name="auction_survey"),
    path("auctions/<slug:slug>/survey/results/", views.AuctionSurveyResults.as_view(), name="auction_survey_results"),
    path("auctions/<slug:slug>/lot-map/", views.AuctionLotMap.as_view(), name="auction_lot_map"),
    path("auctions/<slug:slug>/lot-map/data/", views.AuctionLotMapData.as_view(), name="auction_lot_map_data"),
    path("auctions/<slug:slug>/lot-map/clear/", views.AuctionLotMapClear.as_view(), name="auction_lot_map_clear"),
    path("auctions/<slug:slug>/report/", views.AuctionReportView.as_view(), name="user_list"),
    path(
        "auctions/<slug:slug>/add-to-club/",
        views.AddAuctionUsersToClub.as_view(),
        name="auction_add_users_to_club",
    ),
    path(
        "auctions/<slug:slug>/email-users/",
        views.ComposeEmailToUsers.as_view(),
        name="compose_email_to_users",
    ),
    path(
        "auctions/<slug:slug>/print/",
        views.AuctionBulkPrinting.as_view(),
        name="auction_printing",
    ),
    path(
        "auctions/<slug:slug>/print/pdf",
        views.AuctionBulkPrintingPDF.as_view(),
        name="auction_printing_pdf",
    ),
    path(
        "auctions/<slug:slug>/print/lot-list/",
        views.PrintableLotList.as_view(),
        name="auction_printable_lot_list",
    ),
    path("auctions/<slug:slug>/print/paddles/", views.AuctionPaddles.as_view(), name="auction_paddles"),
    path("auctions/<slug:slug>/print/paddles/pdf/", views.AuctionPaddlesPDF.as_view(), name="auction_paddles_pdf"),
    path("selling/csv/", views.MyLotReportView.as_view(), name="my_lot_report"),
    path("buying/csv/", login_required(views.BuyingCSV.as_view()), name="my_won_lot_csv"),
    path("auctions/<slug:slug>/lotlist/", views.AuctionLotsCSV.as_view(), name="lot_list"),
    path("auctions/<slug:slug>/delete/", views.AuctionDelete.as_view(), name="auction_delete"),
    path("auctions/<slug:slug>/leave/", views.AuctionLeave.as_view(), name="auction_leave"),
    path("auctions/<slug:slug>/chat/", views.AuctionChats.as_view(), name="auction_chat"),
    path(
        "auctions/<slug:slug>/paypal/<int:chunk>/",
        views.AuctionInvoicesPayPalCSV.as_view(),
        name="paypal_csv",
    ),
    path("auctions/all_users/", views.MarketingList.as_view(), name="all_my_users"),
    path("auctions/<slug:slug>/", views.AuctionInfo.as_view(), name="auction_main"),
    path("auctions/<slug:slug>/page-action/", views.AuctionPageAction.as_view(), name="auction_page_action"),
    path("users/<str:slug>/", views.UserByName.as_view(), name="userpage"),
    path("user/<str:slug>/", views.UserByName.as_view()),
    path("u/<str:slug>/", views.UserByName.as_view()),
    path("store/<str:slug>/", views.UserByName.as_view()),
    path(
        "username/",
        login_required(views.UsernameUpdate.as_view()),
        name="change_username",
    ),
    path(
        "ignore/",
        login_required(views.IgnoreCategoriesView.as_view()),
        name="ignore_categories",
    ),
    path("reverify_email/", views.ReverifyEmailView.as_view(), name="reverify_email"),
    path(
        "reverify_email/<str:token>/",
        views.ReverifyEmailConfirmView.as_view(),
        name="reverify_email_confirm",
    ),
    path(
        "contact_info/",
        login_required(views.UserLocationUpdate.as_view()),
        name="contact_info",
    ),
    path(
        "preferences/",
        login_required(views.UserPreferencesUpdate.as_view()),
        name="preferences",
    ),
    path(
        "notifications/",
        login_required(views.UserNotificationsUpdate.as_view()),
        name="notification_preferences",
    ),
    path(
        "account/data/",
        login_required(views.AccountDataExportView.as_view()),
        name="account_data_export",
    ),
    path(
        "account/delete/",
        login_required(views.AccountDeleteView.as_view()),
        name="account_delete",
    ),
    path(
        "account/merge/",
        login_required(views.AccountMergeView.as_view()),
        name="account_merge",
    ),
    # Public: the user is signed out by the time they land here.
    path("account/deleted/", views.AccountDeletedView.as_view(), name="account_deleted"),
    path("messages/", login_required(views.ChatSubscriptions.as_view()), name="messages"),
    path("printing/", login_required(views.UserLabelPrefsView.as_view()), name="printing"),
    # Keys for the MCP endpoint: session-authenticated like any preferences page, since this is
    # where a person issues one. /mcp/ itself never accepts a session.
    path("ai/", views.AIPageView.as_view(), name="ai"),
    path("ai/ask/", views.AIAskView.as_view(), name="ai_ask"),
    path("ai/connect/", views.UserAPIKeyView.as_view(), name="user_api_keys"),
    path("ai/not-interested/", views.HideAiAgentBannerView.as_view(), name="hide_ai_agent_banner"),
    # Printing from a computer to the phone's Bluetooth printer: the waiting page polls the first of
    # these once a second. Session auth -- the phone's half is under /api/mobile/printjobs/.
    path(
        "printing/job/<uuid:job_uuid>/",
        views.RemotePrintJobStatusView.as_view(),
        name="remote_print_job",
    ),
    path(
        "printing/job/<uuid:job_uuid>/retry/",
        views.RemotePrintJobRetryView.as_view(),
        name="remote_print_job_retry",
    ),
    path(
        "printing/job/<uuid:job_uuid>/cancel/",
        views.RemotePrintJobCancelView.as_view(),
        name="remote_print_job_cancel",
    ),
    path("faq/", views.FAQ.as_view(), name="faq"),
    path("help/", views.HelpIndexView.as_view(), name="help"),
    path("help/<slug:slug>/", views.HelpGuideView.as_view(), name="help_guide"),
    path("support/", views.SupportView.as_view(), name="support"),
    path("account/request-access/", views.AccessRequestView.as_view(), name="access_request"),
    path("requests/", views.FeatureRequestsView.as_view(), name="feature_requests"),
    # /contact/ is the App Store Support URL and what older links point at. Unnamed on purpose: a
    # name would put it in front of the palette route audit as a page to describe.
    path("contact/", RedirectView.as_view(pattern_name="support", permanent=True)),
    path(
        "auctions/<slug:slug>/locations/",
        views.PickupLocations.as_view(),
        name="auction_pickup_location",
    ),
    path(
        "auctions/<slug:slug>/locations/new/",
        views.PickupLocationsCreate.as_view(),
        name="create_auction_pickup_location",
    ),
    path(
        "locations/edit/<int:pk>/",
        views.PickupLocationsUpdate.as_view(),
        name="edit_pickup",
    ),
    path(
        "locations/<int:pk>/incoming-lots",
        views.PickupLocationsIncoming.as_view(),
        name="location_incoming",
    ),
    path(
        "locations/<int:pk>/outgoing-lots",
        views.PickupLocationsOutgoing.as_view(),
        name="location_outgoing",
    ),
    path(
        "locations/delete/<int:pk>/",
        views.PickupLocationsDelete.as_view(),
        name="delete_pickup",
    ),
    path("blog/<slug:slug>/", views.BlogPostView.as_view(), name="blog_post"),
    path("privacy/", views.PrivacyPolicyView.as_view(), name="privacy_policy"),
    # 512(c)(2) requires the designated agent's details on the site as well as filed with the
    # Copyright Office. /dmca/ 404s on a deployment with no agent -- see auctions/dmca.py.
    path("dmca/", views.DmcaPolicyView.as_view(), name="dmca"),
    path("dmca/notice/", views.CopyrightNoticeCreate.as_view(), name="dmca_notice"),
    # The library (auctions/documents/).
    path("library/", views.LibraryView.as_view(), name="library"),
    path("library/add/", views.LibraryAddView.as_view(), name="library_add"),
    path("library/search/", views.LibrarySearchView.as_view(), name="library_search"),
    path("library/answer/", views.DocumentAnswerView.as_view(), name="library_answer"),
    path("library/batch/<int:pk>/", views.DocumentBatchView.as_view(), name="document_batch"),
    path("library/page/<int:pk>/", views.BatchPageView.as_view(), name="batch_page"),
    path("library/<int:pk>-<slug:slug>/", views.DocumentDetailView.as_view(), name="document_detail"),
    path("library/<int:pk>/", views.DocumentShortLinkView.as_view(), name="document_link"),
    path("library/<int:pk>/file/", views.DocumentFileView.as_view(), name="document_file"),
    path("library/<int:pk>/pictures/<str:token>/", views.DocumentPicturesView.as_view(), name="document_pictures"),
    path("library/picture/<int:pk>/", views.DocumentPictureView.as_view(), name="document_picture"),
    path("library/<int:pk>/edit/", views.DocumentEditView.as_view(), name="document_edit"),
    path("library/<int:pk>/read-again/", views.DocumentReindexView.as_view(), name="document_reindex"),
    path("library/<int:pk>/delete/", views.DocumentDeleteView.as_view(), name="document_delete"),
    path("library/<int:pk>/report/", views.DocumentFeedbackView.as_view(), name="document_feedback"),
    path("feedback/", views.LeaveFeedbackView.as_view(), name="feedback"),
    path("unsubscribe/<slug:slug>/", views.UnsubscribeView.as_view()),
    path(
        "api/auctionstats/<slug:slug>/attrition",
        views.AuctionStatsAttritionJSONView.as_view(),
        name="auction_stats_attrition",
    ),
    path(
        "api/auctionstats/<slug:slug>/auctioneer",
        views.AuctionStatsAuctioneerSpeedJSONView.as_view(),
        name="auction_stats_auctioneer",
    ),
    path(
        "api/auctionstats/<slug:slug>/activity",
        views.AuctionStatsActivityJSONView.as_view(),
        name="auction_stats_activity",
    ),
    path(
        "api/auctionstats/<slug:slug>/distance_traveled",
        views.AuctionStatsTravelDistanceJSONView.as_view(),
        name="auction_stats_distance_traveled",
    ),
    path(
        "api/auctionstats/<slug:slug>/previous_auctions",
        views.AuctionStatsPreviousAuctionsJSONView.as_view(),
        name="auction_stats_previous_auctions",
    ),
    path(
        "api/auctionstats/<slug:slug>/lots_submitted",
        views.AuctionStatsLotsSubmittedJSONView.as_view(),
        name="auction_stats_lots_submitted",
    ),
    path(
        "api/auctionstats/<slug:slug>/location_volume",
        views.AuctionStatsLocationVolumeJSONView.as_view(),
        name="auction_stats_location_volume",
    ),
    path(
        "api/auctionstats/<slug:slug>/feature_use",
        views.AuctionStatsLocationFeatureUseJSONView.as_view(),
        name="auction_stats_feature_use",
    ),
    path(
        "api/auctionstats/<slug:slug>/referrers",
        views.AuctionStatsReferrersJSONView.as_view(),
        name="auction_stats_referrers",
    ),
    path(
        "api/auctionstats/<slug:slug>/lot_sell_price",
        views.AuctionStatsLotSellPricesJSONView.as_view(),
        name="auction_sell_prices",
    ),
    path(
        "api/auctionstats/<slug:slug>/auction_funnel_chart",
        views.AuctionFunnelChartData.as_view(),
        name="auction_funnel_chart",
    ),
    path(
        "api/auctionstats/<slug:slug>/auction_lot_bidders",
        views.AuctionLotBiddersChartData.as_view(),
        name="auction_lot_bidders",
    ),
    path(
        "api/auctionstats/<slug:slug>/auction_lot_categories",
        views.AuctionCategoriesChartData.as_view(),
        name="auction_lot_categories",
    ),
    path(
        "api/invoices/<slug:slug>/ready",
        views.MarkInvoicesReady.as_view(),
        name="auction_invoices_ready",
    ),
    path(
        "api/invoices/<slug:slug>/paid",
        views.MarkInvoicesPaid.as_view(),
        name="auction_invoices_paid",
    ),
    path(
        "api/invoices/<int:pk>/renewal-toggle/",
        views.InvoiceRenewalNeededToggleView.as_view(),
        name="invoice_renewal_toggle",
    ),
    path(
        "api/users/<slug:slug>/enable-bidding",
        views.EnableBiddingForAllUsers.as_view(),
        name="auction_enable_bidding_for_all",
    ),
    path("api/lots/<int:pk>/refund", views.LotRefundDialog.as_view(), name="lot_refund"),
    path("api/lots/<int:pk>/end-unsold", views.LotEndUnsold.as_view(), name="lot_end_unsold"),
    path(
        "api/lots/<slug:slug>/sell-to-highest-bidder",
        views.BulkSetLotsWon.as_view(),
        name="bulk_set_lots_won",
    ),
    path(
        "auctions/<slug:slug>/no-show/<path:tos>/",
        views.AuctionNoShow.as_view(),
        name="auction_no_show",
    ),
    path(
        "api/auctions/<slug:slug>/no-show/<path:tos>/",
        views.AuctionNoShowAction.as_view(),
        name="auction_no_show_dialog",
    ),
    path(
        "auctions/<slug:slug>/print-label-setup/",
        views.AuctionLabelConfig.as_view(),
        name="auction_label_config",
    ),
    path("auctions/<slug:slug>/pages/", views.AuctionPages.as_view(), name="auction_pages"),
    path(
        "auctions/<slug:slug>/history/",
        views.AuctionHistoryView.as_view(),
        name="auction_history",
    ),
    path(
        "api/auctions/<slug:slug>/find-image/",
        views.FindImageIcon.as_view(),
        name="auto_image_available",
    ),
    path(
        "api/species/suggest/",
        views.SpeciesSuggestions.as_view(),
        name="species_suggestions",
    ),
    path(
        "api/lots/<int:pk>/show-high-bidder",
        views.AuctionShowHighBidder.as_view(),
        name="auction_show_high_bidder",
    ),
    path("calendar/add/", views.AddToCalendarView.as_view(), name="add_to_calendar"),
    path("paypal/success/", views.PayPalSuccessView.as_view(), name="paypal_success"),
    path("paypal/", views.PayPalInfoView.as_view(), name="paypal_seller"),
    path("paypal/unlink/", views.PayPalSellerDeleteView.as_view(), name="paypal_seller_delete"),
    path("square/success/", views.SquareSuccessView.as_view(), name="square_success"),
    path("square/", views.SquareInfoView.as_view(), name="square_seller"),
    path("square/unlink/", views.SquareSellerDeleteView.as_view(), name="square_seller_delete"),
    re_path(
        r"^ses/event-webhook/$",
        SESEventWebhookView.as_view(),
        name="handle-event-webhook",
    ),
    re_path(r"^webpush/", include("webpush.urls")),
    re_path(r"^paypal/webhook/$", views.PayPalWebhookView.as_view(), name="paypal-webhook"),
    re_path(
        r"^clubs/paypal/webhook/?$",
        views.PayPalSubscriptionWebhookView.as_view(),
        name="club_paypal_subscription_webhook",
    ),
    re_path(r"^square/webhook/$", views.SquareWebhookView.as_view(), name="square_webhook"),
    # Speaker directory. Above the clubs/<slug>/ patterns because the list isn't scoped to one club:
    # a club is passed as ?club=<slug> so officers can share the page.
    path("speakers/", views.SpeakerListView.as_view(), name="speaker_list"),
    path("speakers/add/", views.SpeakerCreateView.as_view(), name="speaker_add"),
    path("speakers/add/me/", views.SpeakerSelfCreateView.as_view(), name="speaker_add_self"),
    path("speakers/<slug:slug>/", views.SpeakerDetailView.as_view(), name="speaker_detail"),
    path("speakers/<slug:slug>/panel/", views.SpeakerPanelView.as_view(), name="speaker_panel"),
    path("speakers/<slug:slug>/edit/", views.SpeakerUpdateView.as_view(), name="speaker_edit"),
    path("speakers/<slug:slug>/delete/", views.SpeakerDeleteView.as_view(), name="speaker_delete"),
    path("speakers/<slug:slug>/tag/", views.SpeakerTagView.as_view(), name="speaker_tag"),
    path("speakers/<slug:slug>/claim/", views.SpeakerClaimView.as_view(), name="speaker_claim"),
    path("speakers/<slug:slug>/comment/", views.SpeakerCommentView.as_view(), name="speaker_comment"),
    path(
        "speakers/<slug:slug>/comment/<int:pk>/delete/",
        views.SpeakerCommentDeleteView.as_view(),
        name="speaker_comment_delete",
    ),
    # Club management URLs
    re_path(
        r"^clubs/(?P<slug>[-\w]+)/(?P<tab>bap|hap|culture|my-points)$",
        views.ClubDetailView.as_view(),
        name="club_detail_tab",
    ),
    path("clubs/<slug:slug>/", views.ClubDetailView.as_view(), name="club_detail"),
    path("clubs/<slug:slug>/leave/", views.ClubLeave.as_view(), name="club_leave"),
    path(
        "clubs/<slug:slug>/member/<uuid:uuid>/",
        views.ClubMemberByUUIDView.as_view(),
        name="club_member_by_uuid",
    ),
    path(
        "clubs/<slug:slug>/member-number/<int:number>/",
        views.ClubMemberByNumberView.as_view(),
        name="club_member_by_number",
    ),
    path("clubs/<slug:slug>/pay/", views.ClubMembershipPaymentView.as_view(), name="club_membership_pay"),
    path("clubs/<slug:slug>/mailchimp/", views.ClubMailchimpConfigView.as_view(), name="club_mailchimp_config"),
    path(
        "clubs/<slug:slug>/mailchimp/select-audience/",
        views.MailchimpAudienceSelectView.as_view(),
        name="mailchimp_select_audience",
    ),
    path("clubs/<slug:slug>/mailchimp/sync/", views.MailchimpSyncNowView.as_view(), name="mailchimp_sync_now"),
    path(
        "clubs/<slug:slug>/mailchimp/disconnect/",
        views.MailchimpDisconnectView.as_view(),
        name="mailchimp_disconnect",
    ),
    path(
        "clubs/<slug:slug>/google-calendar/",
        views.ClubGoogleCalendarConfigView.as_view(),
        name="club_google_calendar_config",
    ),
    path(
        "clubs/<slug:slug>/google-calendar/sync/",
        views.GoogleCalendarSyncNowView.as_view(),
        name="google_calendar_sync_now",
    ),
    path(
        "clubs/<slug:slug>/google-calendar/disconnect/",
        views.GoogleCalendarDisconnectView.as_view(),
        name="google_calendar_disconnect",
    ),
    path("club-site/sign-in/", views.club_site_authorize, name="club_site_authorize"),
    path("clubs/<slug:slug>/site/", views.ClubSiteView.as_view(), name="club_site"),
    path("clubs/<slug:slug>/site/enable/", views.ClubSiteEnableView.as_view(), name="club_site_enable"),
    path("clubs/<slug:slug>/site/theme/", views.ClubSiteThemeView.as_view(), name="club_site_theme"),
    path("clubs/<slug:slug>/site/pages/", views.ClubSitePagesView.as_view(), name="club_site_pages"),
    path("clubs/<slug:slug>/site/posts/", views.ClubSitePostsView.as_view(), name="club_site_posts"),
    path("clubs/<slug:slug>/site/sponsors/", views.ClubSiteSponsorsView.as_view(), name="club_site_sponsors"),
    path("clubs/<slug:slug>/site/logo/", views.ClubSiteLogoView.as_view(), name="club_site_logo"),
    path("clubs/<slug:slug>/site/pages/add/", views.ClubSitePageView.as_view(), name="club_site_page_add"),
    path("clubs/<slug:slug>/site/pages/<int:pk>/", views.ClubSitePageView.as_view(), name="club_site_page_edit"),
    path("clubs/<slug:slug>/site/posts/add/", views.ClubSitePostView.as_view(), name="club_site_post_add"),
    path("clubs/<slug:slug>/site/posts/<int:pk>/", views.ClubSitePostView.as_view(), name="club_site_post_edit"),
    path("clubs/<slug:slug>/site/board/add/", views.ClubSiteOfficerView.as_view(), name="club_site_officer_add"),
    path("clubs/<slug:slug>/site/board/<int:pk>/", views.ClubSiteOfficerView.as_view(), name="club_site_officer_edit"),
    path("clubs/<slug:slug>/site/import/", views.ClubSiteImportView.as_view(), name="club_site_import"),
    path("clubs/<slug:slug>/site/domains/", views.ClubSiteDomainsView.as_view(), name="club_site_domains"),
    path("clubs/<slug:slug>/site/forms/add/", views.ClubSiteFormView.as_view(), name="club_site_form_add"),
    path("clubs/<slug:slug>/site/forms/<int:pk>/", views.ClubSiteFormView.as_view(), name="club_site_form_edit"),
    path(
        "clubs/<slug:slug>/site/forms/<int:pk>/answers/",
        views.ClubSiteFormAnswersView.as_view(),
        name="club_site_form_answers",
    ),
    path(
        "clubs/<slug:slug>/site/order/<str:what>/",
        views.ClubSiteOrderView.as_view(),
        name="club_site_order",
    ),
    path(
        "clubs/<slug:slug>/site/pages/<int:pk>/inline/",
        views.ClubSiteInlineSaveView.as_view(),
        name="club_site_page_inline",
    ),
    path("clubs/<slug:slug>/site/dialog/<str:what>/", views.ClubSiteDialogView.as_view(), name="club_site_dialog"),
    path(
        "clubs/<slug:slug>/site/dialog/<str:what>/<int:pk>/",
        views.ClubSiteDialogView.as_view(),
        name="club_site_dialog_item",
    ),
    path("clubs/<slug:slug>/site/picture/", views.ClubSitePictureView.as_view(), name="club_site_picture"),
    path("clubs/<slug:slug>/site/forms/", views.ClubSiteFormsView.as_view(), name="club_site_forms"),
    path("clubs/<slug:slug>/site/sponsors/add/", views.ClubSiteSponsorView.as_view(), name="club_site_sponsor_add"),
    path(
        "clubs/<slug:slug>/site/import/progress/",
        views.ClubSiteImportProgressView.as_view(),
        name="club_site_import_progress",
    ),
    path(
        "clubs/<slug:slug>/site/address-check/",
        views.ClubSiteAddressCheckView.as_view(),
        name="club_site_address_check",
    ),
    path("clubs/<slug:slug>/auction/", views.club_current_auction, name="club_current_auction"),
    path("clubs/<slug:slug>/event/", views.club_next_event, name="club_next_event"),
    path("clubs/<slug:slug>/site/menu/add/", views.ClubSiteMenuLinkView.as_view(), name="club_site_link_add"),
    path("clubs/<slug:slug>/site/menu/<int:pk>/", views.ClubSiteMenuLinkView.as_view(), name="club_site_link_edit"),
    path(
        "clubs/<slug:slug>/site/sponsors/<int:pk>/logo/",
        views.ClubSiteSponsorLogoView.as_view(),
        name="club_site_sponsor_logo",
    ),
    path(
        "clubs/<slug:slug>/site/pages/<int:pk>/history/",
        views.ClubSitePageHistoryView.as_view(),
        name="club_site_page_history",
    ),
    path("clubs/<slug:slug>/events/add/", views.ClubEventCreateView.as_view(), name="club_event_add"),
    path("clubs/<slug:slug>/events/<int:pk>/", views.ClubEventUpdateView.as_view(), name="club_event_edit"),
    path("clubs/<slug:slug>/events.ics", views.ClubEventsICalView.as_view(), name="club_events_ical"),
    path("clubs/<slug:slug>/discord/go/", views.club_discord_go, name="club_discord_go"),
    path("discord/connect/", views.discord_connect, name="discord_connect"),
    path("discord/callback/", views.discord_callback, name="discord_callback"),
    path("clubs/<slug:slug>/brevo/", views.ClubBrevoConfigView.as_view(), name="club_brevo_config"),
    path("clubs/<slug:slug>/brevo/connect/", views.BrevoConnectView.as_view(), name="brevo_connect"),
    path(
        "clubs/<slug:slug>/brevo/select-list/",
        views.BrevoListSelectView.as_view(),
        name="brevo_select_list",
    ),
    path("clubs/<slug:slug>/brevo/sync/", views.BrevoSyncNowView.as_view(), name="brevo_sync_now"),
    path(
        "clubs/<slug:slug>/brevo/disconnect/",
        views.BrevoDisconnectView.as_view(),
        name="brevo_disconnect",
    ),
    path(
        "clubs/<slug:slug>/member/<uuid:uuid>/unsubscribe/",
        views.ClubMemberSelfServiceView.as_view(action="unsubscribe"),
        name="club_member_unsubscribe",
    ),
    path(
        "clubs/<slug:slug>/member/<uuid:uuid>/resubscribe/",
        views.ClubMemberSelfServiceView.as_view(action="resubscribe"),
        name="club_member_resubscribe",
    ),
    path(
        "clubs/<slug:slug>/member/<uuid:uuid>/no-contact/",
        views.ClubMemberSelfServiceView.as_view(action="nocomm"),
        name="club_member_nocomm",
    ),
    path("clubs/<slug:slug>/admin/", views.ClubAdminView.as_view(), name="club_admin"),
    path("clubs/<slug:slug>/setup/", views.ClubSetupView.as_view(), name="club_setup"),
    path(
        "clubs/<slug:slug>/how-often/<str:token>/",
        views.ClubCadenceAnswerView.as_view(),
        name="club_cadence_answer",
    ),
    path("clubs/<slug:slug>/edit/", views.ClubEditView.as_view(), name="club_edit"),
    path(
        "clubs/<slug:slug>/membership-settings/",
        views.ClubMembershipSettingsView.as_view(),
        name="club_membership_settings",
    ),
    path(
        "clubs/<slug:slug>/link-payment/",
        views.ClubLinkPaymentAccountView.as_view(),
        name="club_link_payment_account",
    ),
    path(
        "clubs/<slug:slug>/paypal-credentials/",
        views.ClubPayPalCredentialsView.as_view(),
        name="club_paypal_credentials",
    ),
    path("clubs/<slug:slug>/email-settings/", views.ClubEmailSettingsView.as_view(), name="club_email_settings"),
    path("clubs/<slug:slug>/bap-settings/", views.ClubBapSettingsView.as_view(), name="club_bap_settings"),
    path(
        "clubs/<slug:slug>/bap-settings/category-overrides/save/",
        views.ClubBapCategoryOverrideSaveView.as_view(),
        name="club_bap_category_override_save",
    ),
    path(
        "clubs/<slug:slug>/bap-settings/category-overrides/<int:pk>/delete/",
        views.ClubBapCategoryOverrideDeleteView.as_view(),
        name="club_bap_category_override_delete",
    ),
    path(
        "clubs/<slug:slug>/bap-settings/genus-overrides/save/",
        views.ClubBapGenusOverrideSaveView.as_view(),
        name="club_bap_genus_override_save",
    ),
    path(
        "clubs/<slug:slug>/bap-settings/genus-overrides/<int:pk>/delete/",
        views.ClubBapGenusOverrideDeleteView.as_view(),
        name="club_bap_genus_override_delete",
    ),
    path("clubs/<slug:slug>/bap-admin/", views.ClubBapView.as_view(), name="club_bap"),
    path("clubs/<slug:slug>/bap-admin/lots/", views.ClubBapLotsView.as_view(), name="club_bap_lots"),
    path(
        "clubs/bap-admin/lots/<int:pk>/category/", views.ClubBapLotCategoryView.as_view(), name="club_bap_lot_category"
    ),
    path("clubs/<slug:slug>/bap-admin/import/", views.BapAwardCSVImportView.as_view(), name="club_bap_import"),
    path("clubs/<slug:slug>/admin/history/", views.ClubHistoryView.as_view(), name="club_history"),
    path("clubs/<slug:slug>/admin/stats/", views.ClubStatsView.as_view(), name="club_stats"),
    path("clubs/<slug:slug>/admin/map/", views.ClubMemberMapView.as_view(), name="club_member_map"),
    path(
        "clubs/<slug:slug>/member/<uuid:uuid>/contact/<str:level>/",
        views.SelfServeContactLinkView.as_view(),
        name="club_member_contact_pref",
    ),
    path(
        "clubs/<slug:slug>/admin/treasurer-report/",
        views.ClubTreasurerReportView.as_view(),
        name="club_treasurer_report",
    ),
    path(
        "clubs/<slug:slug>/admin/treasurer-report/export/",
        views.ClubTreasurerReportExportView.as_view(),
        name="club_treasurer_report_export",
    ),
    path(
        "clubs/<slug:slug>/admin/treasurer-report/add/",
        views.ClubMoneyCreateView.as_view(),
        name="club_money_add",
    ),
    path(
        "clubs/<slug:slug>/admin/treasurer-report/balance/",
        views.ClubMoneyBalanceView.as_view(),
        name="club_money_balance",
    ),
    # API key management (login-required UI)
    path("clubs/<slug:slug>/api-keys/", views.ClubAPIKeyListView.as_view(), name="club_api_keys"),
    path("clubs/<slug:slug>/api-keys/create/", views.ClubAPIKeyCreateView.as_view(), name="club_api_key_create"),
    path("clubs/<slug:slug>/api-keys/<int:pk>/", views.ClubAPIKeyDetailView.as_view(), name="club_api_key_detail"),
    path(
        "clubs/<slug:slug>/api-keys/<int:pk>/revoke/", views.ClubAPIKeyRevokeView.as_view(), name="club_api_key_revoke"
    ),
    path(
        "clubs/<slug:slug>/api-keys/<int:pk>/mappings/add/",
        views.ClubAPIKeyFieldMapCreateView.as_view(),
        name="club_api_key_mapping_add",
    ),
    path(
        "clubs/<slug:slug>/api-keys/<int:pk>/mappings/<int:map_pk>/delete/",
        views.ClubAPIKeyFieldMapDeleteView.as_view(),
        name="club_api_key_mapping_delete",
    ),
    path("clubs/<slug:slug>/admin/import/", views.ClubMemberCSVImportView.as_view(), name="club_member_import"),
    path(
        "clubs/<slug:slug>/admin/export/",
        views.ClubMemberCSVExportView.as_view(),
        name="club_member_export",
    ),
    path("api/clubmember/<int:pk>/", views.ClubMemberAdminView.as_view(), name="clubmember_admin"),
    path(
        "api/clubmember/<int:pk>/permissions/", views.ClubMemberPermissionsView.as_view(), name="clubmember_permissions"
    ),
    path("api/clubmember/<int:pk>/discord/", views.ClubMemberDiscordAdminView.as_view(), name="clubmember_discord"),
    path("api/clubmember/<int:pk>/renew/", views.ClubMemberRenewView.as_view(), name="club_member_renew"),
    path("clubs/<slug:slug>/admin/square-dues/", views.ClubSquareDuesView.as_view(), name="club_square_dues"),
    path(
        "api/clubmember/<int:pk>/membership-number/",
        views.ClubMembershipNumberView.as_view(),
        name="club_member_membership_number",
    ),
    path(
        "api/clubmember/<int:pk>/resend-card/",
        views.ClubMemberResendCardView.as_view(),
        name="club_member_resend_card",
    ),
    path(
        "api/clubmember/<int:pk>/apple-wallet.pkpass",
        views.ClubMemberAppleWalletPassView.as_view(),
        name="club_member_apple_wallet",
    ),
    path(
        "clubs/<slug:slug>/member/<uuid:uuid>/apple-wallet.pkpass",
        views.ClubMemberAppleWalletByUUIDView.as_view(),
        name="club_member_apple_wallet_by_uuid",
    ),
    path(
        "clubs/<slug:slug>/bap-embed/",
        views.BapEmbedView.as_view(),
        name="bap_embed",
    ),
    path(
        "clubs/<slug:slug>/events-embed/",
        views.ClubEventsEmbedView.as_view(),
        name="club_events_embed",
    ),
    path(
        "clubs/<slug:slug>/past-events-embed/",
        views.ClubPastEventsEmbedView.as_view(),
        name="club_past_events_embed",
    ),
    path(
        "clubs/<slug:slug>/announcements-embed/",
        views.ClubAnnouncementsEmbedView.as_view(),
        name="club_announcements_embed",
    ),
    path(
        "clubs/<slug:slug>/next-event-embed/",
        views.ClubNextEventEmbedView.as_view(),
        name="club_next_event_embed",
    ),
    path(
        "clubs/<slug:slug>/sponsors-embed/",
        views.ClubSponsorsEmbedView.as_view(),
        name="club_sponsors_embed",
    ),
    path(
        "clubs/<slug:slug>/auction-embed/",
        views.ClubAuctionEmbedView.as_view(),
        name="club_auction_embed",
    ),
    path(
        "clubs/<slug:slug>/announcements/",
        views.ClubAnnouncementsView.as_view(),
        name="club_announcements",
    ),
    path(
        "clubs/<slug:slug>/announcements/<uuid:uuid>/retract/",
        views.ClubAnnouncementRetractView.as_view(),
        name="club_announcement_retract",
    ),
    path(
        "clubs/<slug:slug>/website/",
        views.ClubWebsiteIntegrationView.as_view(),
        name="club_website_integration",
    ),
    path(
        "clubs/<slug:slug>/print-barcodes/",
        views.ClubBarcodeLabelsView.as_view(),
        name="club_barcode_labels",
    ),
    path(
        "clubs/<slug:slug>/print-barcodes/pdf/",
        views.ClubBarcodeLabelsViewPDF.as_view(),
        name="club_barcode_labels_pdf",
    ),
    path(
        "clubs/<slug:slug>/barcode/<int:value>/",
        views.ClubBarcodeView.as_view(),
        name="club_barcode",
    ),
    path(
        "clubs/<slug:slug>/barcode-png/<int:value>/",
        views.ClubBarcodePNGView.as_view(),
        name="club_barcode_png",
    ),
    path("api/clubmember/<int:pk>/delete/", views.ClubMemberDeleteView.as_view(), name="club_member_delete"),
    path(
        "api/clubmember/<int:pk>/permanent-delete/",
        views.ClubMemberPermanentDeleteView.as_view(),
        name="club_member_permanent_delete",
    ),
    path(
        "api/clubmember/<int:pk>/reactivate/",
        views.ClubMemberReactivateView.as_view(),
        name="club_member_reactivate",
    ),
    path(
        "api/clubmember/<int:pk>/confirm/<str:action>/",
        views.ClubMemberConfirmView.as_view(),
        name="club_member_confirm",
    ),
    path("api/clubmember/new/<slug:slug>/", views.ClubMemberCreateView.as_view(), name="clubmember_create"),
    path("api/bapaward/new/<slug:slug>/", views.BapAwardAdminView.as_view(), name="bapaward_create"),
    path("api/bapaward/<int:pk>/", views.BapAwardAdminView.as_view(), name="bapaward_admin"),
    path("api/bapaward/<int:pk>/delete/", views.BapAwardDeleteView.as_view(), name="bapaward_delete"),
    path("api/clubmember-validation/<slug:slug>/", views.ClubMemberValidation.as_view(), name="clubmember_validation"),
    path("clubs/<slug:slug>/admin/merge/<int:pk>/", views.ClubMemberMergeView.as_view(), name="club_member_merge"),
    path(
        "clubs/<slug:slug>/admin/member/<int:pk>/set-expiration/",
        views.ClubMemberRenewPageView.as_view(),
        name="club_member_renew_page",
    ),
    path("api/v1/clubs/<slug:slug>/members/", views.ClubMemberListCreateAPIView.as_view(), name="api_club_members"),
    path(
        "api/v1/clubs/<slug:slug>/members/renew/",
        views.ClubMemberRenewAPIView.as_view(),
        name="api_club_member_renew",
    ),
    path(
        "api/v1/clubs/<slug:slug>/members/<int:pk>/",
        views.ClubMemberDetailAPIView.as_view(),
        name="api_club_member_detail",
    ),
    path(
        "api/v1/clubs/<slug:slug>/members/<int:pk>/bap-awards/",
        views.ClubMemberBapAwardAPIView.as_view(),
        name="api_club_member_bap_awards",
    ),
    path(
        "api/v1/clubs/<slug:slug>/bap-lots/",
        views.ClubBapLotListAPIView.as_view(),
        name="api_club_bap_lots",
    ),
    path(
        "api/v1/clubs/<slug:slug>/auctions/",
        views.ClubAuctionListAPIView.as_view(),
        name="api_club_auctions",
    ),
    # <identifier> is an auction slug, or "current" or "latest", so a club's website can point at
    # one URL that never needs editing.
    path(
        "api/v1/clubs/<slug:slug>/auctions/<str:identifier>/",
        views.ClubAuctionDetailAPIView.as_view(),
        name="api_club_auction_detail",
    ),
    path(
        "api/v1/clubs/<slug:slug>/auctions/<str:identifier>/lots/",
        views.ClubAuctionLotListAPIView.as_view(),
        name="api_club_auction_lots",
    ),
    path(
        "api/v1/clubs/<slug:slug>/auctions/<str:identifier>/lots/<str:lot_number>/",
        views.ClubAuctionLotDetailAPIView.as_view(),
        name="api_club_auction_lot_detail",
    ),
    path(
        "api/v1/clubs/<slug:slug>/species-lookup/",
        views.ClubSpeciesLookupAPIView.as_view(),
        name="api_club_species_lookup",
    ),
    # <identifier> is a species id or a scientific name: a caller that matched free text has the
    # name, not the id.
    path(
        "api/v1/clubs/<slug:slug>/species-lookup/<str:identifier>/common-names/",
        views.ClubSpeciesCommonNameAPIView.as_view(),
        name="api_club_species_common_names",
    ),
    path("api/v1/email-routing/resolve/", views.InboundEmailRoutingView.as_view(), name="inbound_email_routing"),
    path(
        "api/v1/email-routing/donation/",
        donation_views.InboundDonationEmailView.as_view(),
        name="inbound_donation_email",
    ),
    # Donation tracking. The unsubscribe link goes to people with no account here, so it sits
    # outside the clubs/<slug>/ admin block, keyed on an unguessable uuid.
    path(
        "donations/unsubscribe/<uuid:uuid>/",
        donation_views.DonationUnsubscribeView.as_view(),
        name="donation_unsubscribe",
    ),
    path(
        "clubs/<slug:slug>/donations/",
        donation_views.ClubDonationVendorsView.as_view(),
        name="club_donation_vendors",
    ),
    path(
        "clubs/<slug:slug>/donations/settings/",
        donation_views.ClubDonationSettingsView.as_view(),
        name="club_donation_settings",
    ),
    path(
        "clubs/<slug:slug>/donations/add/",
        donation_views.DonationVendorPanelView.as_view(),
        name="club_donation_vendor_create",
    ),
    path(
        "clubs/<slug:slug>/donations/import/",
        donation_views.DonationVendorImportView.as_view(),
        name="club_donation_vendor_import",
    ),
    path(
        "donations/vendor/<int:pk>/",
        donation_views.DonationVendorPanelView.as_view(),
        name="club_donation_vendor",
    ),
    path(
        "donations/vendor/<int:pk>/delete/",
        donation_views.DonationVendorDeleteView.as_view(),
        name="club_donation_vendor_delete",
    ),
    path(
        "donations/email/<int:pk>/",
        donation_views.DonationEmailPreviewView.as_view(),
        name="club_donation_email",
    ),
    # Discord integration
    path("discord/interactions/", views.DiscordInteractionsView.as_view(), name="discord_interactions"),
    path("clubs/<slug:slug>/discord/", views.ClubDiscordConfigView.as_view(), name="club_discord_config"),
    path(
        "clubs/<slug:slug>/discord/fetch-roles/",
        views.ClubDiscordFetchRolesView.as_view(),
        name="club_discord_fetch_roles",
    ),
    path(
        "clubs/<slug:slug>/discord/roles/<int:pk>/edit/",
        views.ClubDiscordEditRoleView.as_view(),
        name="club_discord_edit_role",
    ),
    path(
        "clubs/<slug:slug>/discord/set-default-role/<int:pk>/",
        views.ClubDiscordSetDefaultRoleView.as_view(),
        name="club_discord_set_default_role",
    ),
    path(
        "clubs/<slug:slug>/discord/send-join-message/",
        views.ClubDiscordSendJoinMessageView.as_view(),
        name="club_discord_send_join_message",
    ),
]
