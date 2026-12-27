from django.conf import settings
from django.contrib.auth.views import LogoutView
from django.urls import include, path
from django.views.generic import TemplateView
from django.views.i18n import set_language

from accounts import api, customer_billing, security, signin, storefront, updates, views

urlpatterns = [
    path("", storefront.home),
    path("en/", storefront.home, {"language": "en"}),
    path("th/", storefront.home, {"language": "th"}),
    path("robots.txt", storefront.robots),
    path("sitemap.xml", storefront.sitemap),
    path("language/", set_language),
    path("health/", views.health),
    path("login/", signin.sign_in),
    path("login/verify/", signin.verify),
    path("logout/", LogoutView.as_view()),
    path("account/", views.account),
    path("account/billing/", customer_billing.billing),
    path("account/billing/invoices/", customer_billing.invoices),
    path("account/billing/sync/", customer_billing.sync),
    path("account/security/", security.security),
    path("account/security/sign-out/", security.sign_out_others),
    path("account/security/export/", security.export),
    path("account/security/clear/", security.clear_backup),
    path("account/confirm/", security.confirm),
    path("account/status/", views.status),
    path("account/key/", views.show_key),
    path("account/rotate/", views.rotate_key),
    path("account/device/<int:pk>/", views.device),
    path("billing/", include("billing.urls")),
    path("ops/", include("operations.urls")),
    path("help/", include("support.urls")),
    path("api/v1/preferences/", include("preferences.urls")),
    path("api/v1/updates/", updates.check),
    path("download/", views.download),
    path("download/<slug:variant>/", views.package),
    path("terms/", TemplateView.as_view(template_name="terms.html")),
    path("privacy/", TemplateView.as_view(template_name="privacy.html")),
    path("api/v1/activate/", api.activate),
    path("api/v1/verify/", api.device_access),
    path("api/v1/deactivate/", api.device_access, {"deactivate": True}),
]

if settings.LOCAL_DEMO:
    # This module is never copied into the deployable image.
    from local_demo import preview, preview_billing
    urlpatterns.append(path("preview/", preview))
    urlpatterns.append(path("preview/billing/", preview_billing))
