import http.client
import ipaddress
import re
import socket
import subprocess
import ssl
import threading
from urllib.parse import quote, urljoin, urlsplit


TIMEOUT = 5
TOTAL_TIMEOUT = 20
MAX_REDIRECTS = 5
USER_AGENT = "NEX-AI-Source-Validator/1.0"


def extract_urls(text):
    """Extract unique HTTP/HTTPS URLs from text or Markdown."""
    if not isinstance(text, str):
        return []

    urls = re.findall(r'https?://[^\s<>"\']+', text, flags=re.IGNORECASE)
    cleaned = []

    for url in urls:
        url = url.split("](", 1)[0]
        url = url.rstrip(".,;:!?)]}")
        if url not in cleaned:
            cleaned.append(url)

    return cleaned


def _resolve_public_address(hostname, port):
    """Resolve with a bounded lookup, reject non-public IPs, and pin an address."""
    try:
        completed = subprocess.run(
            ["getent", "ahosts", hostname],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None

    if completed.returncode != 0:
        return None

    addresses = []
    seen = set()

    for line in completed.stdout.splitlines():
        fields = line.split()
        if not fields:
            continue

        try:
            ip = ipaddress.ip_address(fields[0].split("%")[0])
        except ValueError:
            return None

        if not ip.is_global:
            return None

        if ip.version == 4:
            address = (
                socket.AF_INET, socket.SOCK_STREAM,
                socket.IPPROTO_TCP, "", (str(ip), port)
            )
        else:
            address = (
                socket.AF_INET6, socket.SOCK_STREAM,
                socket.IPPROTO_TCP, "", (str(ip), port, 0, 0)
            )

        key = (address[0], address[4])
        if key not in seen:
            seen.add(key)
            addresses.append(address)

    return addresses[0] if addresses else None


def _request_once(parsed, address, port, *, read_body=False, return_metadata=False,
                  max_body=131072):
    """Send one HTTP request to a previously validated, pinned IP."""
    family, socktype, proto, _, sockaddr = address
    connection = socket.socket(family, socktype, proto)

    expired = threading.Event()

    def expire():
        # Each read has its own timeout, so a site could drip bytes for hours
        # and hold a worker. This bounds the whole exchange.
        expired.set()
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(TOTAL_TIMEOUT, expire)
    timer.daemon = True
    try:
        timer.start()
        connection.settimeout(TIMEOUT)
        connection.connect(sockaddr)

        if parsed.scheme == "https":
            context = ssl.create_default_context()
            connection = context.wrap_socket(
                connection, server_hostname=parsed.hostname
            )

        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        default_port = 443 if parsed.scheme == "https" else 80
        if port != default_port:
            host = f"{host}:{port}"

        path = quote(
            parsed.path or "/",
            safe="/%:@!$&'()*+,;=-._~"
        )
        if parsed.query:
            path += "?" + quote(
                parsed.query,
                safe="/?%:@!$&'()*+,;=-._~"
            )

        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"User-Agent: {USER_AGENT}\r\n"
            "Accept: */*\r\n"
            "Connection: close\r\n\r\n"
        )
        connection.sendall(request.encode("ascii"))

        response = http.client.HTTPResponse(connection)
        response.begin()
        if read_body:
            content_type = response.getheader("Content-Type", "")
            location = response.getheader("Location")
            if return_metadata and response.status != 200:
                return response.status, location, content_type, None
            if (response.status != 200
                    or response.getheader("Content-Encoding", "identity") != "identity"):
                raise ValueError("Source unavailable")
            if type(max_body) is not int or not 1 <= max_body <= 1048576:
                raise ValueError("Invalid body limit")
            raw = response.read(max_body + 1)
            if expired.is_set():
                raise ValueError("Source too slow")
            if len(raw) > max_body:
                raise ValueError("Source too large")
            text = raw.decode("utf-8", errors="replace")
            return (response.status, location, content_type, text) if return_metadata else text
        return response.status, response.getheader("Location")
    finally:
        timer.cancel()
        connection.close()


def validate_url(url):
    """Check public URL accessibility without following unchecked redirects."""
    if isinstance(url, str):
        candidate = url.strip()
        if candidate.startswith("[") and "](" in candidate and candidate.endswith(")"):
            destination = candidate.rsplit("](", 1)[1][:-1].strip()
            if destination.lower().startswith(("http://", "https://")):
                url = destination

    result = {
        "url": url,
        "status": "invalid_url",
        "http_status": None,
        "final_url": None,
        "message": "",
        "claim_verified": False,
    }

    try:
        current_url = url

        for redirect_count in range(MAX_REDIRECTS + 1):
            parsed = urlsplit(current_url)

            if parsed.scheme not in ("http", "https"):
                result["message"] = "Only HTTP and HTTPS URLs are allowed."
                return result

            if not parsed.hostname or parsed.username or parsed.password:
                result["message"] = "Invalid or credential-bearing URL."
                return result

            port = parsed.port
            expected_port = 443 if parsed.scheme == "https" else 80
            port = port or expected_port

            if port != expected_port:
                result["message"] = "Only standard HTTP/HTTPS ports are allowed."
                return result

            address = _resolve_public_address(parsed.hostname, port)
            if address is None:
                result["message"] = (
                    "Host is not publicly accessible or could not be verified."
                )
                return result

            status, location = _request_once(parsed, address, port)
            result["http_status"] = status
            result["final_url"] = current_url

            if status in (301, 302, 303, 307, 308):
                if not location:
                    result["status"] = "inaccessible"
                    result["message"] = "Redirect has no Location header."
                    return result

                if redirect_count >= MAX_REDIRECTS:
                    result["status"] = "inaccessible"
                    result["message"] = "Too many redirects."
                    return result

                current_url = urljoin(current_url, location)
                continue

            if 200 <= status < 300:
                result["status"] = "accessible"
                result["message"] = (
                    "URL responded successfully; source claims are not verified."
                )
            else:
                result["status"] = "inaccessible"
                result["message"] = f"HTTP response status {status}."

            return result

        result["status"] = "inaccessible"
        result["message"] = "Too many redirects."

    except ValueError as exc:
        result["status"] = "invalid_url"
        result["message"] = f"Invalid URL: {type(exc).__name__}."
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        result["status"] = "inaccessible"
        result["message"] = f"Request failed: {type(exc).__name__}."

    return result


def fetch_public_page(url, *, max_bytes=131072):
    """Fetch bounded public text/HTML while pinning and rechecking every redirect."""
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError("Source unavailable")
    current_url = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        parsed = urlsplit(current_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.fragment):
            raise ValueError("Source unavailable")
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            raise ValueError("Source unavailable") from None
        if port != (443 if parsed.scheme == "https" else 80):
            raise ValueError("Source unavailable")
        address = _resolve_public_address(parsed.hostname, port)
        if not address:
            raise ValueError("Source unavailable")
        status, location, content_type, text = _request_once(
            parsed, address, port, read_body=True, return_metadata=True, max_body=max_bytes,
        )
        if status in (301, 302, 303, 307, 308):
            if not location or redirect_count >= MAX_REDIRECTS:
                raise ValueError("Source unavailable")
            current_url = urljoin(current_url, location)
            continue
        if status != 200 or text is None:
            raise ValueError("Source unavailable")
        media_type = (content_type or "").split(";", 1)[0].strip().lower()
        if media_type not in {
            "text/html", "application/xhtml+xml", "text/plain", "text/markdown",
        }:
            raise ValueError("Source unavailable")
        return text
    raise ValueError("Source unavailable")


def validate_sources(text):
    """Validate extracted URLs without claiming factual verification."""
    urls = extract_urls(text)

    if not urls:
        return {
            "total_urls": 0,
            "status": "missing",
            "claim_verification": "not_performed",
            "sources": [],
        }

    sources = [validate_url(url) for url in urls]

    return {
        "total_urls": len(sources),
        "status": "checked",
        "claim_verification": "not_performed",
        "sources": sources,
    }
