"""SOAP 入口视图：把 Django 请求桥接到 spyne 的 WSGI 应用。

- `POST /api/v1/association/soap` 处理 SOAP 调用；
- `GET  /api/v1/association/soap?wsdl` 返回 WSDL（spyne 自带）。
"""

from __future__ import annotations

import io

from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt

from apps.compat.service import wsgi_application


def _build_environ(request) -> dict:
    environ = dict(request.META)
    body = request.body
    environ.update(
        {
            "REQUEST_METHOD": request.method,
            "SCRIPT_NAME": "",
            "PATH_INFO": request.path,
            "QUERY_STRING": request.META.get("QUERY_STRING", ""),
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": request.scheme,
            "wsgi.input": io.BytesIO(body),
            "wsgi.errors": io.StringIO(),
            "wsgi.multithread": False,
            "wsgi.multiprocess": True,
            "wsgi.run_once": False,
        }
    )
    return environ


@csrf_exempt  # 老系统/单位端调用不带 CSRF token
def soap_endpoint(request):
    status_holder: dict = {}

    def start_response(status, headers, exc_info=None):
        status_holder["status"] = status
        status_holder["headers"] = headers

    body = b"".join(wsgi_application(_build_environ(request), start_response))
    headers = dict(status_holder.get("headers", []))
    response = HttpResponse(
        body,
        status=int(status_holder.get("status", "500").split()[0]),
        content_type=headers.get("Content-Type", "text/xml; charset=utf-8"),
    )
    for key in ("Content-Length",):
        headers.pop(key, None)
    for key, value in headers.items():
        response[key] = value
    return response
