from django.conf import settings


def price(amount):
    return f"{amount // 100:,}" + (f".{amount % 100:02}" if amount % 100 else "")


def site(request):
    lang = getattr(request, "LANGUAGE_CODE", "en")
    return {
        "lang": lang, "th": lang == "th", "support_email": settings.SUPPORT_EMAIL,
        "trial_days": settings.TRIAL_DAYS, "device_limit": settings.DEVICE_LIMIT,
        "price_usd": "$" + price(settings.PRICE_USD_CENTS),
        "monthly_cents": settings.PRICE_USD_CENTS,
        "checkout_paused": settings.CHECKOUT_PAUSED,
        "profile_examples": (1, 5, 10, 25, 50),
        "daily_cents": round(settings.PRICE_USD_CENTS * 12 / 365),
    }
