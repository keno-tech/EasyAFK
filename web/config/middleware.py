from django.conf import settings
from django.utils.cache import add_never_cache_headers


def safety(get_response):
    def process(request):
        response = get_response(request)
        add_never_cache_headers(response)
        response["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "img-src 'self' data:; form-action 'self' https://checkout.stripe.com https://billing.stripe.com"
        )
        response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if not settings.PUBLIC_STOREFRONT or request.path.startswith(
            ("/account/", "/ops/", "/login/", "/api/", "/billing/", "/help/tickets/", "/help/new/", "/help/staff/")
        ):
            response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    return process
