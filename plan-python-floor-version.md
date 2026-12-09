# CPython 3.11 floor migration plan

## Objective

Ensure every newly built, tested, published, and documented RISE wheel targets CPython 3.11 or newer, while preserving historical package metadata for wheels that were already published with older targets.

This is a per-workflow migration. Do not apply global textual substitutions to workflow files or package metadata.

## Policy source and invariants

`ci_scripts/pending_versions.py` is the only source of the repository distribution-floor policy.

- The distribution floor is CPython 3.11.
- Normal CPython targets below 3.11 must not be selected for new builds, tests, publications, or newly documented artifacts.
- An upstream ABI3 target below the floor maps to a real `cp311-abi3` build target.
- Renaming `cp39-abi3` or `cp310-abi3` artifacts is prohibited. The package must actually compile against the CPython 3.11 limited API and emit `cp311-abi3`.
- Free-threaded CPython has a distinct ABI. Build it only when the central matrix declares it and the package supports it.
- A package whose upstream version requires Python 3.12 or newer must not receive an invented CPython 3.11 wheel.
- Existing published `docs/packages/<package>.yaml` entries are historical records. Preserve their old target and filename data unless deliberately rebuilding that release.

## Scope

Review every `.github/workflows/build-*.yml` individually. A workflow may require no code change after review.

The floor migration must also review the associated package metadata, upstream build configuration, and any existing package patches needed to determine whether a workflow is correct.

## Per-workflow review procedure

For each workflow, record a decision before editing it.

1. Read the complete workflow.
2. Read `docs/packages/<package>.yaml`.
   - Separate historical published versions from pending versions.
   - Run `python ci_scripts/pending_versions.py --python-matrix --glob <version> <package>` for representative versions.
3. Identify each job's actual output shape.
   - Version-only: pure wheels, fixed ABI3 wheel, build-once native dependency, source distribution, GPL source collection, or publish job.
   - Interpreter-specific: normal CPython wheel or test job whose commands/artifacts vary by interpreter.
   - Platform-specific: manylinux and musllinux behavior or artifact names vary by platform.
   - Custom: Bazel, maturin, direct container loops, multiple extra axes, or another non-cibuildwheel builder.
4. Read the relevant upstream release/build workflow and source configuration for the version being built.
   - Confirm which interpreters upstream actually builds.
   - Find the authoritative ABI configuration, such as `Py_LIMITED_API`, `bdist_wheel.py_limited_api`, PyO3 `abi3-py*` features, maturin options, or setuptools-rust configuration.
5. Decide one of the following.
   - **No change:** the workflow already consumes the central matrix correctly or is version-only by design.
   - **Matrix migration:** replace a stale package-local interpreter list with `needs.setup.outputs.matrix`, retaining only justified extra axes.
   - **ABI3 migration:** add or update a versioned source patch and workflow configuration so the compiled wheel genuinely has the central matrix's ABI3 tag.
   - **Version restriction:** preserve a newer upstream floor or add a justified narrow exclusion. Never lower a floor.
   - **Deferred:** upstream or local source configuration requires a package-specific investigation. Do not relabel artifacts as a substitute.
6. Make the smallest package-specific change.
   - Interpreter-varying jobs use `include: ${{ fromJSON(needs.setup.outputs.matrix) }}`.
   - Version-only jobs retain `version: ${{ fromJSON(needs.setup.outputs.versions) }}`.
   - Use `matrix.python`, `matrix.python-version`, `matrix.wheel-tag`, and `matrix.platform` where the job's build selector, test interpreter, name, or artifact name varies by target.
   - Do not introduce duplicate matrix rows.
   - Do not make a manylinux-only workflow silently process a future musllinux target. Either support the platform explicitly or keep the package metadata and workflow scope consistent with upstream.
7. Validate the individual workflow.
   - Parse its YAML.
   - Inspect the exact generated central matrix for a representative version.
   - Confirm no duplicate matrix legs were introduced.
   - For ABI3, inspect the built wheel tag locally when practical. Otherwise require a workflow assertion that checks the actual emitted tag before publication.
   - Run `git diff --check` and scan added text for em dashes.
8. Only after a coherent batch of individually reviewed workflows is complete, run repository-wide validation and commit the reviewed batch.

## Workflow categories and required care

### Ordinary CPython wheels

Use the central target matrix only if the job actually builds or tests per interpreter. Preserve a package's upstream minimum version when it is newer than 3.11.

### ABI3 wheels

These require source-level proof. Update the limited API declaration and any build-tool feature selection, build on the central ABI3 floor, and assert the generated wheel tag. A workflow-level `artifact-tag` change alone is invalid.

### Build-once and pure wheels

Keep a version-only matrix when work does not vary by interpreter. Do not multiply identical work across every central target row.

### Custom interpreter loops

For Bazel, direct manylinux containers, maturin loops, and similar workflows, map each central row to the builder's own interpreter selector. Inspect upstream scripts before changing it.

### Existing metadata and comments

Historical metadata remains intact. Historical workflow comments may describe upstream or formerly published targets, but active selectors, build commands, artifact assertions, and publication inputs must follow the current policy.

## Initial reviewed workflow: tink

`build-tink.yml` was reviewed against:

- `docs/packages/tink.yaml`
- `pending_versions.py --python-matrix --glob 1.16.1 tink`
- upstream `tools/distribution/build_linux_binary_wheels.sh` at Tink `v1.16.1`

Upstream builds ordinary CPython 3.10 through 3.14 wheels. The central matrix correctly selects CPython 3.11 through 3.14 for RISE. The local workflow change replaces its duplicated static interpreter axis with the central matrix and uses the matrix-provided interpreter version and wheel tag. Historical `cp310` metadata remains unchanged.

## Initial workflow requiring ABI3 source work: pyvista-validation

`pyvista-validation` cannot be migrated by changing its workflow labels. Upstream `v0.5.4` has both:

- `Py_LIMITED_API = 0x030A0000`
- `bdist_wheel.py_limited_api = cp310`

A correct migration requires a versioned source patch to the CPython 3.11 limited API, a package-specific build and test review, and verification of the emitted wheel tag. Its existing published `cp310-abi3` records remain historical.

## Prohibited approaches

- Global replacement of `cp39`, `cp310`, or Python version strings.
- Rewriting historical published metadata merely to satisfy the new floor.
- Replacing an ABI3 artifact name without changing the compiled limited-API floor.
- Turning exclusions of old interpreters into exclusions of CPython 3.11.
- Duplicating a matrix row by substituting one interpreter label for another.
- Treating every hard-coded interpreter matrix as stale without reading upstream and the workflow's build logic.
