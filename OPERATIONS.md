# Image maintenance

## Release and verify the builder

1. Review the branch and the read-only [checks](.github/workflows/checks.yml). They run on GitHub-hosted Linux, build the AMD64 runtime from scratch and smoke-test the packaged builder. The nonsecret verification report is retained for 90 days. The former scheduled runtime publisher is removed.
2. A relevant push to `main`, or a manual run on `main`, runs those checks before the [release job](.github/workflows/builder.yml). Only that job receives package write permission. It publishes `ghcr.io/jbeckman1974/lostsurveyor-wordpress-builder:sha-<revision>-<run>-<attempt>` with the job token, pulls it back and verifies its identity. Record the commit and digest from the run summary and `builder-release.json` artifact. Keep a separate copy beyond the 90-day artifact window.
3. Verify that the build host can pull that digest. A new GitHub package can be private. Use separate read-only pull access if needed. Test the reviewed digest before changing any existing pin. A builder release never deploys the runtime.

### Reproduce the tests

Run the unit tests from the repository root. For the integration test, use a clean copy of the exact commit and a **disposable rootless Docker engine on Linux AMD64**. It needs Docker CLI with Buildx, Python 3, outbound access to Docker Hub and Debian mirrors, and adequate space for repeated clean builds. Use a fresh account and storage with no other workloads or credentials.

```sh
python3 -m unittest discover -s tests -v
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///run/user/1001/docker.sock   # example dedicated socket
python3 tests/rehearse.py "$(git rev-parse HEAD)"
```

The rehearsal uses a loopback registry on a random port, pins a locally built builder by digest and verifies a first build. It seeds an older input label, checks recovery-first publication, repeats unchanged, requires a deliberately wrong tile count in a throwaway copy, then stops the registry during comparison. It compares all runtime tags and digests after both failures, removes its own registry and state volume, and leaves image/cache cleanup to disposal of the test engine. It never needs GHCR credentials. A real upstream change between runs can invalidate the unchanged test.

## Configure a check-only nightly job

Use [Docker rootless mode](https://docs.docker.com/engine/security/rootless/tips/) under a dedicated unprivileged account on a separate build host. Ensure the user service and socket survive reboots without a login. A Docker socket gives control over its engine and access to files readable by that account. Keep the account isolated from site files, production engines, databases, SSH keys and administration credentials. Restrict network access to required registries, package mirrors and DNS. Avoid TCP Docker endpoints.

In the build environment, use [the Dockhand Compose example](builder/compose.yaml). Keep host-specific settings outside Git.

| Setting | Value |
| --- | --- |
| `BUILDER_DIGEST` | Reviewed `sha256:…` from the builder release |
| `BUILDER_SOCKET` | Full path to the separate rootless Unix socket |
| `BUILDER_UID`, `BUILDER_GID` | Numeric non-root user and group that can access the socket and write state |
| `BUILDER_STATE` | Pre-created private, persistent local directory shared by every invocation of this publisher |

1. Check the engine identity and file permissions. Leave the command at `check`, mount no registry credentials and omit the scheduled-start label during manual testing. The container is read-only apart from temporary space and state. It rejects a rootful engine.
2. Start once. Confirm the exit status and `last-run.json`. A clean run ends in `unchanged` or `would-publish`. Inspect the source revision, resolved base digest, package list and checks before scheduling.
3. After approval for scheduling, use Dockhand 1.0.55 or newer. The sample starts at 00:37 in the **environment timezone**. Confirm the label-derived entry on Schedules and watch the first run. The label can take several minutes to appear. The job exits with restart policy `no`. The digest pin and `dockhand.update=false` keep builder upgrades deliberate.
4. Alert on nonzero exits, an unfinished or stale report and missed runs. A successful scheduled start alone does not prove a successful build. The state directory retains 90 run reports plus the latest result. Docker keeps five rotating 5 MB logs. Monitor space on the dedicated engine and review cache retention there. The job never prunes host images.

A nonblocking lock on `run.lock` rejects overlapping runs with exit 75. Normal success exits 0. Verification, registry and timeout failures exit nonzero. The job has a 40-minute deadline, including a 30-minute build limit. A stopped or killed run can leave a partial status. Investigate it before retrying.

## What each run proves

The root context admits only the recipe and verifier. The [builder context](builder/Dockerfile.dockerignore) also admits the runtime ignore file and the two needed Python modules. The packaged job never fetches a branch. Each run pulls the official base, requires an unambiguous digest and matches it to BuildKit's actual `FROM` resolution. The clean build refreshes Debian indexes and installs libvips with its required dependencies. It checks the platform and source labels.

[The self-test](verify.sh) checks PHP 8.5, mysqli, GD, DOM, POSIX, proc_open, fsync, Apache configuration and a real HTTP PHP response. It checks timeout, flock, setsid, prlimit, libvips 8 and PNG, JPEG, TIFF, JPEG2000 and WebP round trips. It validates the descriptor, metadata and all 17 decoded Q80 WebP tiles for a 513×257 source with 256-pixel tiles and one-pixel overlap. Apache runs in its own process group so shutdown signals cannot interrupt the verifier. Shutdown also has a bounded fallback for confined build hosts.

A stopped container supplies the embedded `/usr/local/share/lostsurveyor-image/verification.json` without executing the old image. The comparison includes the resolved base, recipe hash, complete Debian package revisions and test report. Builder-only changes and timestamps do not force a runtime release. These checks use synthetic data. Site recovery, database compatibility and the live map viewer require separate verification.

## Runtime publication requires approval

| Command | Behavior |
| --- | --- |
| `verify` | Fresh build and verification only |
| `check` (default) | Also compare anonymously against the existing public runtime |
| `trial --trial-port PORT` | Allow writes only to `127.0.0.1:PORT/trial/wordpress` on the disposable engine |
| `publish` | Allow verified changes only to `ghcr.io/jbeckman1974/lostsurveyor-wordpress`, with an external credential |

**Keep publication off while production follows a mutable tag without a proven update hold.** Moving `latest` can trigger replacement at the next update check. The historical Watchtower hook required a regular, non-symlink renderer lock and a successful nonblocking exclusive lock. An old label alone provides no evidence that Dockhand runs that check. A one-time idle check also leaves a race with a newly started render.

Before cutover, obtain deployment approval. Preserve the current digest, recovery tag, private stack export, settings and data recovery points. Hold automatic replacement for the WordPress service through Dockhand and use a known digest. Rehearse the hold on an isolated copy with an active renderer and with missing, symlinked and inaccessible locks. Replacement must be blocked in each case. Drain the queue and prevent new jobs throughout replacement. If an equivalent interlock cannot be proven, keep deployment manual. Preserve UID/GID 33:33, mounts, private tiles, uploads, PHP settings, health checks, ports, networks, database and cache services.

Confirm the previous workflow is retired, no old publication jobs are queued or running, and no legacy timer or other publisher can write the runtime. Never rerun a historical publishing workflow. The legacy GitHub entry point still checks its repository, Actions environment, trusted main event and candidate. No current workflow calls its publish command.

Only after approval, supply a dedicated identity with minimum package access. Use a protected external Docker configuration file with credentials only for GHCR, mounted read-only as `/run/registry/config.json`. Keep credentials out of Compose values, Git, command arguments, reports and build contexts. Switch the command explicitly to `publish`. Revoke or remove access when retiring the job.

The publisher refuses a missing, unreadable or ambiguous baseline. Identical inputs leave every registry tag untouched. For a change, it pushes a unique recovery tag, pulls it back, verifies its digest, image identity, labels and report, then rechecks the previous `latest` digest. Only then does it advance `latest` and verify the same digest again. Use one writer. The final registry write and the preceding check cannot be atomic.

A failed recovery upload or a racing update can leave an extra recovery tag. A lost response after a push can mean the registry accepted it. `pending.json` blocks new writes in either case. Pause the schedule, inspect both remote tags and compare their digests with the retained record. Resolve any discrepancy, archive the pending record outside the active path and run `check` before resuming. Never guess that a failed push made no change.

## Roll back

- **Trial or builder** — Disable the scheduled start and stop further writes. Preserve reports and pending state. Restore the previously tested builder digest in Dockhand, remove publication access and use `check`. For a first trial, retire just the trial job. Leave the website alone.
- **Runtime after an approved deployment** — Hold automatic updates and publication. Wait for a protected maintenance window with workers, queues and backups idle. Restore only WordPress to the previous verified digest through Dockhand, using the saved stack settings. Confirm health, permissions, mounts, PHP, Apache, database connectivity and public and private map views at full zoom. Keep prior images and external recovery material. Do not restore media or the database solely for an image rollback.
- Persistent WordPress core and plugins update separately. A site backup alone may omit image packages and outside-webroot map data.

See the [Dockhand manual](https://dockhand.pro/manual/), [Actions image publishing guide](https://docs.github.com/en/actions/tutorials/publish-packages/publish-docker-images) and [GHCR authentication guide](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry).
