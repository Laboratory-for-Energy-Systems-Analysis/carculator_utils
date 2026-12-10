# Releasing carculator_utils 1.3.8

Use Python 3.12 and the matching family release set:

| Package | Release version |
| --- | --- |
| `carculator_utils` | 1.3.8 |
| `carculator` | 1.9.7 |
| `carculator_truck` | 0.5.2 |
| `carculator_bus` | 0.1.2 |
| `carculator_two_wheeler` | 0.1.1 |


1. Review `CHANGELOG.md`, known limitations in `docs/validity.rst`, and the worktree.
   Preserve local notebooks and inventories; commit only the intended release files.
2. Check `carculator_utils/_version.py`, `conda/meta.yaml` and dependency metadata together.
   Sphinx reads the package version automatically. All vehicle packages require
   `carculator_utils>=1.3.8`, including the optional export extras.
3. Build and verify actual artifacts from this checkout (use a new output directory):

```bash
python scripts/verify_installation.py --repositories . --output /tmp/carculator_utils-release-check --run-tests
```

For the complete family, run from `carculator_utils`:

```bash
python scripts/verify_installation.py \
  --repositories . ../carculator ../carculator_truck ../carculator_bus ../carculator_two_wheeler \
  --output /tmp/carculator-family-release-check --run-tests --test-timeout 2400
```

The verifier builds wheels and sdists, rebuilds wheels from sdists, compares
packaged resource hashes, runs installed tests with export extras and checks
offline core-only model/LCIA runs. Keep `report.json`, test XML, dependency freezes
and artifact hashes with the release record. A local pass does not establish
that Linux, Windows or hosted CI passed. Confirm the release commit's CI separately.

Each repository's test suite has a 30-minute subprocess limit by default.
Use `--test-timeout SECONDS` to adjust it; the full family CI job uses 2400
seconds per suite within its existing 60-minute job limit. The family matrix
splits sorted `test_*.py` modules across three jobs using `--test-shards 3`
and `--test-shard-index 0`, `1` or `2`. Each module runs exactly once across
the jobs, with its parametrized cases and fixtures kept together. Each job
builds all five packages and retains the resource and offline smoke checks.
All three jobs must pass; sum their test XML counts for full-family coverage.
The report records each job's selected test files. Build, installation
and smoke commands keep their 900-second limits. The installation log records
each command's limit, individual test names and the 20 slowest test durations,
so a timeout can be traced to the active suite and test. Splitting or profiling
expensive integration tests is preferable to repeatedly increasing the limit.

Electricity, emissions and IAM text resources have explicit LF checkout
attributes because their provenance records hash exact bytes. Normalize new or
regenerated resources to LF before computing their fingerprints; Git can
normalize CRLF on commit while leaving the local working file untouched. Hashes
from that working file would then disagree with a fresh checkout. Preserve the
attributes and verify the manifests from fresh checkouts with both
`core.autocrlf=false` and `core.autocrlf=true`:

```bash
python -m pytest tests/test_resource_checkouts.py tests/test_emission_provenance.py tests/test_iam_bundle.py
```

The checkout regression also verifies that an unprotected control file receives
Windows line endings. Binary matrices and scientific values are unchanged by
these text-file conventions; retain their exact-byte manifest checks.

4. Install `docs/docs_requirements.txt`, build with `python -m sphinx -b html docs docs/_build/html`,
   and run the README example. Check wheel/sdist metadata before publication:

```bash
python -m pip install twine
python -m twine check --strict /tmp/carculator-family-release-check/wheels/carculator_utils-1.3.8-py3-none-any.whl /tmp/carculator-family-release-check/wheels/carculator_utils-1.3.8.tar.gz
```

5. Publish `carculator_utils` **first** and confirm that 1.3.8 is available before
   publishing the four vehicle packages. The same ordering applies to conda.
   Replace `Unreleased` with the actual publication date in the changelog, commit
   the final release metadata, and verify the final artifacts. Create an annotated
   `v.1.3.8` tag on that reviewed commit, following existing tag conventions.
   Do not reuse an existing tag or upload a different build under the same version.
6. Publish the GitHub release for the reviewed tag. The `main.yml` workflow
   verifies installed artifacts on Linux, macOS, and Windows before uploading the
   exact verified wheel and sdist to PyPI using the existing `PYPI_TOKEN` secret.
   Tags `v.X.Y.Z` and `vX.Y.Z` are accepted; the tag, package version, and conda
   recipe version must match. Attach the verification record to the release.
7. The workflow also builds and tests the matching noarch conda package, then
   uploads it to the `romainsacchi` channel using `ANACONDA_CLOUD`. Required
   dependencies must already be available in the configured conda channels.

To publish an existing tag after this workflow reaches the default branch, run
**Actions → Installed artifacts and release publishing → Run workflow** on that
branch and enter the tag in `release_tag`. The workflow checks out and verifies
that tag before publishing; an empty input only verifies. Existing registry files
are skipped on reruns. Ordinary pushes and pull requests only run verification;
creating a tag alone does not publish. Publish its GitHub release instead.

Utils publication also requires the existing full vehicle-family verification
job to pass, using the tagged utils checkout.


The metadata and README examples target this release; older published
packages may not provide the documented APIs or 2025 defaults.


## Draft 1.3.8 preparation

The GitHub release remains a draft until publication is explicitly requested.
The draft includes every change since 1.3.7, including calendar-year lifecycle
accounting and the restored battery-origin electricity scenario. Default
`origin="CN"` now changes results; `origin="source"` preserves the previous
battery supply. See `docs/battery_supply.rst` for boundaries and migration.

The four vehicle libraries require utils >=1.3.8 in their next-release metadata,
including export extras and conda. Their existing published >=1.3.7 constraints
already accept 1.3.8 on a fresh install or explicit utils upgrade. An existing
environment is not upgraded automatically. Publish utils first; no vehicle
release is required solely to make the existing published constraints accept it.
CI checks the candidate utils default branch unless CARCULATOR_UTILS_REF is set.
Keep production service Git pins separate from library dependency requirements.

## Coordinated release on 2026-10-11

Publish utils before its consumers, confirming the new dependency is available
on PyPI and conda before publishing the vehicle packages. Do not reuse the
previous utils/car/truck/bus versions published on 2026-10-08.

This release includes the solar-PV and dry-mass hydrogen-tank updates committed
in utils revision `639151d8229872052d882428af1e2927d4aecb3b`.
The [preparation record](docs/_static/release_candidate_20261011.json) distinguishes
the earlier local artifact checks from the final release qualification. Those
earlier artifacts excluded these updates and must not be uploaded as this release.

Verify the final release commits on Linux, macOS and Windows and verify the
coordinated vehicle family before publishing. All five default branches must
contain the matching release metadata; CI uses these branches unless explicit
`CARCULATOR_*_REF` variables override them. Record resolved SHAs with the release.
Attach the final GitHub Actions verification records and artifact hashes.
Conda builds and publication must be checked separately from ordinary push CI.

## Historical verification record

On 2026-10-08, the five-package installed-artifact suites passed **497 tests**,
with one existing expected two-wheeler cost failure. Wheel and sdist-built
wheel resource checks, offline core-only model/LCIA runs, strict Twine metadata
checks, README execution and the documented inventory exports passed. All five
Sphinx sites built using the release wheels and their `docs` extras.

The [release verification record](docs/_static/release_verification.json)
contains versions, artifact hashes, test counts and qualifications. Builds were
local on macOS with Python 3.12; hosted CI and conda builds need separate
qualification. Existing documentation warnings are recorded. These checks
exercise packaging and software consistency; they do not establish physical
plausibility or replace the measurement evidence and limitations in [model validation](docs/validity.rst).

## Documentation-only changes

Pushes and pull requests limited to `docs/`, root Markdown files, or
`examples/` skip CI. Code, test, packaging and workflow changes still run
verification. Release and manual publishing triggers are unaffected.

### Conda channel configuration

Use `conda-forge`, `romainsacchi`, and `cmutel` in that order. The existing
`klausen` dependency is distributed only through its maintainer's `cmutel`
channel; omitting it prevents the conda test environment from resolving.
The publishing workflow includes all three channels. For already-created
release tags, dispatch the current workflow with `release_tag` to build the
unchanged tagged sources using the corrected channel configuration.

### Retry an upload with the shared conda publisher

If a sibling repository has an expired Anaconda credential, use the
`Retry verified family conda upload` workflow in this repository after the
sibling build and tests pass. Attach its exact `release-conda` artifact to the
public GitHub release, then supply the package, version, completed verification
run ID, and artifact SHA256. The workflow verifies platform checks, the conda
build, PyPI publication, and the GitHub asset checksum before using this
repository's existing publisher credential for the `romainsacchi` channel.
It does not rebuild packages or skip verification. Refresh the sibling
`ANACONDA_CLOUD` secret before its next regular release.
