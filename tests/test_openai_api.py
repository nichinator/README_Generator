import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from openai import OpenAI

from readme_generator import cli as main
from readme_generator.openai_api import AnalysisError, ProjectAnalysis, analyze_source_files
from readme_generator.preprocessing import collect_source_files


FILES = [{"path": "src/main.c", "content": "1: int main(void) {\n2:     return 0;\n3: }"}]
CLAIMS = {
    "claims": [{
        "category": "function_interfaces",
        "statement": "The entry point is main(void), returning int.",
        "evidence": [{"path": "src/main.c", "start_line": 1, "end_line": 1,
                      "quote": "int main(void) {"}],
    }],
    "unknowns": ["The build command is not established by the source."],
}


def response_body(data=CLAIMS):
    return {
        "id": "resp_test", "object": "response", "created_at": 0,
        "status": "completed", "model": "test-model",
        "output": [{"id": "msg_test", "type": "message", "role": "assistant",
                    "status": "completed", "content": [{"type": "output_text",
                    "text": json.dumps(data), "annotations": []}]}],
        "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
    }


class AnalysisTests(unittest.TestCase):
    def run_response(self, body, *, status=200, files=None, model="test-model", timeout=120.0,
                     max_revisions=2):
        self.requests = []

        def handle(request):
            self.requests.append(request)
            result = body[min(len(self.requests) - 1, len(body) - 1)] if isinstance(body, list) else body
            return httpx.Response(status, json=result)

        with OpenAI(api_key="test-key", base_url="https://api.example.test/v1",
                    max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handle))) as client:
            result = analyze_source_files(FILES if files is None else files,
                                          client=client, model=model, timeout=timeout,
                                          max_revisions=max_revisions)
            self.assertFalse(client.is_closed())
            return result

    def test_real_sdk_parses_claims_and_sends_numbered_source(self):
        analysis = self.run_response(response_body())
        self.assertEqual(analysis.model_dump(), CLAIMS)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        payload = json.loads(request.content)
        self.assertEqual(request.url.path, "/v1/responses")
        self.assertEqual(json.loads(payload["input"]), {"files": FILES})
        self.assertEqual(payload["model"], "test-model")
        self.assertFalse(payload["store"])
        self.assertTrue(payload["text"]["format"]["strict"])

    def test_fabricated_citations_are_rejected(self):
        for changes in ({"path": "missing.c"}, {"end_line": 99},
                        {"start_line": 3, "end_line": 1},
                        {"quote": "int main(int argc, char **argv) {"}):
            with self.subTest(changes=changes):
                data = copy.deepcopy(CLAIMS)
                data["claims"][0]["evidence"][0].update(changes)
                with self.assertRaises(AnalysisError):
                    self.run_response(response_body(data))
                self.assertEqual(len(self.requests), 3)

    def test_revision_receives_all_errors_and_preserves_source(self):
        invalid = copy.deepcopy(CLAIMS)
        evidence = invalid["claims"][0]["evidence"]
        evidence[0]["quote"] = "int main() {"
        evidence.append(dict(evidence[0], path="missing.c"))
        evidence.append(dict(evidence[0], end_line=99))
        with self.assertLogs("readme_generator.openai_api", level="WARNING") as logs:
            result = self.run_response([response_body(invalid), response_body()])
        self.assertEqual(result.model_dump(), CLAIMS)
        self.assertEqual(len(self.requests), 2)
        self.assertIn("revision 1/2", logs.output[0])
        request = json.loads(self.requests[1].content)
        feedback = json.loads(request["input"])
        self.assertEqual(feedback["files"], FILES)
        self.assertEqual(feedback["previous_analysis"], invalid)
        for fragment in ("evidence mismatch", "unknown file", "invalid evidence line range",
                         "Actual source: 'int main(void) {'"):
            self.assertIn(fragment, feedback["validation_errors"])
        self.assertFalse(request["store"])
        self.assertTrue(request["text"]["format"]["strict"])
        self.assertIn("complete corrected analysis", request["instructions"].replace("\n", " "))

    def test_second_revision_uses_latest_draft_and_rechecks_entire_result(self):
        first = copy.deepcopy(CLAIMS)
        first["claims"][0]["evidence"][0]["quote"] = "wrong quote"
        second = copy.deepcopy(CLAIMS)
        second["claims"].append(copy.deepcopy(second["claims"][0]))
        second["claims"][1]["evidence"][0]["end_line"] = 99
        result = self.run_response([response_body(first), response_body(second), response_body()])
        self.assertEqual(result.model_dump(), CLAIMS)
        self.assertEqual(len(self.requests), 3)
        feedback = json.loads(json.loads(self.requests[2].content)["input"])
        self.assertEqual(feedback["previous_analysis"], second)
        self.assertIn("Claim 2", feedback["validation_errors"])
        self.assertNotIn("wrong quote", feedback["validation_errors"])

    def test_revision_limit_returns_detailed_error(self):
        invalid = copy.deepcopy(CLAIMS)
        invalid["claims"][0]["evidence"][0]["quote"] = "wrong quote"
        with self.assertRaisesRegex(AnalysisError, "failed after 2 revision") as raised:
            self.run_response(response_body(invalid))
        self.assertEqual(len(self.requests), 3)
        self.assertIn("src/main.c:1-1", str(raised.exception))
        self.assertIn("Actual source:", str(raised.exception))

    def test_revision_can_be_disabled(self):
        invalid = copy.deepcopy(CLAIMS)
        invalid["claims"][0]["evidence"][0]["quote"] = "wrong quote"
        with self.assertRaisesRegex(AnalysisError, "failed after 0 revision"):
            self.run_response(response_body(invalid), max_revisions=0)
        self.assertEqual(len(self.requests), 1)

    def test_invalid_revision_limit_is_rejected(self):
        for limit in (-1, 1.5, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                analyze_source_files(FILES, max_revisions=limit)

    def test_multiline_quote_preserves_indentation(self):
        data = copy.deepcopy(CLAIMS)
        data["claims"][0]["evidence"][0].update(
            end_line=3, quote="int main(void) {\n    return 0;\n}")
        self.run_response(response_body(data))

    def test_refusal_incomplete_empty_and_invalid_output(self):
        refusal = response_body()
        refusal["output"][0]["content"] = [{"type": "refusal", "refusal": "No."}]
        incomplete = response_body()
        incomplete.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        empty = response_body()
        empty["output"] = []
        invalid = response_body({"claims": [{"statement": "No evidence"}], "unknowns": []})
        for body in (refusal, incomplete, empty, invalid):
            with self.subTest(body=body), self.assertRaises(AnalysisError):
                self.run_response(body)
            self.assertEqual(len(self.requests), 1)

        bad_citation = copy.deepcopy(CLAIMS)
        bad_citation["claims"][0]["evidence"][0]["quote"] = "wrong quote"
        with self.assertRaisesRegex(AnalysisError, "refused"):
            self.run_response([response_body(bad_citation), refusal])
        self.assertEqual(len(self.requests), 2)

    def test_api_errors_do_not_expose_response_body(self):
        for status in (401, 429, 500):
            with self.subTest(status=status), self.assertRaises(AnalysisError) as raised:
                self.run_response({"error": {"message": "private source code"}}, status=status)
            self.assertIn(f"HTTP {status}", str(raised.exception))
            self.assertNotIn("private source code", str(raised.exception))
            self.assertEqual(len(self.requests), 1)

    def test_missing_key_and_oversized_input_fail_before_network(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(AnalysisError, "OPENAI_API_KEY"):
                analyze_source_files(FILES)
        with self.assertRaises(ValueError):
            analyze_source_files([])
        with self.assertRaises(ValueError):
            analyze_source_files(FILES + FILES)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            analyze_source_files([{"path": "large.c", "content": "x" * 200_001}])

    def test_environment_model(self):
        with patch.dict(os.environ, {"OPENAI_MODEL": "chosen-model"}):
            self.run_response(response_body(), model=None)
        self.assertEqual(json.loads(self.requests[0].content)["model"], "chosen-model")

    def test_timeout_reaches_http_transport(self):
        self.run_response(response_body(), timeout=300)
        self.assertEqual(self.requests[0].extensions["timeout"]["read"], 300)

    def test_timeout_messages_identify_phase_without_leaking_details(self):
        for exception, expected in ((httpx.ReadTimeout, "waiting for response data"),
                                    (httpx.ConnectTimeout, "connecting to OpenAI")):
            def handle(request):
                raise exception("private request details", request=request)

            with self.subTest(exception=exception), OpenAI(
                api_key="test-key", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(handle)),
            ) as client:
                with self.assertRaises(AnalysisError) as raised:
                    analyze_source_files(FILES, client=client, timeout=300)
                message = str(raised.exception)
                self.assertIn(expected, message)
                self.assertIn("300 seconds", message)
                self.assertNotIn("private request details", message)

    def test_invalid_timeout_is_rejected_before_network(self):
        for timeout in (0, -1, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                analyze_source_files(FILES, timeout=timeout)

    def test_cli_passes_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "main.c").write_text("int main(void) { return 0; }\n")
            args = ["main.py", directory, "--analyze", "--timeout", "300"]
            with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    patch("readme_generator.openai_api.analyze_source_files",
                          return_value=ProjectAnalysis.model_validate(CLAIMS)) as analyze:
                main.main()
                analyze.assert_called_once_with(collect_source_files(project), model=None, timeout=300)

    def test_cli_writes_json_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "main.c").write_text("int main(void) { return 0; }\n")
            output = project / "claims.json"
            args = ["main.py", directory, "--analyze", "--output", str(output)]
            with patch("sys.argv", args), contextlib.redirect_stderr(io.StringIO()):
                with patch("readme_generator.openai_api.analyze_source_files",
                           return_value=ProjectAnalysis.model_validate(CLAIMS)) as analyze:
                    main.main()
                    analyze.assert_called_once_with(collect_source_files(project), model=None)
                    self.assertEqual(json.loads(output.read_text()), CLAIMS)
                    with self.assertRaises(SystemExit):
                        main.main()
                    self.assertEqual(analyze.call_count, 1)
                    self.assertEqual(json.loads(output.read_text()), CLAIMS)


if __name__ == "__main__":
    unittest.main()
