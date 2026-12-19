# CI/CD Workflow Guide

How Trading Suite is built and verified on GitHub: one workflow per app,
one release workflow that ties them together, and Dependabot keeping the
pinned actions and dependencies current. Everything lives in
`.github/workflows/` and is version-controlled with the code it builds.

![Web app](https://github.com/mariobgsp/trading-suite/actions/workflows/web-app.yml/badge.svg)
![Linux app](https://github.com/mariobgsp/trading-suite/actions/workflows/linux-app.yml/badge.svg)
![Android app](https://github.com/mariobgsp/trading-suite/actions/workflows/android-app.yml/badge.svg)

## Map

| File | App | Trigger | Produces |
| --- | --- | --- | --- |
| `web-app.yml` | Web desk: Rust core + Python backend + vanilla pages | push / PR on its paths, manual, or called by Release | `trading-core` artifact |
| `linux-app.yml` | Desktop app in `linux/` (Qt Quick + WebEngine) | push / PR on `linux/**`, manual, or called by Release | `trading-suite-linux` artifact |
| `android-app.yml` | Phone shell in `android/` (WebView, no Gradle) | push / PR on `android/**` or `frontend-native/**`, manual, or called by Release | `trading-suite.apk` artifact |
| `release.yml` | All three | tag `v*.*.*` | one GitHub Release with all three files |
| `../dependabot.yml` | Dependencies | weekly schedule | update PRs for Actions, Cargo, pip |

Path filters keep runs cheap: editing only `linux/` does not rebuild Rust,
and a docs-only change triggers nothing. Each workflow also accepts
`workflow_dispatch`, so any of them can be started by hand from the
Actions tab or with `gh workflow run <file> --ref <branch>`.

## Web app — `web-app.yml`

Three independent jobs run in parallel:

1. **Rust core build and test** (`core/`)
   - `cargo test` — includes the golden indicator test that diffs the Rust
     kernel against the Python bundle.
   - `cargo build --release` — uploads `core/target/release/trading-core`
     as the `trading-core` artifact.
   - Cargo registry and `core/target` are cached by `Cargo.lock` hash.
2. **Python backend tests** (`backend/`)
   - Creates `backend/.venv`, installs `requirements.txt` plus `pytest`.
   - Runs the fast suite: every test file except the three slow plan
     invariants (`test_plan_conformance`, `test_plan_momentum`,
     `test_plan_regimes`). Locally `backend/scripts/verify.sh` makes the
     same cut, and adds the slow files back when `app/plan` changed.
   - Study-dependent tests are gated on the study checkout (below).
3. **Frontend syntax check**
   - `node --check` over every `frontend-native/js/*.js`. There is no
     build step; this is the whole frontend gate.

### The study checkout gate

Several plan tests read documents from the separate private repo
`mariobgsp/trading-backtest-docs` (citations 43, evidence tiers 8, one
verdict test). The job behaves in two modes:

- **With** the `STUDY_REPO_TOKEN` secret set: the study repo is checked
  out next to the workspace, `TRADING_DOCS_DIR` points at it, and the
  full fast suite runs.
- **Without** it: those three groups are skipped, everything else runs.
  A clean-checkout run without the secret was verified locally at
  235 passed, 2 skipped, 1 deselected.

To enable the full mode, add a repository secret named
`STUDY_REPO_TOKEN` holding a token with read access to
`trading-backtest-docs` (Settings → Secrets and variables → Actions).
The release workflow inherits secrets into the called workflows.

## Linux app — `linux-app.yml`

- Runner: Ubuntu 24.04 (Qt 6.4.2). Target machines run current Arch Qt;
  the code is kept compatible with both.
- Installs CMake, g++, Qt base/declarative/WebEngine dev packages, the
  `qml6-module-*` runtime modules (Ubuntu splits QML plugins into
  per-module packages; without them the engine cannot load
  `QtQuick.Controls` at test time), and Liberation fonts for headless text.
- `cmake -S linux -B linux/build -DCMAKE_BUILD_TYPE=Release`, then build,
  then `qmllint --unqualified disable linux/src/*.qml` when available.
- Tests run offscreen through `ctest`, exactly like `linux/bin/test`:
  `QT_QPA_PLATFORM=offscreen`, WebEngine sandbox disabled for containers.
- Two Qt-version realities are handled in code, not in the workflow:
  `Material.roundedScale` exists only from Qt 6.5, so `Main.qml` sets it
  dynamically; and the WebEngine load test skips itself below Qt 6.5
  because 6.4's WebEngine segfaults when created offscreen in containers.
  On Qt 6.12 (local Arch) that test runs and passes.
- Uploads `linux/build/trading-suite-linux` as the `trading-suite-linux`
  artifact.

## Android app — `android-app.yml`

- JDK 17 (Temurin), then the runner image's own Android SDK `sdkmanager`
  installs `platforms;android-36` and `build-tools;36.0.0`, accepting
  licenses non-interactively. The workflow drives sdkmanager directly
  because `setup-android@v3` asks for the legacy `tools` package, which
  current SDK repositories no longer publish.
- `bash android/build.sh` does the rest without Gradle: aapt2 → javac →
  d8 → zipalign → apksigner, packing the current `frontend-native/` in as
  WebView assets.
- The APK is signed with the debug keystore `build.sh` generates. It
  installs and runs for testing; it is not a store-traveling release
  signature.
- Uploads `android/trading-suite.apk` as the `trading-suite-apk`
  artifact.

## Release — `release.yml`

Pushing a tag like `v0.2.0` runs the whole pipeline:

1. `web`, `linux`, and `android` jobs call their workflows (with
   `secrets: inherit`, so the study gate behaves the same there).
2. `publish` downloads the three artifacts and attaches them to one
   GitHub Release with generated release notes.

To cut a release: `git tag v0.2.0 && git push origin v0.2.0`. There is
deliberately no manual-dispatch path; a release always comes from a tag.

## Dependabot — `../dependabot.yml`

Weekly PRs for three ecosystems: GitHub Actions (the workflow pins),
Cargo (`core/`), and pip (`backend/`). Reviews follow the same rule as
any code change: the workflow for that app must go green first.

## Permissions and concurrency

- CI workflows run with `contents: read`. Only `release.yml` gets
  `contents: write`, and only its publish job needs it.
- Each CI workflow cancels superseded runs on the same ref
  (`concurrency` group per workflow + ref). Release runs never cancel.

## Branch rules

Five long-lived branches carry protection rules. Every one of them
requires changes to land by pull request (zero approvals: this is a
solo-operated repo, and the PR is the gate, not a second reviewer),
and all of them refuse force pushes and deletions.

| Branch | Required status checks | Admins enforced | Conversations |
| --- | --- | --- | --- |
| `main` | none | yes | not required |
| `master` | none | yes | not required |
| `master-web` | Rust core build and test, Python backend tests, Frontend syntax check | no | must resolve |
| `master-linux` | Build and test (Qt6, offscreen) | no | must resolve |
| `master-android` | Build APK | no | must resolve |

Required checks are strict: the branch must be up to date with its
target before merging.

Why `main`/`master` require no status checks: the workflows are
path-filtered, so a docs-only PR triggers no runs at all. Requiring
checks there would deadlock exactly those PRs. The checks still run
and stay visible on every PR that touches code.

Why admins are not enforced on the app branches: the repo has one
operator. If a required check ever wedges on an app branch (for
example an upstream runner outage), the owner can still merge an
emergency fix. `main` and `master` keep admins enforced because
they are the release source.

## Run it locally (same commands CI runs)

```sh
# Web: Rust
(cd core && cargo test && cargo build --release)

# Web: Python fast suite (needs backend/.venv with pytest)
cd backend/scripts && ./verify.sh        # add --all for the slow invariants

# Web: frontend
for f in frontend-native/js/*.js; do node --check "$f"; done

# Linux app
cd linux && bin/build && bin/test

# Android APK (needs ANDROID_HOME with platform 36 + build-tools, JDK 17)
bash android/build.sh
```

## First run

The first run of every workflow happened on PR #19
(`feat/ci-github-actions`) and went green across all jobs: Rust core,
Python backend, frontend syntax, Linux build + offscreen tests, and the
Android APK build. Three environment fixes landed during that first run
and are permanent parts of the setup: Ubuntu's split QML runtime modules,
the Qt 6.4/6.5 `roundedScale` guard, and driving the runner's sdkmanager
directly. The same three workflows then ran again on `main` after the
merge, green, as the first main-branch run.
