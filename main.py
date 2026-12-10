import argparse
import sys
from pathlib import Path

from preprocessing import collect_source_files


def main():
    parser = argparse.ArgumentParser(description="Collect and preprocess C/C++ source files.")
    parser.add_argument("project", type=Path, help="Path to the project directory")
    args = parser.parse_args()

    try:
        files = collect_source_files(args.project)
    except (OSError, UnicodeError, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")

    if not files:
        parser.exit(1, "Error: no C/C++ source or header files found.\n")

    for index, source in enumerate(files):
        if index:
            print()
        print(f"=== {source['path']} ===")
        print(source["content"])
    print(f"Collected {len(files)} source files.", file=sys.stderr)


if __name__ == "__main__":
    main()
