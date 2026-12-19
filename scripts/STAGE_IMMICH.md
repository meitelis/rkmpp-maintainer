# Stage verified Immich images for Portainer

This optional host task imports a newer verified Immich release and points
`local/immich-rkmpp:verified` at its tested image ID. It keeps the unique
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
docker image inspect local/immich-rkmpp:verified --format '{{.Id}} {{index .Config.Labels "cc.immich-rkmpp.upstream-version"}}'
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

## Portainer

Before each upgrade, review the candidate and check the database backup.
Keep a copy of the current stack configuration and immutable image tag.
Database migrations may require a database restore to roll back.

1. Once the verified tag exists, open the existing **immich** stack in
   Portainer. In **Editor**, change only the image of **immich-server** to
   `local/immich-rkmpp:verified` and keep `pull_policy: never`. Select **Update
   the stack** with re-pull disabled. This first update deploys the staged version.
2. For later versions, check the tag in **Images**. Open **Containers**,
   select **immich_server**, and use **Recreate** with re-pull disabled.
   A restart alone keeps the old image.
3. Confirm the new version, health and playback on your clients before
   accepting the candidate as described in [Ready images](../READY_IMAGES.md).
   Keep the rest of the stack, including machine learning and database, intact.
