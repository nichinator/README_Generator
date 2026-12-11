"""Discover existing build systems or propose commands for a small C/C++ program."""

from dataclasses import asdict, dataclass
from pathlib import Path
import shlex

from preprocessing import discover_source_files

BUILD_DIRECTORY = ".readme-build"
TRANSLATION_UNITS = {".c", ".cc", ".cpp", ".cxx"}
MAKEFILES = ("GNUmakefile", "makefile", "Makefile")


@dataclass
class BuildStep:
    description: str
    argv: list[str]


@dataclass
class BuildPlan:
    system: str
    origin: str
    evidence: list[str]
    assumptions: list[str]
    steps: list[BuildStep]

    def to_dict(self) -> dict:
        result = asdict(self)
        # Commands are for display/copying. The validator executes argv directly.
        for step in result["steps"]:
            step["command"] = shlex.join(step["argv"])
        result["working_directory"] = "project root"
        result["validated"] = False
        return result


def discover_build_plan(project: Path, system: str = "auto") -> BuildPlan:
    """Propose a build without executing commands or contacting an API.

    Auto prefers a root CMakeLists.txt, then a root Makefile, then compiler
    inference. A failed declared build is never silently replaced by inference.
    """
    project = project.resolve()
    if not project.is_dir():
        raise ValueError(f"Not a project directory: {project}")
    if system not in {"auto", "cmake", "make", "compiler"}:
        raise ValueError(f"Unsupported build system: {system}")

    def regular(name):
        path = project / name
        return path.is_file() and not path.is_symlink()

    cmake = regular("CMakeLists.txt")
    makefile = next((name for name in MAKEFILES if regular(name)), None)
    if system == "auto":
        system = "cmake" if cmake else "make" if makefile else "compiler"

    if system == "cmake":
        if not cmake:
            raise ValueError("No regular CMakeLists.txt found at the project root.")
        assumptions = [
            "The default CMake configuration and default build target are sufficient.",
            "Required compilers and external dependencies are already installed.",
        ]
        if makefile:
            assumptions.append("Both CMake and Make files exist; auto selects CMake. Use --build-system make to override.")
        return BuildPlan("cmake", "discovered", ["CMakeLists.txt"], assumptions, [
            BuildStep("Configure", ["cmake", "-S", ".", "-B", BUILD_DIRECTORY]),
            BuildStep("Build", ["cmake", "--build", BUILD_DIRECTORY]),
        ])
    if system == "make":
        if not makefile:
            raise ValueError("No regular GNUmakefile, makefile, or Makefile found at the project root.")
        return BuildPlan("make", "discovered", [makefile], [
            "The default Make target builds the intended program.",
            "Required tools and external dependencies are already installed.",
            "-B forces recipes to run even when copied outputs appear up to date.",
        ], [BuildStep("Build default Make target", ["make", "-B", "-f", makefile])])

    files = discover_source_files(project)
    units = [path.relative_to(project).as_posix() for path in files
             if path.suffix.lower() in TRANSLATION_UNITS]
    if not units:
        raise ValueError("No C/C++ translation units found for compiler inference (headers alone are insufficient).")
    includes = sorted({".", *(path.parent.relative_to(project).as_posix() for path in files)})
    include_flags = [argument for directory in includes for argument in ("-I", "./" + directory)]
    steps = [BuildStep("Create build directory", ["mkdir", "-p", BUILD_DIRECTORY])]
    objects = []
    has_cpp = False
    for index, source in enumerate(units, start=1):
        cpp = Path(source).suffix.lower() != ".c"
        has_cpp = has_cpp or cpp
        output = f"{BUILD_DIRECTORY}/source-{index}.o"
        objects.append(output)
        steps.append(BuildStep(f"Compile {source}", [
            "c++" if cpp else "cc", "-std=c++17" if cpp else "-std=c11",
            *include_flags, "-c", "./" + source, "-o", output,
        ]))
    steps.append(BuildStep("Link program", [
        "c++" if has_cpp else "cc", *objects, "-o", f"{BUILD_DIRECTORY}/program",
    ]))
    return BuildPlan("compiler", "inferred", units, [
        "All discovered translation units belong to one executable with one entry point.",
        "C11 and C++17 are proposed language standards, not requirements established by the source.",
        "Source/header directories are added to the include search path.",
        "No external libraries, generated sources, compile definitions, or platform flags are inferred.",
        "Projects with multiple programs, tests, or library-only code may require a build file instead.",
    ], steps)
