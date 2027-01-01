# Release packaging

The package workflow stages a reviewed Git commit, builds backend and frontend
containers, smoke-tests them on a disposable network, and creates a Local Agent
source ZIP and a source archive with SHA-256 checksums. Verification never
publishes. The manual publish job can push versioned GHCR images and create a
**draft** GitHub Release after the configured environment approval.

## Verify locally

The build reads tracked files from the requested commit. Uncommitted changes
are deliberately excluded. Review and commit the intended files before
building. Use CPython 3.13, Git and Docker on Linux.

```bash
python3.13 -m unittest discover -s release_tools/tests -v
out=$(mktemp -d)
python3.13 release_tools/build.py --ref HEAD --output "$out/kit"
(cd "$out/kit" && sha256sum -c SHA256SUMS)
docker build -t nex-ai-backend:verify "$out/kit/backend-context"
docker build -t nex-ai-frontend:verify "$out/kit/frontend-context"
bash release_tools/smoke.sh nex-ai-backend:verify nex-ai-frontend:verify
```

The output directory must not already exist. The smoke test uses synthetic
credentials and a disposable container filesystem. It removes its containers
and network when finished. It does not use the demo database.

## Publish a version

1. Review the changes and merge the intended commit to master. Wait for
   `tests.yml` and the package verification workflow to pass on that commit.
   Resolve security audit findings before publishing.
2. Create and push a version tag on that reviewed commit, for example
   `v1.0.0-rc.1`. Configure the GitHub environment `nex-ai-release` with
   required reviewers and appropriate deployment restrictions first.
3. In GitHub Actions, select **NEX AI package verification**, then **Run
   workflow**. Enter the existing tag. Leave publish off for verification.
4. For an authorized publication, run it again with publish enabled and
   approve the environment. The job checks full regression success for the
   tagged commit, rebuilds and smoke-tests, pushes two versioned GHCR images,
   and creates a draft GitHub Release with downloadable archives and checksums.
5. Review the draft and package visibility before publishing the release
   publicly. If a run fails after a registry push, inspect the existing images
   and draft before retrying. Version tags should never be reused for new code.

The `compose.yaml` file expects `NEX_BACKEND_IMAGE`, `NEX_FRONTEND_IMAGE`
and `NEX_RUNTIME_ENV_FILE` to be set. Use a private environment file following
the existing deployment documentation. The backend stores data in a named
volume and the frontend binds to loopback port 8080. Use the existing TLS,
backup and operational runbooks before any public deployment. Containers do
not install Playwright browsers. Browser features and PDF deliverables require
separate reviewed browser provisioning. Base image tags should be pinned to reviewed digests
before production use.

The Local Agent ZIP contains source and its dependency constraints. Verify the
outer checksum and the included `SHA256SUMS` before installation. Follow
`local_agent/README.md` for setup and pairing. Never include credentials,
runtime databases or environment files in a release.
