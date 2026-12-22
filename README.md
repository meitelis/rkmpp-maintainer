# RKMPP maintainer

A **Portainer-managed, local RK3588 release maintainer** for
[memories-rkmpp](https://github.com/meitelis/memories-rkmpp) and
[immich-rkmpp](https://github.com/meitelis/immich-rkmpp).
It prepares update candidates; **you deploy running applications manually**.

## Contract

`Detect → Compare → Reconcile → Repair → Test → Export`

1. Detect newer **stable** upstream Memories/Immich releases against each fork's `main`.
2. Reconcile known RKMPP integration files with official changes; use the local
   coding model for bounded source-only repair. The model has file tools, **not a shell**.
3. Run independent source/build checks and board-specific MPP/RGA/playback tests.
   Retry a failed repair up to the configured limit; preserve evidence if it fails.
4. Export a verified Docker `image.tar`, matching metadata and (for Memories)
   the Nextcloud helper. Mark it `candidate_verified=true` and
   `validated-awaiting-owner-review`, **not** deployment-approved.
   Optionally open a **draft** GitHub PR for the candidate.
5. **Stop.** Never modify the running Immich or Memories stack, and never
   automatically merge a PR. After source review, manual deployment and actual
   client playback checks, the owner may explicitly accept that exact image/PR.

The Git-visible candidate source (tracked and unignored untracked files) is
fingerprinted before independent checks and rechecked after checks, build, hardware
tests, export, and before PR publication. Generated ignored caches are not
part of this fingerprint; the independently tested Docker image ID and
export archive checksum remain required. Any detected source mutation fails
the candidate instead of silently publishing changed source.

A passing LLM report, Docker build or CI job is **not** sufficient to approve
a candidate. See [qualification](QUALIFICATION.md) and
[delivery gates](READY_IMAGES.md).

## Current status and limitations

- **Model:** pinned Qwen3-Coder-30B-A3B-Instruct **Q4_0**, CPU-only, 16K
  context, four A76 cores (4–7), Q8_0 KV, no swap. The model cgroup is **18 GiB**,
  the isolated Docker builder **19 GiB**. Admission requires the model limit
  plus 768 MiB of available host RAM (18.75 GiB total).
- **Board evidence:** the actual default coding profile passed the protected
  repair smoke `smoke-cffa6889` on 22 Nov 2026. Earlier matched Q4 CPU 16K
  measurement: **14.94 prompt / 6.23 generation tok/s**, **17.13 GiB peak**,
  no OOM. Tested NPU hybrids were slower; they are not the default.
- **Not yet established:** sustained full-16K prompts, an end-to-end unattended
  upgrade of both applications, and real production-client playback of a new
  candidate. These need a separate on-board qualification; passing CI is not a
  substitute.
- **Trust boundary:** upstream source and LLM-readable diffs are untrusted.
  Fork-supplied build/preflight/hardware scripts now execute in a disposable
  container **inside the isolated Docker daemon**, not directly in the
  token-bearing controller. Where needed, they still have broad control over
  that **inner** Docker daemon, and hardware qualification may use privileged
  **inner** containers. This is risk reduction, **not a hostile-code sandbox**.
  Automatic candidate preparation remains subject to independent checks,
  bounded retries and manual deployment; new-release qualification is
  measured on each candidate, never inferred from an earlier replay.

## Operation

The watcher checks the official Jellyfin FFmpeg release separately from
Immich and Memories. It accepts a stable 8.x.y-N ARM64 Trixie package with
an exact GitHub asset URL and SHA-256 digest. The watcher records the
upstream MPP and RGA commit IDs in `data/media-discovery.json` for review.
It keeps the patched Memories MPP implementation. Arbitrary driver commits
and new FFmpeg major versions need compatibility review.

A newer package can trigger a read-only model review of an existing
application release, including a qualified draft whose parent still matches
the fork base. The rebuild has its own cooldown and attempt counter.
The existing application delivery stays in place until the new job succeeds.
The hardware report is accompanied by hashes for FFmpeg, FFprobe, MPP and
RGA. Memories also compares the smoke image with the shipping image.
Use `once --repo memories` or `once --repo immich` to check a single project.
The host and Nextcloud distribution packages are managed separately.

The production source checkout is `/armbian/rkmpp-maintainer`. Its
`data/` holds models, `jobs/` evidence, candidate archives, `monitor/`
checkouts and release state; `builder/` holds the isolated daemon's cache.
Only the **Portainer** stack manages the running services. Do not run host
`docker compose up/down` against this stack.

| Setting | Behavior |
| --- | --- |
| `MAINTAINER_ACTION=idle` | No watcher; keeps Portainer Console jobs available |
| `MAINTAINER_ACTION=watch` (default) | Check at Dublin midnight and every 15 minutes until 08:00. Start heavy jobs only when the board is idle. |
| `RELEASE_WATCH_ENABLED=false` | Optional Portainer environment override to stop discovery and candidate preparation |
| `AUTO_PUBLISH=false` | Keep verified candidates locally; **no GitHub PR** |
| `AUTO_PUBLISH=true` | Request a candidate PR after qualification for projects outside `local_only_projects`. Publication requires a scoped `GITHUB_TOKEN`. |
| `local_only_projects` in config.json | Immich by default. The watcher prepares local images without creating GitHub branches or PRs. Explicit `--publish` overrides this setting. |

Immich still reads public releases and the RKMPP fork. Keep the workspace, including
`state.json` and the last qualified job. When the fork trails the last successful
local version, the watcher replays that job's cumulative patch on a clean checkout
and checks its source digest and upstream commit before reviewing the next release.
No intermediate GitHub merge is required. An independently changed fork base or
changed evidence stops replay. Every candidate still needs a fresh review, build,
hardware qualification and verified export. Portainer deployment stays manual.

The Radxa samples CPU and I/O wait over five seconds. New heavy jobs need
the night window, at most 25% busy CPU and sufficient RAM. Load average is
reported for diagnostics. A recent stack restart can keep it high while the
CPU is idle. A busy board retries in 90 seconds and logs the expected check
time. In-flight jobs may finish after 08:00. Later jobs defer. Failed
releases have bounded cooldown/retries; unexpected GitHub errors back off
rather than restarting the container repeatedly. Daily wake-ups account
for Irish daylight-saving changes.

An idle check reports the specific busy resources and the RAM shortfall in
bytes. If the required file observations alone exceed the action budget, the
watcher records `manual-integration-required` before loading the model.
It checks again when the fork's main commit, release or review budget changes.
The full review, build and hardware checks still apply.

For [Immich 4 in Portainer](scripts/STAGE_IMMICH.md), set the server and RKNN
image names once. After a successful local build, the host stages the matching
pair. Redeploy the existing stack with re-pull off when ready.

The two-container stack defaults to **release watching enabled** and
**automatic PR publication disabled**. Use `RELEASE_WATCH_ENABLED=false` to
pause watching; older Portainer `AUTO_UPDATE=false` values are deliberately
ignored by the Git Compose file to avoid silently disabling the requested
release workflow. Neither setting enables production deployment.

## Build and deploy the maintainer (not your applications)

The current development work is in
[PR #10](https://github.com/meitelis/rkmpp-maintainer/pull/10).
Until it merges, build its branch explicitly rather than accidentally
building `main`:

```sh
git -c safe.directory=/armbian/rkmpp-maintainer -C /armbian/rkmpp-maintainer fetch origin codex/qwen-17g-board-admission-20261116
git -c safe.directory=/armbian/rkmpp-maintainer -C /armbian/rkmpp-maintainer switch --detach FETCH_HEAD
docker build -t local/rkmpp-maintainer:pr10 /armbian/rkmpp-maintainer
```

In Portainer, update the existing `rkmpp-maintainer` stack using
[`portainer-stack.yml`](portainer-stack.yml), with
`pull_policy: never`. Recreate the maintainer service without
pulling the local image; preserve builder/data mounts and all application
containers. The old qualifier service will be removed. Check for an explicit
`RELEASE_WATCH_ENABLED=false` or `MAINTAINER_ACTION=idle` Portainer override. If Portainer loads the stack from Git,
its repository ref must match the intended branch until PR #10 merges
(the pre-existing `main` ref is not automatically updated by building
a different host checkout). See the
[one-time legacy migration script](scripts/migrate-to-portainer.sh)
for older installations.

Confirm the deployed image before testing:

```sh
docker inspect rkmpp-maintainer-maintainer-1 --format '{{.Image}}'
docker image inspect local/rkmpp-maintainer:pr10 --format '{{.Id}}'
docker exec rkmpp-maintainer-maintainer-1 python3 /opt/maintainer/maintainer.py smoke --model-profile coding --ignore-window
```

The two IDs must match. A `status: ready` **smoke** verifies only a controlled
repair exercise.

### Supervision and recovery

The **maintainer itself** is Docker's foreground service (PID 1), using
`watch` and `restart: unless-stopped`. No separate qualifier container is
needed for release preparation. The controller writes each in-flight attempt
to persistent `/workspace/state.json` **before** starting expensive work.
On a restart, an interrupted job is retained as evidence and retried with
the same bounded cooldown/attempt limit. It starts a new candidate attempt,
not a fake continuation of an interrupted model stream.

Every **actual new-release candidate** still needs complete independent source
checks, an ARM64 build, RK3588 hardware qualification and export verification.
`qualification_queue.py` remains an optional *manual diagnostic* for testing
the model/upgrade machinery; historical replays never establish that a new
release is deployable.

Inspect `docker logs rkmpp-maintainer-maintainer-1` and the persistent
`/armbian/rkmpp-maintainer/data/jobs/` artifacts for results.


## Candidate delivery and acceptance

Qualified jobs retain `/workspace/jobs/<job>/result.json`,
`image.tar`, checksums, logs, source patch and hardware reports.
The owner reviews the PR/diff, imports the matching image, updates only
the relevant app in Portainer, verifies live playback, and compares
the running image ID with `result.json:image_id`.

Only then, **if a candidate PR was published**, the owner must mark the draft
PR *Ready for review* in GitHub and may explicitly authorize its merge from
the maintainer Console:

```sh
python3 /opt/maintainer/maintainer.py accept-deployment \
  --job-id JOB-DIRECTORY-NAME \
  --observed-image-id sha256:ACTUAL-RUNNING-IMAGE-ID \
  --confirm-source-reviewed --confirm-live-playback
```

The controller rechecks the exact PR head, CI results and image evidence
before merging. Stale revisions or failed checks are rejected.
A production rollback remains a manual Portainer operation.

Further details: [qualification and known failures](QUALIFICATION.md),
[deliverable validation](READY_IMAGES.md), [CPU/NPU board evidence](RKNPU-HYBRID.md),
[source provenance](SOURCE.md). Development/CI uses the separate root
`compose.yml`; it is **not** the Portainer deployment manifest.
