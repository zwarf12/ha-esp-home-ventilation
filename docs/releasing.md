# Releasing (maintainers only)

This runbook describes a future release procedure. Documentation preparation
does **not** create a tag or a release.

## Version lockstep

Use a strict `vX.Y.Z` tag with no leading zeroes. At the reviewed release
commit, these six locations must identify the same version:

1. The proposed tag, including its leading `v`.
2. `custom_components/home_ventilation/manifest.json` `version`.
3. `custom_components/home_ventilation/const.py` `INTEGRATION_VERSION`.
4. The hard-pinned manifest assertion in `tests/test_metadata.py`.
5. CI-injected firmware `SW_VERSION`.
6. Generated `version.txt` in the packaged artifact.

The manifest, integration constant, test pin, injected `SW_VERSION`, and
generated `version.txt` contain `X.Y.Z` without the leading `v`. The three
source-file values (manifest, integration constant, and test pin) must be
bumped together. CI derives `SW_VERSION` and `version.txt` from the tag by
construction, but does not compare them with the three source-file values.
Check the packaged `version.txt` and `build-metadata.json` after the build.
Local firmware builds default to `dev`, so a local binary is not a release
candidate unless the release build injects the intended version through CI.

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

## Preflight: complete everything before tagging

Start from a clean, reviewed `main` at the exact commit to be released. Set
`PROPOSED_TAG` as above and complete all manual and CI checks in this section
**before creating or pushing the tag**.

### Manual maintainer checks

1. Run the version-lockstep command above and the test suite. The workflows do
   not run pytest, so CI is not a substitute for this command:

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

3. Run the following manual diff and tracked-file reviews. Inspect the complete
   output for accidental private material and confirm that every changed path
   is intended; these are maintainer reviews, not automated scans:

   ```zsh
   git diff --check
   git ls-files
   git diff --no-ext-diff
   git show --format=fuller --no-ext-diff HEAD
   ```

   After staging, also run `git diff --cached --check` and review the complete
   `git diff --cached --no-ext-diff` output.

4. Build the firmware with the pinned NodeMCU V2 FQBN, ESP8266 Arduino core
   3.1.2, MQTT 2.6.0, and SparkFun Qwiic Alphanumeric Display Arduino Library
   2.2.11. With those dependencies installed, run:

   ```zsh
   BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/home-ventilation-build.XXXXXX")"
   arduino-cli compile \
     --fqbn 'esp8266:esp8266:nodemcuv2:eesz=4M2M' \
     --warnings all \
     --build-path "$BUILD_DIR" \
     --build-property 'compiler.cpp.extra_flags=-DSW_VERSION="dev"' \
     firmware/home_ventilation
   rm -rf "$BUILD_DIR"
   ```

   Add `--config-file <path>` when required by the persistent ArduinoCLI
   configuration. Treat CI's flash, RAM, IRAM, binary-size, and OTA-size gates
   as authoritative.

5. Confirm that no release already exists for the proposed tag and that the
   highest existing non-draft, non-prerelease full release is **strictly lower**
   than the incoming version. The release workflow repeats these lookups and
   fails closed on an existing release, invalid ordering, or inconclusive
   lookup.

### CI-enforced checks

Review the check runs for the exact reviewed commit and require all of these to
pass before tagging:

- **Firmware CI and release / Scan, compile, and check size:** `secrets.h`
  rejection, private-brand-token scan, pinned dependency installation, compile,
  and size gates. On a tag event it also validates the strict tag, derives the
  version, and checks that the checkout matches the tagged commit.
- **hassfest** — **Hassfest validation / Validate Home Assistant integration**.
- **HACS** — **HACS validation / Validate HACS integration**. The current HACS repository
  description/topics issue is user-side repository metadata and must be
  resolved before the first release. Do not edit workflows or otherwise bypass
  validation to make it pass.

These automated checks do not replace the manual pytest, YAML, version-lockstep,
and complete-diff reviews above. CI enforcement of the source-version lockstep
would be optional future hardening; changing the workflow is outside this
documentation procedure.

## Tag and automatically publish exactly one reviewed commit

After every pre-tag check passes, confirm that `HEAD` is still the exact
reviewed commit, then tag it and push only that explicit tag ref:

```zsh
test -z "$(git status --porcelain)"
REVIEWED_COMMIT="$(git rev-parse HEAD)"
git tag -a "$PROPOSED_TAG" "$REVIEWED_COMMIT" -m "$PROPOSED_TAG"
git push origin "refs/tags/$PROPOSED_TAG" --no-follow-tags
```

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
   commit, FQBN, core, library versions, and other metadata. Confirm that the
   release contains no extra hardware binaries, logs, credentials, photographs,
   CAD files, or private notes.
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
