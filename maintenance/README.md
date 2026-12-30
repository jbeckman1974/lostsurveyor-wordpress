# Runtime package retention

The [maintenance client](retention.py) manages only the public `jbeckman1974/lostsurveyor-wordpress` container package. A separate weekly job runs on the build host. It has no Docker socket, deployment credentials or site files. It cannot start WordPress. Its package credential has write and deletion permissions, so use the same trust controls as for the publisher.

## What survives a run

- Always retain `latest` and at least the five most recently created prior releases with recognizable build tags. Count distinct top-level digests. A recovery tag paired with `latest` represents one release.
- Retain versions created or updated within 30 days and any explicitly protected deployment or rollback digest. The prior digest from the last successful build report is also protected.
- Only a top-level release with exactly one generated recovery tag can be retired. Both the GitHub run ID format and the local timestamp plus UUID format are recognized. Adding a separate manual tag preserves a release.
- Retain any shared manifest, tagged child, nested index, and unrelated untagged version. A child is eligible only when it is an old untagged leaf referenced solely by an eligible parent. The client deletes that parent first.
- Limit a pass to five old releases and their eligible children. The builder package, local Docker images and all other repositories are outside this policy.

The client checks GitHub's paginated version list against GHCR tags, digests and OCI manifest links. It locks the publisher's existing run lock and requires a successful publish-mode report less than 30 hours old with a matching registry baseline and no unresolved upload. Unsupported formats, missing dependencies, unexpected tag changes and authorization failures stop the job. Each deletion targets an individual numeric version ID, with a fresh inventory check before it and confirmation afterward. Registry edits are not transactional. Avoid concurrent manual changes.

## Deployment

Use a reviewed, digest-pinned builder image as the Python runtime. Copy the exact script from a reviewed Git revision to a versioned file and verify its SHA-256 before each invocation. Run it as the builder's non-root UID and GID with a read-only root filesystem, dropped capabilities, no new privileges and restart policy `no`. Bind only three read-only paths.

| Container path | Content |
| --- | --- |
| `/job/retention.py` | Reviewed client, verified against a digest pinned separately in the job |
| `/state` | Existing publisher state and lock |
| `/run/registry/config.json` | External GHCR Docker login for the package owner |

The client uses the existing GHCR login for fixed GitHub REST operations and a separate anonymous token for public manifest checks. GitHub's [Packages REST API](https://docs.github.com/en/rest/packages/packages) requires package read and delete access. Never place the token in Compose, script arguments or logs.

Run the following in the job after validating the client checksum. Pass the actual registry digests, including the `sha256:` prefix, as deployment settings.

```sh
python3 -I -B -u /job/retention.py --protect "$DEPLOYED_DIGEST" --protect "$ROLLBACK_DIGEST"
```

The default is a preview. For scheduled removal, append `--apply-after` followed by the approved ISO 8601 timestamp with an explicit offset. Starts before that time remain previews. After that time a manual start can also delete versions. Schedule the job weekly after the normal update window. Verify the completed exit code and final log entry separately from the start event.

Explicit protections are static. The maintenance job has no production access. Refresh those settings or add a manual registry tag when holding another digest for a long deployment freeze or rolling back beyond the automatic retention window. Pause the schedule before deleting a protected tag or doing manual recovery work.

## Failure handling

Disable the scheduled start and remove the activation argument to return to preview mode. Check the version IDs and digests in the job log before retrying a partial run. Never repeat an uncertain deletion blindly. For accidental removal, consult [GitHub package restoration](https://docs.github.com/en/packages/learn-github-packages/deleting-and-restoring-a-package) promptly and check availability of the index and its dependent manifests. A registry retention policy does not replace an independent backup.

Run the test suite from the repository root with `python3 -m unittest discover -s tests -v`. The mutation tests use a fake registry.
