# Tests

Use Python 3.15.2 (selected by `.python-version`) and uv 0.13.10. Update uv with
its existing installation method; for a pip-managed copy, use
`python -m pip install --upgrade uv==0.13.10`, then sync the committed lockfile:

```sh
uv sync --locked
uv run --locked python -m pytest
uv run --locked python -m ruff check app tests
uv run --locked python -m ruff format --check app tests
uv run --locked python -m mypy app
uv run --locked python -m bandit -c pyproject.toml -r app
uv pip check
```

Tests cover shared weighted capacity/reserve/fairness, cancelled leases, real
spawn-worker timeout/crash/reap/recovery, native renderer process cleanup,
CSV/scalar/path contracts, SQLite ownership/constraints/expiry, restart
reconciliation, bounded admission, download/cleanup ownership and API/SSE.
The temporary paths and service settings are isolated from deployment data.

`test_integration.py` calls real GTK/Qt binaries through the entire API pipeline:
named CSV, CJK, multiple render batches, ordered pikepdf merge, page geometry,
barcode decoding, download and restart under the same ID. It skips a renderer
explicitly if unavailable on the host.

Eight additional real-renderer cases compare complete jobs with page-aligned
batches for both copy orders and copies=1/2, on a three-slot-per-page fixture.
They check each page's label sequence, including partial final pages. Unit/API
tests reject missing or oversized page declarations, fail publication on PDF
page-count mismatch, and preserve completed downloads after restart.

Container tests supply those binaries:

```sh
docker build --target test -t labels-test .
docker run --rm --cpus 4 --memory 2g labels-test
docker build --target qt-test -t labels-qt-test .
docker run --rm --cpus 4 --memory 2g labels-qt-test
```

The default production build excludes test dependencies. Test stage includes
tests/fixtures and Poppler/zbar; qt-test additionally compiles the fixed upstream
revision from Dockerfile. Fixtures are authored here, without parsing production
templates. `fixtures/gtk.glabels` and `fixtures/qt.glabels` are renderer-specific
test documents, not production templates. Both use the `.glabels` extension but
have different content. Tests copy the selected fixture to `demo.glabels` in an
isolated template directory; no demo template is installed by the runtime image.
A separate [test_data](../test_data/README.md) directory holds older manual GTK
examples; the automated tests do not use them.
A Windows host without symlink permission skips the symlink test;
Linux container tests exercise it.

Pytest prints statement coverage and missing lines. To save a report, run
`uv run --locked python -m pytest --cov-report=xml`; `coverage.xml` is generated
and should not be committed. Branch coverage is not enabled. Worker behavior is
tested in real spawned processes, whose executed lines may not appear in the
parent's coverage report. A low percentage in `pdf_worker.py` alone does not
mean merging went untested.
CI requires at least 80% statement coverage for each full suite. Targeted test
runs can use `--no-cov`; do not use their partial totals as full-suite coverage.

CI audits the locked Linux runtime dependencies and the full dependency export
(including dev tools) on Linux and Windows. Configured push/PR events and manual
workflow dispatch run the complete CI pipeline. No periodic audit is scheduled;
use manual dispatch to check dependencies between code changes.
CI also submits a real HTTP job, downloads its PDF and checks graceful stop. It
recreates the container with the same state/output volumes, verifies the original
job ID, PDF SHA-256, copy/page options and expiry, then generates another job.
`runtime_smoke.py` uses only the standard library against a running service;
CI supplies `fixtures/gtk.glabels` as its demo template. See the exact commands in
[ci.yml](../.github/workflows/ci.yml). These checks do not establish a production
capacity guarantee or replace acceptance with actual templates and printers.

For an image upgrade check, run `python tests/runtime_smoke.py URL --save RECEIPT.json`
against the old image, then gracefully recreate with the new image and the same
isolated state/output volumes. Run the script with `--verify RECEIPT.json`, then
without either flag to check new work. Keep the receipt outside the container;
remove it and the test containers/volumes after verification.

Quality regression tests also verify app-specific deployment limits and submission admission,
log severity floors and sink failures, OpenAPI media/error contracts, and execution
failures that must retain resource accounting.
HTTP regression cases reject overflowing/nonfinite numbers and unencodable
Unicode with JSON/UTF-8-safe 422 responses, including nested invalid inputs,
without creating jobs. Normal CJK, emoji and escaped surrogate pairs remain
valid. Same-client submissions above the former quota have no 429; real capacity
rejections still use 503. Metrics tests
keep standard method labels distinct and group arbitrary methods under `OTHER`.

Cleanup tests cover post-publication deletion failures, original generation
errors, bounded/fair temporary retries, staging-only restart recovery, workspace
accounting, indexed ownership and repeated cancellation during cleanup I/O.
Completed results retain their original expiry and bytes. Unconfirmed child
exit still prevents deletion. Executable tests bind names/relative paths at
startup before changing to template cwd; POSIX executable scripts skip on Windows,
where the argv resolution case still runs.

As of 2026-12-26, the dependency audit still reports Pillow 13.0.0's
[CVE-2026-137940](https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9),
with no fixed release published on PyPI. The advisory requires specific ImageMath
integer divide/modulo operations; the service's PDF merge/validation path does
not invoke ImageMath; the integration fixture only generates a known RGB image.
CI temporarily excludes only this advisory with
`--ignore-vuln CVE-2026-137940` in both runtime and full dependency audits.
Other findings still fail the audit. This is a scoped risk acceptance, not a
dependency fix. Remove the exception after upgrading to a published Pillow
13.1.0 or later and rerunning the PDF/renderer tests and unfiltered audits.
Updating filelock removes the previously reported development dependency findings.

Regression tests exercise repeated cold spawn and external worker kills,
continuous mixed scheduler producers with cancellation, transient/persistent
SQLite write failures, and fatal shutdown through a separate server process.
`fixtures/failing_server.py` installs fault injection only in that subprocess;
it is never part of the runtime image. Actual OOM recovery is not exercised by CI.

TestClient uses the locked `httpx2` development dependency. Keep that backend
consistent across Windows and renderer-container tests; plain `httpx` is not
needed by this project.

Pytest stores its cache in the ignored `temp/pytest-cache` directory.
Resource and unraisable warnings remain test errors. The former SlowAPI-specific
deprecation filter has been removed with that dependency.

## Performance diagnostics

`python -m tests.profile_workload --scenario pressure` runs eight real jobs in
isolated temporary directories and prints manager startup/job timings as JSON.
Scenarios are `normal`, `pressure`, and `recovery` (kill the PDF worker, verify
failure and recovery); use `--renderer qt` or `--rounds 3` as needed. Each job has
24 pages in three batches by default; `--records 48 --batch-size 48` produces
96 pages in two batches. These small batches are diagnostic inputs, not deployment
recommendations. Compare unprofiled runs with identical CPU/memory limits first.

Python 3.15 sampling can show named jobs, render tasks and PDF merge/reap tasks:

```sh
docker run --rm --cpus 4 --memory 2g --cap-add SYS_PTRACE -v ./temp/profiles:/profiles labels-qt-test python -m profiling.sampling run --async-aware --async-mode all --flamegraph -o /profiles/waits.html -m tests.profile_workload --scenario pressure --rounds 3
```

For Python CPU work, replace `--async-aware --async-mode all` with
`--mode cpu --all-threads --subprocesses` and use a separate output file. Waiting
task samples describe dependencies; their totals are not CPU utilization.
The profiler observes Python processes; gLabels internals need native tools.
Keep profiles under ignored `temp/`, rerun during maintenance or a slowdown,
and review the [profiler options](https://docs.python.org/3.15/library/profiling.sampling.html)
when upgrading Python. Profiling is opt-in and requires process-read permission.
