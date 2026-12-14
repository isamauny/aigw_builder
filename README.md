# aigw-builder

A CLI that builds WSO2 API Platform (AI) Gateway images with policies selected from the [WSO2 Policy Hub](https://wso2.com/api-platform/policy-hub), driven by a single YAML file. It resolves each policy to an exact release, generates the `build.yaml` used by the official gateway builder, runs the gateway builder and builds the two images with docker, podman or buildah. It does the same as [`ap gateway image build`](https://wso2.com/api-platform/docs/api-gateway/1.1.0/policies/custom-policies/building-gateway-with-custom-policies/), without needing the `ap` CLI or Docker.

## Requirements

- Python 3.11+
- A container engine: Docker (the default, running), podman, or buildah. See [Choosing a container engine](#choosing-a-container-engine).
- `git` (used to look up policy release tags)
- For WSO2 subscription images (LTS or STS): an existing `docker login registry.wso2.com` (or `podman login` / `buildah login`). The tool never asks for or stores registry credentials: it reuses that login (`outdated` reads it to list the base image tags).

## Install

Dependencies are pinned, with hashes, in `requirements.lock` (runtime) and `requirements-dev.lock` (runtime + tests). Install from the lock file so you get exactly the audited versions:

```bash
uv venv --python 3.11
uv pip sync --require-hashes requirements-dev.lock     # or requirements.lock for runtime only
uv pip install --no-deps -e .
source .venv/bin/activate
aigw-builder --help
```

Without uv: `python3.11 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements-dev.lock && .venv/bin/pip install --no-deps -e .`

### Updating dependencies

Regenerate the lock files, then audit them before committing:

```bash
uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes -o requirements.lock
uv pip compile pyproject.toml --extra dev --universal --python-version 3.11 --generate-hashes -o requirements-dev.lock
uvx pip-audit -r requirements-dev.lock --require-hashes --disable-pip
```

Add `--upgrade` to the compile commands to move to the newest allowed versions. If an audit finding is fixed in a newer release, raise the minimum version in `pyproject.toml` too.

The [Dependency audit](.github/workflows/dependency-audit.yml) GitHub Actions workflow runs this audit every Monday at 07:00 UTC, on pushes and pull requests that change `pyproject.toml` or the lock files, and on demand from the Actions tab. It fails when a pinned version has a known vulnerability or when a lock file no longer matches `pyproject.toml`. Findings are listed in the run summary.

## Browsing the Policy Hub

```bash
aigw-builder categories                     # all categories with policy counts
aigw-builder policies -c Guardrails         # policies in one category
aigw-builder policies -c AI -c MCP          # several categories (OR)
aigw-builder policies -s routing            # free-text search
aigw-builder show semantic-cache            # versions + parameters of one policy
```

Every listing command accepts `--json`. Set `--hub-url` or `WSO2AP_POLICYHUB_BASE_URL` to point at a different Policy Hub.

## Seeing which policies an image already has

```bash
aigw-builder inspect ghcr.io/wso2/api-platform/gateway-controller:1.1.0
aigw-builder inspect -f aigw.yaml           # base image of the config, diffed against the config
```

Policies are read from the **controller** image: from `/app/build-manifest.yaml` when present, otherwise from the policy definitions in `/app/policies` or `/app/default-policies`. The runtime image compiles its policies into a binary and cannot be listed.

The output also shows the base image the controller image was built on, read from the `build.base-image` label that a gateway build (by aigw-builder or `ap`) puts on its images. A stock image has no such label and shows `none`. With `--json`, it is under the `base_image` key (`null` for a stock image).

## Building an image

```bash
aigw-builder init                           # writes ./aigw.yaml with every option documented
aigw-builder init --template team.yaml      # or start from your own template
aigw-builder validate -f aigw.yaml          # resolve every policy, show the plan
aigw-builder build -f aigw.yaml --dry-run   # write + print build.yaml and the build commands, no build
aigw-builder build -f aigw.yaml             # build
```

The resulting images are `<output.repository>/<gateway.name>-gateway-controller:<output.tag>` and `<output.repository>/<gateway.name>-gateway-runtime:<output.tag>`; `output.tag` defaults to `gateway.version`. By default `output.repository` is `localhost`, so the images stay in your local image store and nothing is pushed. `local` (which Docker expands to `docker.io/local`) is treated the same way. To publish, set `output.repository` to a registry and run `build --push` (or set `push: true`).

A build has two steps:

1. The gateway-builder image runs in a container on a fresh workspace directory (under `~/.cache/aigw-builder/workspaces/`, which Docker Desktop, Rancher Desktop and podman machine share with their VM on macOS). The workspace holds `build.yaml` and a copy of each local policy. The builder downloads the policies, compiles the policy engine with all of them, and writes two build contexts, `output/gateway-runtime/` and `output/gateway-controller/`.
2. The runtime and controller images are built from those contexts, then pushed if asked.

The workspace is deleted afterwards; set `output.output_dir` to keep a copy of the builder's output, for example to build the images with another tool. `build --dry-run` prints every command of both steps.

### Choosing a container engine

Every command that pulls, inspects or builds images (`inspect`, `outdated`, `validate`, `build`, `upgrade`) takes `--engine docker|podman|buildah`. The default is `docker`. Set `AIGW_BUILDER_ENGINE` to change the default for a shell or a CI job; `--engine` wins over it. The value can also be the path to the binary, such as `--engine /opt/podman/bin/podman`; its file name tells aigw-builder which engine it is.

```bash
aigw-builder build -f aigw.yaml --engine podman
AIGW_BUILDER_ENGINE=buildah aigw-builder build -f aigw.yaml
```

| Engine | Gateway builder step | Image builds | Notes |
|---|---|---|---|
| `docker` | `docker run --rm -v <workspace>:/workspace <builder> ...` | `docker build`, `docker push` | Needs a running daemon. See `output.buildx_builder`. |
| `podman` | `podman run --rm -v <workspace>:/workspace <builder> ...` | `podman build`, `podman push` | On macOS or Windows, `podman machine` must be running. |
| `buildah` | `buildah from`, then `buildah run` with the builder's entrypoint, then `buildah rm` | `buildah build`, `buildah push` | No daemon. Rootless image inspection runs in `buildah unshare`. |

- **SELinux:** on SELinux hosts (RHEL, Fedora), the workspace volume gets `:Z`.
- **Go settings:** `GOPROXY`, `GOPRIVATE`, `GONOPROXY`, `GONOSUMDB`, `GOSUMDB`, `GOINSECURE` and `GOFLAGS` are passed on to the builder when they are set, for a Go proxy or policies in private Git repositories.
- **Image stores:** podman and buildah share the same local image store, so images built with one are visible to the other. Docker has its own store.

### Build files for review

Every build keeps two files in `aigw-build/<gateway.name>/` next to the config (or in `output.build_files_dir`):

- `build.yaml`: generated by aigw-builder. It lists the base images and every policy pinned to an exact release, and is what the gateway builder builds from (with local policies pointing at their copy in the workspace).
- `build-manifest.yaml`: written by the gateway builder during a successful build. It records the exact policies baked into the image; the same file is in the controller image at `/app/build-manifest.yaml`.

Both are overwritten by the next build. `build --dry-run` writes `build.yaml` only, so you can review it before building. Commit the folder alongside your config if you want changes reviewed in pull requests.

### Building on top of a base image

The gateway build **replaces** the policy set of the base image; it does not add to it. With `base_policies: keep` (the default), aigw-builder reads the policies already in the base controller image and carries them over, then applies your `policies` on top:

- a policy in your list that is also in the base image overrides its version (shown as upgraded, downgraded or unchanged)
- policies in `exclude_base_policies` are dropped
- everything else is kept at its exact current version

Use `base_policies: none` to build an image with only the policies you list.

## Checking for and applying policy updates

Like `brew outdated` / `brew upgrade`:

```bash
aigw-builder outdated ghcr.io/wso2/api-platform/gateway-controller:1.1.0   # policies in an image
aigw-builder outdated -f aigw.yaml          # policies the config would build (base image + your list)
aigw-builder outdated -f aigw.yaml --all    # include up-to-date policies
aigw-builder outdated -f aigw.yaml --no-new # skip the list of new Policy Hub policies
aigw-builder outdated -f aigw.yaml --no-base-images   # skip the registry check of the base images

aigw-builder upgrade -f aigw.yaml --dry-run # rebuild with base policies moved to newer releases
aigw-builder upgrade -f aigw.yaml --to patch
aigw-builder upgrade -f aigw.yaml --include-new   # also add the policies that are new on the Policy Hub
aigw-builder upgrade -f aigw.yaml --base 2026.09.24   # also move the base images to a newer gateway release
aigw-builder upgrade -f aigw.yaml --base 2026.10.0 --source sts   # ...taken from the STS images

# Start from a previous build instead of the stock base image
aigw-builder outdated -f aigw.yaml --from last
aigw-builder upgrade -f aigw.yaml --from last --to minor
aigw-builder upgrade -f aigw.yaml --from docker.io/local/demo-ai-gateway-gateway-controller:1.2.0.12

# Upgrade an earlier build as is, without a config: same policies and base images, new tag
aigw-builder upgrade --from localhost/my-ai-gateway-gateway-controller:1.2.0 --to patch --tag 1.2.0-p1
```

For each policy, `outdated` shows the newest release at three levels:

- **patch**: newest `vX.Y.*`
- **minor**: newest release published on the Policy Hub within the same major version
- **latest**: the Policy Hub's latest release, which can be a new major version

`outdated` also lists the policies published on the Policy Hub that the image (or the config's build) does not include, such as policies released after the base image was built. Policies listed in `exclude_base_policies` are not reported as new. `--no-new` hides this list; with `--json` it is under the `new` key. To build them in, either list the ones you want under `policies` in the config, or run `upgrade --include-new` to add all of them at their latest Policy Hub release (shown as `hub` / `added` in the plan). A new policy that has no release tag to build from is skipped with a warning instead of failing the build.

`upgrade --to patch|minor|latest` (default `minor`) builds with the carried-over base policies moved to that level.

`outdated` also checks the base images (`gateway-builder`, `gateway-controller`, `gateway-runtime`) for newer tags in their registry: the config's base images with `-f`, or, for an IMAGE, the base images recorded in its labels (a stock base image is checked itself). The same three levels apply to the tag's numbers:

- **patch**: same first two numbers (`1.2.*` on public images, `1.2.*.*` on LTS, `2026.10.*` on STS)
- **minor**: same first number
- **latest**: the newest tag, which can use a new numbering (`1.2.0` to `2026.09.24` on the public images)

Only numeric tags with as many parts as the current one are compared, so tags such as `latest`, `main-<sha>` or `1.2.0-rc1` are ignored, and a base image whose own tag is not numeric is reported as `unknown`. When base images are outdated, `outdated` suggests `upgrade ... --base <tag>` with the newest same-major tag that all three images have. With `--json` the result is under the `base_images` key; `--no-base-images` skips the check.

Listing tags uses the registry's API and your existing login: for `registry.wso2.com` (LTS and STS), run `docker login registry.wso2.com` (or `podman login`) first. aigw-builder reads that login from the selected engine's auth file or credential helper (`~/.docker/config.json`; for podman and buildah, `auth.json` first), sends it only over HTTPS to the registry's token service, and never stores or prints it. Without a login, the base images are reported as `unknown` with the command to run; the policy check is not affected.

### Upgrading the base images

`upgrade --base <tag>` also moves the three base images (`gateway-builder`, `gateway-controller`, `gateway-runtime`) to another gateway release, as if `gateway.version` were `<tag>`. Per-component tags under `images` are replaced by `<tag>`, and full image references under `images` keep their repository but get `<tag>`. The plan shows each old and new base image. Before planning, aigw-builder checks that every new image exists in the registry, so a mistyped tag or a missing registry login is reported straight away.

The new base images come from the first of these that applies:

1. `--source public|lts|sts`: that image source's registry (`registries.<source>.prefix` if you set one).
2. With `--from <image>` or `--from last`: the registry that image was built on. aigw-builder reads it from the `build.base-image` label that the gateway build puts on the images it builds, or from the reference itself for a stock image such as `ghcr.io/wso2/api-platform/gateway-controller:1.2.0`. If that registry is not the config's, a warning says so. A registry that is neither a configured nor a default one, such as a mirror, is used as is.
3. Otherwise, the config's `image_source`. Without a config, that is the registry of the `--from` image anyway.

When the registry changes, every `images` override is dropped, because it points at the old registry. `--source` needs `--base`, because public, LTS and STS images use different tags.

- **Picking the tag:** you choose the release. `outdated` shows the newer tags and suggests one, but `upgrade` never picks it for you, because the tag schemes change between releases (`1.2.0` to `2026.09.24` on the public images; `1.2.0.15` on LTS, `2026.10.0` on STS).
- **Carried-over policies:** without `--from`, they are read from the new base controller image, so you get the new release's stock policies, upgraded to the `--to` level. With `--from last` (or `--from <image>`), they come from your previous build as usual, and the build runs on the new base images.
- **Output tag:** it becomes `<tag>` unless `output.tag` or `--tag` is set. `--from last` still refers to the build at the old tag.
- **Config file:** it is not changed. To stay on the new release for later builds, update `gateway.version` and `images` yourself.

This also works without a config: `upgrade --from <image> --tag <new tag> --base <tag>`.

By default the carried-over policies are read from the configured base controller image. `--from` (on `outdated -f`, `upgrade` and `build`) reads them from another controller image instead, typically one you built earlier, so you upgrade what you actually run. `--from last` means the previous build of this config on this machine (`<output.repository>/<gateway.name>-gateway-controller:<output.tag>`). It must exist locally and is never pulled; any other image is used locally if present, otherwise pulled. The new build still uses the configured base images; only the policy set comes from the `--from` image, with your `policies` and `exclude_base_policies` applied on top. Policies you pin under `policies` are never changed. To make this permanent, set `upgrade_base_policies` in the config (default `none`, which keeps builds reproducible).

Without `--file`, `upgrade --from <image> --tag <new tag>` (and `build`, which then rebuilds without upgrading) needs no config at all. The image must be the controller image of a gateway build, by aigw-builder or `ap` (`<repository>/<name>-gateway-controller:<tag>`). The name and repository come from the image reference, and the base images from the `build.base-image` and `build.builder-version` labels that the gateway build puts on the controller and runtime images. Every policy in the image is carried over and moved to the `--to` level. `--tag` is required and must differ from the image's own tag, so the earlier build is never overwritten. `build.yaml` is written to `aigw-build/<name>/` under the current directory. Policies that were built from a local path cannot be rebuilt this way; use a config with a `path:` for them.

## Configuration reference

[config/aigw.reference.yaml](config/aigw.reference.yaml) documents every option with its default value and the allowed values, ready to copy. `aigw-builder init` writes the same file as `./aigw.yaml`. Only `gateway.version` is required.

### Starting from an example

The three commented examples are complete, working configs. Use any of them as a template for your own:

- [examples/aigw.public.yaml](examples/aigw.public.yaml): public images (`ghcr.io`, no login needed), base policies kept with one excluded, AI policies added or upgraded, local output.
- [examples/aigw.lts.yaml](examples/aigw.lts.yaml): LTS (long-term support, WSO2 subscription) images with per-component base image tags, base policies upgraded at build time, TypeSafe Jev policies added.
- [examples/aigw.sts.yaml](examples/aigw.sts.yaml): the same on STS (short-term support, WSO2 subscription) images.

```bash
aigw-builder init --template examples/aigw.public.yaml -o aigw.yaml   # public images
aigw-builder init --template examples/aigw.lts.yaml -o aigw.yaml      # LTS images
aigw-builder init --template examples/aigw.sts.yaml -o aigw.yaml      # STS images
```

Then edit `aigw.yaml` before building:

1. Set `gateway.name`, which names the output images.
2. Set `gateway.version` and, for LTS or STS images, the per-component tags under `images` to the release you want.
3. Change `policies` (browse with `aigw-builder policies -c <category>`) and `exclude_base_policies`.
4. Set `output.repository` (and `output.tag` if needed) for where the images should go.
5. Run `aigw-builder validate -f aigw.yaml`, then `aigw-builder build -f aigw.yaml`. For LTS or STS images, run `docker login registry.wso2.com` first.

The examples are in the aigw-builder repository, not in the installed package. If you installed from a wheel, download the example file first, or use the team template approach below.

### Team templates

The reference documents the built-in defaults, so leave it as it is (a test checks that it matches them). To give a team its own starting point, such as your registry, image source, output repository and standard policies, keep a template file anywhere (for example, a copy of one of the examples, adjusted) and point `init` at it:

```bash
aigw-builder init --template ~/acme/aigw-template.yaml -o aigw.yaml
export AIGW_BUILDER_TEMPLATE=~/acme/aigw-template.yaml   # or set it once; --template wins if both are set
aigw-builder init
```

`init` checks that the template is a valid config before writing it, resolving relative paths from the output location. Use `--no-validate` to write it anyway, for example when it references local policy directories that only exist in your team's repository.

### All options

| Option | Default | Values |
|---|---|---|
| `gateway.version` | required | gateway release, e.g. `"1.1.0"`; default tag of base and built images |
| `gateway.name` | config directory name | output image name prefix |
| `image_source` | `public` | `public`, `lts` (long-term support), `sts` (short-term support); `supported` is an old name for `lts` |
| `registries.public.prefix` | `ghcr.io/wso2/api-platform` | registry/namespace (only to override) |
| `registries.lts.prefix` | `registry.wso2.com/wso2-api-platform` | registry/namespace (only to override) |
| `registries.sts.prefix` | `registry.wso2.com/wso2-api-platform/sts` | registry/namespace (only to override) |
| `images.builder` / `.controller` / `.runtime` | `<prefix>/gateway-<component>:<gateway.version>` | a tag (keeps the prefix) or a full image reference |
| `base_policies` | `keep` | `keep`, `none` |
| `exclude_base_policies` | `[]` | policy names |
| `upgrade_base_policies` | `none` | `none`, `patch`, `minor`, `latest` |
| `output.repository` | `localhost` (local only) | registry/namespace; `localhost` and `local` are local only, never pushed |
| `output.tag` | `gateway.version` | tag of the built images |
| `output.push` | `false` | `true` needs a registry repository (or pass `--push`) |
| `output.platform` | engine host platform | `linux/amd64` or `linux/arm64`; one platform per build |
| `output.no_cache` | `false` | `true`, `false` |
| `output.output_dir` | none | directory to copy the builder's output (image build contexts) to |
| `output.build_files_dir` | `aigw-build/<gateway.name>/` | directory for `build.yaml` and `build-manifest.yaml` |
| `output.buildx_builder` | `auto` | `auto` or a buildx builder name (docker only) |
| `policies[].name` | required | Policy Hub name |
| `policies[].version` | Policy Hub latest | `"1.2"`, `v1.3.1`, `v1` |
| `policies[].path` | none | local policy directory |
| `policies[].kind` | auto-detected | `go`, `python` |

Base images are `<registries[image_source].prefix>/gateway-{builder,controller,runtime}:<gateway.version>`. Under `images` you can give one component its own tag (for example `runtime: "1.1.0-3"`, keeping the prefix) or a full image reference. Relative paths are resolved against the config file's directory.

### How versions are resolved

The Policy Hub publishes `major.minor` versions (e.g. `1.2`). Policy releases are tagged in [wso2/gateway-controllers](https://github.com/wso2/gateway-controllers) as `policies/<name>/vX.Y.Z`. aigw-builder picks the newest tag that matches the requested version and writes an exact reference: a `gomodule` reference for Go policies, or a `pipPackage` reference for Python policies (detected by whether the release has a `go.mod`).

## Troubleshooting

**The build succeeds but the images are not in `docker images`.** `docker build` is `docker buildx build`, which does not load the result into the local image store with a `docker-container` buildx builder (the only kind when the docker CLI talks to a Podman socket); the results then stay in the build cache. With `output.buildx_builder: auto` (the default), aigw-builder detects this and runs `docker build` with `BUILDX_BUILDER=aigw-builder`, a builder it creates once with `--driver-opt default-load=true`. Your selected builder is not changed. To use your own builder instead, set `output.buildx_builder: <name>`. With `--engine podman` or `buildah` this does not apply: images always land in the local store.

**"Image not found ... project X not found" on registry.wso2.com.** The registry answers like this when the image path is wrong, even if you are logged in. The defaults are `registry.wso2.com/wso2-api-platform` (LTS) and `registry.wso2.com/wso2-api-platform/sts` (STS); if you set `registries.lts.prefix` or `registries.sts.prefix`, check it. A tag published on STS is usually not on LTS and vice versa (e.g. `2026.10.0` is STS only), so check `image_source` too.

**A base image policy shows "not tagged upstream; using nearest release".** Stock images record the version that a floating `@vN` reference resolved to when the image was built. Some of those releases were later removed from wso2/gateway-controllers, so aigw-builder uses the nearest release in the same major.minor and shows it in the plan. To choose a different version, pin the policy under `policies`.

**Building for another architecture.** Set `output.platform` to `linux/amd64` or `linux/arm64`. The gateway builder still runs on the host's own architecture and cross-compiles the policy engine for the target (aigw-builder passes `TARGETARCH`), and both images are built with `--platform`. The runtime image's Dockerfile runs `apt-get` and `pip install`, so a build for another architecture than the host's needs emulation (QEMU / binfmt) in the container engine. Docker Desktop, Rancher Desktop and podman machine usually provide it; on a Linux host, install `qemu-user-static` (or register binfmt handlers). Several platforms at once (a multi-platform image) are not supported: build once per platform.
