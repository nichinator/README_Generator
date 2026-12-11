import argparse
import json
import math
import sys
from pathlib import Path

from . import __version__
from .preprocessing import collect_source_files


def _main(argv=None):
    parser = argparse.ArgumentParser(
        description="Collect C/C++ source or use OpenAI to analyze it and synthesize a README."
    )
    parser.add_argument("project", type=Path, help="Path to the project directory")
    parser.add_argument("--version", action="version", version=f"readme-gen {__version__}")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--all", action="store_true", dest="all_stages",
                      help="Analyze, discover build instructions, and generate documentation in one run")
    mode.add_argument("--analyze", action="store_true",
                        help="Send source code to OpenAI and return structured claims as JSON")
    mode.add_argument("--generate-readme", action="store_true",
                      help="Use OpenAI to synthesize a README from saved claims and a build plan")
    mode.add_argument("--discover-build", action="store_true",
                      help="Ask OpenAI for build commands without executing them")
    parser.add_argument("--validate-build", action="store_true",
                      help="Validate an API-generated build plan in a temporary copy (trusted projects only)")
    parser.add_argument("--run-dir", type=Path,
                        help="New folder for --all outputs (default: PROJECT/.readme-gen/unique-run)")
    parser.add_argument("--build-plan", type=Path,
                        help="Saved API build-plan JSON for --validate-build or --generate-readme")
    parser.add_argument("--build-system", choices=("auto", "cmake", "make", "compiler"),
                        help="Build system requested from OpenAI (default: auto)")
    parser.add_argument("--build-timeout", type=float,
                        help="Total command execution timeout for --validate-build (default: 120 seconds)")
    parser.add_argument("--claims", type=Path, help="Analysis JSON file (requires --generate-readme)")
    parser.add_argument("--model", help="OpenAI model (defaults to OPENAI_MODEL or gpt-6.1-terra)")
    parser.add_argument("--timeout", type=float,
                        help="API network timeout in seconds (default: 120; retries add time)")
    parser.add_argument("-o", "--output", type=Path,
                        help="New JSON report or README path (--all default: RUN_FOLDER/README.md)")
    args = parser.parse_args(argv)
    if args.validate_build and (args.analyze or args.generate_readme or args.discover_build):
        parser.error("--validate-build can only be combined with --all")
    if args.run_dir and not args.all_stages:
        parser.error("--run-dir requires --all")
    if args.all_stages and (args.claims or args.build_plan):
        parser.error("--all creates its own claims and build plan; use individual modes for saved inputs")
    build_mode = args.discover_build or args.validate_build
    if (args.model or args.timeout is not None) and not (args.all_stages or args.analyze or args.generate_readme or build_mode):
        parser.error("--model and --timeout require --all, --analyze, --generate-readme, or a build mode")
    if args.build_plan and not (args.validate_build or args.generate_readme):
        parser.error("--build-plan requires --validate-build or --generate-readme")
    if args.validate_build and args.build_plan and (args.model or args.timeout is not None):
        parser.error("--model and --timeout do not apply when validating a saved --build-plan")
    if args.output and not (args.all_stages or args.analyze or args.generate_readme or build_mode):
        parser.error("--output requires an analysis, documentation, or build mode")
    if args.build_system and not (args.all_stages or build_mode):
        parser.error("--build-system requires --all, --discover-build, or --validate-build")
    if args.build_timeout is not None and not args.validate_build:
        parser.error("--build-timeout requires --validate-build")
    if args.build_timeout is not None and (not math.isfinite(args.build_timeout) or args.build_timeout <= 0):
        parser.error("--build-timeout must be a finite number greater than zero")
    if args.claims and not args.generate_readme:
        parser.error("--claims requires --generate-readme")
    if args.generate_readme and not (args.claims and args.build_plan):
        parser.error("--generate-readme requires --claims and --build-plan")
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout must be a finite number greater than zero")
    if args.output and (args.output.exists() or args.output.is_symlink()):
        parser.error(f"Output already exists: {args.output}")

    if args.all_stages:
        try:
            from .pipeline import run_pipeline
            from .openai_api import AnalysisError
        except ImportError:
            parser.exit(1, "Error: install this project with python -m pip install .\n")
        try:
            result = run_pipeline(
                args.project, output=args.output, run_directory=args.run_dir,
                validate=args.validate_build, system=args.build_system or "auto",
                model=args.model, timeout=args.timeout if args.timeout is not None else 120.0,
                build_timeout=args.build_timeout if args.build_timeout is not None else 120.0,
                progress=lambda message: print(message, file=sys.stderr, flush=True),
            )
        except (AnalysisError, OSError, UnicodeError, ValueError) as error:
            parser.exit(1, f"Error: {error}\n")
        print(f"README: {result.readme}\nEvidence report: {result.evidence}", file=sys.stderr)
        if not result.success:
            parser.exit(1, f"Documentation generated; build validation was {result.build_status}.\n")
        return

    if build_mode:
        try:
            from .build_discovery import discover_build_plan, load_build_plan
            from .build_validation import validate_build
            from .openai_api import AnalysisError
        except ImportError:
            parser.exit(1, "Error: reinstall this package or run python -m pip install . from its checkout.\n")
        try:
            system = args.build_system or "auto"
            if args.validate_build:
                result = validate_build(args.project, system=system,
                                        timeout=args.build_timeout if args.build_timeout is not None else 120.0,
                                        plan=load_build_plan(args.build_plan) if args.build_plan else None,
                                        model=args.model, api_timeout=args.timeout if args.timeout is not None else 120.0)
            else:
                result = discover_build_plan(args.project, system, model=args.model,
                                             timeout=args.timeout if args.timeout is not None else 120.0).to_dict()
            encoded = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
            if args.output:
                with args.output.open("x", encoding="utf-8") as output:
                    output.write(encoded)
            else:
                print(encoded, end="")
        except (AnalysisError, OSError, UnicodeError, ValueError) as error:
            parser.exit(1, f"Error: {error}\n")
        if args.validate_build:
            print(f"Build validation: {result['status']}. "
                  f"Completed {len(result['steps'])} command(s).", file=sys.stderr)
            if not result["success"]:
                parser.exit(1)
        return

    if args.generate_readme:
        try:
            from .document_generation import generate_documentation
            from .openai_api import AnalysisError
        except ImportError:
            parser.exit(1, "Error: reinstall this package or run python -m pip install . from its checkout.\n")
        try:
            readme, report = generate_documentation(
                args.project, args.claims, args.build_plan, args.output,
                model=args.model, timeout=args.timeout if args.timeout is not None else 120.0,
            )
        except (AnalysisError, OSError, UnicodeError, ValueError) as error:
            parser.exit(1, f"Error: {error}\n")
        print(f"README: {readme}\nEvidence report: {report}", file=sys.stderr)
        return

    try:
        files = collect_source_files(args.project)
    except (OSError, UnicodeError, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")

    if not files:
        parser.exit(1, "Error: no C/C++ source or header files found.\n")

    if args.analyze:
        try:
            from .openai_api import AnalysisError, analyze_source_files
        except ImportError:
            parser.exit(1, "Error: reinstall this package or run python -m pip install . from its checkout.\n")
        try:
            options = {"timeout": args.timeout} if args.timeout is not None else {}
            analysis = analyze_source_files(files, model=args.model, **options)
            result = analysis.model_dump_json(indent=2)
            if args.output:
                with args.output.open("x", encoding="utf-8") as output:
                    output.write(result + "\n")
            else:
                print(result)
        except (AnalysisError, OSError, ValueError) as error:
            parser.exit(1, f"Error: {error}\n")
        print(f"Generated {len(analysis.claims)} candidate claims; "
              "citation locations and quotes checked. Semantic review is still required.",
              file=sys.stderr)
        return

    for index, source in enumerate(files):
        if index:
            print()
        print(f"=== {source['path']} ===")
        print(source["content"])
    print(f"Collected {len(files)} source files.", file=sys.stderr)


def main(argv=None):
    try:
        _main(argv)
    except KeyboardInterrupt:
        print("\nInterrupted. Completed pipeline stages remain in the reported run folder.", file=sys.stderr)
        raise SystemExit(130)
