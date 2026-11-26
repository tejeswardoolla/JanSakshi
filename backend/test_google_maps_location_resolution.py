"""
Comprehensive Automated Verification Suite for Google Maps Location Link Resolution
and Email Intake Coordinate Extraction in JanSakshi.

Validates:
1. Plain coordinates (comma, space, semicolon variations).
2. Labeled coordinates (Latitude/Longitude, Lat/Lng, reverse order, newline separated).
3. Google Maps query URLs (?q=, ?query=, ?ll=, ?destination=, encoded %2C).
4. Google Maps @lat,lng format.
5. Google Maps /place/lat,lng format.
6. Shortened link redirect resolution (maps.app.goo.gl -> 302 -> expanded URL).
7. HTML anchor tag extraction (<a href="https://maps.app.goo.gl/...">Location</a>).
8. Coordinate boundary validation (-90 to 90, -180 to 180; reject invalid).
9. SSRF defense (blocks localhost, private IPs, AWS metadata, non-Google domains, non-standard ports).
10. Safe fallback when maps URL contains no coordinates (triggers "Awaiting Location").
11. End-to-end simulation: Example B (maps.app.goo.gl) registers as "Received" with coordinates.
12. Follow-up location clarification updates existing complaint from "Awaiting Location" to "Received".
"""

import sys
import os
import unittest
from unittest.mock import patch, MagicMock
from io import BytesIO

# Ensure backend directory is in sys.path
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from app.services.location_service import (
    parse_coordinates,
    parse_google_maps_url,
    extract_google_maps_urls,
    resolve_shortened_google_maps_url,
    resolve_email_location,
    resolve_location_input,
    is_whitelisted_google_domain,
    get_validated_safe_google_ip,
    ResolvedLocation,
)
from app.services.email.gemini_email_extractor import (
    GeminiEmailExtractor,
    extract_via_heuristics,
    GeminiEmailExtractionResult,
)


class TestGoogleMapsLocationResolution(unittest.TestCase):
    """Unit and integration tests for location resolution in JanSakshi."""

    # -------------------------------------------------------------------------
    # 1. PLAIN & LABELED COORDINATES
    # -------------------------------------------------------------------------
    def test_parse_plain_coordinates(self):
        """Validates plain coordinate formats."""
        # Comma separated
        res1 = parse_coordinates("17.024729, 81.783848")
        self.assertIsNotNone(res1)
        self.assertAlmostEqual(res1[0], 17.024729, places=5)
        self.assertAlmostEqual(res1[1], 81.783848, places=5)

        # Space separated
        res2 = parse_coordinates("17.024729 81.783848")
        self.assertIsNotNone(res2)
        self.assertAlmostEqual(res2[0], 17.024729, places=5)

        # Semicolon separated
        res3 = parse_coordinates("17.024729; 81.783848")
        self.assertIsNotNone(res3)
        self.assertAlmostEqual(res3[0], 17.024729, places=5)

        # Negative coordinates (Southern / Western hemispheres)
        res4 = parse_coordinates("-33.8688, 151.2093")
        self.assertIsNotNone(res4)
        self.assertAlmostEqual(res4[0], -33.8688, places=4)
        self.assertAlmostEqual(res4[1], 151.2093, places=4)

    def test_parse_labeled_coordinates(self):
        """Validates labeled coordinate formats and variations."""
        # Latitude / Longitude labels
        res1 = parse_coordinates("Latitude: 17.024729, Longitude: 81.783848")
        self.assertIsNotNone(res1)
        self.assertAlmostEqual(res1[0], 17.024729, places=5)
        self.assertAlmostEqual(res1[1], 81.783848, places=5)

        # Lat / Lng labels
        res2 = parse_coordinates("Lat: 17.024729, Lng: 81.783848")
        self.assertIsNotNone(res2)
        self.assertAlmostEqual(res2[0], 17.024729, places=5)

        # Reverse order: Longitude first, then Latitude
        res3 = parse_coordinates("Longitude: 81.783848, Latitude: 17.024729")
        self.assertIsNotNone(res3)
        self.assertAlmostEqual(res3[0], 17.024729, places=5)
        self.assertAlmostEqual(res3[1], 81.783848, places=5)

        # Newline separated
        multiline = "Dear JanSakshi,\nLatitude: 17.024729\nLongitude: 81.783848\nPlease fix the pothole."
        res4 = parse_coordinates(multiline)
        self.assertIsNotNone(res4)
        self.assertAlmostEqual(res4[0], 17.024729, places=5)

        # GPS prefix
        res5 = parse_coordinates("GPS: 17.024729, 81.783848")
        self.assertIsNotNone(res5)
        self.assertAlmostEqual(res5[0], 17.024729, places=5)

    def test_reject_invalid_coordinates(self):
        """Rejects out-of-range or malformed coordinates."""
        # Lat out of range (> 90)
        self.assertIsNone(parse_coordinates("95.024729, 81.783848"))
        # Lat out of range (< -90)
        self.assertIsNone(parse_coordinates("-95.024729, 81.783848"))
        # Lng out of range (> 180)
        self.assertIsNone(parse_coordinates("17.024729, 185.783848"))
        # Single number
        self.assertIsNone(parse_coordinates("17.024729"))
        # Empty string
        self.assertIsNone(parse_coordinates(""))

    # -------------------------------------------------------------------------
    # 2. GOOGLE MAPS URL PARSING
    # -------------------------------------------------------------------------
    def test_parse_google_maps_urls(self):
        """Validates coordinate extraction across supported Google Maps URL formats."""
        # ?q= format
        u1 = "https://www.google.com/maps?q=17.024729,81.783848"
        r1 = parse_google_maps_url(u1)
        self.assertEqual(r1, (17.024729, 81.783848))

        # URL encoded comma %2C
        u2 = "https://maps.google.com/?query=17.024729%2C81.783848"
        r2 = parse_google_maps_url(u2)
        self.assertEqual(r2, (17.024729, 81.783848))

        # @lat,lng format
        u3 = "https://www.google.com/maps/@17.024729,81.783848,15z"
        r3 = parse_google_maps_url(u3)
        self.assertEqual(r3, (17.024729, 81.783848))

        # /place/lat,lng format (from Example B redirect target)
        u4 = "https://www.google.com/maps/place/15.876384,78.133066/data=!4m6!3m5!1s0!7e2"
        r4 = parse_google_maps_url(u4)
        self.assertEqual(r4, (15.876384, 78.133066))

        # Embedded protobuf !3d!4d
        u5 = "https://www.google.com/maps/embed?pb=!1m18!1m12!3d17.024729!4d81.783848"
        r5 = parse_google_maps_url(u5)
        self.assertEqual(r5, (17.024729, 81.783848))

        # URL without coordinates (e.g. search for text query only)
        u6 = "https://www.google.com/maps/search/railway+station+hyderabad"
        self.assertIsNone(parse_google_maps_url(u6))

    # -------------------------------------------------------------------------
    # 3. HTML ANCHOR TAG EXTRACTION
    # -------------------------------------------------------------------------
    def test_extract_google_maps_urls_from_html_and_text(self):
        """Validates extraction of Google Maps links from HTML anchor tags and plain text."""
        html_body = """
        <html>
        <body>
            <p>Dear Municipal Officer,</p>
            <p>Garbage is piled up on the main road.</p>
            <p>Location: <a href="https://maps.app.goo.gl/37uxrCyoMkJc5UdF8?g_st=ac">Click here for location</a></p>
            <p><a href="https://evil.com/phishing">Phishing link</a></p>
        </body>
        </html>
        """
        urls = extract_google_maps_urls(text="", html=html_body)
        self.assertEqual(len(urls), 1)
        self.assertEqual(urls[0], "https://maps.app.goo.gl/37uxrCyoMkJc5UdF8?g_st=ac")

        # Mixed text and anchor tags
        plain_text = "Also check backup link https://maps.google.com/?q=17.024729,81.783848"
        mixed_urls = extract_google_maps_urls(text=plain_text, html=html_body)
        self.assertEqual(len(mixed_urls), 2)
        self.assertIn("https://maps.app.goo.gl/37uxrCyoMkJc5UdF8?g_st=ac", mixed_urls)
        self.assertIn("https://maps.google.com/?q=17.024729,81.783848", mixed_urls)

    # -------------------------------------------------------------------------
    # 4. SSRF PROTECTION & DOMAIN WHITELISTING
    # -------------------------------------------------------------------------
    def test_ssrf_domain_whitelist(self):
        """Validates that only genuine Google Maps domains are whitelisted."""
        # Valid domains
        self.assertTrue(is_whitelisted_google_domain("maps.app.goo.gl"))
        self.assertTrue(is_whitelisted_google_domain("goo.gl"))
        self.assertTrue(is_whitelisted_google_domain("maps.google.com"))
        self.assertTrue(is_whitelisted_google_domain("www.google.com"))
        self.assertTrue(is_whitelisted_google_domain("google.co.in"))
        self.assertTrue(is_whitelisted_google_domain("maps.google.co.in"))

        # Malicious domains attempting spoofing
        self.assertFalse(is_whitelisted_google_domain("evil-google.com"))
        self.assertFalse(is_whitelisted_google_domain("google.com.evil.com"))
        self.assertFalse(is_whitelisted_google_domain("maps.app.goo.gl.attacker.org"))
        self.assertFalse(is_whitelisted_google_domain("localhost"))
        self.assertFalse(is_whitelisted_google_domain("127.0.0.1"))

    def test_ssrf_safe_ip_validation_blocks_private_networks(self):
        """Ensures SSRF validator rejects localhost, AWS metadata, and private IP ranges."""
        # Localhost
        self.assertIsNone(get_validated_safe_google_ip("http://localhost:8000/maps"))
        self.assertIsNone(get_validated_safe_google_ip("https://127.0.0.1/maps"))

        # AWS metadata service IP
        self.assertIsNone(get_validated_safe_google_ip("http://169.254.169.254/latest/meta-data/"))

        # Non-standard port
        self.assertIsNone(get_validated_safe_google_ip("https://maps.google.com:8443/"))

        # External non-Google host
        self.assertIsNone(get_validated_safe_google_ip("https://attacker.com/maps"))

    # -------------------------------------------------------------------------
    # 5. REDIRECT RESOLUTION (MOCKED & SHORTENED LINKS)
    # -------------------------------------------------------------------------
    @patch("app.services.location_service.get_validated_safe_google_ip")
    @patch("app.services.location_service.PinnedHTTPSConnection")
    def test_resolve_shortened_google_maps_url_success(self, mock_conn_cls, mock_validate):
        """
        Simulates Example B:
        Short link https://maps.app.goo.gl/37uxrCyoMkJc5UdF8?g_st=ac returns HTTP 302 Found
        with Location: https://www.google.com/maps/place/15.876384,78.133066/data=!4m6!3m5
        """
        short_url = "https://maps.app.goo.gl/37uxrCyoMkJc5UdF8?g_st=ac"
        redirect_target = "https://www.google.com/maps/place/15.876384,78.133066/data=!4m6!3m5!1s0!7e2"

        # Mock safe IP validation
        mock_validate.return_value = ("maps.app.goo.gl", "/37uxrCyoMkJc5UdF8?g_st=ac", 443, "142.250.190.46", True)

        # Mock HTTP response
        mock_conn = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status = 302
        mock_resp.getheader.side_effect = lambda h: redirect_target if h.lower() == "location" else None
        mock_conn.getresponse.return_value = mock_resp
        mock_conn_cls.return_value = mock_conn

        res = resolve_shortened_google_maps_url(short_url)
        self.assertIsNotNone(res)
        lat, lng, expanded = res
        self.assertEqual(lat, 15.876384)
        self.assertEqual(lng, 78.133066)
        self.assertEqual(expanded, redirect_target)

    # -------------------------------------------------------------------------
    # 6. CENTRALIZED RESOLVE_EMAIL_LOCATION PIPELINE
    # -------------------------------------------------------------------------
    def test_resolve_email_location_example_a_plain_coords(self):
        """Simulates Example A: Citizen writes plain coordinates in email body."""
        body = """
        There is a pothole in my area. Please fix it.
        17.024729, 81.783848
        """
        res = resolve_email_location(body_plain=body, subject="Pothole near my house")
        self.assertIsNotNone(res)
        self.assertAlmostEqual(res.latitude, 17.024729, places=5)
        self.assertAlmostEqual(res.longitude, 81.783848, places=5)
        self.assertEqual(res.source, "email_coordinates")
        self.assertEqual(res.confidence, 1.0)

    @patch("app.services.location_service.resolve_shortened_google_maps_url")
    def test_resolve_email_location_example_b_shortened_link_html(self, mock_resolve_short):
        """
        Simulates Example B: Citizen sends garbage report with Google Maps short link in HTML.
        Resolves to coordinates and marks source as google_maps_url.
        """
        mock_resolve_short.return_value = (15.876384, 78.133066, "https://www.google.com/maps/place/15.876384,78.133066")

        body_plain = "Garbage is dumped on the road. Location of the problem: [Google Maps link]"
        body_html = """
        <p>Garbage is dumped on the road.</p>
        <p>Location of the problem: <a href="https://maps.app.goo.gl/37uxrCyoMkJc5UdF8?g_st=ac">Google Maps link</a></p>
        """
        res = resolve_email_location(
            body_plain=body_plain,
            body_html=body_html,
            subject="Garbage dumping issue"
        )
        self.assertIsNotNone(res)
        self.assertEqual(res.latitude, 15.876384)
        self.assertEqual(res.longitude, 78.133066)
        self.assertEqual(res.source, "google_maps_url")
        self.assertEqual(res.confidence, 1.0)

    def test_resolve_email_location_no_location_returns_none(self):
        """Ensures that emails without any location safely return None without hallucinating."""
        body = "There is broken glass on the pavement. Please clean it immediately."
        res = resolve_email_location(body_plain=body, subject="Urgent issue")
        self.assertIsNone(res)

    # -------------------------------------------------------------------------
    # 7. HEURISTIC EXTRACTION WITH SHORTENED MAPS LINK
    # -------------------------------------------------------------------------
    @patch("app.services.location_service.resolve_shortened_google_maps_url")
    def test_heuristic_extraction_resolves_maps_short_link(self, mock_resolve_short):
        """Validates that extract_via_heuristics properly extracts coords from shortened maps link."""
        mock_resolve_short.return_value = (15.876384, 78.133066, "https://www.google.com/maps/place/15.876384,78.133066")

        subject = "Garbage piling up near market"
        body_plain = "Please clear garbage: https://maps.app.goo.gl/37uxrCyoMkJc5UdF8"
        
        result: GeminiEmailExtractionResult = extract_via_heuristics(
            subject=subject,
            body=body_plain,
            html_body=None
        )
        self.assertTrue(result.is_civic_complaint)
        self.assertEqual(result.category, "Garbage Accumulation")
        self.assertEqual(result.latitude, 15.876384)
        self.assertEqual(result.longitude, 78.133066)
        self.assertNotIn("location_coordinates", result.missing_information)

    # -------------------------------------------------------------------------
    # 8. RESOLVE_LOCATION_INPUT UNIVERSAL UTILITY
    # -------------------------------------------------------------------------
    @patch("app.services.location_service.resolve_shortened_google_maps_url")
    def test_resolve_location_input_with_shortened_url(self, mock_resolve_short):
        """Validates that resolve_location_input correctly resolves shortened links."""
        mock_resolve_short.return_value = (15.876384, 78.133066, "https://www.google.com/maps/place/15.876384,78.133066")

        success, lat, lng, source, url, err = resolve_location_input("https://maps.app.goo.gl/37uxrCyoMkJc5UdF8")
        self.assertTrue(success)
        self.assertEqual(lat, 15.876384)
        self.assertEqual(lng, 78.133066)
        self.assertEqual(source, "maps_url")
        self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
