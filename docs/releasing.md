# Releasing (maintainers only)

This runbook describes a future release procedure. Documentation preparation
does **not** create a tag or a release.

## Version lockstep

Use a strict `vX.Y.Z` tag with no leading zeroes. At the reviewed release
commit, FOUR pre-tag source values must identify the same version:

1. The proposed tag, including its leading `v`.
2. `custom_components/home_ventilation/manifest.json` `version`.
3. `custom_components/home_ventilation/const.py` `INTEGRATION_VERSION`.
4. The hard-pinned manifest assertion in `tests/test_metadata.py`.

The manifest, integration constant, and test pin contain `X.Y.Z` without the
leading `v` and must be bumped together. The lockstep script below remains a
manual pre-tag convenience. On tag events, CI now fails the build before
compile/packaging unless tag-minus-`v`, the manifest version,
`INTEGRATION_VERSION`, and the test pin all match and parse as strict semver.

CI separately derives TWO artifact values from that tag: firmware `SW_VERSION`
and generated `version.txt` in the packaged artifact. Both contain `X.Y.Z`
without the leading `v` and are aligned with the tag by construction. Check the
published `version.txt` and `build-metadata.json` during post-publication
follow-up. Local firmware builds default to `dev`, so a local binary is not a
release candidate unless the release build injects the intended version through
CI. A device reporting `dev` or another non-`X.Y.Z` version cannot receive OTA
updates, including manual-image updates; USB-flash the exact tagged release's
verified `firmware.bin` before its first OTA update.

Set the proposed tag and run this check before tagging:

```zsh
PROPOSED_TAG=v2.0.0
python3 - "$PROPOSED_TAG" <<'PY'
import json
import re
import sys
from pathlib import Path

root = Path.cwd()
tag = sys.argv[1]
assert re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag), \
    f"not a strict vX.Y.Z tag: {tag}"

def captured(pattern: str, path: str) -> str:
    match = re.search(pattern, (root / path).read_text(), re.MULTILINE)
    assert match, f"version not found in {path}"
    return match.group(1)

version = tag.removeprefix("v")
manifest = json.loads((root / "custom_components/home_ventilation/manifest.json").read_text())
values = {
    "tag": version,
    "manifest.json": manifest["version"],
    "INTEGRATION_VERSION": captured(
        r'^INTEGRATION_VERSION:\s*Final\s*=\s*"([^"]+)"',
        "custom_components/home_ventilation/const.py",
    ),
    "tests/test_metadata.py pin": captured(
        r'assert manifest\["version"\] == "([^"]+)"',
        "tests/test_metadata.py",
    ),
}
assert len(set(values.values())) == 1, f"version mismatch: {values}"
print(f"Version lockstep OK: {values}")
PY
```

The first release is **v2.0.0**, and it may be tagged only after documentation
preparation and final review by the orchestrator/user.

## Preflight: complete pre-tag checks before tagging

Start from a clean, reviewed `main` at the exact commit to be released. Before
starting preflight, capture `REVIEWED_COMMIT` and preserve it in the same shell
through tagging; never re-derive it from current `HEAD` later. Set `REVIEW_BASE`
to the commit immediately before the change set under review: normally the
previous release tag. For a review that began before its change set was
committed, use the base hash recorded at that review/preflight start; never use
`REVIEWED_COMMIT` itself as the base. `REVIEW_BASE` must be an ancestor of
`REVIEWED_COMMIT` so the range below includes every commit requiring review.
Then run:

```zsh
REVIEWED_COMMIT="$(git rev-parse HEAD)"
REVIEW_BASE="${REVIEW_BASE:?set REVIEW_BASE to the review base}"
test -z "$(git status --porcelain)"
```

Set `PROPOSED_TAG` as above and complete all applicable manual and CI checks in
this section **before creating or pushing the tag**. Verification of the two
CI-derived artifact values occurs after publication as described below. The
tag block below re-validates cleanliness, `HEAD` equality, and nonempty
variables inside a fail-fast subshell, so a failed check during this capture
step cannot lead to an unreviewed tag even if a pasted line is missed.

### Manual maintainer checks

1. Run the version-lockstep command above and the test suite. The workflows do
   not run pytest, so CI does not replace the test suite; the manual lockstep
   command remains a pre-tag convenience:

   ```zsh
   uv run --python 3.14 --with-requirements requirements_test.txt pytest -q
   ```

2. Parse and check both Home Assistant examples. Replace-me entity placeholders
   are intentional YAML strings; this is not a live entity-registry validation:

   ```zsh
   uv run --python 3.14 --with-requirements requirements_test.txt python - <<'PY'
   from pathlib import Path
   import yaml

   dashboard = yaml.safe_load(Path("ha/dashboards/ventilation.yaml").read_text())
   automations = yaml.safe_load(Path("ha/automations/examples.yaml").read_text())
   assert isinstance(dashboard, dict) and isinstance(dashboard.get("views"), list)
   assert dashboard["views"]
   assert isinstance(automations, list) and len(automations) >= 2
   for automation in automations:
       assert automation.get("alias")
       assert isinstance(automation.get("triggers"), list) and automation["triggers"]
       assert isinstance(automation.get("actions"), list) and automation["actions"]
   print("Home Assistant example YAML and structure OK")
   PY
   ```

   Review sanitized discovery topics and payload `unique_id`/`object_id` values
   against the firmware. Registry `entity_id` placeholders must be looked up in
   the Home Assistant UI; never cross-check them for equality with discovery
   object IDs.

3. Run the following manual range-diff and tracked-file reviews. Inspect the
   complete output for accidental private material, confirm that every changed
   path is intended, and review every commit listed by the log; these are
   maintainer reviews, not automated scans:

   ```zsh
   git diff --check "$REVIEW_BASE..$REVIEWED_COMMIT"
   git diff --no-ext-diff "$REVIEW_BASE..$REVIEWED_COMMIT"
   git log --oneline "$REVIEW_BASE..$REVIEWED_COMMIT"
   git ls-files
   ```

   The explicit range remains informative from a clean release-commit `HEAD`;
   no staging step is part of this clean-HEAD preflight.

4. Build the firmware with the pinned NodeMCU V2 FQBN, ESP8266 Arduino core
   3.1.2, MQTT 2.6.0, and SparkFun Qwiic Alphanumeric Display Arduino Library
   2.2.11. With those dependencies installed, run:

   ```zsh
   BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/home-ventilation-build.XXXXXX")"
   : "${ARDUINO_CLI_CONFIG_FILE:?set ARDUINO_CLI_CONFIG_FILE to the persistent configuration}"
   arduino-cli compile \
     --config-file "$ARDUINO_CLI_CONFIG_FILE" \
     --fqbn 'esp8266:esp8266:nodemcuv2:eesz=4M2M' \
     --warnings all \
     --build-path "$BUILD_DIR" \
     --build-property 'compiler.cpp.extra_flags=-DSW_VERSION="dev"' \
     firmware/home_ventilation
   rm -rf "$BUILD_DIR"
   ```

   Set `ARDUINO_CLI_CONFIG_FILE` to the persistent ArduinoCLI configuration
   path before running the block. Treat CI's flash, RAM, IRAM, binary-size, and
   OTA-size gates as authoritative.

5. Confirm that no release already exists for the proposed tag and that the
   highest existing non-draft, non-prerelease full release is **strictly lower**
   than the incoming version. The release workflow repeats these lookups and
   fails closed on an existing release, invalid ordering, or inconclusive
   lookup.

### CI-enforced checks

Review the check runs for the exact reviewed commit and require all of these to
pass before tagging:

- **Firmware CI and release / Scan, compile, and check size:** secret-file
  rejection, private-brand-token scan, pinned dependency installation, compile,
  and size gates. On a tag event it also validates the strict tag, derives the
  version, checks that the checkout matches the tagged commit, and enforces the
  tag/manifest/`INTEGRATION_VERSION`/test-pin source-version lockstep before
  compile and packaging.
- **hassfest** — **Hassfest validation / Validate Home Assistant integration**.
- **HACS** — **HACS validation / Validate HACS integration**. The current HACS repository
  description/topics issue is user-side repository metadata and must be
  resolved before the first release. Do not edit workflows or otherwise bypass
  validation to make it pass.

These automated checks do not replace the manual pytest, YAML, and
complete-diff reviews above. CI enforces the source-version lockstep on tag
events; the manual command above remains a pre-tag convenience.

## Tag and automatically publish exactly one reviewed commit

After every applicable pre-tag check passes, confirm that `HEAD` is still the
exact commit captured before preflight, then tag that explicit hash and push
only that explicit tag ref. The equality test is mandatory: if it fails, stop
and repeat review/preflight for the new `HEAD`; do not update
`REVIEWED_COMMIT` to make the test pass.

```zsh
(
  set -euo pipefail
  test -n "$REVIEWED_COMMIT"
  test -n "$PROPOSED_TAG"
  test -z "$(git status --porcelain)"
  test "$(git rev-parse HEAD)" = "$REVIEWED_COMMIT"
  git tag -a "$PROPOSED_TAG" -m "$PROPOSED_TAG" "$REVIEWED_COMMIT"
  git push origin "refs/tags/$PROPOSED_TAG" --no-follow-tags
)
```

The block runs in a fail-fast subshell (`set -euo pipefail`): if any check or
command fails — dirty worktree, `HEAD` mismatch, empty variables, an
existing tag, or a failed push — the subshell stops immediately and no
later command (in particular no `git push`) runs. Do not paste the lines
individually without the subshell wrapper.

Never use `git push --tags` and do not push unrelated tags.

**Pushing a matching `v*` tag automatically triggers the workflow and, after
its build and automated release preflight succeed, publishes a non-draft,
non-prerelease release marked as latest. There is no environment approval or
other manual pre-publication gate.** Do not push the tag until automatic
publication is intended. The automated checks can fail the workflow, but they
are not a manual approval step.

The repository-wide release concurrency group uses
`cancel-in-progress: false`. CI packages exactly these four release assets:

```text
firmware.bin
version.txt
firmware.bin.sha256
build-metadata.json
```

### Post-publication detection and follow-up

These steps occur **after publication**; they are not a publication gate:

1. Download the exact published package. From the directory containing the
   assets, run `sha256sum -c firmware.bin.sha256` and verify the version, tag,
   commit, FQBN, core, library versions, and other metadata. For the TWO
   CI-derived values, confirm that the published metadata records the intended
   firmware `SW_VERSION` and that packaged `version.txt` contains the `X.Y.Z`
   matching the tag. Confirm that the release contains no extra hardware
   binaries, logs, credentials, photographs, CAD files, or private notes.
2. Watch the integration's update pollers, installation reports, and user
   feedback for problems that only appear after distribution.

**Never move or reuse tags.** If a correction is needed, update every source
lockstep version and create a new, higher tag and release. Do not overwrite an
existing release or reuse its assets. Release preflight also rejects an already
existing release for the tag and rejects an incoming version that is not
strictly higher than the highest eligible existing release.

Optional future hardening such as `draft: true` or an environment-approval gate
would require a separate workflow change and is outside this runbook's current
procedure.
