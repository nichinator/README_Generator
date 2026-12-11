"""Render checked documentation claims as Markdown without another API call."""

from contextlib import ExitStack
import html
import os
from pathlib import Path
import re
from urllib.parse import quote

from openai_api import ProjectAnalysis, validate_evidence
from preprocessing import collect_source_files

SECTIONS = (
    ("description", "Project description"),
    ("functionality", "Functionality"),
    ("command_line_arguments", "Command-line arguments"),
    ("default_values", "Default values"),
    ("function_interfaces", "Function interfaces"),
    ("input_output_behavior", "Input and output behavior"),
)


def markdown_text(value: str) -> str:
    """Render model-provided prose as literal text in a single Markdown paragraph."""
    value = html.escape(" ".join(value.split()), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+.!|>~\-])", r"\\\1", value)


def relative_link(target: Path, document: Path) -> str:
    """Make portable links, including filenames containing spaces or punctuation."""
    relative = Path(os.path.relpath(target.resolve(), document.parent.resolve())).as_posix()
    return quote(relative, safe="/.")


def render_readme(analysis: ProjectAnalysis, title: str, evidence_link: str) -> str:
    """Organize claims without inventing, paraphrasing, or dropping statements."""
    lines = [
        f"# {markdown_text(title)}", "",
        "Source citations have been checked; behavior descriptions still require review. "
        f"See the [evidence report]({evidence_link}) for source excerpts and validation details.",
    ]
    for category, heading in SECTIONS:
        lines.extend(["", f"## {heading}", ""])
        claims = [(index, claim) for index, claim in enumerate(analysis.claims, start=1)
                  if claim.category == category]
        if not claims:
            lines.append("No source-backed claims were provided for this section.")
        for index, claim in claims:
            lines.append(
                f"- {markdown_text(claim.statement)} "
                f"[C{index}]({evidence_link}#claim-{index})"
            )
    if analysis.unknowns:
        lines.extend(["", "## Unknowns and limitations", ""])
        lines.extend(f"- {markdown_text(item)}" for item in analysis.unknowns)
    return "\n".join(lines) + "\n"


def render_evidence_report(
    analysis: ProjectAnalysis, project: Path, readme: Path, report: Path,
) -> str:
    """Include every cited excerpt and explain the scope of local validation."""
    lines = [
        f"# {markdown_text(project.name)}: evidence report", "",
        f"Companion to the [generated README]({relative_link(readme, report)}).", "",
        "## Validation", "",
        "All cited paths, inclusive 1-based line ranges, and exact source quotes "
        "matched the source snapshot collected for this generation.", "",
        "These checks do not prove that the claims correctly describe program behavior. "
        "No compilation, execution, or automatic semantic verification was performed "
        "by the document generator. Review the claims and their evidence before publishing.",
        "Source links refer to local files and may change if the source is edited.",
    ]
    headings = dict(SECTIONS)
    for index, claim in enumerate(analysis.claims, start=1):
        lines.extend([
            "", f"## Claim {index}", "",
            f"Category: {headings[claim.category]}", "",
            markdown_text(claim.statement),
        ])
        for citation in claim.evidence:
            fragment = f"#L{citation.start_line}"
            if citation.end_line != citation.start_line:
                fragment += f"-L{citation.end_line}"
            target = relative_link(project / citation.path, report) + fragment
            label = markdown_text(f"{citation.path}:{citation.start_line}-{citation.end_line}")
            # A longer fence prevents backticks in C/C++ source from ending it.
            runs = re.findall(r"`+", citation.quote)
            fence = "`" * max(3, max((len(run) + 1 for run in runs), default=3))
            language = "c" if Path(citation.path).suffix.lower() in {".c", ".h"} else "cpp"
            lines.extend(["", f"Source: [{label}]({target})", "",
                          fence + language, citation.quote, fence])
    if analysis.unknowns:
        lines.extend(["", "## Unknowns and limitations", ""])
        lines.extend(f"- {markdown_text(item)}" for item in analysis.unknowns)
    return "\n".join(lines) + "\n"


def generate_documentation(
    project: Path, claims_file: Path, output: Path | None = None,
) -> tuple[Path, Path]:
    """Load saved claims, recheck citations, and write a new README/report pair.

    Existing files are never overwritten. If either write fails, files created
    by this call are removed. No API key is required and no API calls are made.
    """
    project = project.resolve()
    analysis = ProjectAnalysis.model_validate_json(claims_file.read_text(encoding="utf-8"))
    if not analysis.claims:
        raise ValueError("No documentation claims to render.")
    if any(not claim.statement.strip() for claim in analysis.claims):
        raise ValueError("Documentation claims must contain non-blank statements.")
    files = collect_source_files(project)
    validate_evidence(analysis, files)

    readme = Path(os.path.abspath(output if output is not None else project / "README.generated.md"))
    report = readme.with_name(f"{readme.stem}.evidence.md")
    if readme == report:
        raise ValueError("README and evidence report paths must differ.")
    for path in (readme, report):
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"Output already exists: {path}")

    documents = (
        (readme, render_readme(analysis, project.name, relative_link(report, readme))),
        (report, render_evidence_report(analysis, project, readme, report)),
    )
    readme.parent.mkdir(parents=True, exist_ok=True)
    created = []
    try:
        with ExitStack() as stack:
            streams = []
            for path, content in documents:
                stream = stack.enter_context(path.open("x", encoding="utf-8", newline="\n"))
                created.append(path)
                streams.append((stream, content))
            for stream, content in streams:
                stream.write(content)
    except OSError:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return readme, report
