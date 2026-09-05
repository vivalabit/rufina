"""Scrapling is the only network backend for direct employer requests.

HTTPX still builds requests and handles redirects, encodings and status errors
for the existing parsers. A client owns one Scrapling session per search. An
explicit test transport can replay fixtures without loading browser engines.
"""

from __future__ import annotations

import ssl
from contextlib import ExitStack
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any

import httpx
from curl_cffi.requests.exceptions import RequestException, Timeout


def _response(page: Any, request: httpx.Request) -> httpx.Response:
    # FetcherSession returns decompressed bytes (including original PDFs).
    # It manages its own cookie jar, including multiple Set-Cookie fields.
    headers = {
        k: v.encode("utf-8")
        for k, v in page.headers.items()
        if k.lower()
        not in {"content-encoding", "content-length", "transfer-encoding", "set-cookie"}
    }
    response = httpx.Response(
        int(page.status),
        headers=headers,
        content=b"" if request.method == "HEAD" else page.body,
        request=request,
    )
    response.scrapling = page
    return response


class ScraplingTransport(httpx.BaseTransport):
    """Carry all pages, JSON, XML and attachments over FetcherSession."""

    def __init__(self, verify: bool | ssl.SSLContext = True, *, defaults: bool = False) -> None:
        self._defaults = defaults
        self._verify = verify
        self._stack = ExitStack()
        self._lock = Lock()
        self._session = None

    def _start(self) -> Any:
        # Several readers enrich a list of job records concurrently.
        with self._lock:
            if self._session is None:
                from scrapling.fetchers import FetcherSession

                verify = self._verify
                if isinstance(verify, ssl.SSLContext):
                    # Preserve the extra public TLS intermediate used by CSL.
                    bundle = self._stack.enter_context(
                        NamedTemporaryFile(mode="w", suffix=".pem")  # noqa: SIM115
                    )
                    for der in verify.get_ca_certs(binary_form=True):
                        bundle.write(ssl.DER_cert_to_PEM_cert(der))
                    bundle.flush()
                    verify = bundle.name
                self._session = self._stack.enter_context(
                    FetcherSession(
                        **(
                            {}
                            if self._defaults
                            else {"impersonate": None, "stealthy_headers": False}
                        ),
                        follow_redirects=False,
                        verify=verify,
                        retries=2,
                        retry_delay=1,
                    )
                )
            return self._session

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method not in ("GET", "POST", "HEAD"):
            raise httpx.UnsupportedProtocol("Unsupported career request method", request=request)
        session = self._start()
        headers = {
            key: value
            for key, value in request.headers.items()
            if key not in {"host", "content-length", "connection", "accept-encoding"}
            and not (self._defaults and key in {"user-agent", "accept", "accept-language"})
        }
        args = {"headers": headers, "timeout": request.extensions.get("timeout", {}).get("read")}
        url = str(request.url)
        try:
            if request.method == "POST":
                page = session.post(url, data=request.read(), **args)
            else:
                # Scrapling has no HEAD method. The JOIN availability check
                # only uses status and redirect location, so discard its body.
                page = session.get(url, **args)
        except Timeout as exc:
            raise httpx.ReadTimeout(str(exc), request=request) from exc
        except RequestException as exc:
            raise httpx.NetworkError(str(exc), request=request) from exc
        return _response(page, request)

    def close(self) -> None:
        self._stack.close()


class ScraplingClient(httpx.Client):
    """Allow HTTPX request syntax without any fallback to HTTPX networking."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        defaults = kwargs.pop("scrapling_defaults", False)
        if kwargs.get("transport") is None:
            kwargs["transport"] = ScraplingTransport(kwargs.pop("verify", True), defaults=defaults)
        super().__init__(*args, **kwargs)

    def dynamic(self, url: str, **options: Any) -> httpx.Response:
        """Render a public job widget in an isolated Scrapling browser."""
        if isinstance(self._transport, httpx.MockTransport):
            return self.get(url)
        from scrapling.fetchers import DynamicFetcher

        options.setdefault("timeout", int((self.timeout.read or 30) * 1000))
        options.setdefault("headless", True)
        options.setdefault("google_search", False)
        page = DynamicFetcher.fetch(str(url), **options)
        return _response(page, httpx.Request("GET", page.url))
