"""Language-specific campaign URLs and public discovery metadata."""
from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import translation
from django.utils.html import escape
from django.views.decorators.http import require_safe


@require_safe
def home(request, language=None):
    lang = language or request.LANGUAGE_CODE
    request.LANGUAGE_CODE = lang
    with translation.override(lang):
        response = render(request, "home.html", {"origin": settings.SITE_URL})
    response["Content-Language"] = lang
    if language and request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME) != lang:
        response.set_cookie(
            settings.LANGUAGE_COOKIE_NAME, lang, max_age=settings.LANGUAGE_COOKIE_AGE,
            path=settings.LANGUAGE_COOKIE_PATH, domain=settings.LANGUAGE_COOKIE_DOMAIN,
            secure=settings.LANGUAGE_COOKIE_SECURE, httponly=settings.LANGUAGE_COOKIE_HTTPONLY,
            samesite=settings.LANGUAGE_COOKIE_SAMESITE,
        )
    return response


@require_safe
def robots(request):
    if not settings.PUBLIC_STOREFRONT:
        return HttpResponse("User-agent: *\nDisallow: /\n", content_type="text/plain")
    paths = ("account/", "login/", "ops/", "billing/", "api/", "help/tickets/", "download/windows/",
             "download/source/", "help/staff/", "help/new/", "health/")
    rules = "".join(f"Disallow: /{path}\n" for path in paths)
    return HttpResponse(f"User-agent: *\n{rules}Sitemap: {settings.SITE_URL}/sitemap.xml\n",
                        content_type="text/plain")


@require_safe
def sitemap(request):
    origin = escape(settings.SITE_URL)
    urls = "".join(f"<url><loc>{origin}/{lang}/</loc></url>" for lang, _ in settings.LANGUAGES)
    return HttpResponse('<?xml version="1.0" encoding="UTF-8"?>\n'
                        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
                        content_type="application/xml")
