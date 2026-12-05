"""Rejestracja i logowanie kontem Google (django-allauth)."""

from __future__ import annotations

from django.http import HttpRequest

from allauth.account.models import EmailAddress
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.socialaccount.models import SocialLogin

from elections.models import VoterProfile


def verified_provider_email(sociallogin: SocialLogin) -> str:
    for address in sociallogin.email_addresses:
        if address.verified and address.email:
            return address.email.strip().lower()
    return ""


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    """Konto Google dostaje ten sam profil wyborcy co rejestracja emailem.

    Login po emailu (`u{id}`) zostaje wewnętrzny. Zweryfikowany adres Google
    łączy się z istniejącym kontem. Hasło zostaje, jeśli konto było już
    aktywne; przy niedokończonej rejestracji allauth je czyści, bo email
    nie był wcześniej potwierdzony.
    """

    def populate_user(self, request: HttpRequest, sociallogin: SocialLogin, data):
        user = super().populate_user(request, sociallogin, data)
        email = (user.email or "").strip().lower()
        user.email = email
        for address in sociallogin.email_addresses:
            if address.email:
                address.email = address.email.strip().lower()
        return user

    def save_user(self, request: HttpRequest, sociallogin: SocialLogin, form=None):
        user = super().save_user(request, sociallogin, form)
        _assign_internal_username(user)
        VoterProfile.objects.get_or_create(user=user, defaults={"is_approved": False})
        return user

    def pre_social_login(self, request: HttpRequest, sociallogin: SocialLogin) -> None:
        user = sociallogin.user
        if user is None or not getattr(user, "pk", None):
            return
        email = verified_provider_email(sociallogin)
        if not email:
            return
        if user.is_active:
            _ensure_verified_email(user, email)
        else:
            user.is_active = True
            user.save(update_fields=["is_active"])
        _assign_internal_username(user)
        VoterProfile.objects.get_or_create(user=user, defaults={"is_approved": False})


def _assign_internal_username(user) -> None:
    desired = f"u{user.pk}"
    if user.username != desired:
        user.username = desired
        user.save(update_fields=["username"])


def _ensure_verified_email(user, email: str) -> None:
    address = EmailAddress.objects.filter(email__iexact=email).first()
    if address is not None and address.user_id != user.pk:
        return
    if address is None:
        EmailAddress.objects.create(
            user=user,
            email=email,
            verified=True,
            primary=True,
        )
        return
    if not address.verified or not address.primary:
        address.verified = True
        address.primary = True
        address.save(update_fields=["verified", "primary"])
