import os
from pathlib import Path

SOURCE_EXTENSIONS = {".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hh", ".hxx"}
EXCLUDED_DIRECTORIES = {".git", ".svn", ".hg", "build", ".readme-build", ".readme-gen", "cmake-build-debug",
                        "cmake-build-release", ".venv", "__pycache__", "node_modules"}


def discover_source_files(project: Path) -> list[Path]:
    """Find supported source files without following symbolic links."""
    if not project.is_dir():
        raise ValueError(f"Not a project directory: {project}")

    def raise_walk_error(error):
        raise error

    files = []
    for directory, subdirectories, filenames in os.walk(
        project, followlinks=False, onerror=raise_walk_error
    ):
        current = Path(directory)
        subdirectories[:] = sorted(
            name for name in subdirectories
            if name not in EXCLUDED_DIRECTORIES
            and not (current / name).is_symlink()
        )
        for name in sorted(filenames):
            path = current / name
            if (path.suffix.lower() in SOURCE_EXTENSIONS
                    and not path.is_symlink() and path.is_file()):
                files.append(path)
    return sorted(files)


def preprocess_file(path: Path, project: Path) -> dict:
    """Preserve source text and associate each line with its original number."""
    try:
        with path.open(encoding="utf-8", newline="") as source:
            lines = "\n".join(
                "{}: {}".format(number, line.rstrip("\r\n"))
                for number, line in enumerate(source, start=1)
            )
    except (OSError, UnicodeError) as error:
        raise ValueError(f"Cannot read {path}: {error}") from error

    return {"path": path.relative_to(project).as_posix(), "content": lines}


def collect_source_files(project: Path) -> list[dict]:
    """Collect and preprocess all supported files in one project."""
    project = project.resolve()
    return [preprocess_file(path, project) for path in discover_source_files(project)]
