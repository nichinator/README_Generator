"""Exercise the full pipeline with real SDK parsing and mocked HTTP responses."""

from contextlib import ExitStack, redirect_stderr
import copy
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import httpx
from openai import OpenAI

from readme_generator.cli import main
from readme_generator.openai_api import AnalysisError
from readme_generator.pipeline import run_pipeline


CLAIMS = {
    "claims": [{"category": "description", "statement": "A small C program.",
                "evidence": [{"path": "main.c", "start_line": 1, "end_line": 1,
                              "quote": "int main(void) { return 0; }"}]}],
    "unknowns": [],
}
PLAN = {
    "system": "compiler", "origin": "inferred",
    "evidence": [{"path": "main.c", "start_line": 1, "end_line": 1,
                  "reason": "Defines an entry point."}],
    "assumptions": ["A C compiler is available."],
    "steps": [{"description": "Create output directory", "argv": ["mkdir", "-p", ".readme-build"]},
              {"description": "Compile", "argv": ["cc", "main.c", "-o", ".readme-build/app"]}],
}


def response(data):
    return {
        "id": "resp_test", "object": "response", "created_at": 0,
        "status": "completed", "model": "test-model",
        "output": [{"id": "msg_test", "type": "message", "role": "assistant",
                    "status": "completed", "content": [{"type": "output_text",
                    "text": data if isinstance(data, str) else json.dumps(data), "annotations": []}]}],
        "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
    }


class PipelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        (self.project / "main.c").write_text("int main(void) { return 0; }\n")
        (self.project / "README.md").write_text("Original README\n")
        self.responses = [response(CLAIMS), response(PLAN), response("# Example\n\nGenerated documentation.\n")]
        self.requests = []
        self.after_request = lambda count: None
        self.clients = []

        def handle(request):
            self.requests.append(json.loads(request.content))
            body = self.responses[(len(self.requests) - 1) % 3]
            self.after_request(len(self.requests))
            return httpx.Response(200, json=body)

        def factory(**options):
            client = OpenAI(api_key="test-key", base_url="https://api.example.test/v1", max_retries=0,
                            http_client=httpx.Client(transport=httpx.MockTransport(handle)))
            self.clients.append(client)
            self.addCleanup(client.close)
            return client

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}))
        for module in ("openai_api", "build_discovery", "document_generation"):
            stack.enter_context(patch(f"readme_generator.{module}.OpenAI", side_effect=factory))

    def test_full_run_preserves_project_and_saves_intermediates_without_building(self):
        messages = []
        with patch("subprocess.Popen", side_effect=AssertionError("Unexpected build execution")):
            result = run_pipeline(self.project, model="chosen-model", timeout=300, progress=messages.append)
        self.assertTrue(result.success)
        self.assertEqual(result.run_directory.parent, self.project / ".readme-gen")
        self.assertEqual((self.project / "README.md").read_text(), "Original README\n")
        self.assertEqual(json.loads((result.run_directory / "claims.json").read_text()), CLAIMS)
        self.assertTrue((result.run_directory / "build-plan.json").is_file())
        self.assertTrue(result.readme.is_file())
        self.assertTrue(result.evidence.is_file())
        self.assertIn("../../main.c#L1", result.evidence.read_text())
        self.assertFalse((result.run_directory / "build-result.json").exists())
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(all(request["model"] == "chosen-model" for request in self.requests))
        self.assertTrue(all(client.is_closed() for client in self.clients))
        self.assertIn("[4/4]", "\n".join(messages))
        self.assertNotIn("build_validation", json.loads(self.requests[-1]["input"]))

    def test_repeated_runs_get_separate_folders(self):
        first = run_pipeline(self.project)
        second = run_pipeline(self.project)
        self.assertNotEqual(first.run_directory, second.run_directory)
        self.assertEqual(len(self.requests), 6)
        self.assertTrue(first.readme.is_file())

    def test_custom_output_and_run_directory(self):
        run = self.root / "saved run"
        output = self.root / "docs" / "Generated README.md"
        result = run_pipeline(self.project, run_directory=run, output=output)
        self.assertEqual(result.run_directory, run)
        self.assertEqual(result.readme, output)
        self.assertTrue(output.is_file())
        self.assertTrue((run / "claims.json").is_file())

    def test_missing_tools_result_reaches_documents_and_cli_exits_nonzero(self):
        run = self.root / "run"
        with patch("readme_generator.build_validation.shutil.which", return_value=None), \
                redirect_stderr(io.StringIO()) as messages, self.assertRaises(SystemExit) as raised:
            main([str(self.project), "--all", "--validate-build", "--run-dir", str(run)])
        self.assertEqual(raised.exception.code, 1)
        report = json.loads((run / "build-result.json").read_text())
        self.assertEqual(report["status"], "missing_tools")
        summary = json.loads(self.requests[-1]["input"])["build_validation"]
        self.assertEqual(summary["status"], "missing_tools")
        self.assertNotIn("input_sha256", summary)
        self.assertNotIn("project", summary)
        self.assertIn("missing_tools", (run / "README.evidence.md").read_text())
        self.assertNotIn("Commands were not executed.", (run / "README.evidence.md").read_text())
        self.assertIn("Documentation generated", messages.getvalue())

    @unittest.skipUnless(shutil.which("cc") and shutil.which("mkdir"), "C compiler required")
    def test_actual_build_is_connected_to_readme_generation(self):
        result = run_pipeline(self.project, validate=True)
        self.assertTrue(result.success)
        self.assertEqual(result.build_status, "passed")
        summary = json.loads(self.requests[-1]["input"])["build_validation"]
        self.assertTrue(summary["success"])
        self.assertEqual(summary["status"], "passed")
        self.assertFalse((self.project / ".readme-build").exists())
        report = json.loads((result.run_directory / "build-result.json").read_text())
        self.assertNotIn(".readme-gen", " ".join(report["input_sha256"]))
        self.assertIn("Status: **passed**", result.evidence.read_text())

    @unittest.skipUnless(shutil.which("make"), "Make required")
    def test_failed_build_still_generates_documentation(self):
        (self.project / "Makefile").write_text("app:\n\tfalse\n")
        plan = copy.deepcopy(PLAN)
        plan.update(system="make", steps=[{"description": "Build", "argv": ["make", "-B", "app"]}])
        self.responses[1] = response(plan)
        result = run_pipeline(self.project, validate=True)
        self.assertFalse(result.success)
        self.assertEqual(result.build_status, "failed")
        self.assertTrue(result.readme.is_file())
        self.assertEqual(json.loads(self.requests[-1]["input"])["build_validation"]["status"], "failed")

    def test_generation_failure_preserves_completed_stages(self):
        self.responses[2] = response("")
        run = self.root / "run"
        with self.assertRaisesRegex(AnalysisError, "Generating documentation failed"):
            run_pipeline(self.project, run_directory=run)
        self.assertTrue((run / "claims.json").is_file())
        self.assertTrue((run / "build-plan.json").is_file())
        self.assertFalse((run / "README.md").exists())

    def test_changed_project_stops_before_synthesis(self):
        def change(count):
            if count == 2:
                (self.project / "extra.c").write_text("int extra(void) { return 1; }\n")
        self.after_request = change
        with self.assertRaisesRegex(AnalysisError, "Project inputs changed"):
            run_pipeline(self.project)
        self.assertEqual(len(self.requests), 2)

    def test_preflight_rejects_existing_outputs_and_run_directory_without_api_calls(self):
        output = self.root / "output.md"
        evidence = self.root / "output.evidence.md"
        for existing in (output, evidence):
            existing.write_text("Preserve me")
            with self.assertRaises(FileExistsError):
                run_pipeline(self.project, output=output)
            self.assertEqual(existing.read_text(), "Preserve me")
            existing.unlink()
        with self.assertRaises(FileExistsError):
            run_pipeline(self.project, run_directory=self.project)
        self.assertEqual(self.requests, [])

    def test_missing_key_and_empty_project_fail_before_creating_run_folder(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(AnalysisError, "OPENAI_API_KEY"):
            run_pipeline(self.project)
        self.assertFalse((self.project / ".readme-gen").exists())
        (self.project / "main.c").unlink()
        with self.assertRaisesRegex(ValueError, "No C/C\\+\\+ source"):
            run_pipeline(self.project)
        self.assertEqual(self.requests, [])

    def test_cli_rejects_conflicting_options_before_api_calls(self):
        for flags in (["--all", "--analyze"], ["--all", "--claims", "claims.json"],
                      ["--all", "--build-plan", "plan.json"], ["--all", "--build-timeout", "3"],
                      ["--run-dir", "run"], ["--all", "--timeout", "nan"],
                      ["--analyze", "--validate-build"]):
            with self.subTest(flags=flags), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                main([str(self.project), *flags])
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.requests, [])

    def test_interrupt_has_conventional_exit_status(self):
        with patch("readme_generator.pipeline.analyze_source_files", side_effect=KeyboardInterrupt), \
                redirect_stderr(io.StringIO()) as messages, self.assertRaises(SystemExit) as raised:
            main([str(self.project), "--all"])
        self.assertEqual(raised.exception.code, 130)
        self.assertIn("Run folder:", messages.getvalue())
        self.assertNotIn("Traceback", messages.getvalue())


if __name__ == "__main__":
    unittest.main()
