# Evidence-based README generator for C/C++ projects

Collects source and header files, preserves their line numbers, and optionally
uses OpenAI to extract structured documentation claims with source evidence,
then uses OpenAI to synthesize a user-facing Markdown README from saved claims
and a build plan, alongside a companion evidence report.
Requires Python 3.10 or newer. The installed command is `readme-gen`.

## Install from this checkout

Run these commands from the repository folder:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
export OPENAI_API_KEY="your-api-key"
```

The API key is read from the environment. `.env` files are not loaded automatically.
An API key is needed for `--all`, `--analyze`, build discovery, and `--generate-readme`.
Validating a saved build plan does not need an API key.

## Generate everything in one command

```sh
readme-gen /path/to/c-or-cpp-project --all
```

This collects and analyzes source, discovers build instructions, and synthesizes a
README and evidence report. Progress appears on stderr. By default it makes three
OpenAI requests; analysis revisions and network retries may add requests and cost.
Build commands are **not** executed unless you explicitly add `--validate-build`:

```sh
readme-gen /path/to/trusted-project --all --validate-build
```

Each run creates a new folder under `PROJECT/.readme-gen/` containing:

```text
claims.json
build-plan.json
build-result.json       # only with --validate-build
README.md
README.evidence.md
```

The command prints the exact folder and document paths. Existing project READMEs
are preserved. The `.readme-gen` directory is excluded from source collection and
build copies; add it to the target project's `.gitignore` if desired. Source links
in evidence reports are relative to the original project, so keep that relationship
when moving generated documents.

Choose a new run folder or an explicit README destination with:

```sh
readme-gen /path/to/project --all --run-dir ./documentation-run
readme-gen /path/to/project --all --output /path/to/project/README.generated.md
```

`--run-dir` must not already exist. Neither the README nor its companion evidence
report is overwritten. API settings (`--model`, `--timeout`) and `--build-system`
also work with `--all`; `--build-timeout` requires `--validate-build`.

When validation is enabled, its status is supplied to README synthesis and the
full local report is included in the evidence document. Raw build logs and local
file/tool paths from that report are not sent to OpenAI. Missing tools, unsupported
plans, timeouts, and failed commands still produce documentation, but the command
returns exit code **1**. Passing only establishes that the listed commands exited
successfully for that snapshot in the recorded environment. Build scripts can
execute arbitrary code: validate only trusted projects.

A later-stage failure retains completed JSON files. There is no automatic resume
or cache reuse yet. To retry just README generation without repeating analysis and
discovery, use the saved files:

```sh
readme-gen /path/to/project --generate-readme \
  --claims /path/to/run/claims.json \
  --build-plan /path/to/run/build-plan.json \
  --output /path/to/project/README.generated.md
```

That individual mode rechecks the saved inputs, but does not load the saved build
result; its build instructions remain unverified. Run `--all --validate-build`
again to perform and incorporate a fresh validation. Changed inputs may require
new analysis or discovery. Exit codes are 0 for completion, 1 for operational/build
failure, 2 for invalid arguments, and 130 for interruption with Ctrl+C.

## Install as a standalone command

For everyday use without activating a virtual environment, install
[pipx](https://pipx.pypa.io/stable/installation/) and run from this checkout:

```sh
pipx install .
readme-gen --version
readme-gen --help
```

`pipx` manages an isolated environment and exposes `readme-gen` on your PATH.
This follows the [Python packaging guide for standalone CLI tools](https://packaging.python.org/en/latest/guides/installing-stand-alone-command-line-tools/).
Set `OPENAI_API_KEY` in the shell where you run it. Compilers, Make, and CMake are
external tools; installing this Python package does not install them.

For development, the editable installation above (`pip install -e .`) picks up
code changes immediately. `python -m readme_generator` and the compatibility
launcher `python main.py` accept the same arguments as `readme-gen`. With no mode
flag, all three retain the source-preview behavior.

## Package and share

`pyproject.toml` defines the package metadata, Python requirement, dependencies,
and command entry point. Runtime dependencies have one source of truth there;
`requirements.txt` remains a convenience shortcut for an editable installation.
The Python modules live under `readme_generator/`; Python API imports now use that
package prefix, for example `from readme_generator.pipeline import run_pipeline`.
The version is defined in `readme_generator/__init__.py`.

Build a wheel and source archive from this checkout:

```sh
python -m pip install -e '.[dev]'
python -m build
```

The files appear in `dist/`. A recipient with Python and pipx can install the wheel:

```sh
pipx install /path/to/evidence_readme_generator-0.1.0-py3-none-any.whl
```

They still need an API key and internet access for OpenAI requests and dependency
installation. The wheel packages the Python tool; it is not a standalone binary.
There is no need to publish to PyPI to install locally or share a wheel. Before a
public release, choose a license, confirm the distribution name is available, and
add the appropriate author/repository metadata. No license or public release is
implied by this checkout.

## Individual stages

Preview the collected source without making an API request:

```sh
readme-gen /path/to/c-or-cpp-project
```

Analyze the source and save candidate claims:

```sh
readme-gen /path/to/c-or-cpp-project --analyze --output claims.json
```

Discover a build plan, then synthesize documentation using both saved JSON files:

```sh
readme-gen /path/to/c-or-cpp-project --discover-build --output build-plan.json
readme-gen /path/to/c-or-cpp-project --generate-readme --claims claims.json --build-plan build-plan.json
```

This writes `README.md` and `README.evidence.md` inside the source project.
To choose another location, add `--output /path/to/README.generated.md`; the report
is placed beside it as `README.generated.evidence.md`. Neither file is overwritten.
Both `--claims` and `--build-plan` are required for README generation. This step
sends the saved claims (including source excerpts) and checked build plan to
OpenAI and uses API credits. It does not execute build commands.

Analysis sends the collected source text to OpenAI and uses API credits. Existing
output files are never overwritten. Omit `--output` to print JSON to stdout.
Set `OPENAI_MODEL` or pass `--model` to override the default `gpt-6.1-terra`;
the selected model must support the Responses API and Structured Outputs.

If analysis times out while waiting for a response, allow a longer wait:

```sh
readme-gen /path/to/c-or-cpp-project --analyze --timeout 300 --output claims.json
```

The default timeout is 120 seconds per network operation, not a deadline for the
whole analysis. Automatic retries can extend the total wait. A timeout alone does
not indicate an invalid API key: slow generation or a network problem can cause
it. Connection timeouts call for checking your network, VPN, or proxy; increasing
the timeout may help a slow response but cannot fix an unreachable service.

## API component

`readme_generator.openai_api.analyze_source_files(files)` accepts the dictionaries returned by
`readme_generator.preprocessing.collect_source_files()` and returns a `ProjectAnalysis` model:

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

`readme_generator.document_generation.generate_documentation(project, claims_file, build_plan_file,
output=None, *, model=None, client=None, timeout=120.0, build_result=None)` loads both saved inputs.
It rechecks every claim citation and validates the build plan's schema, source
fingerprint, evidence locations, and supported command forms against the current
project before contacting OpenAI. Missing or changed evidence, stale plans,
empty claims, and existing output files stop generation before an API request.

The Responses API synthesizes the inputs into a finished Markdown README. The
prompt asks for a clear overview, relevant features, prerequisites, build and
usage instructions, supported options/defaults, and meaningful limitations. It
merges related claims and omits empty sections. Build steps must preserve the
plan's commands, order, assumptions, and platform restrictions. Proposed builds
are described as unverified; unsupported plans do not acquire invented commands.
Source-only unknowns may be resolved by the build plan, while unresolved issues
remain explicit. The model is instructed to treat all input as reference data and
avoid inventing licenses, URLs, dependencies, or behavior.

Generation uses `--model`/`OPENAI_MODEL` and `--timeout`, a 16,000-token output
limit, up to two SDK retries, and `store=False`. The combined JSON payload is
limited to 200,000 characters without truncation. Refused, incomplete, empty,
or incorrectly framed responses are rejected before any output files are created.
There is no template fallback. A supplied Python `client` remains caller-owned.

The README contains a link to the locally rendered evidence report, which retains
every original claim, exact source excerpt, relative source link with line
anchors, and the checked build plan. Line-anchor navigation depends on the
Markdown viewer. Evidence text is escaped as literal prose; the README is model
authored Markdown and is not escaped. If writing either file fails, files created
by that call are removed.

The generated wording is not deterministic or automatically checked for semantic
accuracy or command fidelity. Citation checks verify source locations and quotes,
not the truth of the claims or synthesized examples. The individual generation CLI does not read saved build-result reports. The
pipeline passes its local result directly; Python callers can supply `build_result`.
Supplied results are checked against the plan and hashes of selected current build
inputs, and a reported success must include every passing command. This does not
authenticate externally supplied reports or track external dependencies. Review the README before
publishing. Invalid saved inputs must be corrected or regenerated; the citation
revision loop remains part of source analysis only.

## Build discovery and validation

Ask OpenAI to discover or infer candidate build instructions without running them:

```sh
readme-gen /path/to/project --discover-build --output build-plan-api.json
```

Validate those exact proposed instructions and save the results without a second
API call:

```sh
readme-gen /path/to/project --validate-build --build-plan build-plan-api.json --build-timeout 120 --output build-result-api.json
```

Omit `--build-plan` to discover a new plan through the API and validate it in one
command. Both discovery paths send source and selected build-file contents to
OpenAI, require `OPENAI_API_KEY`, and consume API tokens. `--model` and `--timeout`
configure the API call, while `--build-timeout` controls local command execution.
In `--validate-build` mode, API options cannot be combined with a saved
`--build-plan` because that mode makes no API call. README generation still accepts
API options alongside its required saved plan. Omit `--output` to print JSON in
build modes. Validation returns exit code 0 only when
all commands succeed; it saves build failure reports before returning exit code 1.
Existing output files are never overwritten.

OpenAI chooses the build system, target, source files, language standard, compiler
flags, include paths, and library flags. `--build-system cmake`, `make`, or
`compiler` constrains that choice; `auto` leaves it to the model. There is no local
recipe selection or compiler fallback. The model labels instructions as discovered
or inferred, cites supplied files, and lists assumptions. If it cannot propose a
supported recipe, it returns `unsupported`, which is never treated as a successful
build. A failed build is reported rather than silently replaced by another recipe.

`readme_generator.build_discovery.discover_build_plan(project, system="auto")` uses the Responses
API with a strict structured-output schema. Evidence includes numbered C/C++
source and header files, Makefiles, CMake configuration/presets, `.mk`/`.cmake`
files, and selected Meson/Autotools configuration files. READMEs, `.env` files,
symlinks, and excluded build/cache directories are not sent. Unsupported systems
can be recognized from their configuration, but the executor currently supports
only Make, CMake, and direct compiler recipes. Input is capped at 200,000 JSON
characters without truncation. API failures do not trigger a local fallback.

Each returned evidence reference is a structured object, for example:

```json
{
  "path": "main.c",
  "start_line": 143,
  "end_line": 143,
  "reason": "Defines the program entry point."
}
```

The API schema restricts `path` to the exact filenames supplied in that request.
Explanations belong in `reason`, and separate source ranges use separate objects.
Local checks verify that the path exists in the supplied evidence, the inclusive
1-based line range is valid, and the explanation is nonblank. These checks do not
prove the explanation is semantically correct. Rejected paths and invalid ranges
are reported with their values before any build commands run.

Plans record `generated_by`, the model, and a fingerprint of the collected build
inputs. `readme_generator.build_validation.validate_build` copies the project, loads or requests a
plan, checks its schema, cited paths and line ranges, input fingerprint and command forms, then
checks tool availability and executes the proposed argument lists without a shell.
It does not select flags, change the commands, or trust an API assertion of success.
Saved plans are rejected if collected inputs have changed. This fingerprint does
not track external dependencies or files outside the selected evidence set.
Build plans now use schema version 3. Older plans, including version 2 plans with
string evidence, must be regenerated with `--discover-build` and a new output
filename. The loader does not guess source ranges or parse explanatory sentences
as filenames. Existing plan files are not modified automatically.

The supported command subset is checked in `readme_generator/build_command_checks.py`: compiler
commands need an explicit output under `.readme-build`; CMake configure/build
trees use that directory; Make uses `-B` to force recipes to run. Supported tools
are `mkdir`, `make`, `cmake`, `cc`, `gcc`, `clang`, `c++`, `g++`, and `clang++`.
Shell wrappers/operators, install/run/clean targets, response files, unsupported
compiler flags, and paths outside the project are rejected before execution.
Complex toolchains may require extending this supported subset. These checks
constrain the direct commands but cannot sandbox the build scripts they invoke.

The original project is not the build working directory. Generated build/cache
directories, version-control directories, symbolic links, and special files are
omitted from the copy and listed in the report.

**Build files execute code. Use validation only with trusted projects.** The
temporary copy is not a security sandbox: project-defined recipes can access the
host, network, environment, or absolute paths, and can run programs themselves.
The validator does not separately launch the compiled program or install packages.
Timeouts stop the process group on macOS/Linux; on other systems only the direct
process is stopped. The command-execution timeout is a total budget across all
steps, excluding copying, hashing, and API discovery.

The JSON report records the selected commands, platform, available tool paths,
input SHA-256 hashes, skipped paths, per-step exit codes, elapsed time, and combined
stdout/stderr. It retains at most the last 64 KiB of each command's output and
marks truncated logs. Temporary copies and compiled artifacts are removed after
validation. Status distinguishes success, command failure, missing tools, launch
errors, unsupported plans, and timeouts. Passing proves only that these commands exited successfully
for this snapshot in this environment; it does not prove program correctness or
portability. Build reports are separate from the claims JSON. The one-command pipeline passes
the result summary into README synthesis and retains the full report in the
evidence document; standalone validation only saves the report.

API references: [Python quickstart](https://developers.openai.com/api/docs/quickstart),
[Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs).

## Tests

```sh
python -m unittest discover -s tests -v
```

API tests use a mocked HTTP transport with the real SDK, including build-plan
discovery and README synthesis; no API key or paid requests are needed. README
tests cover both inputs, stale evidence, CLI options, API failures, client cleanup,
and output preservation. Pipeline tests exercise all stages through mocked HTTP,
result propagation, source changes, failure recovery, CLI conflicts, and opt-in
local builds. Validator tests execute explicit
model-output fixtures against temporary C/C++ and Make projects when local tools
are installed. They cover saved-plan reuse, changed inputs, failure, timeout,
missing tools, and output capture. CMake failure handling is mocked; installing
CMake is not required for tests.
