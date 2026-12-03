import json,tempfile,unittest,sys
from pathlib import Path
from scripts.render_wechat import render
from scripts.preflight import main as preflight_main
class RendererTests(unittest.TestCase):
    def test_renderer_escapes_unsafe_markup_and_keeps_inline_styles(self):
        output=render("# Page title\n\n## Heading\n\n<script>alert(1)</script> **bold**")
        self.assertIn("font-size:20px",output);self.assertIn("&lt;script&gt;",output);self.assertIn("<strong>bold</strong>",output)

    def test_bare_latex_equation_and_intrinsic_fraction_rule(self):
        output = render(r"γ* = \frac{Eslab - N · Ebulk}{2A}")
        self.assertNotIn(r"\frac", output)
        self.assertNotIn("<table", output)
        self.assertIn("<sup", output)
        self.assertIn("border-bottom:1px solid #1c2e2a", output)
        self.assertIn("display:inline-block;vertical-align:middle", output)
        self.assertIn("Eslab - N · Ebulk", output)
        self.assertIn("2A", output)

    def test_nested_fraction_sqrt_and_inline_delimiters(self):
        output = render(r"Free energy: $\frac{1}{1+\frac{K}{C}}$ and \( \sqrt{x^2} \)")
        self.assertNotIn(r"\frac", output)
        self.assertNotIn(r"\sqrt", output)
        self.assertIn("border-bottom:1px solid #1c2e2a", output)
        self.assertIn("√", output)
        self.assertIn("<sup", output)

    def test_display_latex_delimiter_is_rendered(self):
        output = render(r"\[\Delta G = \frac{a}{b}\]")
        self.assertIn("Δ", output)
        self.assertNotIn(r"\frac", output)
        self.assertIn("text-align:center", output)


    def test_bare_greek_equation_without_fraction_is_recovered(self):
        output = render(r"\Delta G^* = \Delta H - T\Delta S")
        self.assertNotIn(r"\Delta", output)
        self.assertIn("Δ", output)
        self.assertIn("<sup", output)

    def test_bare_fraction_inside_prose_is_recovered(self):
        output = render(r"The normalized term is \frac{a}{b} in this expression.")
        self.assertNotIn(r"\frac", output)
        self.assertIn("border-bottom:1px solid #1c2e2a", output)


    def test_malformed_fraction_does_not_crash_or_recurse(self):
        output = render(r"Malformed formula: $\frac{a}{b$")
        self.assertIn("Malformed formula:", output)
        self.assertIn("display:inline-block", output)

    def test_preflight_passes_local_assets(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/"assets").mkdir();(root/"assets"/"body.png").write_bytes(b"png");(root/"cover.jpg").write_bytes(b"jpg")
            (root/"article.html").write_text('<section><p>Body with <a href="https://source.example">source</a>.</p><img src="" data-local-path="assets/body.png"/></section>',encoding="utf-8")
            (root/"metadata.json").write_text(json.dumps({"title":"A useful AI research update","author":"Editor","digest":"A short summary.","cover_image":"cover.jpg"}),encoding="utf-8")
            old=sys.argv
            try:
                sys.argv=["preflight.py",str(root/"article.html"),"--metadata",str(root/"metadata.json"),"--report",str(root/"result.json")]
                self.assertEqual(preflight_main(),0)
            finally:sys.argv=old

    def test_preflight_blocks_unrendered_latex(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "article.html").write_text(
                r"<p>γ* = \frac{Eslab - N · Ebulk}{2A}</p>",
                encoding="utf-8",
            )
            (root / "metadata.json").write_text(
                json.dumps({"title": "Surface energy"}),
                encoding="utf-8",
            )
            old = sys.argv
            try:
                sys.argv = ["preflight.py", str(root / "article.html"), "--metadata", str(root / "metadata.json")]
                self.assertEqual(preflight_main(), 1)
            finally:
                sys.argv = old

    def test_preflight_blocks_template_placeholders(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/"a.html").write_text("<p>请根据来源撰写中文稿。待编辑</p>",encoding="utf-8")
            (root/"metadata.json").write_text(json.dumps({"title":"待编辑"}),encoding="utf-8")
            old=sys.argv
            try:
                sys.argv=["preflight.py",str(root/"a.html"),"--metadata",str(root/"metadata.json")]
                self.assertEqual(preflight_main(),1)
            finally:sys.argv=old
if __name__=="__main__":unittest.main()
