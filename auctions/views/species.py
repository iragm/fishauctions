"""Adding species and common names, the superuser's cleanup queue, and each species' public page.

``/species/new/`` and ``/species/name/`` are open to auction runners; a non-superuser's row is
unapproved and scoped to them and their club. The gaps page approves, merges or rejects.
"""

import logging
import string

from dal import autocomplete
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import (
    Q,
)
from django.db.models.base import Model as Model
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import DetailView, TemplateView, View
from django.views.generic.edit import (
    CreateView,
    FormView,
)

from auctions import club_sites, species_admin, species_stats
from auctions.forms import (
    SpeciesAdminForm,
    SpeciesCommonNameForm,
)
from auctions.models import (
    Lot,
    Species,
    SpeciesNameRejection,
    SpeciesSearchCache,
    normalize_species_name,
)
from auctions.species_matching import (
    base_words,
    singularize,
    species_already_named,
    split_scientific_name,
    visible_species,
)
from auctions.species_matching import remember as remember_species

from .base import AdminOnlyViewMixin, AuctionAdminAnywhereViewMixin

logger = logging.getLogger(__name__)


class SpeciesAutocomplete(LoginRequiredMixin, autocomplete.Select2QuerySetView):
    """Search the whole species list by hand.

    ``?varieties=1`` includes strains, for the lot forms' "search all species" box (the way to a species
    the matcher missed). Without it, nominal species only, for the "strain of" field.
    """

    def get_queryset(self):
        # Same visibility as suggestions.
        queryset = visible_species(self.request.user)
        if self.request.GET.get("varieties") != "1":
            # Nominal only; hybrids pass parent__isnull but can't have strains.
            queryset = queryset.filter(parent__isnull=True, is_hybrid=False)
        if self.q:
            queryset = queryset.filter(
                Q(scientific_name__icontains=self.q)
                | Q(common_name__icontains=self.q)
                | Q(variety__icontains=self.q)
                | Q(common_names__name_normalized__icontains=normalize_species_name(self.q))
                | Q(synonyms__name_normalized__icontains=normalize_species_name(self.q))
            ).distinct()
        # Suggestions' ordering: freshwater and in-trade first (species_matching._rank). Each label reads
        # the recent renames (``Species.formerly_names``), so they come in two queries for the page.
        return (
            queryset.order_by("-freshwater", "trade_rank", "scientific_name")
            .select_related("parent")
            .prefetch_related("synonyms", "parent__synonyms")
        )

    def get_result_label(self, result):
        # Plain text: none of the select2 boxes on this endpoint set data-html, so select2 escapes it
        # itself, and an escaped label showed "Hybrid &#x27;Tibee&#x27;".
        return result.label_with_formerly


class SpeciesGapsView(AdminOnlyViewMixin, TemplateView):
    """Lot names that should have a species and don't, grouped by name, as a work queue. Every button on
    it is a function in :mod:`auctions.species_admin`, which ``/mcp/admin/`` proposes too.
    """

    template_name = "species_gaps.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["gaps"] = species_admin.needs_a_person()
        context["total_missing"] = species_admin.missing_lots().count()
        context["total_with_species"] = species_admin.lots_with_species().count()
        context["rejected"] = list(
            SpeciesSearchCache.objects.filter(species__isnull=True).order_by("-hits", "-createdon")[:25]
        )
        # Remembered wrong species: worse than a remembered "no", and shown nowhere else.
        context["mappings"] = list(
            SpeciesSearchCache.objects.filter(species__isnull=False)
            .select_related("species", "created_by")
            .order_by("-hits", "-createdon")[:50]
        )
        # Species admins added, visible only to them until approved here.
        context["pending"] = list(species_admin.pending_species()[:50])
        # Retired pairings, undoable only here (species_matching.record_choice), with the lots that retired them.
        context["rejections"] = list(SpeciesNameRejection.objects.select_related("species").order_by("-createdon")[:50])
        species_admin.attach_votes(context["mappings"] + context["rejections"])
        context["duplicates"] = species_admin.duplicate_pairs()
        context["species_total"] = Species.objects.count()
        context["species_added_here"] = Species.objects.filter(source="admin").count()
        return context


class SpeciesGapAssignView(AdminOnlyViewMixin, View):
    """The gaps page's "best guess" buttons: put one species on every lot with that name, and remember it.
    Acts at once; it is the superuser's own page."""

    def post(self, request):
        species = get_object_or_404(Species, pk=request.POST.get("species") or 0)
        name = (request.POST.get("lot_name") or "").strip()[:255]
        lots, _taught = species_admin.assign_name(name, species, user=request.user)
        plural = "" if lots == 1 else "s"
        messages.success(request, f"{species.label} set on {lots} lot{plural} called \u201c{name}\u201d.")
        return redirect("species_gaps")


class SpeciesGapNotASpeciesView(AdminOnlyViewMixin, View):
    """The gaps page's "Not a species" button: remember it for every spelling and stop asking."""

    def post(self, request):
        name = (request.POST.get("lot_name") or "").strip()[:255]
        names = species_admin.names_like(name) if name else []
        written = species_admin.remember_not_a_species(names, user=request.user)
        if written:
            messages.success(request, f"\u201c{name}\u201d is not a species.")
        else:
            messages.warning(request, f"The list already answers \u201c{name}\u201d, so nothing was remembered.")
        return redirect("species_gaps")


class SpeciesSearchCacheForgetView(AdminOnlyViewMixin, View):
    """Delete one remembered answer so the name is worked out again. The undo for
    :func:`species_matching.remember`.
    """

    def post(self, request, pk):
        name = species_admin.forget(get_object_or_404(SpeciesSearchCache, pk=pk))
        messages.success(request, f"Forgot the remembered answer for “{name}”.  It will be looked up again.")
        return redirect("species_gaps")


class SpeciesNameRejectionDeleteView(AdminOnlyViewMixin, View):
    """Let a retired pairing be matched again, usually because the rejections were about the lot names,
    not the species. The escape hatch for :func:`species_matching.record_choice`.

    The lots that took it off are overruled, so their votes go: left in place, the next lot to take it off
    would retire it again at once.
    """

    def post(self, request, pk):
        name, species = species_admin.allow_again(get_object_or_404(SpeciesNameRejection, pk=pk))
        messages.success(request, f"“{name}” may be matched to {species.label} again.")
        return redirect("species_gaps")


class SpeciesDuplicateDismissView(AdminOnlyViewMixin, View):
    """ "These two are not the same species." Clears the flag on both sides; some species really share a
    designated name.
    """

    def post(self, request, pk):
        species = get_object_or_404(Species, pk=pk)
        species_admin.dismiss_duplicate(species)
        messages.success(request, f"{species.label} is not a duplicate.")
        return redirect("species_gaps")


class SpeciesMergeView(AdminOnlyViewMixin, View):
    """Fold one species into another. Superusers only: irreversible, and which name the site keeps is the
    list maintainer's call. ``keep`` survives; the URL's pk is folded in.
    """

    def post(self, request, pk):
        duplicate = get_object_or_404(Species, pk=pk)
        keep = get_object_or_404(Species, pk=request.POST.get("keep") or 0)
        losing_label = duplicate.label
        moved, problem = species_admin.merge(keep, duplicate)
        if problem:
            messages.error(request, problem)
        else:
            messages.success(request, species_admin.merged_sentence(losing_label, keep, moved))
        return redirect("species_gaps")


class SpeciesApproveView(AdminOnlyViewMixin, View):
    """Approve a species for everyone. Also writes the lot-name mapping that ``remember()`` refused while
    it was unapproved.
    """

    def post(self, request, pk):
        species = get_object_or_404(Species, pk=pk)
        species_admin.approve(species)
        messages.success(request, f"{species.label} is now suggested for everyone.")
        return redirect("species_gaps")


#: Species one person may have waiting for review at once: enough for a club's odd fish, too few to
#: fill the review with junk.
MAX_PENDING_PER_USER = 10

_GENUS_CHARS = frozenset(string.ascii_letters)
_EPITHET_CHARS = _GENUS_CHARS | frozenset(".'-")


def _is_quick_name(typed):
    """Genus, then an epithet and an optional subspecies, ASCII letters (the epithets also ``.'-``), one
    space apart: ``typed`` has its whitespace collapsed already. No regex, which CodeQL flags on input.
    """
    words = typed.split(" ")
    return (
        2 <= len(words) <= 3
        and bool(words[0])
        and set(words[0]) <= _GENUS_CHARS
        and all(word and set(word) <= _EPITHET_CHARS for word in words[1:])
    )


class SpeciesQuickCreate(LoginRequiredMixin, View):
    """The full-page lot form's "Add": a scientific name the search can't find becomes a species.

    Visible only to its author (no club) until the weekly species review approves it or merges it into
    the species it was a typo of. The genus must already be on the list, and the epithet must not be a
    word of that genus' common names, or "cherry shrimp" and "Corydoras catfish" would become species.
    Answers ``{"id", "text"}`` for the picker, or ``{"error"}``.
    """

    def post(self, request, *args, **kwargs):
        typed = " ".join((request.POST.get("scientific_name") or "").split())[:200]
        if not _is_quick_name(typed):
            return JsonResponse({"error": "Type the genus and species, e.g. Ancistrus cirrhosus."}, status=400)
        genus, epithet = split_scientific_name(typed)
        existing = species_already_named(genus, epithet, user=request.user)
        if existing:
            return JsonResponse({"id": existing.pk, "text": existing.label})
        relatives = visible_species(request.user).filter(genus__iexact=genus, is_hybrid=False)
        relative = relatives.order_by("trade_rank").first()
        if relative is None:
            return JsonResponse({"error": f"{genus} isn't a genus on the list.  Check the spelling."}, status=400)
        words = set(base_words(epithet)) | {singularize(word) for word in base_words(epithet)}
        if not words or relatives.filter(common_name_normalized__iregex=rf"\b({'|'.join(words)})\b").exists():
            return JsonResponse({"error": f"Type the species' scientific name, e.g. {relative.label}."}, status=400)
        # select_for_update: two quick clicks mustn't both get under the cap.
        with transaction.atomic():
            User.objects.select_for_update().filter(pk=request.user.pk).first()
            if Species.objects.filter(added_by=request.user, approved=False).count() >= MAX_PENDING_PER_USER:
                return JsonResponse({"error": "You have plenty of species waiting for review already."}, status=400)
            existing = species_already_named(genus, epithet, user=request.user)
            if existing:
                return JsonResponse({"id": existing.pk, "text": existing.label})
            # Family, habitat and category from the genus. trade_rank is left alone: an unreviewed row
            # must not reorder the genus for everyone (recompute_trade_ranks runs on approval).
            species = Species.objects.create(
                genus=relative.genus,
                species=epithet,
                family=relative.family,
                order=relative.order,
                freshwater=relative.freshwater,
                brackish=relative.brackish,
                saltwater=relative.saltwater,
                category=relative.category,
                source="admin",
                added_by=request.user,
                approved=request.user.is_superuser,
            )
        return JsonResponse({"id": species.pk, "text": species.label})


def species_page_success_url(request):
    """Where to go after adding or naming a species: ``?next=`` wins for everyone (these open from the lot
    editor in a new tab). Host-checked.
    """
    following = request.GET.get("next") or request.POST.get("next") or ""
    if following and url_has_allowed_host_and_scheme(
        following, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return following
    if request.user.is_superuser:
        return reverse("species_gaps")
    return reverse("selling")


class LotNameSpeciesMixin:
    """The lots a ``?lot_name=`` refers to, shared by the add-species and name-species pages."""

    def _lot_name(self):
        return (self.request.GET.get("lot_name") or self.request.POST.get("lot_name") or "").strip()[:200]

    def _matching_lots(self):
        """The lots this name would be attached to, never ones that already have a species.

        Matched on the normalised name too, since many links carry only that. The ``icontains`` keeps it off
        a full scan with a wide net (words and singulars); the decision is the normalised comparison.
        """
        from auctions.species_matching import base_words, normalize, singularize

        name = self._lot_name()
        if not name:
            return Lot.objects.none()
        base = Lot.objects.filter(species__isnull=True, is_deleted=False, auction__use_scientific_name=True)
        # Non-superusers: only lots in auctions they administer.
        if not self.request.user.is_superuser:
            base = base.filter(auction__in=self.request.user.userdata.auctions_i_admin)
        normalized = normalize(name)
        words = sorted(base_words(name), key=len, reverse=True)[:3]
        if not normalized or not words:
            return base.filter(lot_name__iexact=name)
        narrowing = Q()
        for word in words:
            for form in {word, singularize(word)}:
                narrowing |= Q(lot_name__icontains=form)
        also = [
            pk
            for pk, lot_name in base.filter(narrowing).values_list("pk", "lot_name")
            if normalize(lot_name) == normalized
        ]
        return base.filter(Q(lot_name__iexact=name) | Q(pk__in=also))


class SpeciesCreateView(AuctionAdminAnywhereViewMixin, LotNameSpeciesMixin, CreateView):
    """Add a species or strain from the site, usually from the gaps page with ``?lot_name=``.

    Open to auction runners, for the check-in table. What they add is unapproved and visible only to
    them until a superuser approves it. Matching lots get the species.
    """

    model = Species
    form_class = SpeciesAdminForm
    template_name = "species_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["lot_name"] = self._lot_name()
        kwargs["lot_count"] = self._matching_lots().count()
        # The form stamps added_by and decides approved from this.
        kwargs["added_by"] = self.request.user
        return kwargs

    def get_initial(self):
        from auctions.species_matching import normalize

        initial = super().get_initial()
        name = self._lot_name()
        if name:
            # The lot name is the best guess at the common name.
            initial["common_name"] = name[:255]
            # A gap row already knows the scientific name; don't make anyone retype it.
            gap = SpeciesSearchCache.objects.filter(search_text=normalize(name), species__isnull=True).first()
            if gap and gap.is_a_gap:
                initial["scientific_name_input"] = gap.scientific_name
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        name = self._lot_name()
        context["lot_name"] = name
        context["title"] = f"Add a species for “{name}”" if name else "Add a species"
        # Who will see it; often None (UserData.only_club).
        context["club"] = self.request.user.userdata.only_club
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        species = self.object
        name = self._lot_name()
        attached = 0
        if name and form.cleaned_data.get("attach_to_lots"):
            # save(), not update(): it derives the category. Tens of rows.
            for lot in self._matching_lots()[:500]:
                lot.species = species
                lot.species_reviewed_on = timezone.now()
                lot.save()
                attached += 1
            # A no-op until approved; the name is learned when the species is.
            remember_species(name, species, source="user", user=self.request.user)
        messages.success(
            self.request,
            f"Added {species.label}."
            + (f"  Set it on {attached} lot{'' if attached == 1 else 's'} called “{name}”." if attached else ""),
        )
        if not species.approved:
            messages.info(
                self.request,
                f"{species.label} is yours for now: it will be suggested on your lots and nobody "
                "else's until a site admin approves it for everyone.",
            )
        return response

    def get_success_url(self):
        return species_page_success_url(self.request)


class SpeciesCommonNameCreateView(AuctionAdminAnywhereViewMixin, LotNameSpeciesMixin, FormView):
    """Add a common name to a species already on the list; the usual fix ("yellow lab" for *Labidochromis
    caeruleus*), instead of a duplicate species.

    Same access and scoping as adding a species. Deliberately doesn't write ``SpeciesSearchCache``: the
    name table is read first anyway, and the cache is global.
    """

    form_class = SpeciesCommonNameForm
    template_name = "species_name_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["lot_name"] = self._lot_name()
        kwargs["lot_count"] = self._matching_lots().count()
        kwargs["added_by"] = self.request.user
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        # ?species= preselects; scoped so a guessed id reveals nothing.
        wanted = self.request.GET.get("species") or ""
        if wanted.isdigit():
            initial["species"] = visible_species(self.request.user).filter(pk=int(wanted)).first()
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        name = self._lot_name()
        context["lot_name"] = name
        context["title"] = f"Name a species for \u201c{name}\u201d" if name else "Add a name to a species"
        # Who this name will answer for; often no club (UserData.only_club).
        context["club"] = self.request.user.userdata.only_club
        return context

    def form_valid(self, form):
        created = form.save()
        species = form.cleaned_data["species"]
        name = self._lot_name()
        attached = 0
        if name and form.cleaned_data.get("attach_to_lots"):
            # save(), not update(): it derives the category.
            for lot in self._matching_lots()[:500]:
                lot.species = species
                lot.species_reviewed_on = timezone.now()
                lot.save()
                attached += 1
        if created:
            written = ", ".join(f"\u201c{row.name}\u201d" for row in created)
            messages.success(
                self.request,
                f"{species.label} now answers to {written}."
                + (f"  Set it on {attached} lot{'' if attached == 1 else 's'}." if attached else ""),
            )
        else:
            messages.info(
                self.request,
                f"{species.label} already answered to {'that name' if len(form.cleaned_data['names']) == 1 else 'those names'}."
                + (f"  Set it on {attached} lot{'' if attached == 1 else 's'}." if attached else ""),
            )
        if any(not row.approved for row in created):
            messages.info(
                self.request,
                "That name is yours for now: it will be matched on your own lots and nobody "
                "else's until a site admin approves it for everyone.",
            )
        return redirect(species_page_success_url(self.request))


class SpeciesDetailView(DetailView):
    """One species' public page: its names, a photo from its lots, CARES, a price guide and what the site's
    sales say about it (:mod:`auctions.species_stats`). Open to anyone, linked only for superusers, and
    kept out of search results until it is linked (:data:`INDEXED`).
    """

    #: Whether search engines may index species pages. Off while nothing public links to them.
    INDEXED = False

    model = Species
    template_name = "species_detail.html"
    context_object_name = "species"

    def get_queryset(self):
        queryset = Species.objects.select_related("parent", "category")
        if self.request.user.is_superuser:
            return queryset
        # An unapproved row belongs to whoever added it until approved: not a public page yet.
        return queryset.filter(approved=True)

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        canonical = self.object.get_absolute_url()
        if request.path != canonical:
            # Only the address the species builds, never the request's query string: echoing that into a
            # redirect is an open-redirect pattern (CodeQL py/url-redirection), and nothing here reads it.
            return redirect(canonical, permanent=True)
        return self.render_to_response(self.get_context_data(object=self.object))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        species = self.object
        stats = species_stats.species_stats(species)
        names = []
        seen = {normalize_species_name(species.common_name)} if species.common_name else set()
        for name in species.common_names.filter(approved=True).order_by("-is_preferred", "name"):
            key = normalize_species_name(name.name)
            if key and key not in seen:
                seen.add(key)
                names.append(name.name)
        habitat = [
            word
            for word, flag in (
                ("freshwater", species.freshwater),
                ("brackish", species.brackish),
                ("saltwater", species.saltwater),
            )
            if flag
        ]
        name = species.full_scientific_name or species.common_name
        title = f"{species.common_name} ({name})" if species.common_name and name != species.common_name else name
        price = stats["price"]
        if price:
            description = (
                f"{title}: sold {stats['sold']} times in fish club auctions, usually for "
                f"{price['symbol']}{price['median']}."
            )
        elif stats["lots"]:
            description = f"{title}: listed {stats['lots']} times in fish club auctions."
        else:
            description = f"{title} in fish club auctions."
        context.update(
            {
                "stats": stats,
                "price_years": species_stats.PRICE_GUIDE_YEARS,
                "page_title": title,
                "meta_description": description,
                "other_names": names[:8],
                "formerly": species.formerly_line,
                "habitat": habitat,
                "varieties": species_stats.varieties_with_lots(species),
                "fishbase_url": (
                    f"https://www.fishbase.se/summary/{species.speccode}"
                    if species.source == "fishbase" and species.speccode
                    else ""
                ),
                "canonical_url": club_sites.canonical_main_url(self.request, species.get_absolute_url()),
                "indexable": self.INDEXED,
            }
        )
        return context
