"""Attempt discovered build commands in a temporary copy and report evidence."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
import platform
import shutil
import signal
import stat
import subprocess
import tempfile
import time

from .build_discovery import BuildPlan, check_build_plan, collect_build_files, discover_build_plan
from .preprocessing import EXCLUDED_DIRECTORIES

MAX_LOG_BYTES = 64 * 1024


@dataclass
class StepResult:
    description: str
    argv: list[str]
    status: str
    returncode: int | None
    duration_seconds: float
    output: str
    output_truncated: bool = False


def _run_step(step, directory: Path, timeout: float) -> StepResult:
    """Run one argv command; capture logs on disk and bound the returned excerpt."""
    started = time.monotonic()
    with tempfile.TemporaryFile() as log:
        try:
            process = subprocess.Popen(
                step.argv, cwd=directory, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, shell=False,
                start_new_session=(os.name == "posix"),
            )
        except OSError as error:
            return StepResult(step.description, step.argv, "tool_error", None,
                              round(time.monotonic() - started, 3), str(error))
        status = "passed"
        try:
            process.wait(timeout=timeout)
            if process.returncode != 0:
                status = "failed"
        except subprocess.TimeoutExpired:
            status = "timed_out"
            _stop_process(process)
        except BaseException:
            _stop_process(process)
            raise
        size = log.seek(0, os.SEEK_END)
        log.seek(max(0, size - MAX_LOG_BYTES))
        output = log.read(MAX_LOG_BYTES).decode("utf-8", errors="replace")
        return StepResult(step.description, step.argv, status, process.returncode,
                          round(time.monotonic() - started, 3), output, size > MAX_LOG_BYTES)


def _stop_process(process):
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait()


def _copy_project(project: Path, destination: Path) -> list[str]:
    skipped = []

    def ignore(directory, names):
        ignored = []
        for name in names:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if ((stat.S_ISDIR(mode) and name in EXCLUDED_DIRECTORIES)
                    or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode))):
                ignored.append(name)
                skipped.append(path.relative_to(project).as_posix())
        return ignored

    shutil.copytree(project, destination, ignore=ignore)
    return sorted(skipped)


def _snapshot(directory: Path) -> dict[str, str]:
    manifest = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
            manifest[path.relative_to(directory).as_posix()] = digest.hexdigest()
    return manifest


def validate_build(
    project: Path, *, system: str = "auto", timeout: float = 120.0,
    plan: BuildPlan | None = None, model: str | None = None, api_timeout: float = 120.0,
) -> dict:
    """Run a saved API plan or ask OpenAI for one, preserving the original project.

    Build scripts execute local code: this temporary copy is not a security
    sandbox. Only use with trusted projects. The compiled program is not run by
    this validator, though a project-defined build recipe can run arbitrary code.
    The timeout is a total budget for commands, excluding snapshot setup and API calls.
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Build timeout must be a finite number greater than zero.")
    project = project.resolve()
    if not project.is_dir():
        raise ValueError(f"Not a project directory: {project}")
    with tempfile.TemporaryDirectory(prefix="readme-build-") as temporary:
        working = Path(temporary) / "project"
        skipped = _copy_project(project, working)
        if plan is None:
            plan = discover_build_plan(working, system, model=model, timeout=api_timeout)
        check_build_plan(plan, collect_build_files(working), working)
        if system != "auto" and plan.system not in {system, "unsupported"}:
            raise ValueError("The saved plan does not match the requested build system.")
        manifest = _snapshot(working)
        tools = {step.argv[0]: shutil.which(step.argv[0]) for step in plan.steps}
        missing = sorted(tool for tool, location in tools.items() if location is None)
        report = {
            "schema_version": 2,
            "project": str(project),
            "checked_at_utc": datetime.now(timezone.utc).isoformat(),
            "platform": platform.platform(),
            "plan": plan.to_dict(),
            "status": "unsupported" if plan.system == "unsupported" else "missing_tools" if missing else "passed",
            "success": False,
            "missing_tools": missing,
            "tools": tools,
            "input_sha256": manifest,
            "skipped_paths": skipped,
            "timeout_seconds": timeout,
            "steps": [],
            "limitations": [
                "Passing means the listed build commands exited successfully in this local environment.",
                "It does not prove runtime behavior, portability, or that a default build target produced the intended program.",
                "The temporary copy and generated binaries are deleted after validation.",
                "Excluded build/cache directories, symbolic links, and special files are not copied.",
                "Build scripts can execute arbitrary code; the copy is not a security sandbox.",
            ],
        }
        if missing or plan.system == "unsupported":
            return report
        deadline = time.monotonic() + timeout
        for step in plan.steps:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                report["status"] = "timed_out"
                break
            result = _run_step(step, working, remaining)
            report["steps"].append(asdict(result))
            if result.status != "passed":
                report["status"] = result.status
                break
        report["success"] = report["status"] == "passed"
        report["plan"]["validated"] = report["success"]
        return report
