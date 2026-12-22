# Releasing (maintainers only)

This runbook describes a future release procedure. The documentation-only S5
change does **not** create a tag or a release.

## Version lockstep

Use a strict `vX.Y.Z` tag with no leading zeroes. At the reviewed release
commit, all of the following must identify the same version:

```text
tag == custom_components/home_ventilation/manifest.json version
     == integration INTEGRATION_VERSION
     == CI-injected SW_VERSION
     == generated version.txt
```

The tag includes the leading `v`; the manifest, integration constant, injected
`SW_VERSION`, and generated `version.txt` contain `X.Y.Z` without it. Local
firmware builds default to `dev`, so a local binary is not a release candidate
unless the release build injects the intended version through CI.

The first release is **v2.0.0**, and it may be tagged only after S5 and final
review by the orchestrator/user. Do not tag during documentation preparation.

## Preflight

Start from a clean, reviewed `main` at the exact commit to be released. Complete
all of these checks before tagging:

1. Run the test suite with
   `uv run --python 3.14 --with-requirements requirements_test.txt pytest -q`.
2. Run the documentation/example content, YAML structure, entity cross-check,
   allowlist, protected-path, and private-token scans. Review the complete diff
   for accidental private material.
3. Build the firmware with the pinned NodeMCU V2 FQBN, ESP8266 Arduino core
   3.1.2, MQTT 2.6.0, and SparkFun Qwiic Alphanumeric Display Arduino Library
   2.2.11. Use the persistent ArduinoCLI configuration required by the build
   environment and treat CI's size gates as authoritative.
4. Require **hassfest** and **HACS** to be all green. The current HACS repository
   description/topics issue is user-side repository metadata and must be
   resolved before the first release. Do not edit workflows or otherwise bypass
   validation to make it pass.
5. Confirm that no release already exists for the proposed tag and that the
   highest existing non-draft, non-prerelease full release is **strictly lower**
   than the incoming version. The release preflight fails closed on either
   condition or on an inconclusive release lookup.

## Tag and publish exactly one reviewed commit

Tag the exact reviewed commit, not a later moving branch tip. Push only that
explicit tag ref; never use `git push --tags` and do not push unrelated tags.
The release workflow checks out the event ref and verifies that its HEAD is the
tagged commit.

The repository-wide release concurrency group uses `cancel-in-progress: false`.
CI packages exactly these four release assets:

```text
firmware.bin
version.txt
firmware.bin.sha256
build-metadata.json
```

After the workflow completes, download the exact package and verify the
SHA-256, version, tag, commit, FQBN, core, library versions, and metadata before
publishing or distributing anything. Confirm that the release contains no
extra hardware binaries, logs, credentials, photographs, CAD files, or private
notes.

**Never move or reuse tags.** If a correction is needed, update every lockstep
version and create a new, higher tag and release. Do not overwrite an existing
release or reuse its assets. Release preflight also rejects an already existing
release for the tag and rejects an incoming version that is not strictly higher
than the highest eligible existing release.
