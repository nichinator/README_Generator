import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote

import httpx
from openai import OpenAI

from readme_generator import cli as main
from readme_generator.build_discovery import (BuildEvidence, BuildPlan, BuildStep, build_input_digest,
                             collect_build_files)
from readme_generator.document_generation import SECTIONS, generate_documentation
from readme_generator.openai_api import AnalysisError, DEFAULT_MODEL


README = """# Example project

A small C program with an `int main(void)` entry point.

## Build

Proposed, inferred commands; they have not been tested. Run from the project root
with a C compiler available:

```sh
mkdir -p .readme-build
cc src/main.c -o .readme-build/example
```
"""


def response_body(markdown=README):
    return {
        "id": "resp_readme", "object": "response", "created_at": 0,
        "status": "completed", "model": "test-model",
        "output": [{"id": "msg_readme", "type": "message", "role": "assistant",
                    "status": "completed", "content": [{"type": "output_text",
                    "text": markdown, "annotations": []}]}],
        "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
    }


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
        self.plan_file = self.root / "build-plan.json"
        self.plan = BuildPlan(
            "compiler", "inferred",
            [BuildEvidence("src/main.c", 1, 1, "Defines the entry point.")],
            ["A C compiler is available."],
            [BuildStep("Prepare output", ["mkdir", "-p", ".readme-build"]),
             BuildStep("Compile", ["cc", "src/main.c", "-o", ".readme-build/example"])],
            model="test-model",
        )
        self.save_plan()
        self.requests = []
        self.body = response_body()
        self.status = 200

        def handle(request):
            self.requests.append(request)
            if isinstance(self.body, Exception):
                raise self.body
            return httpx.Response(self.status, json=self.body)

        self.client = OpenAI(api_key="test-key", base_url="https://api.example.test/v1",
                             max_retries=0,
                             http_client=httpx.Client(transport=httpx.MockTransport(handle)))
        self.addCleanup(self.client.close)

    def save_claims(self):
        self.claims.write_text(json.dumps(self.data), encoding="utf-8")

    def save_plan(self):
        self.plan.input_digest = build_input_digest(collect_build_files(self.project))
        self.plan_file.write_text(json.dumps(self.plan.to_dict()), encoding="utf-8")

    def generate(self, output=None, **options):
        return generate_documentation(self.project, self.claims, self.plan_file, output,
                                      client=self.client, **options)

    def test_real_sdk_receives_both_inputs_and_writes_synthesized_markdown(self):
        with patch("subprocess.Popen", side_effect=AssertionError("Executed build commands")):
            readme, report = self.generate(model="chosen-model", timeout=300)
        self.assertEqual(readme.name, "README.md")
        self.assertEqual(report.name, "README.evidence.md")
        self.assertEqual(readme.read_text(), README + "\n[Documentation evidence](README.evidence.md)\n")
        evidence = report.read_text()
        self.assertIn("## Claim 1", evidence)
        self.assertIn("(src/main.c#L1)", evidence)
        self.assertIn("```c\nint main(void) {\n```", evidence)
        self.assertIn("## Build plan", evidence)
        self.assertIn('"validated": false', evidence)
        self.assertIn("No compilation, execution, or automatic semantic verification", evidence)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(request.url.path, "/v1/responses")
        payload = json.loads(request.content)
        inputs = json.loads(payload["input"])
        self.assertEqual(inputs["claims"], self.data)
        self.assertEqual(inputs["build_plan"], self.plan.to_dict())
        self.assertEqual(inputs["project_name"], self.project.name)
        self.assertEqual(payload["model"], "chosen-model")
        self.assertFalse(payload["store"])
        self.assertEqual(payload["max_output_tokens"], 16_000)
        self.assertEqual(request.extensions["timeout"]["read"], 300)
        self.assertFalse(self.client.is_closed())

    def test_every_claim_and_citation_is_retained_in_evidence_report(self):
        original = copy.deepcopy(self.data["claims"][0])
        self.data["claims"] = []
        for category, _ in SECTIONS:
            item = copy.deepcopy(original)
            item.update(category=category, statement=f"Statement for {category}")
            item["evidence"].append({"path": "src/main.c", "start_line": 2, "end_line": 3,
                                     "quote": "    return 0;\n}"})
            self.data["claims"].append(item)
        self.save_claims()
        _, report = self.generate()
        for index in range(1, 7):
            self.assertIn(f"## Claim {index}\n", report.read_text())
        self.assertEqual(report.read_text().count("Source: ["), 12)
        self.assertIn("#L2-L3", report.read_text())

    def build_result(self):
        return {
            "schema_version": 2, "plan": dict(self.plan.to_dict(), validated=True),
            "status": "passed", "success": True, "platform": "test-platform",
            "checked_at_utc": "2026-12-11T00:00:00+00:00", "missing_tools": [],
            "limitations": ["Local build only."],
            "input_sha256": {"src/main.c": hashlib.sha256(self.source.read_bytes()).hexdigest()},
            "steps": [{"argv": step.argv, "status": "passed", "returncode": 0,
                       "output": "Private build log"} for step in self.plan.steps],
        }

    def test_build_result_summary_is_sent_but_logs_remain_local(self):
        result = self.build_result()
        _, evidence = self.generate(build_result=result)
        inputs = json.loads(json.loads(self.requests[-1].content)["input"])
        self.assertEqual(inputs["build_validation"]["status"], "passed")
        self.assertNotIn("Private build log", json.dumps(inputs))
        self.assertIn("Private build log", evidence.read_text())
        self.assertNotIn("Commands were not executed.", evidence.read_text())

    def test_stale_mismatched_and_false_success_results_stop_before_api(self):
        for change in ("hash", "plan", "missing_step", "failed_step", "status", "missing_tools"):
            result = self.build_result()
            if change == "hash":
                result["input_sha256"]["src/main.c"] = "stale"
            elif change == "plan":
                result["plan"]["model"] = "different-plan"
            elif change == "missing_step":
                result["steps"].pop()
            elif change == "failed_step":
                result["steps"][0]["returncode"] = 1
            elif change == "status":
                result["status"] = "failed"
            else:
                result["missing_tools"] = ["cc"]
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.generate(build_result=result)
        self.assertEqual(self.requests, [])

    def test_rejects_changed_or_missing_cited_source_before_api(self):
        self.source.write_text("int main(int argc, char **argv) { return 0; }\n")
        with self.assertRaises(AnalysisError):
            self.generate()
        self.source.unlink()
        with self.assertRaises(AnalysisError):
            self.generate()
        self.assertEqual(self.requests, [])
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_rejects_malformed_empty_and_blank_claims_before_api(self):
        for content in ("not json", '{"claims":[],"unknowns":[]}',
                        '{"claims":[{"statement":"no evidence"}],"unknowns":[]}'):
            with self.subTest(content=content):
                self.claims.write_text(content)
                with self.assertRaises(ValueError):
                    self.generate()
        self.data["claims"][0]["statement"] = "   "
        self.save_claims()
        with self.assertRaises(ValueError):
            self.generate()
        self.assertEqual(self.requests, [])

    def test_invalid_stale_or_unsafe_build_plan_fails_before_api(self):
        original = self.plan.to_dict()
        cases = ["not json", "{}"]
        for change in ({"schema_version": 2}, {"input_digest": "stale"},
                       {"evidence": [{"path": "missing.c", "start_line": 1, "end_line": 1,
                                      "reason": "Absent"}]},
                       {"steps": [{"description": "Unsafe", "argv": ["sh", "-c", "bad"]}]}):
            cases.append(json.dumps(dict(original, **change)))
        for content in cases:
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.plan_file.write_text(content)
                self.generate()
        self.plan_file.unlink()
        with self.assertRaises(FileNotFoundError):
            self.generate()
        self.assertEqual(self.requests, [])
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_changed_build_configuration_is_rejected(self):
        (self.project / "Makefile").write_text("all:\n\tcc src/main.c -o app\n")
        with self.assertRaisesRegex(ValueError, "Build inputs changed"):
            self.generate()
        self.assertEqual(self.requests, [])

    def test_unsupported_plan_is_sent_without_inventing_commands(self):
        self.plan.system = "unsupported"
        self.plan.steps = []
        self.save_plan()
        self.body = response_body("# Example\n\nSupported build instructions are unavailable.\n")
        self.generate()
        plan = json.loads(json.loads(self.requests[0].content)["input"])["build_plan"]
        self.assertEqual(plan["steps"], [])
        self.assertEqual(plan["system"], "unsupported")

    def test_existing_readme_report_or_symlink_is_not_overwritten(self):
        for name in ("README.md", "README.evidence.md"):
            existing = self.project / name
            existing.write_text("Keep this document")
            with self.subTest(name=name), self.assertRaises(FileExistsError):
                self.generate()
            self.assertEqual(existing.read_text(), "Keep this document")
            self.assertEqual(list(self.project.glob("*.md")), [existing])
            existing.unlink()
        (self.project / "README.md").symlink_to(self.project / "missing.md")
        with self.assertRaises(FileExistsError):
            self.generate()
        self.assertEqual(self.requests, [])

    def test_external_output_uses_relative_encoded_source_links(self):
        renamed = self.source.with_name("main [copy] #1.c")
        self.source.rename(renamed)
        relative = "src/" + renamed.name
        self.data["claims"][0]["evidence"][0]["path"] = relative
        self.plan.evidence[0].path = relative
        self.plan.steps[1].argv[1] = relative
        self.save_claims()
        self.save_plan()
        output = self.root / "docs folder" / "Project README.md"
        readme, report = self.generate(output)
        self.assertEqual(readme, output)
        self.assertIn("Project%20README.evidence.md", readme.read_text())
        expected = "../example-project/src/main%20%5Bcopy%5D%20%231.c#L1"
        self.assertIn(expected, report.read_text())
        self.assertEqual((report.parent / unquote(expected.split("#")[0])).resolve(), renamed.resolve())
        plan = json.loads(json.loads(self.requests[0].content)["input"])["build_plan"]
        self.assertIn("'src/main [copy] #1.c'", plan["steps"][1]["command"])

    def test_evidence_report_escapes_markup_and_preserves_source_fences(self):
        source = '// ``` <tag>\n'
        self.source.write_text(source)
        self.data["claims"][0]["statement"] = "<script>alert(1)</script>\n# Heading [link](bad)"
        self.data["claims"][0]["evidence"][0]["quote"] = source.rstrip("\n")
        self.plan.assumptions = ["A ``` fence in data"]
        self.save_claims()
        self.save_plan()
        _, report = self.generate()
        self.assertNotIn("<script>", report.read_text())
        self.assertNotIn("\n# Heading", report.read_text())
        self.assertIn("\\[link\\]", report.read_text())
        self.assertIn("````c\n// ``` <tag>\n````", report.read_text())
        self.assertIn("\\u0060\\u0060\\u0060", report.read_text())

    def test_refused_incomplete_empty_and_non_markdown_responses_leave_no_files(self):
        refusal = response_body()
        refusal["output"][0]["content"] = [{"type": "refusal", "refusal": "No."}]
        incomplete = response_body()
        incomplete.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        empty = response_body()
        empty["output"] = []
        for body in (refusal, incomplete, empty, response_body("  "),
                     response_body("```markdown\n# Example\n```"), response_body("Here is your README:")):
            self.body = body
            with self.subTest(body=body), self.assertRaises(AnalysisError):
                self.generate(self.root / "new docs" / "README.md")
            self.assertFalse((self.root / "new docs").exists())

    def test_api_errors_and_timeouts_leave_no_files_or_private_details(self):
        for status in (401, 429, 500):
            self.status = status
            self.body = {"error": {"message": "private input"}}
            with self.subTest(status=status), self.assertRaises(AnalysisError) as raised:
                self.generate()
            self.assertIn(f"HTTP {status}", str(raised.exception))
            self.assertNotIn("private input", str(raised.exception))
        self.body = httpx.ReadTimeout("private input")
        with self.assertRaisesRegex(AnalysisError, "timed out"):
            self.generate()
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_missing_key_payload_limit_and_invalid_timeout_fail_before_network(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("readme_generator.document_generation.OpenAI") as factory, \
                self.assertRaisesRegex(AnalysisError, "OPENAI_API_KEY"):
            generate_documentation(self.project, self.claims, self.plan_file)
        factory.assert_not_called()
        for timeout in (0, -1, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.generate(timeout=timeout)
        self.data["unknowns"] = ["x" * 200_001]
        self.save_claims()
        with self.assertRaisesRegex(ValueError, "exceeds"):
            self.generate()
        self.assertEqual(self.requests, [])

    def test_environment_and_default_model(self):
        with patch.dict(os.environ, {}, clear=True):
            self.generate(self.root / "default.md")
        self.assertEqual(json.loads(self.requests[-1].content)["model"], DEFAULT_MODEL)
        with patch.dict(os.environ, {"OPENAI_MODEL": "environment-model"}):
            self.generate(self.root / "environment.md")
        self.assertEqual(json.loads(self.requests[-1].content)["model"], "environment-model")

    def test_owned_client_is_closed_on_success_and_failure(self):
        for body in (response_body(), response_body("")):
            self.body = body
            client = OpenAI(api_key="test-key", max_retries=0,
                            http_client=httpx.Client(transport=httpx.MockTransport(
                                lambda request: httpx.Response(200, json=self.body))))
            with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), \
                    patch("readme_generator.document_generation.OpenAI", return_value=client):
                if body["output"][0]["content"][0]["text"]:
                    paths = generate_documentation(self.project, self.claims, self.plan_file)
                    for path in paths:
                        path.unlink()
                else:
                    with self.assertRaises(AnalysisError):
                        generate_documentation(self.project, self.claims, self.plan_file)
            self.assertTrue(client.is_closed())

    def test_failed_second_file_creation_removes_partial_first_file(self):
        original_open = Path.open

        def fail_report(path, *args, **kwargs):
            if path.name.endswith(".evidence.md"):
                raise OSError("Simulated write failure")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", fail_report), self.assertRaises(OSError):
            self.generate()
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_cli_passes_both_inputs_model_timeout_and_output(self):
        output = self.root / "docs" / "README.md"
        args = ["main.py", str(self.project), "--generate-readme", "--claims", str(self.claims),
                "--build-plan", str(self.plan_file), "--model", "cli-model", "--timeout", "300",
                "--output", str(output)]
        with patch("sys.argv", args), patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), \
                patch("readme_generator.document_generation.OpenAI", return_value=self.client), \
                contextlib.redirect_stderr(io.StringIO()) as messages:
            main.main()
        self.assertTrue(output.is_file())
        self.assertTrue(output.with_name("README.evidence.md").is_file())
        self.assertIn("Evidence report:", messages.getvalue())
        self.assertEqual(json.loads(self.requests[0].content)["model"], "cli-model")
        self.assertEqual(self.requests[0].extensions["timeout"]["read"], 300)

    def test_cli_reports_api_failure_without_creating_outputs(self):
        args = ["main.py", str(self.project), "--generate-readme", "--claims", str(self.claims),
                "--build-plan", str(self.plan_file)]
        with patch("sys.argv", args), patch.dict(os.environ, {}, clear=True), \
                contextlib.redirect_stderr(io.StringIO()) as messages, \
                self.assertRaises(SystemExit) as raised:
            main.main()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("OPENAI_API_KEY", messages.getvalue())
        self.assertEqual(list(self.project.glob("*.md")), [])

    def test_cli_requires_both_inputs_and_rejects_conflicting_modes(self):
        for flags in (["--generate-readme"], ["--claims", str(self.claims)],
                      ["--generate-readme", "--claims", str(self.claims)],
                      ["--generate-readme", "--build-plan", str(self.plan_file)],
                      ["--generate-readme", "--analyze"],
                      ["--build-plan", str(self.plan_file)],
                      ["--validate-build", "--build-plan", str(self.plan_file), "--model", "test"]):
            with self.subTest(flags=flags), patch("sys.argv", ["main.py", str(self.project), *flags]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                main.main()
            self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
