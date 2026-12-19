# Stage Memories for an owner-triggered Portainer update

This optional host job targets the Radxa's existing Nextcloud 35 stack and the
Memories 11 helper. It never redeploys a container or upgrades the official
Memories app. Use Nextcloud to update that app. The job looks up the exact
**enabled** Memories version, even if a newer build exists. Keep the official
app and matching engine upgrades close together to avoid protocol mismatches.

## One-time setup

Use the trusted checkout under `/armbian/rkmpp-maintainer`, Linux, Python 3.11+,
Docker CLI and cron. The operator must own the Nextcloud helper files and be
able to use Docker. Keep the host Docker socket out of the builder. The live
helper directory and the private staging directory must be on the same
filesystem for atomic exchange.

Run `python3 -I scripts/stage_memories.py` from the checkout and verify that
`docker image inspect local/memories-rkmpp:verified` shows the expected image ID.
For repeat checks, add this one line to the operator's crontab.

```cron
*/5 * * * * /usr/bin/flock -n /armbian/rkmpp-maintainer/scripts/stage_memories.py /usr/bin/python3 -I /armbian/rkmpp-maintainer/scripts/stage_memories.py 2>&1 | /usr/bin/logger -t rkmpp-stage-memories
```

In Portainer, edit **Stacks → nextcloud_stack → Editor**. Under
**memories-rkmpp**, replace the image and pull policy lines with the following
block. Keep the rest of the service intact. Merge the label into any existing
labels section. Keep re-pull off when updating the stack.

```yaml
    image: local/memories-rkmpp:verified
    pull_policy: never
    labels:
      cc.memories-rkmpp.sync-helper: "true"
```

This label explicitly enables helper installation after a verified container
starts. Without it, changed helper files remain staged. The first stack update
and **any subsequent recreation** using this tag can activate the staged image.
A simple restart keeps the old image.

## Each release

1. Review the matching candidate, keep the previous image tag and back up
   Nextcloud. Check that the official Memories app is at the intended version.
2. Allow the next five-minute check to stage the matching build. Verify the
   tag's image ID against the new candidate in Portainer **Images**. A build
   with GitHub publication pending may stage after all technical checks pass.
3. In **Containers → memories-rkmpp**, select **Recreate** with re-pull off.
   Keep the rest of the Nextcloud stack running.
4. Within the next check, the job verifies the running image, health, go-vod
   binary and Nextcloud handshake. If needed, it exchanges the helper with a
   backup, refreshes the cache and retests. Check the log with
   `journalctl -t rkmpp-stage-memories`. Reload Memories and test playback.
   A synthetic check cannot confirm your browser's actual playback.

The private host directory `.memories-stage/<job>/` contains the qualified
helper, its result and, after activation, an `applied.json` receipt. The
`previous-*` directory holds the old files after a successful exchange.
Same-version updates require a newer qualified Jellyfin revision. The job
refuses downgrades, conflicting candidate tags, changed helper
file layouts and migration files. If the post-install checks fail, it attempts
to restore the previous files and helper version marker and leaves
`sync-pending` for investigation. The backup covers the helper files only.
Check the directory contents, Nextcloud database state and logs before any
manual recovery. The job does not roll back the running engine or Nextcloud.
Remove the cron line to disable all future staging and synchronization.
