"""Validator tests use explicit model-output fixtures, never paid API calls."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from readme_generator.build_discovery import (BUILD_DIRECTORY, BuildEvidence, BuildPlan, BuildStep, build_input_digest,
                             collect_build_files, load_build_plan)
from readme_generator.build_validation import MAX_LOG_BYTES, _run_step, validate_build
from readme_generator import cli as main


class BuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="readme-build-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "project with spaces"
        self.project.mkdir()

    def write(self, name, text):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def plan(self, system, evidence, commands):
        return BuildPlan(system, "inferred" if system == "compiler" else "discovered",
                         [BuildEvidence(path, 1, 1, "Supports this test build.") for path in evidence],
                         [], [BuildStep(f"Step {n}", argv) for n, argv in enumerate(commands)],
                         build_input_digest(collect_build_files(self.project)), "test-model")

    def compiler_plan(self, files, cpp=False):
        commands = [["mkdir", "-p", BUILD_DIRECTORY]]
        objects = []
        for number, filename in enumerate(files):
            output = f"{BUILD_DIRECTORY}/{number}.o"
            objects.append(output)
            commands.append(["cc" if filename.endswith(".c") else "c++", "-c", "./" + filename, "-o", output])
        commands.append(["c++" if cpp else "cc", *objects, "-o", f"{BUILD_DIRECTORY}/program"])
        return self.plan("compiler", files, commands)

    def cmake_plan(self):
        return self.plan("cmake", ["CMakeLists.txt"], [
            ["cmake", "-S", ".", "-B", BUILD_DIRECTORY], ["cmake", "--build", BUILD_DIRECTORY]])

    @unittest.skipUnless(shutil.which("cc") and shutil.which("mkdir"), "C compiler unavailable")
    def test_real_c_build_in_copy_and_source_unchanged(self):
        self.write("src/main.c", "int main(void) { return 0; }\n")
        report = validate_build(self.project, plan=self.compiler_plan(["src/main.c"]))
        self.assertTrue(report["success"], report["steps"])
        self.assertTrue(report["plan"]["validated"])
        self.assertEqual(len(report["steps"]), 3)
        self.assertEqual(len(report["input_sha256"]["src/main.c"]), 64)
        self.assertFalse((self.project / BUILD_DIRECTORY).exists())

    @unittest.skipUnless(shutil.which("cc") and shutil.which("c++"), "C/C++ compilers unavailable")
    def test_real_mixed_language_build_with_literal_shell_characters(self):
        self.write("src/main $(never-run).cpp",
                   'extern "C" int answer(void);\nint main() { return answer() == 42 ? 0 : 1; }\n')
        self.write("src/answer.c", "int answer(void) { return 42; }\n")
        plan = self.compiler_plan(["src/answer.c", "src/main $(never-run).cpp"], cpp=True)
        report = validate_build(self.project, plan=plan)
        self.assertTrue(report["success"], report["steps"])
        self.assertEqual([step["argv"] for step in report["steps"]], [step.argv for step in plan.steps])

    @unittest.skipUnless(shutil.which("cc"), "C compiler unavailable")
    def test_compile_failure_has_diagnostics_and_stops_before_link(self):
        self.write("main.c", "int main(void) { this is not valid C; }\n")
        report = validate_build(self.project, plan=self.compiler_plan(["main.c"]))
        self.assertFalse(report["success"])
        self.assertEqual(report["status"], "failed")
        self.assertEqual(len(report["steps"]), 2)
        self.assertIn("error", report["steps"][-1]["output"].lower())

    @unittest.skipUnless(shutil.which("cc"), "C compiler unavailable")
    def test_link_failure_is_not_reported_as_success(self):
        for name in ("one.c", "two.c"):
            self.write(name, "int main(void) { return 0; }\n")
        report = validate_build(self.project, plan=self.compiler_plan(["one.c", "two.c"]))
        self.assertFalse(report["success"])
        self.assertEqual(len(report["steps"]), 4)
        self.assertEqual(report["steps"][-1]["status"], "failed")

    @unittest.skipUnless(shutil.which("make") and shutil.which("cc"), "Make/C compiler unavailable")
    def test_saved_api_plan_builds_without_rediscovery_or_key(self):
        self.write("main.c", "int main(void) { return 0; }\n")
        self.write("Makefile", "program: main.c\n\tcc main.c -o program\n")
        original = self.write("program", "old artifact")
        plan = self.plan("make", ["Makefile"], [["make", "-B", "-f", "Makefile", "program"]])
        saved = self.root / "plan.json"
        saved.write_text(json.dumps(plan.to_dict()))
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}), \
                patch("readme_generator.build_validation.discover_build_plan", side_effect=AssertionError("Unexpected API call")):
            report = validate_build(self.project, plan=load_build_plan(saved))
        self.assertTrue(report["success"], report["steps"])
        self.assertIn("cc main.c", report["steps"][0]["output"])
        self.assertEqual(original.read_text(), "old artifact")

    def test_missing_tool_is_reported_without_recipe_fallback(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        with patch("readme_generator.build_validation.shutil.which", return_value=None):
            report = validate_build(self.project, plan=self.cmake_plan())
        self.assertEqual(report["status"], "missing_tools")
        self.assertEqual(report["missing_tools"], ["cmake"])
        self.assertEqual(report["steps"], [])

    def test_without_saved_plan_discovery_uses_snapshot_and_api_options(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        from readme_generator.build_validation import StepResult
        failure = StepResult("Configure", ["cmake"], "failed", 1, 0.1, "missing dependency")
        with patch("readme_generator.build_validation.discover_build_plan", return_value=self.cmake_plan()) as discover, \
                patch("readme_generator.build_validation.shutil.which", return_value="/fake/cmake"), \
                patch("readme_generator.build_validation._run_step", return_value=failure) as run:
            report = validate_build(self.project, model="chosen-model", api_timeout=30)
        self.assertNotEqual(discover.call_args.args[0], self.project)
        self.assertEqual(discover.call_args.kwargs, {"model": "chosen-model", "timeout": 30})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(report["status"], "failed")

    def test_stale_plan_rejected_before_any_command(self):
        self.write("main.c", "int main(void) { return 0; }\n")
        plan = self.compiler_plan(["main.c"])
        self.write("main.c", "int main(void) { return 1; }\n")
        with patch("readme_generator.build_validation._run_step") as run, self.assertRaisesRegex(ValueError, "inputs changed"):
            validate_build(self.project, plan=plan)
        run.assert_not_called()

    def test_saved_plan_evidence_is_checked_before_any_command(self):
        self.write("main.c", "int main(void) { return 0; }\n")
        plan = self.compiler_plan(["main.c"])
        for change, expected in (({"end_line": 2}, "invalid line range"),
                                 ({"path": "missing.c", "end_line": 1}, "Rejected evidence paths")):
            for key, value in change.items():
                setattr(plan.evidence[0], key, value)
            with self.subTest(change=change), patch("readme_generator.build_validation._run_step") as run, \
                    self.assertRaisesRegex(ValueError, expected):
                validate_build(self.project, plan=plan)
            run.assert_not_called()

    def test_unsupported_model_plan_never_reports_success(self):
        self.write("meson.build", "project('example', 'c')\n")
        plan = self.plan("unsupported", ["meson.build"], [])
        with patch("readme_generator.build_validation._run_step") as run:
            report = validate_build(self.project, plan=plan)
        self.assertEqual(report["status"], "unsupported")
        self.assertFalse(report["success"])
        run.assert_not_called()

    def test_timeout_stops_process(self):
        result = _run_step(BuildStep("Slow", [sys.executable, "-c", "import time; time.sleep(10)"]), self.project, 0.1)
        self.assertEqual(result.status, "timed_out")
        self.assertIsNotNone(result.returncode)

    def test_output_excerpt_is_bounded(self):
        step = BuildStep("Verbose", [sys.executable, "-c", f"print('x' * {MAX_LOG_BYTES + 1000}); print('FINAL ERROR')"])
        result = _run_step(step, self.project, 10)
        self.assertTrue(result.output_truncated)
        self.assertLessEqual(len(result.output), MAX_LOG_BYTES)
        self.assertIn("FINAL ERROR", result.output)

    def test_command_not_found_is_recorded(self):
        result = _run_step(BuildStep("Missing", ["/no/such/readme-build-tool"]), self.project, 10)
        self.assertEqual(result.status, "tool_error")

    def test_copy_excludes_symlinks_and_generated_build_directory(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        (self.project / "outside").symlink_to(self.root)
        self.write(f"{BUILD_DIRECTORY}/cache.txt", "old build")
        with patch("readme_generator.build_validation.shutil.which", return_value=None):
            report = validate_build(self.project, plan=self.cmake_plan())
        self.assertEqual(report["skipped_paths"], [BUILD_DIRECTORY, "outside"])

    def test_invalid_timeout_fails_before_discovery(self):
        for timeout in (0, -1, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                validate_build(self.project, timeout=timeout)

    def test_cli_saved_plan_failure_writes_report_and_returns_nonzero(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        saved, output = self.root / "plan.json", self.root / "result.json"
        saved.write_text(json.dumps(self.cmake_plan().to_dict()))
        args = ["main.py", str(self.project), "--validate-build", "--build-plan", str(saved), "-o", str(output)]
        with patch("sys.argv", args), patch("readme_generator.build_validation.shutil.which", return_value=None), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            main.main()
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(json.loads(output.read_text())["status"], "missing_tools")


if __name__ == "__main__":
    unittest.main()
