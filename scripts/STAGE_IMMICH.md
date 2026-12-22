# Stage verified Immich images for Portainer

For Immich 4, the host task prepares two stable local image names. The server
comes from the isolated RKMPP builder. The machine-learning image comes from
Immich's official ARM64 RKNN release. The host checks both version labels and
the upstream commit before assigning either name. It keeps the unique
candidate tag for each import. It never starts, stops or recreates containers,
edits stacks, accepts deployments or merges pull requests. The running container
continues using its existing image until recreated. **Any** recreation from that
tag, including a separate stack update, can pick up the newer version.

## Host setup

Run from the trusted maintainer checkout under `/armbian/rkmpp-maintainer`
as the Docker operator with Python 3.11+, Docker CLI, flock and cron. This uses
the existing host Docker permissions. Never mount the host Docker socket into
the controller or its isolated builder. Allow space for two temporary archive
copies plus the imported Docker layers. The first run may take a few minutes.

```sh
cd /armbian/rkmpp-maintainer
python3 -I scripts/stage_immich.py
docker image inspect local/immich-rkmpp:ready local/immich-ml-rknn:ready --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.version"}}'
```

For unattended staging, add this one line to the operator's crontab with
`crontab -e`. Remove the line to disable it. Review output with
`journalctl -t rkmpp-stage-immich`. A successful no-op is silent.

```cron
*/5 * * * * /usr/bin/flock -n /armbian/rkmpp-maintainer/scripts/stage_immich.py /usr/bin/python3 -I /armbian/rkmpp-maintainer/scripts/stage_immich.py 2>&1 | /usr/bin/logger -t rkmpp-stage-immich
```

The host reads the highest completed stable Immich job in the controller's
state. GitHub publication can be pending. Review the matching source and
job before deploying. The host checks the completion record, hardware result,
delivery metadata, archive checksum, ARM64 image config and each layer.
It removes unrelated archive metadata and loads without tags, then inspects
the immutable image ID and version before assigning tags. Same-version
refreshes require a newer qualified Jellyfin revision. Downgrades are
rejected. Major app upgrades require separate migration review and manual
import before the staging task can follow the new major. Keep the existing
candidate tag for rollback. Memories requires a paired Nextcloud helper and
is outside this task.

## Portainer setup for v4

Before each upgrade, review the candidate and check the database backup.
Keep a copy of the current stack configuration and immutable image tag.
Database migrations may require a database restore to roll back.

The older v3 service uses `local/immich-rkmpp:verified`. This name stays
separate so a routine v3 redeploy cannot start a major upgrade. Before the
one-time switch, review the [v4 migration guide](https://immich.app/blog/v4-migration),
check backups and verify that both local images exist. Use v3 or newer mobile
clients. Preserve the existing storage, RKMPP devices, settings and database.
Mount a dedicated fast directory at `/cache` on the server.

In the existing **immich** stack editor, merge only these fields into their
services. Do not replace the other fields or duplicate the image keys.

```yaml
services:
  immich-server:
    image: local/immich-rkmpp:ready
    pull_policy: never
  immich-machine-learning:
    image: local/immich-ml-rknn:ready
    pull_policy: never
```

Select **Update the stack** with re-pull disabled. This deploys both images.
For subsequent v4 releases use the same action with the same YAML. A restart
alone keeps the old images. Docker changes tags separately. Wait for the
`READY` log line before redeploying. If staging reports an error, check the
two image versions first. The host attempts to restore the previous tags on a
failed switch. Confirm both containers are healthy and test playback.

The five-minute host check also restores a missing or mismatched RKNN alias
for an existing v4 server tag, even on days with no new release. It verifies
the official image's ARM64 architecture, source, release and commit. If the
registry is unavailable it leaves both tags alone and retries next time.
The host check never rewrites the saved Portainer stack. Both services must
use the names shown above for a redeploy to pick up the pair.

The watcher uses the exact tested source in Immich fork PR 12 only while main
still points to its original parent. This avoids repeating the v3-to-v4 port
while it awaits review. Later main changes take precedence. No branch is
automatically merged. Large or conflicting updates, unavailable RKNN releases,
failed checks and later major migrations may need manual review.
