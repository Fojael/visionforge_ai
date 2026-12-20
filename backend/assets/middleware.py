import re

from django.conf import settings
from django.http import HttpResponse


_ASSET_UPLOAD_PATH = re.compile(
    r"^/api/v1/projects/(?:[0-9A-Fa-f]{32}|"
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
    r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})/assets/?$"
)
class AssetUploadRequestLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.method == "POST"
            and _ASSET_UPLOAD_PATH.match(request.path_info)
        ):
            content_length = request.META.get("CONTENT_LENGTH")
            if content_length:
                try:
                    if int(content_length) > settings.VISIONFORGE_REQUEST_BODY_LIMIT_BYTES:
                        return HttpResponse(
                            "Upload request is too large.",
                            status=413,
                            content_type="text/plain",
                        )
                except (TypeError, ValueError):
                    return HttpResponse(
                        "Invalid upload request length.",
                        status=400,
                        content_type="text/plain",
                    )
        return self.get_response(request)
