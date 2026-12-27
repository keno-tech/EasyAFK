import re

from django import forms

from .models import Ticket

# A backstop for accidental pastes. Never put rejected input in validation messages.
_SECRET = re.compile(
    r"EAFK-[A-Z0-9]{5}|\.ROBLOSECURITY|WARNING:-DO-NOT-SHARE-THIS|"
    r"Bearer\s+\S+|(?:password|รหัสผ่าน|cookie|token|authorization)\s*[:=]\s*\S+|"
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])|"
    r"(?<!\d)\d{8}(?!\d)|(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)",
    re.IGNORECASE | re.ASCII,
)


def safe_text(value):
    if _SECRET.search(value):
        raise forms.ValidationError("Remove sensitive information.", code="private")


class ReplyForm(forms.Form):
    body = forms.CharField(max_length=3000, validators=[safe_text])

    def clean_body(self):
        return self.cleaned_data["body"].replace("\r\n", "\n").replace("\r", "\n")


class TicketForm(ReplyForm):
    topic = forms.ChoiceField(choices=Ticket.Topic.choices)
    subject = forms.CharField(max_length=120, validators=[safe_text])

    def clean_subject(self):
        return " ".join(self.cleaned_data["subject"].split())
