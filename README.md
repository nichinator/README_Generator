# Evidence-based README generator for C/C++ projects

Collects source and header files, preserves their line numbers, and optionally
uses OpenAI to extract structured documentation claims with source evidence.
Requires Python 3.10 or newer.

## Setup

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export OPENAI_API_KEY="your-api-key"
```

The API key is read from the environment. `.env` files are not loaded automatically.

## Usage

Preview the collected source without making an API request:

```sh
python main.py /path/to/c-or-cpp-project
```

Analyze the source and save candidate claims:

```sh
python main.py /path/to/c-or-cpp-project --analyze --output claims.json
```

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
Semantic verification and final README/evidence-report rendering are separate
pipeline stages and are not implemented here.

API references: [Python quickstart](https://developers.openai.com/api/docs/quickstart),
[Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs).

## Tests

```sh
python -m unittest discover -s tests -v
```

Tests use a mocked HTTP transport with the real SDK; no API key or paid requests
are needed.
