from django import forms
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import (
    Ballot,
    CandidacyBlock,
    ElectionResultCache,
    ElectoralDistrict,
    Office,
    Party,
    VoterProfile,
)
from .services.blocks import apply_block_transition, snapshot_block
from .services.candidate_requests import approve_voter_profile

User = get_user_model()


class VoterProfileInline(admin.StackedInline):
    model = VoterProfile
    can_delete = False
    fk_name = "user"
    raw_id_fields = ("territorial_unit",)
    fields = ("second_name", "birth_date", "territorial_unit")


class UserWithProfileAdmin(BaseUserAdmin):
    inlines = (VoterProfileInline,)
    list_display = ("email", "first_name", "last_name", "second_name_display", "is_staff", "is_active")
    search_fields = (
        "first_name",
        "last_name",
        "email",
        "voter_profile__second_name",
    )
    ordering = ("pk",)
    # Username jest tylko wewnętrzne (u{id}) — logowanie po email.
    fieldsets = (
        (None, {"fields": ("password",)}),
        (_("Dane osobowe"), {"fields": ("first_name", "last_name", "email")}),
        (
            _("Uprawnienia"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (_("Ważne daty"), {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "first_name", "last_name", "password1", "password2"),
                "description": (
                    "Po utworzeniu uzupełnij drugie imię i jednostkę w profilu wyborcy. "
                    "Logowanie po email."
                ),
            },
        ),
    )

    @admin.display(description="Drugie imię")
    def second_name_display(self, obj):
        try:
            return obj.voter_profile.second_name or "—"
        except VoterProfile.DoesNotExist:
            return "—"

    def save_model(self, request, obj, form, change):
        import uuid

        creating = obj.pk is None
        if creating and not obj.username:
            obj.username = f"_tmp_{uuid.uuid4().hex[:12]}"
        super().save_model(request, obj, form, change)
        desired = f"u{obj.pk}"
        if obj.username != desired:
            obj.username = desired
            obj.save(update_fields=["username"])


admin.site.unregister(User)
admin.site.register(User, UserWithProfileAdmin)


@admin.register(Party)
class PartyAdmin(admin.ModelAdmin):
    list_display = ("name", "abbreviation", "is_active", "display_order")
    list_filter = ("is_active",)
    search_fields = ("name", "slug", "abbreviation")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Office)
class OfficeAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "min_age",
        "candidacy_level",
        "results_visibility_level",
        "is_open",
        "display_order",
    )
    list_filter = ("is_open", "candidacy_level", "results_visibility_level")
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    autocomplete_fields = ("candidacy_level", "results_visibility_level")


@admin.register(ElectoralDistrict)
class ElectoralDistrictAdmin(admin.ModelAdmin):
    list_display = ("name", "office", "seats_count", "display_order")
    list_filter = ("office",)
    search_fields = ("name", "slug", "office__name")
    prepopulated_fields = {"slug": ("name",)}
    filter_horizontal = ("territorial_units",)


@admin.register(Ballot)
class BallotAdmin(admin.ModelAdmin):
    list_display = ("user", "district", "is_voided", "void_reason", "updated_at")
    list_filter = ("is_voided", "district__office", "void_reason")
    search_fields = (
        "user__first_name",
        "user__last_name",
        "user__email",
        "district__name",
    )
    raw_id_fields = ("user", "district")
    readonly_fields = ("created_at", "updated_at", "voided_at")


@admin.register(VoterProfile)
class VoterProfileAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "second_name",
        "territorial_unit",
        "birth_date",
        "is_approved",
        "requested_by",
    )
    list_filter = ("is_approved", "territorial_unit__kind")
    search_fields = (
        "second_name",
        "user__first_name",
        "user__last_name",
        "user__email",
        "request_note",
    )
    raw_id_fields = ("user", "territorial_unit", "requested_by", "approved_by")
    readonly_fields = ("approved_at",)
    actions = ("approve_selected",)

    @admin.action(description="Zatwierdź zaznaczone profile")
    def approve_selected(self, request, queryset):
        done = 0
        for profile in queryset.filter(is_approved=False):
            approve_voter_profile(profile, reviewer=request.user)
            done += 1
        self.message_user(request, f"Zatwierdzono {done} profili.")


class CandidacyBlockForm(forms.ModelForm):
    class Meta:
        model = CandidacyBlock
        fields = ("user", "kind", "office", "districts", "reason", "is_active")

    def clean(self):
        cleaned = super().clean()
        kind = cleaned.get("kind")
        office = cleaned.get("office")
        districts = cleaned.get("districts")
        user = cleaned.get("user")
        if kind == CandidacyBlock.Kind.ALL:
            if office is not None:
                self.add_error(
                    "office",
                    "Przy blokadzie wszystkich wyborów zostaw organ pusty.",
                )
            if districts:
                self.add_error(
                    "districts",
                    "Przy blokadzie wszystkich wyborów nie wybieraj okręgów.",
                )
        elif kind == CandidacyBlock.Kind.OFFICE:
            if office is None:
                self.add_error("office", "Wybierz organ.")
            if districts:
                self.add_error(
                    "districts",
                    "Przy blokadzie organu nie wybieraj okręgów. "
                    "Organ obejmuje wszystkie jego wybory.",
                )
        elif kind == CandidacyBlock.Kind.ELECTIONS:
            if office is not None:
                self.add_error(
                    "office",
                    "Przy blokadzie konkretnych wyborów zostaw organ pusty.",
                )
            if not districts:
                self.add_error("districts", "Wybierz co najmniej jeden okręg.")

        if user and kind and cleaned.get("is_active") and not self.errors:
            self._reject_duplicate(user, kind, office, districts)
        return cleaned

    def _reject_duplicate(self, user, kind, office, districts) -> None:
        qs = CandidacyBlock.objects.filter(user=user, is_active=True, kind=kind)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if kind == CandidacyBlock.Kind.ALL and qs.exists():
            self.add_error(
                "kind",
                "Ta osoba ma już aktywną blokadę wszystkich wyborów.",
            )
        elif kind == CandidacyBlock.Kind.OFFICE and office is not None:
            if qs.filter(office=office).exists():
                self.add_error("office", "Ta osoba jest już zablokowana w tym organie.")
        elif kind == CandidacyBlock.Kind.ELECTIONS and districts:
            overlap = qs.filter(districts__in=districts).distinct()
            if overlap.exists():
                self.add_error(
                    "districts",
                    "Część okręgów jest już objęta aktywną blokadą tej osoby.",
                )


@admin.register(CandidacyBlock)
class CandidacyBlockAdmin(admin.ModelAdmin):
    form = CandidacyBlockForm
    list_display = (
        "user",
        "kind",
        "scope_display",
        "is_active",
        "reason_short",
        "created_at",
    )
    list_filter = ("is_active", "kind", "office")
    search_fields = (
        "reason",
        "user__first_name",
        "user__last_name",
        "user__email",
        "office__name",
        "districts__name",
    )
    autocomplete_fields = ("user", "office", "districts")
    readonly_fields = ("created_by", "created_at", "lifted_by", "lifted_at")
    radio_fields = {"kind": admin.VERTICAL}
    actions = ("lift_selected",)
    fieldsets = (
        (None, {"fields": ("user", "kind", "reason", "is_active")}),
        (
            "Zakres",
            {
                "fields": ("office", "districts"),
                "description": (
                    "Konkretne wybory: wskaż okręgi i zostaw organ pusty. "
                    "Konkretny organ: wskaż urząd i zostaw okręgi puste. "
                    "Wszystkie wybory: oba pola puste. "
                    "Zapisane głosy nie są usuwane. Macierz okręgów, w których "
                    "ta osoba jest na kartach, jest liczona od nowa."
                ),
            },
        ),
        (
            "Historia",
            {"fields": ("created_by", "created_at", "lifted_by", "lifted_at")},
        ),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("user", "office", "created_by")
            .prefetch_related("districts")
            .distinct()
        )

    @admin.display(description="Zakres")
    def scope_display(self, obj: CandidacyBlock) -> str:
        if obj.kind == CandidacyBlock.Kind.ALL:
            return "wszystkie wybory"
        if obj.kind == CandidacyBlock.Kind.OFFICE:
            return obj.office.name if obj.office_id else "organ"
        names = [district.name for district in obj.districts.all()]
        if not names:
            return "wybory"
        if len(names) <= 3:
            return ", ".join(names)
        return f"{', '.join(names[:3])} (+{len(names) - 3})"

    @admin.display(description="Powód")
    def reason_short(self, obj: CandidacyBlock) -> str:
        text = (obj.reason or "").strip()
        if len(text) <= 80:
            return text
        return text[:77] + "…"

    def save_model(self, request, obj, form, change):
        if change:
            previous = CandidacyBlock.objects.get(pk=obj.pk)
            form._block_before = snapshot_block(previous)
            if previous.is_active and not obj.is_active:
                obj.lifted_at = timezone.now()
                obj.lifted_by = request.user
            elif obj.is_active and not previous.is_active:
                obj.lifted_at = None
                obj.lifted_by = None
        else:
            form._block_before = None
            if obj.created_by_id is None:
                obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        touched = apply_block_transition(
            getattr(form, "_block_before", None),
            snapshot_block(form.instance),
        )
        self._tell_about_recompute(request, form.instance, touched)

    def delete_model(self, request, obj):
        before = snapshot_block(obj)
        super().delete_model(request, obj)
        touched = apply_block_transition(before, None)
        self._tell_about_recompute(request, obj, touched, active=False)

    def delete_queryset(self, request, queryset):
        snaps = [snapshot_block(obj) for obj in queryset]
        super().delete_queryset(request, queryset)
        touched: set[int] = set()
        for snap in snaps:
            part = apply_block_transition(snap, None)
            if part:
                touched |= part
        if touched:
            self.message_user(
                request,
                f"Macierz jest przeliczana w {len(touched)} okręgach. "
                "Zapisane głosy nie są ruszane.",
            )

    @admin.action(description="Odblokuj zaznaczone i przelicz macierz")
    def lift_selected(self, request, queryset):
        touched: set[int] = set()
        lifted = 0
        for block in queryset.filter(is_active=True):
            before = snapshot_block(block)
            block.is_active = False
            block.lifted_at = timezone.now()
            block.lifted_by = request.user
            block.save(update_fields=["is_active", "lifted_at", "lifted_by"])
            part = apply_block_transition(before, snapshot_block(block))
            if part:
                touched |= part
            lifted += 1
        if not lifted:
            self.message_user(request, "Zaznaczone blokady są już zdjęte.")
            return
        if touched:
            self.message_user(
                request,
                f"Odblokowano {lifted}. Macierz jest przeliczana w {len(touched)} "
                "okręgach, jakby głosy z tymi osobami właśnie wróciły na karty.",
            )
        else:
            self.message_user(
                request,
                f"Odblokowano {lifted}. Na kartach nie było tych osób, "
                "więc macierz bez zmian.",
            )

    def _tell_about_recompute(
        self, request, block, touched: set[int] | None, *, active: bool | None = None
    ) -> None:
        if not touched:
            still_active = block.is_active if active is None else active
            if touched is not None and still_active:
                self.message_user(
                    request,
                    "Blokada obowiązuje. Ta osoba nie występuje na kartach "
                    "w objętych wyborach.",
                )
            return
        self.message_user(
            request,
            f"Macierz jest przeliczana w {len(touched)} okręgach. "
            "Zapisane głosy nie są ruszane.",
        )


@admin.register(ElectionResultCache)
class ElectionResultCacheAdmin(admin.ModelAdmin):
    list_display = (
        "district",
        "status",
        "ballot_count",
        "generation",
        "computed_generation",
        "is_stale",
        "computed_at",
        "updated_at",
    )
    list_filter = ("status", "is_stale")
    search_fields = ("district__name", "district__slug")
    readonly_fields = ("fingerprint", "computed_at", "updated_at", "payload")
