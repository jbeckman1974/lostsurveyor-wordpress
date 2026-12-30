# LostSurveyor WordPress

The [runtime recipe](Dockerfile) adds Debian `libvips-tools` to the current official `wordpress:php8.5-apache` image for Linux AMD64. It tests PHP through Apache, five image codecs and 17 Q80 WebP Deep Zoom tiles using synthetic input.

| Image | Purpose |
| --- | --- |
| `ghcr.io/jbeckman1974/lostsurveyor-wordpress-builder` | Versioned one-shot job. Pin a reviewed release by digest. |
| `ghcr.io/jbeckman1974/lostsurveyor-wordpress` | WordPress runtime. Only an explicitly authorized publisher may advance `latest`. |

Pull requests run tests without package write permission. Trusted changes on `main` release the **builder** through GitHub Actions. The package includes the recipe and verifier from the same commit. Dockhand can start it nightly on a separate build host without a Git checkout or an operator's computer.

The [example stack](builder/compose.yaml) runs **check** mode. It pulls fresh inputs, builds and verifies, then compares with the public runtime. It has no publication credential, site mounts or deployment step. Missing or uncertain registry state fails the run.

See [operations and rollback](OPERATIONS.md) for the trial, approval gates, retained reports and recovery. The builder never administers WordPress or its database.

Every run builds and tests a local candidate. Publishing compares the resolved base digest, recipe, installed Debian package versions and verification report. Identical inputs leave registry tags unchanged. The separate [runtime retention job](maintenance/README.md) keeps the current release, at least five prior releases and a minimum 30-day history.
