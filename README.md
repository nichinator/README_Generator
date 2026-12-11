# Evidence-based README generator for C/C++ projects

Collects source and header files, preserves their line numbers, and optionally
uses OpenAI to extract structured documentation claims with source evidence,
then generates a Markdown README and companion evidence report from saved claims.
Requires Python 3.10 or newer.

## Setup

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export OPENAI_API_KEY="your-api-key"
```

The API key is read from the environment. `.env` files are not loaded automatically.
An API key is needed only for `--analyze`, not for rendering saved claims.

## Usage

Preview the collected source without making an API request:

```sh
python main.py /path/to/c-or-cpp-project
```

Analyze the source and save candidate claims:

```sh
python main.py /path/to/c-or-cpp-project --analyze --output claims.json
```

Generate documentation from that JSON without another API call:

```sh
python main.py /path/to/c-or-cpp-project --generate-readme --claims claims.json
```

This writes `README.generated.md` and `README.generated.evidence.md` inside the
source project. To choose the README location, add `--output /path/to/README.md`;
the report is placed beside it as `README.evidence.md`. Neither file is overwritten.

Analysis sends the collected source text to OpenAI and uses API credits. Existing
output files are never overwritten. Omit `--output` to print JSON to stdout.
Set `OPENAI_MODEL` or pass `--model` to override the default `gpt-6.1-terra`;
the selected model must support the Responses API and Structured Outputs.

If analysis times out while waiting for a response, allow a longer wait:

```sh
python main.py /path/to/c-or-cpp-project --analyze --timeout 300 --output claims.json
```

The default timeout is 120 seconds per network operation, not a deadline for the
whole analysis. Automatic retries can extend the total wait. A timeout alone does
not indicate an invalid API key: slow generation or a network problem can cause
it. Connection timeouts call for checking your network, VPN, or proxy; increasing
the timeout may help a slow response but cannot fix an unreachable service.

## API component

`openai_api.analyze_source_files(files)` accepts the dictionaries returned by
`preprocessing.collect_source_files()` and returns a `ProjectAnalysis` model:

- `claims`: categorized statements about description, functionality, command-line
  arguments, default values, function interfaces, and input/output behavior.
- Each claim has `evidence` entries with `path`, inclusive `start_line` and
  `end_line`, and an exact source `quote` without the line-number prefixes.
- `unknowns`: information that cannot be established from the supplied source.

The API uses a Pydantic schema, a configurable network timeout, up to two SDK retries
for transient failures, and a 16,000-token output limit. It rejects incomplete,
refused, or invalid responses. The JSON source payload is limited to 200,000
characters for this small-project prototype; this is not an exact token count.
Oversized input is rejected without truncation. Requests use `store=False`.

When citation validation fails, the program sends the original source, the latest
analysis, and all citation errors back to the API for revision. Every revised
analysis is checked again. It makes at most two revision calls after the initial
generation, reports revision progress on stderr, and stops with detailed errors
if the final attempt still fails. Invalid claims are never saved as a successful
result. Revisions use additional API tokens and time; they are separate from SDK
retries for network failures. Python callers can set `max_revisions=0` to disable
revision or another non-negative integer to change the limit. API failures,
refusals, incomplete responses, and malformed structured output are not sent
through the citation revision loop.

Citation checks confirm that referenced files, line ranges, and quotes match the
input. They do **not** establish that a claim correctly interprets the code.
Automatic semantic verification is not implemented here.

## Document generation

`document_generation.generate_documentation(project, claims_file, output=None)`
loads saved JSON using the analysis schema and rechecks every citation against
the current project before writing either Markdown file. Changed or missing
cited source causes generation to stop. An empty claims list is rejected.

The renderer uses the six claim categories as fixed README sections, preserves
the supplied statements, includes unknowns, and links every claim to its evidence
in the companion report. Empty sections are marked as undocumented; no build,
installation, or license information is invented. Statements are rendered as
literal prose, so embedded Markdown or HTML cannot change the document structure.
The report contains all exact source excerpts, relative source links with line
anchors, and the scope of validation. Line-anchor navigation depends on the
Markdown viewer. Identical inputs and output paths produce identical Markdown.

Rendering uses no model calls. The API revision loop is used during analysis;
invalid saved claims must be corrected or regenerated before rendering. Citation
checks do not verify a claim's meaning or detect all behavior changes elsewhere
in the source. Review the generated draft before publishing it.

## Build discovery and validation

Discover candidate build instructions without running them:

```sh
python main.py /path/to/project --discover-build --output build-plan.json
```

Attempt the build and save its validation report:

```sh
python main.py /path/to/project --validate-build --build-timeout 120 --output build-result.json
```

These modes need no API key. Omit `--output` to print JSON. Validation returns exit
code 0 only when all build commands succeed; it saves failure reports before
returning exit code 1. Existing output files are never overwritten.

Discovery prefers a root `CMakeLists.txt`, then `GNUmakefile`, `makefile`, or
`Makefile`. Use `--build-system cmake`, `make`, or `compiler` to override selection.
CMake uses a fresh `.readme-build` directory and its default configuration/target.
Make uses its default target with `-B` to force rebuilding copied outputs.
Failed declared builds are reported; they do not silently fall back to inference.

When there is no supported build file, the compiler fallback proposes one
executable from all discovered `.c`, `.cc`, `.cpp`, and `.cxx` files. It compiles C
with `cc -std=c11`, C++ with `c++ -std=c++17`, and links with `c++` if any C++ is
present. Source/header directories supply include paths. These are explicit
assumptions, not discovered requirements. Projects with multiple entry points,
generated code, external libraries, or special flags may fail and require a real
build file. Root Make and CMake projects are the only build systems discovered
automatically; README commands, install scripts, and other build systems are not
parsed or executed as a fallback.

`build_discovery.discover_build_plan(project, system="auto")` returns the proposed
commands, their source evidence, and assumptions. `build_validation.validate_build`
copies the project to a temporary directory, discovers commands from that copy,
checks tool availability, and runs command argument lists without a shell.
The original project is not the build working directory. Generated build/cache
directories, version-control directories, symbolic links, and special files are
omitted from the copy and listed in the report.

**Build files execute code. Use validation only with trusted projects.** The
temporary copy is not a security sandbox: project-defined recipes can access the
host, network, environment, or absolute paths, and can run programs themselves.
The validator does not separately launch the compiled program or install packages.
Timeouts stop the process group on macOS/Linux; on other systems only the direct
process is stopped. The command-execution timeout is a total budget across all
steps, excluding copying and hashing the snapshot.

The JSON report records the selected commands, platform, available tool paths,
input SHA-256 hashes, skipped paths, per-step exit codes, elapsed time, and combined
stdout/stderr. It retains at most the last 64 KiB of each command's output and
marks truncated logs. Temporary copies and compiled artifacts are removed after
validation. Status distinguishes success, command failure, missing tools, launch
errors, and timeouts. Passing proves only that these commands exited successfully
for this snapshot in this environment; it does not prove program correctness or
portability. Build reports are separate from the claims JSON and are not yet
automatically inserted into generated READMEs.

API references: [Python quickstart](https://developers.openai.com/api/docs/quickstart),
[Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs).

## Tests

```sh
python -m unittest discover -s tests -v
```

API tests use a mocked HTTP transport with the real SDK; no API key or paid
requests are needed. Build tests compile temporary C/C++ fixtures and exercise
Make when the required local tools are installed. They also test failure,
timeout, missing-tool, and output-capture behavior. CMake command handling is
mocked when testing failure behavior; installing CMake is not required for tests.
