# Validation record — 0.1.0

## Repository preparation on Windows — 2026-12-11

The supplied wheel and source archive contain identical `agentwork/` runtime
files. Repository preparation changes installation documentation and project
URLs; the runtime code and package name are unchanged.

The existing 42-test suite was run with Python 3.12 on Windows: 41 tests passed.
`test_traversal_symlinks_and_protected_paths` could not run to completion because
the local Windows account lacks permission to create symlinks (WinError 1314).
The Linux CI workflow runs the full suite on Python 3.11, 3.12 and 3.13.

The prepared source was rebuilt into a wheel using Python 3.12 and installed in
a fresh virtual environment with `--no-index --no-deps`. Outside the source
directory, `agentwork --version` returned `0.1.0`, `agentwork demo --json`
completed with two child results, and `pip check` reported no broken
requirements. No hosted model API was contacted. A scan for common credential
formats found no matches in the supplied source.

## Original record supplied with the source archive

The following is the original project's validation record, preserved for
provenance. Its Linux results were not independently rerun during the Windows
checks above.

Validated on Linux with Python 3.12.16. This record distinguishes local execution
checks from model-service testing; no production model API key was used.

| Check | Result |
| --- | --- |
| `python -m unittest discover -v` | 42 tests passed |
| OpenAI-compatible HTTP tool loop | Local HTTP fixture received the request, returned a file-write call, and received its matching tool result |
| Multi-agent HTTP loop | Coordinator + two concurrent workers; six real localhost HTTP requests; child file reads and result aggregation verified |
| Actual worker overlap | Barrier-based concurrency checks passed; workers must overlap to complete |
| Shared limits | Atomic request reservations, HTTP retries counting toward the limit, agent count and reported-token ceiling verified |
| Error handling | Invalid arguments, truncated responses, disabled tools, cancellation and HTTP errors verified |
| Files | Relative paths, symlink escape rejection, protected files, explicit overwrite and literal search verified |
| Commands | Disabled by default; timeout and configured credential removal verified |
| External API tool | Local HTTP service verified query encoding and environment-supplied authentication |
| History | Successful conversation continued with complete tool-call/result pairs preserved |
| Credentials | Known credential values redacted in saved files; redaction preserves valid tool-result JSON |
| Wheel installation | Installed in a new venv with `--no-index --no-deps`; imported from site-packages outside the source directory |
| Git source build | pip cloned a clean local Git URL and successfully built the package with PEP 517; GitHub hosting/authentication was not exercised |
| Installed CLI | `--version`, `init`, and `demo --json` succeeded |
| Installed demonstration | Both child completions and the actual output file verified; no tool errors |
| Installed extension | Example plugin separately built, installed and invoked; `hello world` returned 11 characters and 2 words |
| Dependency check | `pip check`: no broken requirements |

The offline demo uses a deterministic fixture and reports zero API tokens. Its
request counter records fixture invocations, not billable HTTP calls. The real
OpenAI-compatible adapter was tested against a local HTTP server separately.

The GitHub Actions workflow is configured for Python 3.11, 3.12 and 3.13; those
remote jobs have not been run here. A real hosted model's tool selection,
reasoning quality, provider-specific parameters, rate limits and credentials
still need validation against the endpoint you choose. No GitHub repository or
PyPI release was created during this implementation.
