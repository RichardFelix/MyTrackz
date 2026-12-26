# https://docs.djangoproject.com/en/stable/ref/templates/api/#writing-your-own-context-processors

from django.conf import settings
from django.templatetags.static import static

from app.models import MediaTypes, Sources, Status, UserMessage


def export_vars(request):  # noqa: ARG001
    """Export variables to templates."""
    return {
        "REGISTRATION": settings.REGISTRATION,
        "REDIRECT_LOGIN_TO_SSO": settings.REDIRECT_LOGIN_TO_SSO,
        "IMG_NONE": settings.IMG_NONE,
        "IMG_PLACEHOLDER": static("img/no-image.svg"),
        "TRACK_TIME": settings.TRACK_TIME,
    }


def media_enums(request):  # noqa: ARG001
    """Export media enums to templates."""
    return {
        "MediaTypes": MediaTypes,
        "Sources": Sources,
        "Status": Status,
    }


def unread_notifications(request):
    """Return how many saved notifications the user has not read yet."""
    if not request.user.is_authenticated:
        return {"unread_notification_count": 0}

    return {
        "unread_notification_count": UserMessage.objects.filter(
            user=request.user,
            shown_at__isnull=True,
        ).count(),
    }
