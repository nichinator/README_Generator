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

from build_discovery import BUILD_DIRECTORY, BuildStep, discover_build_plan
from build_validation import MAX_LOG_BYTES, _run_step, validate_build
import main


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

    def test_discovery_prefers_cmake_and_supports_make_override(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        self.write("Makefile", "all:\n\t@echo built\n")
        with patch("subprocess.Popen", side_effect=AssertionError("Discovery executed code")):
            plan = discover_build_plan(self.project)
            self.assertEqual(plan.system, "cmake")
            self.assertEqual(plan.origin, "discovered")
            self.assertEqual(plan.evidence, ["CMakeLists.txt"])
            self.assertFalse(plan.to_dict()["validated"])
            self.assertEqual(discover_build_plan(self.project, "make").system, "make")

    def test_makefile_precedence(self):
        for filename in ("Makefile", "makefile", "GNUmakefile"):
            self.write(filename, "all:\n\t@echo built\n")
        plan = discover_build_plan(self.project)
        self.assertEqual(plan.evidence, ["GNUmakefile"])
        self.assertEqual(plan.steps[0].argv, ["make", "-B", "-f", "GNUmakefile"])

    def test_inference_has_separate_c_cpp_compilation_and_cpp_linking(self):
        self.write("src/main.cpp", "int main() { return 0; }\n")
        self.write("src/helper.c", "int helper(void) { return 1; }\n")
        self.write("include/helper.h", "int helper(void);\n")
        self.write(f"{BUILD_DIRECTORY}/ignored.c", "invalid source\n")
        plan = discover_build_plan(self.project)
        self.assertEqual(plan.origin, "inferred")
        self.assertEqual(plan.evidence, ["src/helper.c", "src/main.cpp"])
        self.assertEqual([step.argv[0] for step in plan.steps], ["mkdir", "cc", "c++", "c++"])
        self.assertIn("./include", plan.steps[1].argv)
        self.assertNotIn("./include/helper.h", plan.steps[1].argv)

    def test_unsupported_inputs_fail_clearly(self):
        self.write("library.h", "int answer(void);\n")
        for system in ("auto", "cmake", "make", "unknown"):
            with self.subTest(system=system), self.assertRaises(ValueError):
                discover_build_plan(self.project, system)

    @unittest.skipUnless(shutil.which("cc") and shutil.which("mkdir"), "C compiler unavailable")
    def test_real_c_build_in_copy_and_source_unchanged(self):
        self.write("src/main.c", "int main(void) { return 0; }\n")
        report = validate_build(self.project)
        self.assertTrue(report["success"], report["steps"])
        self.assertTrue(report["plan"]["validated"])
        self.assertEqual(len(report["steps"]), 3)
        self.assertEqual(len(report["input_sha256"]["src/main.c"]), 64)
        self.assertFalse((self.project / BUILD_DIRECTORY).exists())
        self.assertEqual((self.project / "src/main.c").read_text(), "int main(void) { return 0; }\n")

    @unittest.skipUnless(shutil.which("cc") and shutil.which("c++"), "C/C++ compilers unavailable")
    def test_real_mixed_language_build_and_filename_with_shell_characters(self):
        self.write("src/main $(never-run).cpp",
                   'extern "C" int answer(void);\nint main() { return answer() == 42 ? 0 : 1; }\n')
        self.write("src/answer.c", "int answer(void) { return 42; }\n")
        report = validate_build(self.project)
        self.assertTrue(report["success"], report["steps"])
        self.assertIn("'./src/main $(never-run).cpp'", report["plan"]["steps"][2]["command"])

    @unittest.skipUnless(shutil.which("cc"), "C compiler unavailable")
    def test_compile_failure_has_diagnostics_and_stops_before_link(self):
        self.write("main.c", "int main(void) { this is not valid C; }\n")
        report = validate_build(self.project)
        self.assertFalse(report["success"])
        self.assertEqual(report["status"], "failed")
        self.assertEqual(len(report["steps"]), 2)
        self.assertNotEqual(report["steps"][-1]["returncode"], 0)
        self.assertIn("error", report["steps"][-1]["output"].lower())

    @unittest.skipUnless(shutil.which("cc"), "C compiler unavailable")
    def test_link_failure_is_not_reported_as_success(self):
        self.write("one.c", "int main(void) { return 0; }\n")
        self.write("two.c", "int main(void) { return 0; }\n")
        report = validate_build(self.project)
        self.assertFalse(report["success"])
        self.assertEqual(report["steps"][-1]["description"], "Link program")
        self.assertEqual(report["steps"][-1]["status"], "failed")

    @unittest.skipUnless(shutil.which("make") and shutil.which("cc"), "Make/C compiler unavailable")
    def test_real_make_build_rebuilds_stale_output_without_touching_original(self):
        self.write("main.c", "int main(void) { return 0; }\n")
        self.write("Makefile", "program: main.c\n\tcc main.c -o program\n")
        original_binary = self.write("program", "old artifact")
        report = validate_build(self.project)
        self.assertTrue(report["success"], report["steps"])
        self.assertIn("cc main.c", report["steps"][0]["output"])
        self.assertEqual(original_binary.read_text(), "old artifact")

    def test_missing_build_tool_is_reported_without_fallback(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        self.write("Makefile", "all:\n\t@echo built\n")
        with patch("build_validation.shutil.which", return_value=None):
            report = validate_build(self.project)
        self.assertEqual(report["status"], "missing_tools")
        self.assertEqual(report["missing_tools"], ["cmake"])
        self.assertEqual(report["steps"], [])
        self.assertFalse(report["success"])

    def test_cmake_configuration_failure_prevents_build(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        from build_validation import StepResult
        failure = StepResult("Configure", ["cmake"], "failed", 1, 0.1, "missing dependency")
        with patch("build_validation.shutil.which", return_value="/fake/cmake"), \
                patch("build_validation._run_step", return_value=failure) as run:
            report = validate_build(self.project)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(report["status"], "failed")

    def test_timeout_is_recorded_and_process_is_stopped(self):
        step = BuildStep("Slow command", [sys.executable, "-c", "import time; time.sleep(10)"])
        result = _run_step(step, self.project, 0.1)
        self.assertEqual(result.status, "timed_out")
        self.assertIsNotNone(result.returncode)
        self.assertLess(result.duration_seconds, 3)

    def test_output_excerpt_is_bounded(self):
        step = BuildStep("Verbose command", [sys.executable, "-c",
                         f"print('x' * {MAX_LOG_BYTES + 1000}); print('FINAL ERROR')"])
        result = _run_step(step, self.project, 10)
        self.assertEqual(result.status, "passed")
        self.assertTrue(result.output_truncated)
        self.assertLessEqual(len(result.output), MAX_LOG_BYTES)
        self.assertIn("FINAL ERROR", result.output)

    def test_command_not_found_is_recorded(self):
        result = _run_step(BuildStep("Missing", ["/no/such/readme-build-tool"]), self.project, 10)
        self.assertEqual(result.status, "tool_error")
        self.assertIsNone(result.returncode)

    def test_copy_excludes_symlinks_and_generated_build_directory(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        (self.project / "outside").symlink_to(self.root)
        self.write(f"{BUILD_DIRECTORY}/cache.txt", "old build")
        with patch("build_validation.shutil.which", return_value=None):
            report = validate_build(self.project)
        self.assertEqual(report["skipped_paths"], [BUILD_DIRECTORY, "outside"])
        self.assertEqual(list(report["input_sha256"]), ["CMakeLists.txt"])

    def test_invalid_timeout_fails_before_copy(self):
        for timeout in (0, -1, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                validate_build(self.project, timeout=timeout)

    def test_cli_discovery_writes_json_and_refuses_overwrite(self):
        self.write("main.c", "int main(void) { return 0; }\n")
        output = self.root / "build-plan.json"
        args = ["main.py", str(self.project), "--discover-build", "--output", str(output)]
        with patch("sys.argv", args):
            main.main()
        saved = output.read_text()
        self.assertFalse(json.loads(saved)["validated"])
        with patch("sys.argv", args), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            main.main()
        self.assertEqual(output.read_text(), saved)

    def test_cli_failed_validation_saves_report_and_returns_nonzero(self):
        self.write("CMakeLists.txt", "project(example C)\n")
        output = self.root / "build-result.json"
        args = ["main.py", str(self.project), "--validate-build", "--output", str(output)]
        with patch("sys.argv", args), patch("build_validation.shutil.which", return_value=None), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            main.main()
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(json.loads(output.read_text())["status"], "missing_tools")


if __name__ == "__main__":
    unittest.main()
