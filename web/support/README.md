# EasyAFK Pro support

The site mounts `support.urls` at `/help/`. The public guide uses the site's English and Thai language setting. Search filters the guide locally without sending a request. The complete guide and ticket forms work without JavaScript.

## Tickets

- Signed-in customers can use `/help/new/` and `/help/tickets/` even after a subscription expires. Each customer can see and update only tickets they own.
- Staff sign in at `/ops/login/` with their dedicated password and email code. Both `operations.auth.staff_required` and `support.change_ticket` protect `/help/staff/` and every staff conversation. The operations roles `support` and `manager` include this permission.
- New tickets and customer replies go to **Awaiting support**, with the oldest pending update first. A staff reply moves the ticket to **Answered**. Either side can close a ticket. Closed threads remain readable and reject further writes. A new issue needs a new ticket.
- Subjects allow 120 characters, messages 3,000. Attachments are rejected. The form catches common accidental credential pastes and clears rejected fields. This cannot detect every secret. Never request passwords, session cookies, keys, sign-in codes, payment details, logs or dumps.
- The shared database limiter allows five creation attempts per user and twenty per IP each hour. Replies and closures share a ten-minute window of fifteen per customer or sixty per staff member. Windows are fixed. The existing accounts maintenance task clears expired counters.

## Delivery and data

Use the project's usual migrations and static collection. Configure `SUPPORT_EMAIL`, `SITE_URL`, `DEFAULT_FROM_EMAIL` and the site's mail backend. Ticket creation and customer replies notify the support address. Staff replies and closures notify the owner in the language used to open the ticket. Each email includes a sign-in-protected link and fixed text. The subject and message text stay out of email.

Delivery runs after the database commit and is best effort. SMTP failures log a warning with a short ticket reference. Check the queue even if email delivery is unavailable. Tickets store their owner, topic, language, timestamps, subject, state and plain-text conversation. Deleting a customer cascades to their tickets. Deleting a staff account clears the author reference while preserving the reply and its staff label.

## Isolated checks

From `web/`, run against SQLite with the Django test mail backend. The second test also needs Chrome and Playwright.

```powershell
$env:EASYAFK_ENV = "development"
$env:DATABASE_URL = "sqlite:///:memory:"
uv run python manage.py test support
uv run --with playwright python manage.py test support.browser_smoke
```

Keep the Windows instructions aligned with [the launcher guide](../../windows/README.md) and the shortcuts in [the dashboard guide](../../README.md#local-multi-client-dashboard).
