# macOS host

## Linux runners under OrbStack

[OrbStack](https://orbstack.dev) runs the Linux containers in a lightweight VM, so on Apple silicon
they're arm64, not the x64 of `ubuntu-latest`. Most Node, Python and Rust CI doesn't care; jobs
that download x64-only binaries do. Give the VM enough memory for every runner's `mem_limit`
(limits, not reservations, so they may add up to more than the VM). Check no runner is mid-job
before restarting OrbStack: restarting it restarts every container.

Docker Desktop works too; OrbStack has been faster and lighter for this.

## Time Machine local snapshots eat the disk

Time Machine takes an **hourly local snapshot of the whole volume** and keeps each one for 24
hours. Every snapshot pins whatever is deleted after it was taken, and a CI host deletes
constantly: finished containers, cache churn, and rewrites inside the VM's disk image. A busy day
of snapshots has held **over 100 GB** of already-deleted data.

- **Excluding paths from Time Machine doesn't help.** Exclusions only keep paths off the backup
  disk; a local snapshot still covers the whole volume.
- **The watchdog thins them**: every 15 minutes it deletes local snapshots older than
  `SNAPSHOT_KEEP_HOURS` (default 2), and thins harder below `WARN_GB` free. Backups on the Time
  Machine disk are untouched. Deleting snapshots by date needs no root.
- **A separate APFS volume** keeps data out of snapshots entirely. Time Machine only snapshots the
  volumes it backs up, so make one and exclude the whole volume:
  `diskutil apfs addVolume disk3 APFS CI -quota 200g`, then `sudo tmutil addexclusion -v /Volumes/CI`.
  A volume in the same container shares free space and needs no fixed size; the quota caps runaway
  use. **Choose the quota up front:** `diskutil` sets one only when it creates the volume, so
  changing it later means deleting and re-creating the volume. Add the volume to the watchdog's
  `DISKS` (`DISKS="/ /Volumes/CI"`), or a full volume goes unnoticed while `/` has room. What to put
  there:
  - **The Docker VM's data.** In OrbStack, set the storage location (Settings, or
    `orb config set data_dir /Volumes/CI/OrbStack`) and restart it. **This doesn't move anything:**
    OrbStack starts empty in the new place and leaves the old data where it was. Stop the runners
    first, then rebuild the runner image, and carry over anything else you need: images with
    `docker save` / `docker load`, volumes with a `tar` through a throwaway container. Delete the
    old data folder once everything checks out. **A re-created cache volume comes back owned by
    root**, and the runners (non-root) fail with "Permission denied" until it's fixed: run the
    `chown` recipe in the `volumes:` comment of
    [examples/mac/compose.yml](../examples/mac/compose.yml).
  - **The native macOS runners' work folders:** set `WORK_ROOT` in the conf (below); `setup.sh`
    creates them, owned by the runner user.
  - **The runner user's whole home**, which keeps *all* their churn off the main volume (Xcode
    DerivedData, simulator devices, package caches, temp files):
    `sudo bash macos/move-ci-home.sh /Volumes/CI/Users`, then re-run `setup.sh` and log the user
    in again. It skips sockets and the caches macOS protects even from root, and keeps the old
    home as `<home>.old` until you delete it.
  - Agent worktrees and build output.

## Native macOS runners (`macos/setup.sh`)

For jobs that need macOS itself: Xcode builds, the iOS Simulator, Electron end-to-end tests.

```bash
sudo bash werkbank/macos/setup.sh /path/to/macos-runners.conf   # see examples/mac/
```

- They run as a dedicated **standard** (non-admin) user, `ci`, so jobs can't use sudo or read other
  users' homes.
- Jobs need a **GUI session** (Electron windows, the Simulator), which a LaunchDaemon can't give
  them. So each runner is a LaunchAgent in `ci`'s own session: log `ci` in once with fast user
  switching, then switch back, and it keeps running. **After a reboot, `ci` must be logged in
  again** or macOS jobs queue.
- The script is re-runnable. It removes `RETIRED` runners first, registers missing ones, rewrites
  each runner's `.env` (`LANG`, because CocoaPods refuses to run without a UTF-8 locale, and
  `PATH`, because a launchd-started runner gets almost none), and installs a cleanup agent that
  runs every 6 h, between jobs only. Unlike the containers, these runners keep their files, and
  each iOS build leaves gigabytes of DerivedData and simulators behind.
- Registration tokens are passed to `curl` on stdin, not the command line, where any user's `ps`
  could see them.
- **More than one runner per org or repo:** write the entry as `my-org*2`. The runners share one
  user, one home and one GUI session, so two jobs can run side by side only if they don't collide
  there: fixed ports, a single-instance app lock in a shared profile directory, build output at a
  fixed path under `$HOME` (key it by `$RUNNER_NAME`), or a step that shuts down every simulator
  (`xcrun simctl shutdown all`). The cleanup agent already waits until no runner has a job.

## The registrar (`registrar/`)

`registrar/install-launchd.sh /path/to/deployment` runs the registrar as a LaunchAgent of the user
whose Docker runs the runners. It registers each runner container as it starts, with the App key
from the deployment's `.env`, so the containers hold no credential
([github-app.md](github-app.md#3-runners)). Log: `~/Library/Logs/io.handarbeit.werkbank.registrar.log`.

## The watchdog (`maintenance/`)

`maintenance/install-launchd.sh /path/to/deployment` runs `host-maintenance.sh` every 15 minutes:

- Time Machine snapshot thinning (above).
- **Disk floor:** notify under `WARN_GB` free, stop the Linux runners under `STOP_GB` (a full disk
  can stop the Docker VM itself, taking every job down), restart them at `START_GB`.
- **Daily, only while no runner is mid-job:** wipe the shared cache volume past `CACHE_MAX_GB`
  (it refills on demand), prune dangling images, and trim Docker's build cache (entries unused for
  `BUILD_CACHE_DAYS`, 7, then down to `BUILD_CACHE_MAX_GB`, 10).
- **pnpm store repair** ([pnpm.md](pnpm.md)).
- **Runner upgrades:** rebuild the image when GitHub releases a new Actions runner, and move idle
  runners onto it ([runners.md](runners.md#runner-versions)). It needs `gh` to check that a
  runner is idle: a `gh` login, or, without one, a token from the overflow controller's config
  (`overflow.py --token`).
- **Controller heartbeat:** if the overflow controller's heartbeat is stale, warn and restore any
  shed runners ([overflow.md](overflow.md)).
- **Other hosts' runners** (optional, `EXPECT_RUNNERS`): alert when another host's runners are
  missing on GitHub. Alerts can also go to Pushover ([alerts.md](alerts.md)).

Override any setting in `maintenance.env` in the deployment directory.
