import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts.literature_harvester import PROXY_BASES, WebVpnDownloader


class RscWebVpnFallbackTests(unittest.TestCase):
    def setUp(self):
        self.base = PROXY_BASES["rsc"]
        self.doi = "10.1039/d6eb00186f"
        self.landing_url = f"{self.base}doi/{self.doi}"

    def test_derives_direct_rsc_pdf_url_when_landing_html_has_no_pdf_link(self):
        urls = WebVpnDownloader._build_rsc_webvpn_candidate_urls(
            base=self.base,
            clean_doi=self.doi,
            landing_url=self.landing_url,
            response_url=f"{self.base}en/content/articlelanding/2026/eb/d6eb00186f",
            response_html="<html><body>No pdf anchor here</body></html>",
        )
        self.assertEqual(
            urls,
            [f"{self.base}en/content/articlepdf/2026/eb/d6eb00186f"],
        )

    def test_derives_c_and_d_decade_dois_without_landing_response(self):
        urls_2026 = WebVpnDownloader._build_rsc_webvpn_candidate_urls(
            base=self.base,
            clean_doi="10.1039/D6EB00186F",
            landing_url=self.landing_url,
        )
        self.assertEqual(urls_2026, [f"{self.base}en/content/articlepdf/2026/eb/d6eb00186f"])

        urls_2019 = WebVpnDownloader._build_rsc_webvpn_candidate_urls(
            base=self.base,
            clean_doi="10.1039/c9ta01234b",
            landing_url=f"{self.base}doi/10.1039/c9ta01234b",
        )
        self.assertEqual(urls_2019, [f"{self.base}en/content/articlepdf/2019/ta/c9ta01234b"])

    def test_rewrites_pubs_rsc_org_citation_meta_and_preserves_priority(self):
        html = (
            '<head>'
            '<meta name="citation_pdf_url" content="https://pubs.rsc.org/en/content/articlepdf/2026/eb/d6eb00186f">'
            '</head>'
            '<body><a href="/http/1DE1aiIwAFgOEEMKH7ntgyvONzR19UVjM/en/content/articlepdf/2026/eb/d6eb00186f?page=search">PDF</a></body>'
        )
        urls = WebVpnDownloader._build_rsc_webvpn_candidate_urls(
            base=self.base,
            clean_doi=self.doi,
            landing_url=self.landing_url,
            response_url=f"{self.base}en/content/articlehtml/2026/eb/d6eb00186f",
            response_html=html,
        )
        self.assertEqual(urls[0], f"{self.base}en/content/articlepdf/2026/eb/d6eb00186f?page=search")
        self.assertEqual(urls[1], f"{self.base}en/content/articlepdf/2026/eb/d6eb00186f")
        self.assertEqual(len(urls), 2)

    def test_download_via_webvpn_fetches_rsc_pdf_using_doi_fallback_when_html_lacks_link(self):
        dl = WebVpnDownloader()
        dl.vpn_healthy = True
        fake_pdf = b"%PDF-1.7\n" + b"0" * 250_000
        landing_resp = SimpleNamespace(
            status_code=200,
            url=f"{self.base}en/content/articlelanding/2026/eb/d6eb00186f",
            text="<html><body>JS-only page without articlepdf anchor</body></html>",
            content=b"<html></html>",
            headers={"Content-Type": "text/html"},
        )
        pdf_resp = SimpleNamespace(
            status_code=200,
            url=f"{self.base}en/content/articlepdf/2026/eb/d6eb00186f",
            text="",
            content=fake_pdf,
            headers={"Content-Type": "application/pdf"},
        )
        session = MagicMock()
        session.get.side_effect = [landing_resp, pdf_resp]
        dl.session = session

        with patch.object(dl, "ensure_session", return_value=True):
            result = dl.download_via_webvpn(self.doi)

        self.assertEqual(result, fake_pdf)
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(
            session.get.call_args_list[1].args[0],
            f"{self.base}en/content/articlepdf/2026/eb/d6eb00186f",
        )

    def test_download_via_webvpn_trips_auth_expired_on_rsc_landing_login_redirect_when_session_dead(self):
        dl = WebVpnDownloader()
        dl.vpn_healthy = True
        login_resp = SimpleNamespace(
            status_code=200,
            url="https://sep.ucas.ac.cn/login",
            text="<html>统一身份认证 登录</html>",
            content=b"<html>login</html>",
            headers={"Content-Type": "text/html"},
        )
        dead_auth_resp = SimpleNamespace(
            status_code=401,
            json=lambda: {"success": False},
        )
        session = MagicMock()
        session.get.side_effect = [login_resp, dead_auth_resp]
        dl.session = session

        with patch.object(dl, "ensure_session", return_value=True):
            result = dl.download_via_webvpn(self.doi)

        self.assertIsNone(result)
        self.assertFalse(dl.vpn_healthy)
        self.assertEqual(session.get.call_count, 2)

    def test_download_via_webvpn_falls_back_to_direct_rsc_pdf_on_transient_landing_redirect(self):
        dl = WebVpnDownloader()
        dl.vpn_healthy = True
        fake_pdf = b"%PDF-1.3\n" + b"0" * 250_000
        transient_login_resp = SimpleNamespace(
            status_code=200,
            url="https://libywn.ucas.ac.cn/http/xyz/connect/authorize?client_id=rsc",
            text="<html>libywn.ucas.ac.cn login</html>",
            content=b"<html>login</html>",
            headers={"Content-Type": "text/html"},
        )
        alive_auth_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {"success": True, "data": {"username": "wangchunli@ucas.ac.cn"}},
        )
        pdf_resp = SimpleNamespace(
            status_code=200,
            url=f"{self.base}en/content/articlepdf/2026/ee/d6ee05975a",
            text="",
            content=fake_pdf,
            headers={"Content-Type": "application/pdf"},
        )
        session = MagicMock()
        session.get.side_effect = [transient_login_resp, alive_auth_resp, pdf_resp]
        dl.session = session

        with patch.object(dl, "ensure_session", return_value=True):
            result = dl.download_via_webvpn("10.1039/d6ee05975a")

        self.assertEqual(result, fake_pdf)
        self.assertTrue(dl.vpn_healthy)
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual(
            session.get.call_args_list[2].args[0],
            f"{self.base}en/content/articlepdf/2026/ee/d6ee05975a",
        )

    def test_download_via_webvpn_keeps_session_alive_on_transient_pdf_login_redirect(self):
        dl = WebVpnDownloader()
        dl.vpn_healthy = True
        transient_login_resp = SimpleNamespace(
            status_code=200,
            url="https://sep.ucas.ac.cn/login",
            text="<html>统一身份认证 登录</html>",
            content=b"<html>login</html>",
            headers={"Content-Type": "text/html"},
        )
        alive_auth_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {"success": True},
        )
        session = MagicMock()
        session.get.side_effect = [transient_login_resp, alive_auth_resp]
        dl.session = session

        with patch.object(dl, "ensure_session", return_value=True):
            result = dl.download_via_webvpn("10.1038/s41467-026-00001-1")

        self.assertIsNone(result)
        self.assertTrue(dl.vpn_healthy)
        self.assertEqual(session.get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
