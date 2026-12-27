from django.urls import path

from . import auth, views


app_name = "operations"
urlpatterns = [
    path("login/", auth.sign_in, name="login"),
    path("login/verify/", auth.verify, name="verify"),
    path("logout/", auth.sign_out, name="logout"),
    path("", views.index, name="index"),
    path("customers/<int:pk>/", views.customer, name="customer"),
    path("customers/<int:pk>/<str:action>/", views.review, name="review"),
    path("customers/<int:pk>/unlink/<int:device_id>/", views.review,
         {"action": "unlink"}, name="unlink"),
    path("audit/", views.audit, name="audit"),
]
