# Releasing ballastd

Only the maintainer releases. PyPI gets a release through
[`publish.yml`](.github/workflows/publish.yml) and nothing else: there is no API token, and nobody
uploads by hand.

## Once, before the first upload

1. On PyPI, under **Your account > Publishing**, add a pending publisher: project `ballastd`, owner
   `PatrickBamber`, repository `ballastd`, workflow `publish.yml`, environment `pypi`. A pending
   publisher does not reserve the name.
2. On GitHub, the environment `pypi` has a required reviewer, allows only tags `v*`, and holds no secrets.
3. Do a dry run (below).

## The pull request of a release

1. Set the version in `src/ballastd/__init__.py`, the only source. The plugin manifests must equal it.
2. In `CHANGELOG.md`, move what is under **Unreleased** to the new version, with its date.
3. Update the version and the install line in `README.md`, and the version in `SECURITY.md`.
4. **The first release for PyPI** also changes the install commands in `README.md`, `docs/SETUP.md` and `llms.txt`.
   They no longer say that ballastd is not on PyPI, and name PyPI first:

   ```sh
   uv tool install "ballastd[links]"
   ```

   Keep the install from the git tag as the alternative. PyPI shows this README and never changes it for a
   version, so it has to be right before the upload. Until that release, no text may say that
   installing from PyPI works. The workflow refuses a release whose README breaks this rule.
5. CI has to be green. Merge.

## Publish

1. Tag the merged commit on `main` as `v` and the version, and publish a GitHub release for that tag.
   For the first release for PyPI, have the approval below follow soon, as the README already names PyPI.
2. The workflow builds the wheel and the sdist and checks them: tag and version, metadata, README, licence files,
   contents, and an installation in a clean environment.
3. It then waits for approval in the environment `pypi`. Look at the result of **Build and check** first.
   Approve to upload. Reject, and nothing reaches PyPI.
4. Check it from a clean machine: `uvx --refresh --from ballastd ballast --version`. The page on PyPI
   shows the attestations next to each file.

A version on PyPI cannot be replaced. If something is wrong, yank it there and release a new version.
If the workflow failed before the upload, fix the cause, and run it again or release a new version.

## Dry run

It builds and checks, and never uploads: the publishing job runs only for a published release, and the environment refuses
anything but a tag `v*`.

```sh
gh workflow run publish.yml --ref main
gh run watch "$(gh run list --workflow publish.yml --limit 1 --json databaseId --jq '.[0].databaseId')"
```

GitHub offers this only once `publish.yml` is on `main`. In the result, **Build and check** is green, **Publish to PyPI** is
skipped, and the artifact `dist` holds one wheel and one sdist.

## The tools of the build

Actions are pinned to full commit IDs. The build backend and `twine` are pinned with hashes in
`.github/release/requirements.txt`. Dependabot proposes updates of both. To renew the file by hand, run
the command in its first lines.
