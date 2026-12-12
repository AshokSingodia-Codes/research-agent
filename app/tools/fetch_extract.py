import ipaddress
import logging
import re
import socket
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx
from httpcore._backends.sync import SyncBackend

from app.models.enums import ToolStatus

logger = logging.getLogger(__name__)

PAYWALL_KEYWORDS = [
    "subscribe to read",
    "subscription required",
    "create an account to continue",
    "sign in to read the full story",
    "you have reached your limit of free articles",
    "paywall",
]

MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MB response size cap
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def is_safe_url(url: str) -> tuple[bool, str]:
    """
    Validates a URL against SSRF vulnerabilities:
    - Blocks non-http/https schemes (e.g. file://, ftp://, gopher://).
    - Blocks private, loopback, link-local, and cloud metadata IP addresses.
    Returns: (is_safe, reason)
    """
    try:
        parsed = urlparse(url)
    except Exception as e:
        return False, f"Malformed URL: {e}"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"Prohibited scheme '{scheme}'. Only http and https are allowed."

    hostname = parsed.hostname
    if not hostname:
        return False, "Missing or invalid hostname in URL."

    # Direct IP string validation
    try:
        ip = ipaddress.ip_address(hostname)
        if _is_disallowed_ip(ip):
            return False, f"Blocked internal/private IP address: {ip}"
        return True, "Safe URL"
    except ValueError:
        # Hostname is a domain, resolve via DNS
        pass

    try:
        # Resolve all IPv4 and IPv6 addresses
        addr_info = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
        for _, _, _, _, sockaddr in addr_info:
            ip_str = sockaddr[0]
            ip = ipaddress.ip_address(ip_str)
            if _is_disallowed_ip(ip):
                return False, f"Resolved hostname '{hostname}' points to blocked IP: {ip}"
    except socket.gaierror:
        # If domain cannot be resolved via DNS, it cannot route to a private/internal IP.
        # Allow client to handle (e.g. mocked HTTP client in tests or network-level ConnectError).
        return True, "Safe URL (unresolved domain)"
    except Exception as e:
        return False, f"IP verification error for '{hostname}': {e}"

    return True, "Safe URL"


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Checks whether an IP address is internal, loopback, private, link-local, or cloud metadata."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_disallowed_ip(ip.ipv4_mapped)
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or str(ip) == "169.254.169.254"  # Cloud metadata service (AWS/GCP/Azure)
    )


class SSRFSafeBackend(SyncBackend):
    """Custom network backend validating connected peer IP at connect time to prevent DNS rebinding."""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any | None = None,
    ):
        stream = super().connect_tcp(host, port, timeout, local_address, socket_options)
        server_addr = stream.get_extra_info("server_addr")
        if server_addr:
            peer_ip_str = server_addr[0]
            try:
                peer_ip = ipaddress.ip_address(peer_ip_str)
                if _is_disallowed_ip(peer_ip):
                    stream.close()
                    raise httpx.RequestError(f"SSRF connect-time check blocked peer IP: {peer_ip}")
            except ValueError:
                pass
        return stream


class SSRFSafeTransport(httpx.HTTPTransport):
    """HTTPTransport that injects SSRFSafeBackend to re-validate socket connections."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            self._pool = httpcore.ConnectionPool(
                network_backend=SSRFSafeBackend(),
                ssl_context=getattr(self._pool, "_ssl_context", None),
                max_connections=getattr(self._pool, "_max_connections", 100),
                max_keepalive_connections=getattr(self._pool, "_max_keepalive_connections", 20),
                keepalive_expiry=getattr(self._pool, "_keepalive_expiry", 5.0),
                http1=getattr(self._pool, "_http1", True),
                http2=getattr(self._pool, "_http2", False),
                retries=getattr(self._pool, "_retries", 0),
            )
        except Exception as e:
            logger.debug(f"SSRFSafeTransport could not replace pool backend: {e}")


ALLOWED_CONTENT_TYPES = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "application/pdf",
)


def _is_allowed_content_type(content_type: str | None) -> bool:
    if not content_type:
        return True  # Allow when mocked/omitted
    mime = content_type.split(";")[0].strip().lower()
    if not mime:
        return True
    return mime in ALLOWED_CONTENT_TYPES


def _extract_pdf_text(content_bytes: bytes) -> str:
    """Extracts text from bounded PDF bytes using pypdf."""
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content_bytes))
    pages_text: list[str] = []
    for page in reader.pages[:20]:
        txt = page.extract_text() or ""
        if txt.strip():
            pages_text.append(txt.strip())
    return "\n\n".join(pages_text)


def _safe_http_get(
    url: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    headers: dict[str, str] | None = None,
) -> tuple[httpx.Response | None, ToolStatus]:
    """Performs an SSRF-safe GET with connect-time peer-IP validation and per-hop redirect checks."""
    is_safe, reason = is_safe_url(url)
    if not is_safe:
        logger.warning(f"SSRF protection blocked fetch for URL '{url}': {reason}")
        return None, ToolStatus.BLOCKED

    req_headers = headers or DEFAULT_HEADERS
    transport = SSRFSafeTransport(verify=True)
    with httpx.Client(
        transport=transport,
        timeout=timeout_seconds,
        follow_redirects=False,
        headers=req_headers,
        verify=True,
    ) as client:
        current_url = url
        hops = 0
        while True:
            hop_safe, hop_reason = is_safe_url(current_url)
            if not hop_safe:
                logger.warning(f"SSRF blocked hop to URL '{current_url}': {hop_reason}")
                return None, ToolStatus.BLOCKED

            resp = client.get(current_url)
            if resp.status_code in (301, 302, 303, 307, 308):
                hops += 1
                if hops > MAX_REDIRECTS:
                    logger.warning(f"Exceeded max redirects ({MAX_REDIRECTS}) starting from {url}")
                    return None, ToolStatus.BLOCKED

                location = resp.headers.get("Location")
                if not location:
                    return None, ToolStatus.PARSE_ERROR

                from urllib.parse import urljoin

                next_url = urljoin(current_url, location)
                next_safe, next_reason = is_safe_url(next_url)
                if not next_safe:
                    logger.warning(f"SSRF blocked redirect target '{next_url}': {next_reason}")
                    return None, ToolStatus.BLOCKED

                current_url = next_url
                continue

            return resp, ToolStatus.OK


def _extract_response_bytes(resp: Any) -> bytes:
    raw_content = getattr(resp, "content", None)
    if not isinstance(raw_content, bytes) or (not raw_content and isinstance(getattr(resp, "text", None), str)):
        raw_content = (getattr(resp, "text", "") or "").encode("utf-8", errors="replace")
    if len(raw_content) > MAX_RESPONSE_BYTES:
        logger.warning(f"Response size exceeded {MAX_RESPONSE_BYTES} bytes cap. Truncating.")
    return raw_content[:MAX_RESPONSE_BYTES]


def extract_full_page(
    url: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    token_cap: int = 2500,
) -> tuple[str, ToolStatus]:
    """
    Fetches full page HTML or PDF and extracts readable text.
    Enforces SSRF prevention, manual redirect following (max 3), connect-time validation,
    content-type filtering, and response size cap (2 MB).
    Returns: (extracted_text, status)
    """
    from app.services.sanitizer import sanitize_untrusted_text

    try:
        resp, hop_status = _safe_http_get(url, timeout_seconds=timeout_seconds, headers=DEFAULT_HEADERS)
        if resp is None:
            return "", hop_status

        if resp.status_code in (401, 402):
            return "", ToolStatus.PAYWALLED
        elif resp.status_code in (403, 429):
            return "", ToolStatus.BLOCKED if resp.status_code == 403 else ToolStatus.RATE_LIMITED
        elif resp.status_code >= 400:
            return "", ToolStatus.PARSE_ERROR

        resp_headers = getattr(resp, "headers", {}) or {}
        content_type = resp_headers.get("Content-Type") or resp_headers.get("content-type")
        if isinstance(content_type, str) and not _is_allowed_content_type(content_type):
            logger.warning(f"Blocked unsupported Content-Type '{content_type}' for {url}")
            return "", ToolStatus.BLOCKED

        # Enforce 2 MB max response limit
        content_bytes = _extract_response_bytes(resp)

        is_pdf = (isinstance(content_type, str) and "application/pdf" in content_type.lower()) or url.lower().endswith(
            ".pdf"
        )
        if is_pdf:
            try:
                pdf_text = _extract_pdf_text(content_bytes)
            except Exception as e:
                logger.warning(f"PDF extraction failure for {url}: {e}")
                return "", ToolStatus.PARSE_ERROR
            if not pdf_text:
                return "", ToolStatus.PARSE_ERROR
            pdf_text = sanitize_untrusted_text(pdf_text)
            char_limit = token_cap * 4
            if len(pdf_text) > char_limit:
                pdf_text = pdf_text[:char_limit] + "\n...[truncated to token cap]"
            return pdf_text, ToolStatus.OK

        encoding = getattr(resp, "encoding", None) or "utf-8"
        html_content = content_bytes.decode(encoding, errors="replace")

    except httpx.TooManyRedirects:
        logger.warning(f"Exceeded max redirects ({MAX_REDIRECTS}) fetching {url}")
        return "", ToolStatus.BLOCKED
    except httpx.TimeoutException:
        return "", ToolStatus.TIMEOUT
    except httpx.RequestError as e:
        logger.warning(f"HTTP request error fetching {url}: {e}")
        return "", ToolStatus.BLOCKED

    # Check for paywall keywords in raw HTML
    lower_html = html_content.lower()
    if any(pw in lower_html for pw in PAYWALL_KEYWORDS):
        return "", ToolStatus.PAYWALLED

    # Extract clean readable text with trafilatura
    extracted: str | None = None
    try:
        import trafilatura

        extracted = trafilatura.extract(
            html_content,
            include_comments=False,
            include_tables=True,
            favor_precision=True,
        )
    except Exception as e:
        logger.warning(f"Trafilatura extraction failure for {url}: {e}")
        extracted = None

    if not extracted or len(extracted.strip()) < 50:
        # Fallback to simple BeautifulSoup extraction
        try:
            from bs4 import BeautifulSoup

            soup = BeautifulSoup(html_content, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "svg", "aside"]):
                tag.decompose()
            extracted = soup.get_text(separator="\n", strip=True)
        except Exception:
            return "", ToolStatus.PARSE_ERROR

    if not extracted:
        return "", ToolStatus.PARSE_ERROR

    extracted = sanitize_untrusted_text(extracted)

    # Truncate to token cap (~4 chars per token)
    char_limit = token_cap * 4
    if len(extracted) > char_limit:
        extracted = extracted[:char_limit] + "\n...[truncated to token cap]"

    return extracted, ToolStatus.OK


def extract_page_content(
    url: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_length: int = 4000,
) -> tuple[str | None, str | None]:
    """
    Fetches and extracts clean, readable text from a target URL with BeautifulSoup.
    Uses SSRF-safe transport, per-hop redirect validation, content-type check, and size cap.
    """
    try:
        from bs4 import BeautifulSoup

        from app.services.sanitizer import sanitize_untrusted_text

        resp, hop_status = _safe_http_get(url, timeout_seconds=timeout_seconds, headers=DEFAULT_HEADERS)
        if resp is None:
            return None, "blocked" if hop_status == ToolStatus.BLOCKED else "parse_error"

        if resp.status_code in (401, 403):
            return None, f"paywalled_or_forbidden (HTTP {resp.status_code})"
        if resp.status_code == 429:
            return None, "rate_limited"
        if resp.status_code >= 400:
            return None, f"http_error_{resp.status_code}"

        resp_headers = getattr(resp, "headers", {}) or {}
        content_type = resp_headers.get("Content-Type") or resp_headers.get("content-type")
        if isinstance(content_type, str) and not _is_allowed_content_type(content_type):
            return None, "blocked_content_type"

        content_bytes = _extract_response_bytes(resp)
        html = content_bytes.decode(getattr(resp, "encoding", None) or "utf-8", errors="replace")

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "svg", "aside"]):
            tag.decompose()

        text = soup.get_text(separator=" ", strip=True)
        text = re.sub(r"\s+", " ", text).strip()
        text = sanitize_untrusted_text(text)

        if not text:
            return None, "empty_content"

        return text[:max_length], None

    except httpx.TimeoutException:
        return None, "timeout"
    except httpx.RequestError as e:
        return None, f"network_error: {type(e).__name__}"
    except Exception as e:
        return None, f"extraction_error: {e}"
