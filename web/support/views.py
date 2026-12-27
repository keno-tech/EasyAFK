from functools import partial

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from accounts.limits import address, limited
from operations.auth import staff_required

from .forms import ReplyForm, TicketForm
from .models import Ticket
from .notifications import notify


def _topics(request):
    if request.LANGUAGE_CODE == "th":
        return [
            ("setup", "การติดตั้งบน Windows"), ("license", "การเปิดใช้งานและเครื่องที่เชื่อมต่อ"),
            ("billing", "การชำระเงิน"), ("dashboard", "แดชบอร์ด"), ("other", "อื่น ๆ"),
        ]
    return Ticket.Topic.choices


def _inbox(request, staff):
    state = request.GET.get("state", Ticket.State.OPEN)
    if state not in Ticket.State.values:
        state = Ticket.State.OPEN
    if staff:
        sort = "updated_at" if state == Ticket.State.OPEN else "-updated_at"
        rows = Ticket.objects.filter(state=state).select_related("owner").order_by(sort, "pk")
    else:
        rows = Ticket.objects.filter(owner=request.user).order_by("-updated_at", "pk")
    page = Paginator(rows, 20).get_page(request.GET.get("page"))
    topics = dict(_topics(request))
    for ticket in page:
        ticket.topic_label = topics[ticket.topic]
    return render(request, "support/inbox.html", {
        "page": page, "staff": staff, "state": state, "states": Ticket.State.values,
    })


@login_required
@require_GET
def tickets(request):
    return _inbox(request, False)


@staff_required
@permission_required("support.change_ticket", raise_exception=True)
@require_GET
def queue(request):
    return _inbox(request, True)


def _invalid(form):
    if any(form.has_error(field, "private") for field in form.fields):
        return "private"
    return "invalid"


@login_required
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("subject", "body")
def new(request):
    context = {"topics": _topics(request)}
    if request.method == "GET" and request.GET.get("request") == "deletion":
        th = request.LANGUAGE_CODE == "th"
        context["draft"] = {
            "topic": "other", "subject": "คำขอลบข้อมูลบัญชี" if th else "Account deletion request",
            "body": "กรุณาตรวจสอบคำขอลบบัญชี EasyAFK ของฉันและแจ้งขั้นตอนต่อไป" if th
                    else "Please review my request to delete my EasyAFK account and let me know the next steps.",
        }
    if request.method == "POST":
        form = TicketForm(request.POST)
        valid = form.is_valid()
        if limited("ticket-ip", address(request), 20, 3600) or limited("ticket-open", request.user.pk, 5, 3600):
            issue = "limit"
        elif not valid or request.FILES:
            issue = _invalid(form)
        else:
            with transaction.atomic():
                ticket = Ticket.objects.create(
                    owner=request.user, language=request.LANGUAGE_CODE,
                    subject=form.cleaned_data["subject"], topic=form.cleaned_data["topic"],
                )
                ticket.entries.create(author=request.user, body=form.cleaned_data["body"])
                transaction.on_commit(partial(notify, ticket, by_staff=False))
            messages.success(request, "ส่งคำขอแล้ว" if request.LANGUAGE_CODE == "th" else "Ticket submitted.")
            return redirect("support:ticket", pk=ticket.pk)
        # Never echo a rejected field, even when a different field was valid.
        context.update(issue=issue, draft=form.cleaned_data)
        return render(request, "support/new.html", context, status=429 if issue == "limit" else 400)
    return render(request, "support/new.html", context)


def _thread(request, ticket, staff, issue="", status=200, draft=None):
    pages = Paginator(ticket.entries.order_by("pk"), 20)
    page = pages.get_page(request.GET.get("page", pages.num_pages))
    return render(request, "support/thread.html", {
        "ticket": ticket, "topic": dict(_topics(request))[ticket.topic], "page": page,
        "staff": staff, "issue": issue, "draft": draft,
    }, status=status)


def _conversation(request, pk, staff):
    scope = Ticket.objects.all() if staff else Ticket.objects.filter(owner=request.user)
    if request.method == "GET":
        return _thread(request, get_object_or_404(scope, pk=pk), staff)

    with transaction.atomic():
        # Serialize close and reply so a stale tab cannot append to a closed ticket.
        ticket = get_object_or_404(scope.select_for_update(), pk=pk)
        if ticket.state == Ticket.State.CLOSED:
            return _thread(request, ticket, staff, "closed", 409)
        action = request.POST.get("action")
        if action not in ("reply", "close") or request.FILES:
            return HttpResponseBadRequest()
        if limited("ticket-staff" if staff else "ticket-update", request.user.pk, 60 if staff else 15):
            form = ReplyForm(request.POST)
            draft = form.cleaned_data if action == "reply" and form.is_valid() else None
            return _thread(request, ticket, staff, "limit", 429, draft)
        if action == "close":
            ticket.state = Ticket.State.CLOSED
        else:
            form = ReplyForm(request.POST)
            if not form.is_valid():
                return _thread(request, ticket, staff, _invalid(form), 400)
            ticket.entries.create(author=request.user, by_staff=staff, body=form.cleaned_data["body"])
            ticket.state = Ticket.State.ANSWERED if staff else Ticket.State.OPEN
        ticket.save(update_fields=["state", "updated_at"])
        if staff or action == "reply":
            transaction.on_commit(partial(notify, ticket, by_staff=staff))
    return redirect("support:staff_ticket" if staff else "support:ticket", pk=pk)


@login_required
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("body")
def ticket(request, pk):
    return _conversation(request, pk, False)


@staff_required
@permission_required("support.change_ticket", raise_exception=True)
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("body")
def staff_ticket(request, pk):
    return _conversation(request, pk, True)
