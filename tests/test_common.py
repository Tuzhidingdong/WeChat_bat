import unittest
from datetime import timezone
from scripts.common import normalize_url,normalize_title,parse_datetime,html_to_text
class CommonTests(unittest.TestCase):
    def test_normalize_url_removes_tracking_only(self):
        self.assertEqual(normalize_url("HTTPS://Example.com/a/?utm_source=x&id=4#frag"),"https://example.com/a?id=4")
    def test_normalize_title(self):self.assertEqual(normalize_title("New AI — Model 3.0!"),"newaimodel30")
    def test_parse_datetime(self):self.assertEqual(parse_datetime("2026-11-09T01:00:00Z").tzinfo,timezone.utc)
    def test_html_to_text_skips_script(self):self.assertEqual(html_to_text("<p>A</p><script>secret()</script><p>B</p>"),"A B")
if __name__=="__main__":unittest.main()
