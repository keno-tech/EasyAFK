from django.urls import path
from django.views.generic import TemplateView

from . import views

app_name = "support"
urlpatterns = [
    path("", TemplateView.as_view(template_name="support/home.html"), name="home"),
    path("new/", views.new, name="new"),
    path("tickets/", views.tickets, name="tickets"),
    path("tickets/<uuid:pk>/", views.ticket, name="ticket"),
    path("staff/", views.queue, name="queue"),
    path("staff/<uuid:pk>/", views.staff_ticket, name="staff_ticket"),
]
