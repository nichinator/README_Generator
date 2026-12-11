"""Check the command subset the local build validator is prepared to execute."""

from pathlib import Path
import re

COMPILERS = {"cc", "gcc", "clang", "c++", "g++", "clang++"}
COMPILER_FLAGS = {"-c", "-g", "-Wall", "-Wextra", "-Wpedantic", "-pedantic",
                  "-pthread", "-fPIC", "-shared", "-static", "-O0", "-O1", "-O2",
                  "-O3", "-Os", "-Oz"}


def _path(value: str, project: Path, *, output=False):
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts or value.startswith(("~", "@", "-")):
        raise ValueError(f"Build paths must stay inside the project: {value!r}")
    root = project.resolve()
    if not (root / path).resolve().is_relative_to(root):
        raise ValueError(f"Build path escapes the project: {value!r}")
    if output and (not path.parts or path.parts[0] != ".readme-build"):
        raise ValueError(f"Build outputs must be under .readme-build: {value!r}")


def _target(value):
    if not re.fullmatch(r"[A-Za-z0-9_.+/\-]+", value) or value.startswith("-") or ".." in Path(value).parts:
        raise ValueError(f"Unsupported build target: {value!r}")
    if any(part in {"install", "uninstall", "clean", "distclean", "run", "test", "check", "deploy"}
           for part in value.lower().split("/")):
        raise ValueError(f"Non-build target is not permitted: {value!r}")


def check_build_commands(steps, project: Path):
    """Reject unsupported commands rather than rewriting the model's recipe.

    This constrains direct commands, not behavior inside trusted build scripts.
    It is not a security sandbox.
    """
    build_seen = False
    for step in steps:
        argv = step.argv
        if not argv or any(not token or any(char in token for char in "\0\n\r") for token in argv):
            raise ValueError("Build commands must contain nonempty single-line arguments.")
        if any(token in {"&&", "||", ";", "|", ">", ">>", "<", "&"} for token in argv):
            raise ValueError("Shell operators are not supported in build commands.")
        tool, *args = argv
        if tool == "mkdir":
            if len(args) < 2 or args[0] != "-p":
                raise ValueError("Only mkdir -p for build directories is supported.")
            for path in args[1:]:
                _path(path, project, output=True)
        elif tool in COMPILERS:
            output_seen = False
            index = 0
            while index < len(args):
                token = args[index]
                if token in {"-o", "-I", "-isystem", "-L", "-D", "-U"}:
                    index += 1
                    if index == len(args):
                        raise ValueError(f"Missing compiler argument after {token}.")
                    if token in {"-D", "-U"}:
                        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(=.*)?", args[index]):
                            raise ValueError("Unsupported macro definition.")
                    else:
                        _path(args[index], project, output=token == "-o")
                    output_seen = output_seen or token == "-o"
                elif token in COMPILER_FLAGS or re.fullmatch(r"-std=[a-zA-Z0-9+]+", token):
                    pass
                elif token.startswith(("-I", "-L")):
                    _path(token[2:], project)
                elif re.fullmatch(r"-[DU][A-Za-z_][A-Za-z0-9_]*(=.*)?", token) or re.fullmatch(r"-l[A-Za-z0-9_+.-]+", token):
                    pass
                elif token.startswith(("-", "@")):
                    raise ValueError(f"Unsupported compiler flag: {token!r}")
                else:
                    _path(token, project)
                index += 1
            if not output_seen:
                raise ValueError("Compiler commands must specify -o under .readme-build.")
            build_seen = True
        elif tool == "make":
            if "-B" not in args:
                raise ValueError("Make commands must use -B to rebuild copied artifacts.")
            index = 0
            while index < len(args):
                token = args[index]
                if token in {"-f", "-C", "-j"}:
                    index += 1
                    if index == len(args):
                        raise ValueError(f"Missing Make argument after {token}.")
                    if token == "-j":
                        if not args[index].isdigit() or int(args[index]) < 1:
                            raise ValueError("Make parallelism must be a positive integer.")
                    else:
                        _path(args[index], project)
                elif token == "-B" or re.fullmatch(r"-j[1-9][0-9]*", token):
                    pass
                else:
                    _target(token)
                    _path(token, project)
                index += 1
            build_seen = True
        elif tool == "cmake":
            build = bool(args and args[0] == "--build")
            allowed = {"--build", "--target", "--config", "--parallel"} if build else {"-S", "-B"}
            seen = set()
            index = 0
            while index < len(args):
                token = args[index]
                if not build and re.fullmatch(r"-D[A-Za-z_][A-Za-z0-9_]*(?::[A-Z]+)?=[A-Za-z0-9_.+\-]+", token):
                    index += 1
                    continue
                if token not in allowed or token in seen or index + 1 == len(args):
                    raise ValueError(f"Unsupported CMake argument: {token!r}")
                seen.add(token)
                value = args[index + 1]
                if token in {"-B", "--build", "-S"}:
                    _path(value, project, output=token != "-S")
                elif token == "--parallel":
                    if not value.isdigit() or int(value) < 1:
                        raise ValueError("CMake parallelism must be a positive integer.")
                else:
                    _target(value)
                index += 2
            if not build and not {"-S", "-B"}.issubset(seen):
                raise ValueError("CMake configure requires -S and -B.")
            build_seen = build_seen or build
        else:
            raise ValueError(f"Unsupported executable in build plan: {tool!r}")
    if not build_seen:
        raise ValueError("Build plan has no compilation or build step.")
