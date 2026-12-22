# RKMPP maintainer

The Portainer stack builds updates for Immich and Nextcloud Memories on the Radxa.
You decide when to deploy each application. Routine updates need no GitHub write
access, pull requests, new stack tags or hosted model calls.

## Operation

The container entrypoint is `controller.py watch`. The two existing services
are the controller and its isolated Docker builder. Keep the host Docker socket
out of both. Keep `/armbian/rkmpp-maintainer/data` and `builder` on persistent
storage. Only Portainer manages the running containers.

1. At midnight Europe/Dublin and every 15 minutes until 08:00, check stable
   Immich and Memories releases and the official Jellyfin FFmpeg ARM64 package.
   The controller checks again on startup inside the window. An active job can
   finish after 08:00. A busy board retries after 90 seconds. Admission samples
   CPU and I/O for five seconds and requires at most 75% busy and at least
   18.75 GiB of available RAM. Load average does not block the job.
2. Start from the last qualified full source snapshot or the input bundled
   in the image. Verify its digest and the official base tag. Reconcile only the
   changes since that snapshot. The image build fetches the two initial
   integrations by exact commit. The nightly service never fetches a fork branch.
3. Review fixed pages with the local Qwen coding model. Each page requires an
   explicit decision. Only eligible local files can be edited. A correction
   invalidates the previous review. Identical reviewed pages can be reused
   after a restart. Only missing reviews start Qwen. The controller stops
   reading at the first page over the limit and unloads Qwen before building.
4. Run independent checks, build for ARM64, exercise the hardware and check
   the runtime and Docker archive against the tested image ID. A failure keeps
   the last verified delivery intact. One repair attempt is allowed per job.
   A failed request retries after 15 and 30 minutes. Three failed attempts
   block those inputs until the release, dependency or input source changes.
5. The existing host staging jobs run every five minutes. They validate and
   import the export. Immich also requires a matching official RKNN image.
   The controller cannot deploy applications. Check that staging succeeded
   before updating in Portainer.

## Portainer

Keep the existing `local/rkmpp-maintainer:pr10` name. For a maintainer upgrade,
build the reviewed checkout locally while the board is idle. Use
`docker build -t local/rkmpp-maintainer:pr10 .` in the trusted checkout.
In Portainer update the existing rkmpp-maintainer stack with image re-pull
disabled. A restart alone reuses the old image. Set `RELEASE_WATCH_ENABLED=false`
to pause automatic builds. The watcher ignores legacy publication settings.

Set these application references **once** with `pull_policy: never`. After
a matching release is staged, use **Update the stack** on the application
with re-pull off. A stack update can recreate other changed services too.

| Service | Local reference |
| --- | --- |
| Immich server | `local/immich-rkmpp:ready` |
| Immich machine learning | `local/immich-ml-rknn:ready` |
| Memories engine | `local/memories-rkmpp:verified` |

See [Immich staging](scripts/STAGE_IMMICH.md) and [Memories staging](scripts/STAGE_MEMORIES.md)
for host setup, recovery and the opt-in helper label. The official Nextcloud
Memories app remains managed by Nextcloud. Its installed version must match
the engine. Major migrations, changed package checksums, incompatible upstream
changes and failed device tests require review. Keep backups before migrations.

## Progress and recovery

```sh
docker logs --tail 30 -f rkmpp-maintainer-maintainer-1
journalctl -t rkmpp-stage-immich -t rkmpp-stage-memories -n 30
```

The foreground service prints the current phase, review page and next wake time.
A verified export still needs host staging. Inspect `data/release-queue.json`
for running or blocked requests and `data/jobs/<job>/result.json` for evidence.
Keep `data/state.json` and qualified job sources. The staging index changes
only after successful export. On restart a completed export is rechecked and
committed without a duplicate build. An interrupted attempt counts toward the
limit. An unreadable or changed export follows the same retry limit and
cannot replace a verified delivery. A malformed queue entry is reported for
its own project so the other project can still run. Reaping orphaned model
and device probe containers requires the exclusive workspace lock.

## Development

Run `python3 -m unittest discover -s tests` on Linux. Tests cover restart,
cooldown, release selection, review checkpoints, source integrity, isolated
execution, archive verification and host staging. The root `compose.yml` is
for development and CI. The production stack uses [portainer-stack.yml](portainer-stack.yml).
`maintainer.py` retains manual diagnostics and historical publication tools.
The release service uses `release_source.py`, `release_review.py` and
`release_pipeline.py`. A successful automated run does not establish playback
on a particular browser or phone. See [board evidence](RKNPU-HYBRID.md).
