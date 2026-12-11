import argparse
import math
import sys
from pathlib import Path

from preprocessing import collect_source_files


def main():
    parser = argparse.ArgumentParser(
        description="Collect C/C++ source files and optionally analyze them with OpenAI."
    )
    parser.add_argument("project", type=Path, help="Path to the project directory")
    parser.add_argument("--analyze", action="store_true",
                        help="Send source code to OpenAI and return structured claims as JSON")
    parser.add_argument("--model", help="OpenAI model (defaults to OPENAI_MODEL or gpt-6.1-terra)")
    parser.add_argument("--timeout", type=float,
                        help="Network timeout in seconds for analysis (default: 120; retries add time)")
    parser.add_argument("-o", "--output", type=Path,
                        help="Save analysis JSON to a new file instead of stdout")
    args = parser.parse_args()
    if (args.model or args.output or args.timeout is not None) and not args.analyze:
        parser.error("--model, --output, and --timeout require --analyze")
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        parser.error("--timeout must be a finite number greater than zero")
    if args.output and args.output.exists():
        parser.error(f"Output already exists: {args.output}")

    try:
        files = collect_source_files(args.project)
    except (OSError, UnicodeError, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")

    if not files:
        parser.exit(1, "Error: no C/C++ source or header files found.\n")

    if args.analyze:
        try:
            from openai_api import AnalysisError, analyze_source_files
        except ImportError:
            parser.exit(1, "Error: install dependencies with pip install -r requirements.txt\n")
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


if __name__ == "__main__":
    main()
