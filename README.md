# intentumdiff-release

Releases the IntentumDiff estate from one place. `release.json` lists the packages in
release order and **pins** what each one ships: the release-branch CI run, its source
commit, and the SHA-256 of every artifact. A release tags each package and dispatches its
own `publish.yml` with those pins. Nothing is built or uploaded from this repository: PyPI
Trusted Publishing and the Marketplace tokens stay where they are.

## Two ways to release a package

Releasing from a package's own repository keeps working. The two are always told apart, by
the tag and by the run name:

| | Repo release | Orchestrated release |
|---|---|---|
| Started by | pushing a `v*` tag in the package repository | the **Release** workflow here |
| Tag | lightweight, or annotated by hand | annotated, ending `Release-Orchestrator: <this run's URL>` |
| Pins from | that repository's `INTENTUMDIFF_*` variables | `release.json`, passed as dispatch inputs; variables are never read |
| Publish run name | `Release v0.0.3b2` | `Orchestrated release of v0.0.3b2 (<run URL>)` |
| The tag's own push | publishes | does nothing (`deferred`), so one tag cannot publish twice |

This repository owns the decision and every pin. Each package's `publish.yml` only reads the
tag's marker, in the shell step [`.github/rab/estate/release_mode_step.sh`](.github/rab/estate/release_mode_step.sh) (print it with `release.py estate step`),
embedded verbatim (it declares `intentumdiff-release-contract: 1`). A release refuses a package
whose step differs, because that package could not tell the two apart. It also refuses to touch
a tag that already exists as a repo release.

## Releasing

1. **Merge the release.** Each package's RC → `main` PR is merged with a merge commit, and
   its RC push CI run has passed.
2. **Pin it.** Run this on a machine signed in with `gh auth login`:

   ```bash
   python3 .github/rab/scripts/release.py estate pin intentumdiff-python --run <RC CI run ID>
   ```

   It refuses a run that did not pass on the release branch, and an artifact whose bytes
   are not the ones GitHub and the run's own evidence recorded. For VS Code it also pins the
   same run's `rc-release-media`, refusing media for another version, commit, run or VSIX.
   Look at those images before merging: the pin is the release-media approval. Commit
   `release.json` in a PR; review and merge it.
3. **Rehearse.** Run **Actions → Release** with `dry_run` checked. Every package's
   `publish.yml` verifies its pins on `main` (`orchestrated-dry-run`). Nothing is tagged.
4. **Release.** Run **Release** again with `dry_run` unchecked. For each package in
   order, it:
   1. checks that `main` has the reviewed tree;
   2. creates the annotated tag;
   3. dispatches `publish.yml` on that tag;
   4. waits for that run to succeed;
   5. checks the registry serves exactly the pinned bytes.

   A re-run skips a package that is already published, and reuses a tag this repository
   already created.

`python3 .github/rab/scripts/release.py estate plan` shows, read-only, what a release would do.

## One-time setup

1. **A GitHub App** owned by `buchochelliq-labs`, installed only on the package
   repositories in `release.json`, with these repository permissions:
   - **Contents: read and write**, to create tags;
   - **Actions: read and write**, to dispatch and read `publish.yml` runs;
   - **Metadata: read**.

   It needs no webhook. Tags it creates trigger workflows, unlike tags made with
   `GITHUB_TOKEN`; the release-mode step defers those runs.
2. **A `release` environment** in this repository, with you as required reviewer. Every
   run waits for approval, rehearsals included. Put in it:
   - `RELEASE_APP_CLIENT_ID`: the App's client ID (`Iv…`), as a variable or a secret;
   - secret `RELEASE_APP_PRIVATE_KEY`: a private key generated for the App.
3. **If a package repository protects `v*` tags** with a ruleset, allow the App to create
   them.

## Development

The orchestration code and its tests live in rab
([release-asset-bundle](https://github.com/buchochelliq-labs/release-asset-bundle), `release.py
estate`). This repository holds the manifest and the gated workflow, with rab installed at a
pinned tag under `.github/rab/`:

```bash
python3 .github/rab/scripts/release.py vendored        # the installed rab is the pinned one
python3 .github/rab/scripts/release.py estate check    # release.json is valid
python3 .github/rab/scripts/release.py estate plan     # what a release would do, read-only
```

To move to a newer rab, run its `release.py install` from that tag and commit the result.
