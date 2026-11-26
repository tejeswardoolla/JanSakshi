import re
import urllib.parse
from urllib.parse import urlparse, urljoin
import ipaddress
import socket
import ssl
import http.client
import logging
from dataclasses import dataclass
from typing import Optional, Tuple, List, Dict, Any
from openlocationcode import openlocationcode as olc

logger = logging.getLogger("jansakshi.location_service")

# Whitelisted Google Domains for SSRF-safe URL expansion
WHITELISTED_GOOGLE_DOMAINS = (
    "maps.app.goo.gl",
    "goo.gl",
    "google.com",
    "google.co.in",
    "googleapis.com",
)

@dataclass
class ResolvedLocation:
    """Normalized resolved location representation across email intake channels."""
    latitude: float
    longitude: float
    source: str  # "email_coordinates", "google_maps_url", "plus_code"
    confidence: float  # 1.0 for explicit coordinates / maps URL, 0.9 for plus code
    google_maps_url: Optional[str] = None
    landmark: Optional[str] = None

class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """
    HTTP client connection that pins the TCP connection to a pre-validated public IP address
    while preserving TLS SNI and certificate verification against the target hostname.
    Eliminates TOCTOU DNS rebinding SSRF vulnerabilities.
    """
    def __init__(self, host: str, port: int = 443, pinned_ip: Optional[str] = None, **kwargs):
        super().__init__(host, port, **kwargs)
        self.pinned_ip = pinned_ip

    def connect(self):
        sock = socket.create_connection(
            (self.pinned_ip or self.host, self.port),
            self.timeout
        )
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)

class PinnedHTTPConnection(http.client.HTTPConnection):
    """Plain HTTP client connection pinned to a pre-validated public IP address."""
    def __init__(self, host: str, port: int = 80, pinned_ip: Optional[str] = None, **kwargs):
        super().__init__(host, port, **kwargs)
        self.pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection(
            (self.pinned_ip or self.host, self.port),
            self.timeout
        )

def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False

def is_whitelisted_google_domain(hostname: str) -> bool:
    """Validates that the hostname is an authentic Google domain or Google Maps service."""
    if not hostname:
        return False
    host = hostname.lower().strip(".")
    for root in WHITELISTED_GOOGLE_DOMAINS:
        if host == root or host.endswith("." + root):
            return True
    return False

def get_validated_safe_google_ip(url: str) -> Optional[Tuple[str, str, int, str, bool]]:
    """
    Validates URL to prevent SSRF, DNS rebinding, and private network attacks:
    - HTTP/HTTPS schemes only
    - No userinfo credentials
    - Standard ports only (80, 443)
    - Hostname must be in WHITELISTED_GOOGLE_DOMAINS
    - Hostname cannot be numeric IP, localhost, or link-local
    - Resolves DNS and verifies target IP is public (blocks private/loopback/link-local/multicast/reserved)

    Returns (hostname, path_and_query, port, safe_ip, is_https) or None.
    """
    if not url or not isinstance(url, str):
        return None

    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return None
        is_https = (scheme == "https")

        if parsed.username or parsed.password:
            return None

        port = parsed.port or (443 if is_https else 80)
        if port not in (80, 443):
            return None

        hostname = (parsed.hostname or "").lower().strip(".")
        if not hostname or hostname == "localhost" or hostname.endswith(".localhost"):
            return None

        if _is_ip_address(hostname):
            return None

        if not is_whitelisted_google_domain(hostname):
            logger.warning(f"SSRF block: Domain {hostname} is not in whitelisted Google domains.")
            return None

        # Resolve DNS and verify IP
        addr_info = socket.getaddrinfo(hostname, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
        safe_ip = None
        for family, socktype, proto, canonname, sockaddr in addr_info:
            ip_str = sockaddr[0]
            ip_obj = ipaddress.ip_address(ip_str)
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
            ):
                logger.warning(f"SSRF block: Google domain {hostname} resolved to unsafe IP {ip_str}")
                return None
            if safe_ip is None:
                safe_ip = ip_str

        if not safe_ip:
            return None

        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        return hostname, path, port, safe_ip, is_https

    except Exception as e:
        logger.warning(f"Error validating safe Google URL {url}: {e}")
        return None

def parse_coordinates(text: str) -> Optional[Tuple[float, float]]:
    """
    Parse latitude and longitude from plain text coordinates.
    Supports:
    - Standard comma/space/semicolon: '17.024729, 81.783848', '17.024729 81.783848', '17.024729; 81.783848'
    - Labeled pairs: 'Latitude: 17.024729, Longitude: 81.783848' or 'Lat: ..., Lng: ...'
    - Reverse labeled pairs: 'Longitude: 81.783848, Latitude: 17.024729'
    - Newline-separated latitude and longitude
    - Prefixed pairs: 'GPS: 17.024729, 81.783848' or 'Coordinates: 17.024729, 81.783848'
    """
    if not text or not isinstance(text, str):
        return None

    cleaned = text.strip()

    # 1. Check for labeled latitude and longitude (order-independent, handles newlines)
    lat_match = re.search(r"(?:^|[^\w])(?:Latitude|Lat)\s*[:=]\s*(-?\d{1,2}(?:\.\d+)?)", cleaned, re.IGNORECASE)
    lng_match = re.search(r"(?:^|[^\w])(?:Longitude|Long|Lng|Lon)\s*[:=]\s*(-?\d{1,3}(?:\.\d+)?)", cleaned, re.IGNORECASE)
    if lat_match and lng_match:
        try:
            lat = float(lat_match.group(1))
            lng = float(lng_match.group(1))
            if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
                return lat, lng
        except ValueError:
            pass

    # 2. Check for prefixed coordinates: GPS / Coords / Location: lat, lng
    prefixed_match = re.search(
        r"(?:(?:GPS|Coordinates|Coords|Location)\s*[:=]?\s*)?(-?\d{1,2}\.\d{3,10})\s*[,;\s]\s*(-?\d{1,3}\.\d{3,10})",
        cleaned,
        re.IGNORECASE
    )
    if prefixed_match:
        try:
            lat = float(prefixed_match.group(1))
            lng = float(prefixed_match.group(2))
            if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
                return lat, lng
        except ValueError:
            pass

    # 3. Standard fallback regex for lat, lng pairs with at least 1 decimal place
    standard_match = re.search(r"(-?\d{1,2}\.\d+)\s*[,;\s]\s*(-?\d{1,3}\.\d+)", cleaned)
    if standard_match:
        try:
            lat = float(standard_match.group(1))
            lng = float(standard_match.group(2))
            if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
                return lat, lng
        except ValueError:
            pass

    return None

def parse_google_maps_url(url: str) -> Optional[Tuple[float, float]]:
    """
    Extract coordinates from Google Maps URLs (query parameters, @lat,lng, /place/, /search/, protobuf !3d!4d).
    Validates latitude (-90 to 90) and longitude (-180 to 180).
    """
    if not url or not isinstance(url, str):
        return None

    raw = url.strip()
    unquoted = urllib.parse.unquote(raw)

    patterns = [
        # 1. ?q=lat,lng or &query=lat,lng or &ll=lat,lng or ?daddr=lat,lng or ?destination=lat,lng
        r"[?&](?:q|query|ll|daddr|saddr|destination)=(-?\d{1,2}\.\d+)(?:[,\s\+]|%2C|%2c)+(-?\d{1,3}\.\d+)",
        # 2. @lat,lng (e.g. /@17.024729,81.783848,15z)
        r"@(-?\d{1,2}\.\d+)(?:,|%2C|%2c)(-?\d{1,3}\.\d+)",
        # 3. !3dlat!4dlng (Google Maps embedded coordinate format)
        r"!3d(-?\d{1,2}\.\d+)!4d(-?\d{1,3}\.\d+)",
        # 4. /place/lat,lng or /place/lat+lng (e.g. /place/15.876384,78.133066/data=...)
        r"/place/(-?\d{1,2}\.\d+)(?:[,\s\+]|%2C|%2c)+(-?\d{1,3}\.\d+)",
        # 5. /search/lat,lng or /search/lat+lng
        r"/search/(?:[^/?#]+/)?(-?\d{1,2}\.\d+)(?:[,\s\+]|%2C|%2c)+(-?\d{1,3}\.\d+)",
        # 6. /maps/dir//lat,lng or /dir/lat,lng
        r"/dir/[^/?#]*/(-?\d{1,2}\.\d+)(?:[,\s\+]|%2C|%2c)+(-?\d{1,3}\.\d+)",
    ]

    for candidate in (unquoted, raw):
        for pat in patterns:
            m = re.search(pat, candidate, re.IGNORECASE)
            if m:
                try:
                    lat = float(m.group(1))
                    lng = float(m.group(2))
                    if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
                        return lat, lng
                except ValueError:
                    continue

    return None

def extract_google_maps_urls(text: str, html: Optional[str] = None) -> List[str]:
    """
    Extracts all unique Google Maps URLs from plain text and HTML bodies.
    Prioritizes explicit anchor tags (<a href="...">) and plain text links.
    """
    found_urls: List[str] = []
    seen = set()

    def _add_url(u: str):
        cleaned_url = u.strip().rstrip(".,;)>'\"")
        if cleaned_url and cleaned_url not in seen:
            seen.add(cleaned_url)
            found_urls.append(cleaned_url)

    # 1. Search HTML anchor tags if provided
    if html:
        # Match <a ... href="https://..."
        for href_match in re.finditer(r'<a\s+[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>', html, re.IGNORECASE):
            raw_href = href_match.group(1)
            parsed = urlparse(raw_href)
            host = (parsed.hostname or "").lower()
            if is_whitelisted_google_domain(host) and ("maps" in host or "maps" in parsed.path or "goo.gl" in host):
                _add_url(raw_href)

    # 2. Search plain text URLs
    combined = f"{text or ''}\n{html or ''}"
    patterns = [
        r'https?://maps\.app\.goo\.gl/[^\s<>"\']+',
        r'https?://goo\.gl/maps/[^\s<>"\']+',
        r'https?://maps\.google\.[a-z.]+(?:/[^\s<>"\']*)?',
        r'https?://(?:[a-zA-Z0-9-]+\.)?google\.[a-z.]+/maps[^\s<>"\']*',
    ]
    for pat in patterns:
        for m in re.findall(pat, combined, re.IGNORECASE):
            _add_url(m)

    return found_urls

def resolve_shortened_google_maps_url(
    url: str,
    max_redirects: int = 5,
    timeout: float = 4.0
) -> Optional[Tuple[float, float, str]]:
    """
    Safely follows HTTP/HTTPS redirects for shortened Google Maps links (e.g. maps.app.goo.gl)
    with strict SSRF protection and socket IP pinning.

    Returns (latitude, longitude, resolved_url) or None.
    """
    # Check if url already contains coordinates directly
    direct = parse_google_maps_url(url)
    if direct:
        return direct[0], direct[1], url

    current_url = url.strip()

    for hop in range(max_redirects):
        validated = get_validated_safe_google_ip(current_url)
        if not validated:
            logger.warning(f"Aborting Google Maps redirect resolution at hop {hop}: URL {current_url} failed safe validation.")
            return None

        hostname, path_and_query, port, safe_ip, is_https = validated

        try:
            if is_https:
                ctx = ssl.create_default_context()
                conn = PinnedHTTPSConnection(
                    host=hostname,
                    port=port,
                    pinned_ip=safe_ip,
                    timeout=timeout,
                    context=ctx
                )
            else:
                conn = PinnedHTTPConnection(
                    host=hostname,
                    port=port,
                    pinned_ip=safe_ip,
                    timeout=timeout
                )

            # Send HEAD request first
            conn.request(
                "HEAD",
                path_and_query,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                }
            )
            response = conn.getresponse()
            status = response.status

            # If HEAD is disallowed (405), fallback to GET with small read limit
            if status == 405:
                conn.close()
                if is_https:
                    conn = PinnedHTTPSConnection(host=hostname, port=port, pinned_ip=safe_ip, timeout=timeout, context=ctx)
                else:
                    conn = PinnedHTTPConnection(host=hostname, port=port, pinned_ip=safe_ip, timeout=timeout)
                conn.request("GET", path_and_query, headers={"User-Agent": "JanSakshi-Grievance-Intake/1.0"})
                response = conn.getresponse()
                status = response.status

            # Handle Redirects (301, 302, 303, 307, 308)
            if status in (301, 302, 303, 307, 308):
                location_header = response.getheader("Location")
                conn.close()
                if not location_header:
                    break

                # Resolve relative URL if needed
                next_url = urljoin(current_url, location_header)

                # Check if coordinates are in this redirected URL
                coords = parse_google_maps_url(next_url)
                if coords:
                    logger.info(f"Resolved coordinates {coords} from redirect hop {hop + 1}: {next_url}")
                    return coords[0], coords[1], next_url

                current_url = next_url
                continue

            elif status == 200:
                # Inspect response body for embedded coords if not found in URL (max 32KB)
                body_bytes = response.read(32768)
                conn.close()
                body_text = body_bytes.decode("utf-8", errors="ignore")

                # Check for meta refresh or canonical link
                meta_match = re.search(r'<meta\s+[^>]*content=["\'][^"\']*url=([^"\'>\s]+)', body_text, re.IGNORECASE)
                if meta_match:
                    meta_url = urljoin(current_url, meta_match.group(1))
                    coords = parse_google_maps_url(meta_url)
                    if coords:
                        return coords[0], coords[1], meta_url

                # Check for raw coords in body text
                body_coords = parse_google_maps_url(body_text)
                if body_coords:
                    return body_coords[0], body_coords[1], current_url

                break
            else:
                conn.close()
                break

        except Exception as e:
            logger.warning(f"Error during Google Maps redirect resolution for {current_url}: {e}")
            break

    # Final check on current_url
    final_coords = parse_google_maps_url(current_url)
    if final_coords:
        return final_coords[0], final_coords[1], current_url

    return None

def resolve_plus_code(code: str) -> Optional[Tuple[float, float]]:
    """Convert a Google Plus Code (Open Location Code) to latitude and longitude."""
    if not code:
        return None
    cleaned = code.strip()
    if olc.isValid(cleaned):
        if olc.isFull(cleaned):
            area = olc.decode(cleaned)
            return area.latitudeCenter, area.longitudeCenter
        else:
            return None

    words = cleaned.split()
    for w in words:
        clean_w = w.strip(",.;")
        if olc.isValid(clean_w) and olc.isFull(clean_w):
            area = olc.decode(clean_w)
            return area.latitudeCenter, area.longitudeCenter
    return None

def resolve_email_location(
    body_plain: str,
    body_html: Optional[str] = None,
    subject: Optional[str] = None,
    explicit_url: Optional[str] = None
) -> Optional[ResolvedLocation]:
    """
    Centralized location extraction and resolution pipeline for citizen emails.
    Execution Order:
    1. Extract explicit coordinates from plain text, HTML, and subject (labeled/plain).
    2. Extract Google Maps URLs from text and HTML anchor tags; resolve coordinates directly
       or follow redirects with SSRF protection for shortened links (e.g. maps.app.goo.gl).
    3. Extract and decode full Google Plus Codes.
    """
    combined_text = f"{subject or ''}\n{body_plain or ''}"

    # Step 1: Explicit coordinates in text
    coords = parse_coordinates(combined_text)
    if not coords and body_html:
        coords = parse_coordinates(body_html)
    if coords:
        lat, lng = coords
        return ResolvedLocation(
            latitude=lat,
            longitude=lng,
            source="email_coordinates",
            confidence=1.0,
            google_maps_url=f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}"
        )

    # Step 2: Google Maps URLs
    candidate_urls: List[str] = []
    if explicit_url:
        candidate_urls.append(explicit_url)
    candidate_urls.extend(extract_google_maps_urls(text=combined_text, html=body_html))

    for url in candidate_urls:
        # Check direct coordinate parsing first
        direct_coords = parse_google_maps_url(url)
        if direct_coords:
            lat, lng = direct_coords
            return ResolvedLocation(
                latitude=lat,
                longitude=lng,
                source="google_maps_url",
                confidence=1.0,
                google_maps_url=url
            )

        # Attempt safe redirect resolution for shortened URLs (maps.app.goo.gl, goo.gl/maps)
        if "goo.gl" in url.lower() or "maps.app" in url.lower():
            resolved = resolve_shortened_google_maps_url(url)
            if resolved:
                lat, lng, expanded_url = resolved
                return ResolvedLocation(
                    latitude=lat,
                    longitude=lng,
                    source="google_maps_url",
                    confidence=1.0,
                    google_maps_url=expanded_url
                )

    # Step 3: Plus Code
    plus_code_match = re.search(r'\b([23456789CFGHJMPQRVWX]{4,8}\+[23456789CFGHJMPQRVWX]{2,4}(?:\s+[A-Za-z\s,]+)?)\b', combined_text)
    if plus_code_match:
        pc_coords = resolve_plus_code(plus_code_match.group(1))
        if pc_coords:
            lat, lng = pc_coords
            return ResolvedLocation(
                latitude=lat,
                longitude=lng,
                source="plus_code",
                confidence=0.9,
                google_maps_url=f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}"
            )

    return None

def resolve_location_input(raw: str) -> Tuple[bool, Optional[float], Optional[float], str, Optional[str], Optional[str]]:
    """
    Returns (success, lat, lng, source, google_maps_url, message)
    """
    cleaned = raw.strip()
    if not cleaned:
        return False, None, None, "unknown", None, "Location input cannot be empty."

    # 1. Direct coordinates
    coords = parse_coordinates(cleaned)
    if coords:
        lat, lng = coords
        return True, lat, lng, "manual", f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}", None

    # 2. Google Maps URL
    if "maps" in cleaned.lower() or "goo.gl" in cleaned.lower():
        coords = parse_google_maps_url(cleaned)
        if coords:
            lat, lng = coords
            return True, lat, lng, "maps_url", f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}", None

        # Check if shortened link can be resolved
        if "goo.gl" in cleaned.lower() or "maps.app" in cleaned.lower():
            resolved = resolve_shortened_google_maps_url(cleaned)
            if resolved:
                lat, lng, expanded_url = resolved
                return True, lat, lng, "maps_url", expanded_url, None

        return False, None, None, "maps_url", None, "Could not extract coordinates from Google Maps link. Please paste full link containing coordinates or enter latitude/longitude directly."

    # 3. Plus Code
    coords = resolve_plus_code(cleaned)
    if coords:
        lat, lng = coords
        return True, lat, lng, "plus_code", f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}", None

    if "+" in cleaned:
        return False, None, None, "plus_code", None, "Short Plus Code detected. Plus Codes without area prefix (full 10-11 char code like 7J4V9F72+8M) cannot be uniquely resolved. Please use full Plus Code, GPS, or coordinates."

    return False, None, None, "unknown", None, "Unrecognized location format. Please provide coordinates (e.g. 17.3850, 78.4867), full Plus Code, or Google Maps URL."
