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

from readme_generator.build_discovery import collect_build_files, discover_build_plan, load_build_plan
from readme_generator.openai_api import AnalysisError
from readme_generator import cli as main


MAKE_PLAN = {
    "system": "make", "origin": "discovered",
    "evidence": [{"path": "Makefile", "start_line": 1, "end_line": 2,
                  "reason": "Defines the app target and its compiler command."}],
    "assumptions": ["The app target builds the program."],
    "steps": [{"description": "Build app target", "argv": ["make", "-B", "-f", "Makefile", "app"]}],
}


def response_body(plan):
    return {
        "id": "resp_build_test", "object": "response", "created_at": 0,
        "status": "completed", "model": "test-model", "parallel_tool_calls": False,
        "tool_choice": "auto", "tools": [],
        "output": [{"id": "msg_test", "type": "message", "role": "assistant",
                    "status": "completed", "content": [{"type": "output_text",
                    "text": json.dumps(plan), "annotations": []}]}],
    }


class APIDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)
        (self.project / "Makefile").write_text("app: main.c\n\tcc main.c -o app\n")
        (self.project / "main.c").write_text("int main(void) { return 0; }\n")

    def discover(self, body=None, *, status=200, system="auto", model="test-model", timeout=25):
        self.requests = []

        def handle(request):
            self.requests.append(request)
            if isinstance(body, Exception):
                raise body
            return httpx.Response(status, json=body if body is not None else response_body(MAKE_PLAN))

        with OpenAI(api_key="test-key", base_url="https://api.example.test/v1", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handle))) as client:
            plan = discover_build_plan(self.project, system, model=model, timeout=timeout, client=client)
            self.assertFalse(client.is_closed())
            return plan

    def test_api_decides_system_target_and_flags_even_when_cmake_exists(self):
        (self.project / "CMakeLists.txt").write_text("project(example C)\n")
        with patch("subprocess.Popen", side_effect=AssertionError("Discovery executed commands")):
            plan = self.discover()
        self.assertEqual(plan.system, "make")
        self.assertEqual(plan.steps[0].argv, MAKE_PLAN["steps"][0]["argv"])
        self.assertEqual(plan.to_dict()["generated_by"], "openai")
        self.assertFalse(plan.to_dict()["validated"])
        self.assertEqual(len(plan.input_digest), 64)
        request = self.requests[0]
        payload = json.loads(request.content)
        self.assertEqual(request.url.path, "/v1/responses")
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(request.extensions["timeout"]["read"], 25)
        self.assertFalse(payload["store"])
        self.assertTrue(payload["text"]["format"]["strict"])
        evidence_schema = payload["text"]["format"]["schema"]["$defs"]["ProjectBuildEvidence"]
        self.assertEqual(set(evidence_schema["required"]), {"path", "start_line", "end_line", "reason"})
        self.assertEqual(set(evidence_schema["properties"]["path"]["enum"]),
                         {"Makefile", "main.c", "CMakeLists.txt"})
        files = {source["path"]: source["content"] for source in json.loads(payload["input"])["files"]}
        self.assertEqual(files["main.c"], "1: int main(void) { return 0; }")
        self.assertIn("CMakeLists.txt", files)
        self.assertIn("Makefile", files)

    def test_inferred_units_and_standard_come_from_api_not_local_defaults(self):
        (self.project / "test.c").write_text("int main(void) { return 1; }\n")
        data = {"system": "compiler", "origin": "inferred",
                "evidence": [{"path": "main.c", "start_line": 1, "end_line": 1,
                              "reason": "Defines the app entry point."}],
                "assumptions": ["C99 is sufficient; test.c is a separate executable."],
                "steps": [
                    {"description": "Prepare", "argv": ["mkdir", "-p", ".readme-build"]},
                    {"description": "Compile app only", "argv": ["cc", "-std=c99", "./main.c", "-lm", "-o", ".readme-build/app"]},
                ]}
        plan = self.discover(response_body(data), system="compiler")
        self.assertEqual([step.argv for step in plan.steps], [step["argv"] for step in data["steps"]])
        self.assertNotIn("test.c", " ".join(plan.steps[-1].argv))
        self.assertEqual(json.loads(json.loads(self.requests[0].content)["input"])["requested_system"], "compiler")

    def test_collects_nested_configuration_without_readmes_or_secrets(self):
        (self.project / "cmake").mkdir()
        (self.project / "cmake" / "Options.cmake").write_text("set(OPTION ON)\n")
        (self.project / "flags.mk").write_text("CFLAGS=-O2\n")
        (self.project / ".env").write_text("SECRET=do-not-send\n")
        (self.project / "README.md").write_text("Hidden evaluation documentation")
        (self.project / "linked.c").symlink_to(self.project / "main.c")
        (self.project / ".readme-build").mkdir()
        (self.project / ".readme-build" / "generated.c").write_text("ignored")
        names = {item["path"] for item in collect_build_files(self.project)}
        self.assertEqual(names, {"Makefile", "main.c", "flags.mk", "cmake/Options.cmake"})

    def test_missing_key_does_not_fall_back_to_local_make_recipe(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(AnalysisError, "OPENAI_API_KEY"):
            discover_build_plan(self.project)

    def test_empty_or_oversized_inputs_fail_before_network(self):
        with tempfile.TemporaryDirectory() as empty, self.assertRaisesRegex(ValueError, "No source"):
            discover_build_plan(Path(empty))
        (self.project / "main.c").write_text("x" * 200_001)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            discover_build_plan(self.project)

    def test_refused_incomplete_empty_and_malformed_results_fail(self):
        refused = response_body(MAKE_PLAN)
        refused["output"][0]["content"] = [{"type": "refusal", "refusal": "No"}]
        incomplete = response_body(MAKE_PLAN)
        incomplete["status"] = "incomplete"
        empty = response_body(MAKE_PLAN)
        empty["output"] = []
        for body in (refused, incomplete, empty, response_body({"system": "make"})):
            with self.subTest(body=body), self.assertRaises(AnalysisError):
                self.discover(body)

    def test_api_failures_do_not_fall_back_or_leak_raw_body(self):
        with self.assertRaises(AnalysisError) as raised:
            self.discover({"error": {"message": "private response body"}}, status=401)
        self.assertNotIn("private response body", str(raised.exception))
        self.assertIn("401", str(raised.exception))
        with self.assertRaisesRegex(AnalysisError, "timed out"):
            self.discover(httpx.ReadTimeout("network details"))

    def test_rejects_unprovided_evidence_and_ignoring_requested_system(self):
        invalid = copy.deepcopy(MAKE_PLAN)
        invalid["evidence"] = [
            {"path": path, "start_line": 1, "end_line": 1, "reason": "Supports this build."}
            for path in ("Makefile", "imaginary.c", "./main.c", "imaginary.c", "main.c ")
        ]
        with self.assertRaisesRegex(AnalysisError, "not supplied") as raised:
            self.discover(response_body(invalid))
        self.assertEqual(
            str(raised.exception),
            "Invalid API build plan: Build plan cites paths that were not supplied to the API.\n"
            "Rejected evidence paths:\n- './main.c'\n- 'imaginary.c'\n- 'main.c '",
        )
        with self.assertRaisesRegex(AnalysisError, "requested build system"):
            self.discover(system="cmake")

    def test_rejects_commands_outside_supported_build_subset(self):
        commands = [
            ["sh", "-c", "make"], ["curl", "https://example.com"],
            ["make", "-B", "install"], ["cmake", "--install", ".readme-build"],
            ["cmake", "-P", "script.cmake"], ["mkdir", "-p", "/tmp/outside"],
            ["cc", "main.c", "-o", "../outside"], ["cc", "@flags", "-o", ".readme-build/app"],
            ["cc", "-fplugin=plugin.so", "main.c", "-o", ".readme-build/app"],
            ["make", "-B", "&&", "other"], ["make", "-B", "-C", "../outside"],
        ]
        for command in commands:
            invalid = copy.deepcopy(MAKE_PLAN)
            invalid["steps"][0]["argv"] = command
            with self.subTest(command=command), self.assertRaises(AnalysisError):
                self.discover(response_body(invalid))

    def test_unsupported_plan_is_explicit(self):
        data = dict(MAKE_PLAN, system="unsupported", steps=[], assumptions=["Requires unsupported toolchain"])
        plan = self.discover(response_body(data))
        self.assertEqual(plan.system, "unsupported")
        self.assertEqual(plan.steps, [])

    def test_save_load_ignores_display_command_and_rejects_legacy_plan(self):
        plan = self.discover()
        saved = self.project / "plan.json"
        data = plan.to_dict()
        data["steps"][0]["command"] = "this display string must not be executed"
        saved.write_text(json.dumps(data))
        self.assertEqual(load_build_plan(saved), plan)
        saved.write_text(json.dumps({"system": "make", "steps": []}))
        with self.assertRaisesRegex(ValueError, "version 3"):
            load_build_plan(saved)

    def test_explanations_and_multiple_source_ranges_are_not_treated_as_paths(self):
        lines = ["/* source */"] * 143
        lines[38] = "for (int i = 0; i < 10; i++) {}"
        lines[86] = "return isfinite(value);"
        lines[142] = "int main(void) { return 0; }"
        (self.project / "main.c").write_text("\n".join(lines) + "\n")
        data = copy.deepcopy(MAKE_PLAN)
        data["evidence"] = [
            {"path": "main.c", "start_line": 143, "end_line": 143,
             "reason": "main.c:143 defines the program entry point."},
            {"path": "main.c", "start_line": 39, "end_line": 39,
             "reason": "Uses a C99-style loop declaration."},
            {"path": "main.c", "start_line": 87, "end_line": 87,
             "reason": "Uses isfinite."},
        ]
        plan = self.discover(response_body(data))
        self.assertEqual(plan.to_dict()["evidence"], data["evidence"])
        self.assertEqual(plan.to_dict()["schema_version"], 3)

    def test_invalid_line_ranges_and_blank_explanations_are_rejected(self):
        for changes in ({"start_line": 2, "end_line": 1}, {"end_line": 3},
                        {"start_line": 0}, {"reason": "   "}):
            data = copy.deepcopy(MAKE_PLAN)
            data["evidence"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(AnalysisError):
                self.discover(response_body(data))

    def test_old_sentence_evidence_is_rejected_as_wrong_structure(self):
        data = copy.deepcopy(MAKE_PLAN)
        data["evidence"] = ["main.c:143 defines the program entry point."]
        with self.assertRaises(AnalysisError) as raised:
            self.discover(response_body(data))
        self.assertNotIn("Rejected evidence paths", str(raised.exception))

    def test_single_supplied_file_is_constrained_and_valid(self):
        (self.project / "main.c").unlink()
        plan = self.discover()
        self.assertEqual(plan.evidence[0].path, "Makefile")
        schema = json.loads(self.requests[0].content)["text"]["format"]["schema"]
        self.assertEqual(schema["$defs"]["ProjectBuildEvidence"]["properties"]["path"]["const"], "Makefile")

    def test_version_two_plan_requires_regeneration_without_guessing_ranges(self):
        plan = self.discover().to_dict()
        plan.update(schema_version=2, evidence=["Makefile"])
        saved = self.project / "old-plan.json"
        saved.write_text(json.dumps(plan))
        with self.assertRaisesRegex(ValueError, "regenerate older plans"):
            load_build_plan(saved)

    def test_cli_passes_api_options_and_does_not_overwrite_plan(self):
        plan = self.discover()
        output = self.project / "plan.json"
        args = ["main.py", str(self.project), "--discover-build", "--model", "chosen-model",
                "--timeout", "30", "-o", str(output)]
        with patch("sys.argv", args), patch("readme_generator.build_discovery.discover_build_plan", return_value=plan) as discover:
            main.main()
            discover.assert_called_once_with(self.project, "auto", model="chosen-model", timeout=30)
        self.assertEqual(json.loads(output.read_text())["generated_by"], "openai")
        with patch("sys.argv", args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main.main()


if __name__ == "__main__":
    unittest.main()
