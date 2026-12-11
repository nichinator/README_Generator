"""Coordinate the existing components and retain each completed stage."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Callable

from .build_discovery import build_input_digest, collect_build_files, discover_build_plan
from .build_validation import validate_build
from .document_generation import generate_documentation
from .openai_api import AnalysisError, analyze_source_files
from .preprocessing import collect_source_files


@dataclass(frozen=True)
class PipelineResult:
    run_directory: Path
    readme: Path
    evidence: Path
    build_status: str | None

    @property
    def success(self) -> bool:
        return self.build_status in (None, "passed")


def _save_json(path: Path, data: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def run_pipeline(
    project: Path, *, output: Path | None = None, run_directory: Path | None = None,
    validate: bool = False, system: str = "auto", model: str | None = None,
    timeout: float = 120.0, build_timeout: float = 120.0,
    progress: Callable[[str], None] | None = None,
) -> PipelineResult:
    """Generate documents; only execute builds when explicitly requested.

    Each run owns a new directory. Successful intermediate stages survive a later
    failure and can be supplied to the individual CLI modes. Build failures still
    produce documentation describing the failure, but return success=False.
    """
    report = progress if progress is not None else lambda message: None
    project = project.resolve()
    for label, value in (("API timeout", timeout), ("Build timeout", build_timeout)):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{label} must be a finite number greater than zero.")
    if system not in {"auto", "cmake", "make", "compiler"}:
        raise ValueError(f"Unsupported build system: {system}")
    files = collect_source_files(project)
    if not files:
        raise ValueError("No C/C++ source or header files found.")
    fingerprint = build_input_digest(collect_build_files(project))
    if output is not None:
        output = Path(os.path.abspath(output))
        evidence = output.with_name(f"{output.stem}.evidence.md")
        if output == evidence:
            raise ValueError("README and evidence report paths must differ.")
        for path in (output, evidence):
            if path.exists() or path.is_symlink():
                raise FileExistsError(f"Output already exists: {path}")
    if not os.getenv("OPENAI_API_KEY", "").strip():
        raise AnalysisError("Set OPENAI_API_KEY before running the pipeline.")
    if run_directory is None:
        parent = project / ".readme-gen"
        parent.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
        run_directory = Path(tempfile.mkdtemp(prefix=stamp, dir=parent))
    else:
        run_directory = run_directory.resolve()
        run_directory.mkdir(parents=True, exist_ok=False)
    report(f"Run folder: {run_directory}")
    output = output if output is not None else run_directory / "README.md"
    claims_file = run_directory / "claims.json"
    plan_file = run_directory / "build-plan.json"
    if output in {claims_file, plan_file, run_directory / "build-result.json"}:
        raise ValueError("README output must not replace an intermediate JSON file.")

    stage = "Analyzing source"
    try:
        report(f"[1/4] {stage} ({len(files)} files)...")
        analysis = analyze_source_files(files, model=model, timeout=timeout)
        _save_json(claims_file, analysis.model_dump())
        stage = "Discovering build instructions"
        report(f"[2/4] {stage}...")
        plan = discover_build_plan(project, system, model=model, timeout=timeout)
        _save_json(plan_file, plan.to_dict())
        if build_input_digest(collect_build_files(project)) != fingerprint:
            raise ValueError("Project inputs changed during this run; start a new run.")
        build_result = None
        stage = "Validating build"
        if validate:
            report(f"[3/4] {stage} in a temporary copy...")
            build_result = validate_build(project, system=system, timeout=build_timeout, plan=plan)
            _save_json(run_directory / "build-result.json", build_result)
            report(f"Build validation: {build_result['status']}")
        else:
            report("[3/4] Build execution skipped (enable with --validate-build).")
        stage = "Generating documentation"
        report(f"[4/4] {stage}...")
        readme, evidence = generate_documentation(
            project, claims_file, plan_file, output, model=model, timeout=timeout,
            build_result=build_result,
        )
    except (AnalysisError, OSError, UnicodeError, ValueError) as error:
        raise AnalysisError(f"{stage} failed: {error}\nCompleted stages are saved in: {run_directory}") from error
    return PipelineResult(run_directory, readme, evidence,
                          build_result["status"] if build_result is not None else None)
