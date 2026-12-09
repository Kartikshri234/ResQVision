from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie


def health(request):
    """Lightweight healthcheck endpoint for PaaS routers and load balancers."""
    return JsonResponse({"status": "ok"})


@ensure_csrf_cookie
def index(request):
    """Serves the single-page HTML/CSS/JS application (and sets the CSRF cookie the API calls need)."""
    return render(request, "web/index.html", {
        "demo": settings.DEBUG,
        "auth": request.user.is_authenticated,
    })
