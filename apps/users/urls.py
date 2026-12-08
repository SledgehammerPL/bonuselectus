from django.urls import path

from users import password_reset, views

urlpatterns = [
    path("register/", views.register, name="register"),
    path(
        "register/resend/",
        views.resend_verification,
        name="resend_verification",
    ),
    path(
        "register/verify/<uidb64>/<token>/",
        views.verify_email,
        name="verify_email",
    ),
    path(
        "password-reset/",
        password_reset.BePasswordResetView.as_view(),
        name="password_reset",
    ),
    path(
        "password-reset/done/",
        password_reset.BePasswordResetDoneView.as_view(),
        name="password_reset_done",
    ),
    path(
        "password-reset/<uidb64>/<token>/",
        password_reset.BePasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "password-reset/complete/",
        password_reset.BePasswordResetCompleteView.as_view(),
        name="password_reset_complete",
    ),
    path("settings/profile/", views.profile, name="profile"),
    path("settings/station/", views.change_station, name="change_station"),
    path(
        "settings/station/children/",
        views.station_unit_children,
        name="station_unit_children",
    ),
    path(
        "settings/station/stations/",
        views.station_unit_stations,
        name="station_unit_stations",
    ),
    path(
        "settings/station/preview/",
        views.preview_station_change_api,
        name="preview_station_change",
    ),
]
