# 0005: Telling that a workload could be updated

Status: proposed for 0.5. Nothing of this exists yet.

## Question

A container image, a model or a package gets a new version. How can ballastd say so, and help to
install it, without surprises?

## Off by default

It needs requests to registries and hubs, and those tell others what runs here. ballastd makes no
outbound request today. So nothing is asked unless a workload names its source:

```toml
[workloads.updates]
kind = "container"          # or "huggingface", "pypi"
every_h = 24
```

Without that section there is no request, no badge and no control. A source that did not answer is
"not known", never "up to date".

## What counts as a version

| Kind | Installed | Available |
| --- | --- | --- |
| `container` | Digest of the image that the running container uses | Digest that the registry gives for the same tag |
| `huggingface` | Commit of the snapshot in the local cache | Commit of the same branch on the hub |
| `pypi` | Version in the workload's own environment | Newest version that is not a pre-release |

A container started by digest, a model given as a local path and a native program without a
package have no source. They show nothing.

## Request update

1. **Preview.** `POST /updates/plan` says what changes from which to which version, how much there is
   to download, which workload stops, for how long it was away last time, and who depends on it.
2. **Confirm.** Only a control token can, and only that plan, once, as with `optimise`
   ([0004](0004-optimise.md)).
3. **Download first**, while the old version still runs.
4. **Switch** through the ordinary path: stop, verified release, plan, start, readiness probe. There is
   no second way to start or stop anything.
5. **Back.** If the new version does not become ready, the old one is started again. So the
   digest or commit from before is kept until the new one has run.

## Rules it has to keep

- Requests go to the host that the workload's source names, over HTTPS, bounded in time and size. A
  key for a private registry comes from a variable of the environment, as `api_key_env` does.
- An update is never applied by itself, and never because a page was opened.
- Every check and every update is a line in the audit log.
- `argv` stays as configured. A new digest or commit is pinned next to it, not written into the
  user's file.

## Open questions

- **Who downloads?** `docker pull` and the hub's own client exist. Proposed: call them as argv, as the
  drivers do, instead of a new dependency.
- **Does the new version need more memory?** Nobody knows before it ran. Proposed: say so in the
  preview and compare the highest use afterwards.
- **A tag such as `nightly`** changes every day. Proposed: show the age of the installed version and
  let the user mute a workload.

## Not planned

Automatic updates, updates of ballastd itself, and security advice about versions.
