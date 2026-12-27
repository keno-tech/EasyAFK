import logging
from smtplib import SMTPException

from django.conf import settings
from django.core.mail import send_mail
from django.urls import reverse

from .models import Ticket

logger = logging.getLogger(__name__)


def notify(ticket, *, by_staff):
    """After commit, send only the ticket URL and a fixed notification."""
    if by_staff:
        recipient = ticket.owner.email
        route = "support:ticket"
        if ticket.language == "th":
            title = "ฝ่ายสนับสนุนปิดคำขอแล้ว" if ticket.state == Ticket.State.CLOSED else "ฝ่ายสนับสนุนตอบกลับแล้ว"
            prompt = "เข้าสู่ระบบเพื่ออ่านคำขอของคุณ"
        else:
            title = "Support closed your ticket" if ticket.state == Ticket.State.CLOSED else "Support replied to your ticket"
            prompt = "Sign in to read your ticket."
    else:
        recipient = settings.SUPPORT_EMAIL
        route = "support:staff_ticket"
        title = "A ticket needs a reply"
        prompt = "Sign in to the staff portal to review the ticket."

    url = settings.SITE_URL + reverse(route, args=[ticket.pk])
    try:
        if send_mail(f"EasyAFK Pro · {title}", f"{prompt}\n\n{url}", settings.DEFAULT_FROM_EMAIL, [recipient]):
            return
    except (OSError, SMTPException, ValueError):
        pass
    logger.warning("Support notification could not be delivered for ticket %s", ticket.reference)
