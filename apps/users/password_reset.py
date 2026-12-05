"""Widoki resetu hasła (email)."""

from django.conf import settings
from django.contrib.auth.views import (
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.urls import reverse_lazy

from users.forms import EmailPasswordResetForm, EmailSetPasswordForm


class BePasswordResetView(PasswordResetView):
    template_name = "registration/password_reset_form.html"
    email_template_name = "registration/password_reset_email.txt"
    subject_template_name = "registration/password_reset_subject.txt"
    form_class = EmailPasswordResetForm
    success_url = reverse_lazy("password_reset_done")
    extra_email_context = {"site_name": settings.SITE_NAME}

    def form_valid(self, form):
        # Użyj DEFAULT_FROM_EMAIL z settings (domena akceptowana przez Postfix).
        self.from_email = settings.DEFAULT_FROM_EMAIL
        return super().form_valid(form)


class BePasswordResetDoneView(PasswordResetDoneView):
    template_name = "registration/password_reset_done.html"


class BePasswordResetConfirmView(PasswordResetConfirmView):
    template_name = "registration/password_reset_confirm.html"
    form_class = EmailSetPasswordForm
    success_url = reverse_lazy("password_reset_complete")


class BePasswordResetCompleteView(PasswordResetCompleteView):
    template_name = "registration/password_reset_complete.html"
