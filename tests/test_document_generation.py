import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote

import main
from document_generation import SECTIONS, generate_documentation
from openai_api import AnalysisError


class DocumentGenerationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "example-project"
        (self.project / "src").mkdir(parents=True)
        self.source = self.project / "src" / "main.c"
        self.source.write_text("int main(void) {\n    return 0;\n}\n", encoding="utf-8")
        self.claims = self.root / "claims.json"
        self.data = {
            "claims": [{
                "category": "function_interfaces",
                "statement": "The entry point is main(void), returning int.",
                "evidence": [{"path": "src/main.c", "start_line": 1, "end_line": 1,
                              "quote": "int main(void) {"}],
            }],
            "unknowns": ["The build command is not established by the source."],
        }
        self.save_claims()

    def save_claims(self):
        self.claims.write_text(json.dumps(self.data), encoding="utf-8")

    def test_generates_both_documents_offline_with_citations(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("openai_api.OpenAI", side_effect=AssertionError("Unexpected API client")):
            readme, report = generate_documentation(self.project, self.claims)
        markdown = readme.read_text()
        evidence = report.read_text()
        for _, heading in SECTIONS:
            self.assertIn(f"## {heading}\n", markdown)
        self.assertIn("[C1](README.generated.evidence.md#claim-1)", markdown)
        self.assertIn("main\\(void\\)", markdown)
        self.assertIn("## Claim 1", evidence)
        self.assertIn("(src/main.c#L1)", evidence)
        self.assertIn("```c\nint main(void) {\n```", evidence)
        self.assertIn("The build command is not established", markdown)
        self.assertIn("No source-backed claims were provided", markdown)
        self.assertIn("No compilation, execution, or automatic semantic verification", evidence)

    def test_each_claim_and_each_citation_is_retained(self):
        original = copy.deepcopy(self.data["claims"][0])
        self.data["claims"] = []
        for category, _ in SECTIONS:
            item = copy.deepcopy(original)
            item.update(category=category, statement=f"Statement for {category}")
            item["evidence"].append({"path": "src/main.c", "start_line": 2, "end_line": 3,
                                     "quote": "    return 0;\n}"})
            self.data["claims"].append(item)
        self.save_claims()
        readme, report = generate_documentation(self.project, self.claims)
        for index in range(1, 7):
            self.assertIn(f"[C{index}]", readme.read_text())
            self.assertIn(f"## Claim {index}\n", report.read_text())
        self.assertEqual(report.read_text().count("Source: ["), 12)
        self.assertIn("#L2-L3", report.read_text())

    def test_rejects_changed_source_before_creating_outputs(self):
        self.source.write_text("int main(int argc, char **argv) { return 0; }\n")
        with self.assertRaises(AnalysisError):
            generate_documentation(self.project, self.claims)
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_rejects_missing_cited_source(self):
        self.source.unlink()
        with self.assertRaises(AnalysisError):
            generate_documentation(self.project, self.claims)
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_rejects_malformed_empty_and_blank_claims(self):
        for content in ("not json", '{"claims":[],"unknowns":[]}',
                        '{"claims":[{"statement":"no evidence"}],"unknowns":[]}'):
            with self.subTest(content=content):
                self.claims.write_text(content)
                with self.assertRaises(ValueError):
                    generate_documentation(self.project, self.claims)
        self.data["claims"][0]["statement"] = "   "
        self.save_claims()
        with self.assertRaises(ValueError):
            generate_documentation(self.project, self.claims)
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_existing_readme_or_report_is_not_overwritten(self):
        for name in ("README.generated.md", "README.generated.evidence.md"):
            existing = self.project / name
            existing.write_text("Keep this document")
            with self.subTest(name=name), self.assertRaises(FileExistsError):
                generate_documentation(self.project, self.claims)
            self.assertEqual(existing.read_text(), "Keep this document")
            self.assertEqual(list(self.project.glob("*.md")), [existing])
            existing.unlink()

    def test_external_output_uses_relative_encoded_source_links(self):
        renamed = self.source.with_name("main [copy] #1.c")
        self.source.rename(renamed)
        self.data["claims"][0]["evidence"][0]["path"] = "src/" + renamed.name
        self.save_claims()
        output = self.root / "docs folder" / "Project README.md"
        readme, report = generate_documentation(self.project, self.claims, output)
        self.assertEqual(readme, output)
        self.assertIn("Project%20README.evidence.md#claim-1", readme.read_text())
        expected = "../example-project/src/main%20%5Bcopy%5D%20%231.c#L1"
        self.assertIn(expected, report.read_text())
        self.assertEqual((report.parent / unquote(expected.split("#")[0])).resolve(), renamed.resolve())

    def test_model_markup_is_literal_and_source_cannot_close_fence(self):
        source = '// ``` <tag>\n'
        self.source.write_text(source)
        self.data["claims"][0]["statement"] = "<script>alert(1)</script>\n# Heading [link](bad)"
        self.data["claims"][0]["evidence"][0]["quote"] = source.rstrip("\n")
        self.save_claims()
        readme, report = generate_documentation(self.project, self.claims)
        self.assertNotIn("<script>", readme.read_text())
        self.assertNotIn("\n# Heading", readme.read_text())
        self.assertIn("\\[link\\]", readme.read_text())
        self.assertIn("````c\n// ``` <tag>\n````", report.read_text())

    def test_outputs_are_deterministic(self):
        paths = generate_documentation(self.project, self.claims)
        first = [path.read_bytes() for path in paths]
        for path in paths:
            path.unlink()
        paths = generate_documentation(self.project, self.claims)
        self.assertEqual(first, [path.read_bytes() for path in paths])

    def test_failed_second_file_creation_removes_partial_first_file(self):
        original_open = Path.open

        def fail_report(path, *args, **kwargs):
            if path.name.endswith(".evidence.md"):
                raise OSError("Simulated write failure")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", fail_report), self.assertRaises(OSError):
            generate_documentation(self.project, self.claims)
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_cli_generates_from_saved_json_without_api_key(self):
        output = self.root / "docs" / "README.md"
        args = ["main.py", str(self.project), "--generate-readme", "--claims", str(self.claims),
                "--output", str(output)]
        with patch.dict(os.environ, {}, clear=True), patch("sys.argv", args), \
                contextlib.redirect_stderr(io.StringIO()) as messages:
            main.main()
        self.assertTrue(output.is_file())
        self.assertTrue(output.with_name("README.evidence.md").is_file())
        self.assertIn("Evidence report:", messages.getvalue())

    def test_cli_requires_claims_and_rejects_conflicting_modes(self):
        for flags in (["--generate-readme"], ["--claims", str(self.claims)],
                      ["--generate-readme", "--analyze"]):
            with self.subTest(flags=flags), patch("sys.argv", ["main.py", str(self.project), *flags]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                main.main()
            self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
