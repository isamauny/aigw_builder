"""Loading and validation of the aigw.yaml build configuration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

IMAGE_SOURCES = ("public", "lts", "sts")
# Old source names still accepted (with a warning), and what they mean now.
SOURCE_ALIASES = {"supported": "lts"}
COMPONENTS = ("builder", "controller", "runtime")
POLICY_KINDS = ("go", "python")
UPGRADE_LEVELS = ("none", "patch", "minor", "latest")
LOCAL_REPOSITORY = "localhost"  # default: images stay in the local image store
# Repositories that mean "local image store only": built images are never pushed from them.
# Docker expands a bare "local" to docker.io/local.
LOCAL_REPOSITORIES = ("localhost", "local", "docker.io/local")


def is_local_repository(repository: str) -> bool:
    return repository.strip().rstrip("/").lower() in LOCAL_REPOSITORIES
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")  # Docker tag syntax

DEFAULT_REGISTRIES = {
    "public": "ghcr.io/wso2/api-platform",
    # WSO2 subscription images; both need `docker login registry.wso2.com`
    "lts": "registry.wso2.com/wso2-api-platform",  # long-term support
    "sts": "registry.wso2.com/wso2-api-platform/sts",  # short-term support
}


def canonical_source(name: str) -> Tuple[str, Optional[str]]:
    """Image source for a name, resolving old aliases: ('lts', warning) for 'supported', (name, None) otherwise."""
    if name in SOURCE_ALIASES:
        new = SOURCE_ALIASES[name]
        return new, f"{name!r} is the old name of {new!r}; please rename it"
    return name, None


class ConfigError(Exception):
    def __init__(self, source: Path, errors: List[str]) -> None:
        self.source = source
        self.errors = errors
        super().__init__(f"{source}: " + "; ".join(errors))


@dataclass
class PolicyRef:
    name: str
    version: Optional[str] = None  # None -> latest on the hub
    path: Optional[Path] = None  # local policy directory (absolute)
    kind: Optional[str] = None  # go | python, overrides auto-detection

    @property
    def is_local(self) -> bool:
        return self.path is not None


@dataclass
class OutputConfig:
    repository: str = LOCAL_REPOSITORY
    push: bool = False
    platform: Optional[str] = None
    no_cache: bool = False
    output_dir: Optional[Path] = None
    tag: Optional[str] = None  # tag of the built images; None -> gateway.version
    build_files_dir: Optional[Path] = None  # where build.yaml + build-manifest.yaml are kept
    buildx_builder: Optional[str] = None  # docker only. None/auto: pick a builder that loads into the local store


@dataclass
class Config:
    source: Path
    gateway_version: str
    name: Optional[str]
    image_source: str
    registries: Dict[str, str]
    image_overrides: Dict[str, str]
    base_policies: str  # keep | none
    upgrade_base_policies: str  # none | patch | minor | latest
    exclude_base_policies: List[str]
    output: OutputConfig
    policies: List[PolicyRef] = field(default_factory=list)
    from_image: Optional[str] = None  # set when the config was derived from an earlier build, not read from a file
    previous_build: Optional[str] = None  # last_build_image, frozen before --tag / --base change the output tag
    warnings: List[str] = field(default_factory=list)  # non-fatal problems found while parsing (e.g. old names)

    @property
    def base_dir(self) -> Path:
        return self.source.parent

    @property
    def gateway_name(self) -> str:
        return self.name or self.base_dir.name

    @property
    def build_files_dir(self) -> Path:
        """Where the generated build.yaml and the builder's build-manifest.yaml are kept for review."""
        return self.output.build_files_dir or self.base_dir / "aigw-build" / self.gateway_name

    def output_images(self) -> List[str]:
        """Images produced by the build: controller first, then runtime."""
        repo, name, tag = self.output.repository, self.gateway_name, self.output_tag
        return [f"{repo}/{name}-gateway-controller:{tag}", f"{repo}/{name}-gateway-runtime:{tag}"]

    @property
    def last_build_image(self) -> str:
        """Controller image of the previous build of this config (what `--from last` refers to)."""
        return self.previous_build or self.output_images()[0]

    @property
    def output_tag(self) -> str:
        return self.output.tag or self.gateway_version

    @property
    def registry_prefix(self) -> str:
        return self.registries[self.image_source]

    def image(self, component: str) -> str:
        """Base image for a component. An override is either a full reference or just a tag."""
        override = self.image_overrides.get(component)
        if override and "/" in override:
            return override
        return f"{self.registry_prefix}/gateway-{component}:{override or self.gateway_version}"

    def images(self) -> Dict[str, str]:
        return {c: self.image(c) for c in COMPONENTS}


def image_repository(ref: str) -> str:
    """Image reference without its tag or digest: 'host:5000/a/b:1.0@sha256:..' -> 'host:5000/a/b'."""
    ref = ref.split("@", 1)[0]
    head, _, last = ref.rpartition("/")
    return f"{head}/{last.split(':', 1)[0]}" if head else last.split(":", 1)[0]


def source_for_prefix(registries: Dict[str, str], prefix: str) -> Tuple[str, Dict[str, str]]:
    """Image source and registries under which base images come from `prefix`.

    A prefix already configured for a source (or a default registry) selects that source. Any other prefix (a
    mirror) is used as the `public` source's registry.
    """
    for source in IMAGE_SOURCES:
        if registries.get(source) == prefix:
            return source, dict(registries)
    source = next((s for s, p in DEFAULT_REGISTRIES.items() if p == prefix), "public")
    return source, dict(registries, **{source: prefix})


def retag_base_images(cfg: Config, tag: str, source: Optional[str] = None,
                      prefix: Optional[str] = None) -> Dict[str, Tuple[str, str]]:
    """Move all three base images to `tag` (upgrade --base). Returns {component: (old, new)} for those that change.

    `source` switches image_source (upgrade --source); `prefix` instead takes the images from that registry
    prefix (the one an earlier build was made from), see source_for_prefix. `source` wins if both are given.
    gateway.version becomes `tag`, so the output tag follows it unless output.tag (or --tag) is set. Tag-only
    overrides are dropped; full-reference overrides keep their repository and get the new tag, unless the
    registry changes: then every override is dropped, since it points at the old registry (or a mirror of it).
    If nothing changes, the config is left untouched.
    """
    if not TAG_RE.match(tag):
        raise ValueError(f"{tag!r} is not a valid image tag (letters, digits, _ . -; max 128)")
    source = canonical_source(source)[0] if source else None
    if source and source not in IMAGE_SOURCES:
        raise ValueError(f"image source must be one of {', '.join(IMAGE_SOURCES)}, got {source!r}")
    registries = dict(cfg.registries)
    if not source and prefix:
        source, registries = source_for_prefix(registries, prefix.rstrip("/"))
    source = source or cfg.image_source
    if registries[source] != cfg.registry_prefix:
        overrides: Dict[str, str] = {}
    else:
        overrides = {c: f"{image_repository(ref)}:{tag}" for c, ref in cfg.image_overrides.items() if "/" in ref}
    upgraded = replace(cfg, gateway_version=tag, image_overrides=overrides, image_source=source, registries=registries)
    old, new = cfg.images(), upgraded.images()
    changes = {c: (old[c], new[c]) for c in COMPONENTS if old[c] != new[c]}
    if changes:
        cfg.previous_build = cfg.last_build_image
        cfg.gateway_version, cfg.image_overrides = tag, overrides
        cfg.image_source, cfg.registries = source, registries
    return changes


def _as_bool(value: Any, where: str, errors: List[str]) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    errors.append(f"{where}: expected true/false, got {value!r}")
    return False


def _opt_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _resolve_path(base: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def parse_config(raw: Any, source: Path) -> Config:
    errors: List[str] = []
    base = source.parent
    if not isinstance(raw, dict):
        raise ConfigError(source, ["top level must be a mapping"])

    gateway = raw.get("gateway") or {}
    if not isinstance(gateway, dict):
        errors.append("gateway: must be a mapping")
        gateway = {}
    version = _opt_str(gateway.get("version"))
    if not version:
        errors.append("gateway.version: required (e.g. \"1.1.0\")")

    warnings: List[str] = []
    image_source, alias = canonical_source(str(raw.get("image_source") or "public").strip())
    if alias:
        warnings.append(f"image_source: {alias}")
    if image_source not in IMAGE_SOURCES:
        errors.append(f"image_source: must be one of {', '.join(IMAGE_SOURCES)}, got {image_source!r}")
        image_source = "public"

    registries = dict(DEFAULT_REGISTRIES)
    raw_regs = raw.get("registries") or {}
    if not isinstance(raw_regs, dict):
        errors.append("registries: must be a mapping")
        raw_regs = {}
    for raw_key, value in raw_regs.items():
        key, alias = canonical_source(str(raw_key))
        if alias:
            warnings.append(f"registries.{raw_key}: {alias}")
        if key not in IMAGE_SOURCES:
            errors.append(f"registries.{raw_key}: unknown image source (expected {', '.join(IMAGE_SOURCES)})")
            continue
        prefix = value.get("prefix") if isinstance(value, dict) else value
        prefix = _opt_str(prefix)
        if not prefix:
            errors.append(f"registries.{key}.prefix: required")
            continue
        registries[key] = prefix.rstrip("/")

    overrides: Dict[str, str] = {}
    raw_images = raw.get("images") or {}
    if not isinstance(raw_images, dict):
        errors.append("images: must be a mapping")
        raw_images = {}
    for key, value in raw_images.items():
        if key not in COMPONENTS:
            errors.append(f"images.{key}: unknown component (expected {', '.join(COMPONENTS)})")
        elif _opt_str(value):
            ref = str(value).strip()
            # Without a "/" the value is a tag for <registry prefix>/gateway-<component>.
            if "/" not in ref and not TAG_RE.match(ref):
                errors.append(f"images.{key}: {ref!r} is neither a tag nor a full image reference")
            overrides[key] = ref

    base_policies = str(raw.get("base_policies") or "keep").strip()
    if base_policies not in ("keep", "none"):
        errors.append(f"base_policies: must be 'keep' or 'none', got {base_policies!r}")
    upgrade = str(raw.get("upgrade_base_policies") or "none").strip()
    if upgrade not in UPGRADE_LEVELS:
        errors.append(f"upgrade_base_policies: must be one of {', '.join(UPGRADE_LEVELS)}, got {upgrade!r}")
        upgrade = "none"
    exclude = raw.get("exclude_base_policies") or []
    if not isinstance(exclude, list):
        errors.append("exclude_base_policies: must be a list of policy names")
        exclude = []

    raw_out = raw.get("output") or {}
    if not isinstance(raw_out, dict):
        errors.append("output: must be a mapping")
        raw_out = {}
    out_dir = _opt_str(raw_out.get("output_dir"))
    files_dir = _opt_str(raw_out.get("build_files_dir"))
    output = OutputConfig(
        repository=(_opt_str(raw_out.get("repository")) or LOCAL_REPOSITORY).rstrip("/"),
        push=_as_bool(raw_out.get("push"), "output.push", errors),
        platform=_opt_str(raw_out.get("platform")),
        no_cache=_as_bool(raw_out.get("no_cache"), "output.no_cache", errors),
        output_dir=_resolve_path(base, out_dir) if out_dir else None,
        tag=_opt_str(raw_out.get("tag")),
        build_files_dir=_resolve_path(base, files_dir) if files_dir else None,
        buildx_builder=None if _opt_str(raw_out.get("buildx_builder")) in (None, "auto")
        else _opt_str(raw_out.get("buildx_builder")),
    )

    if output.tag and not TAG_RE.match(output.tag):
        errors.append(f"output.tag: {output.tag!r} is not a valid image tag (letters, digits, _ . -; max 128)")
    if output.push and is_local_repository(output.repository):
        errors.append(
            f"output.push: {output.repository!r} means local images only; set output.repository to a registry "
            "(e.g. myregistry.example.com/team) to push"
        )

    policies: List[PolicyRef] = []
    raw_policies = raw.get("policies") or []
    if not isinstance(raw_policies, list):
        errors.append("policies: must be a list")
        raw_policies = []
    seen: Dict[str, int] = {}
    for i, entry in enumerate(raw_policies):
        where = f"policies[{i}]"
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be a policy name or a mapping")
            continue
        name = _opt_str(entry.get("name"))
        if not name:
            errors.append(f"{where}.name: required")
            continue
        where = f"policies[{i}] ({name})"
        unknown = set(entry) - {"name", "version", "path", "kind"}
        if unknown:
            errors.append(f"{where}: unknown keys {', '.join(sorted(unknown))}")
        if name in seen:
            errors.append(f"{where}: duplicate of policies[{seen[name]}]")
        seen[name] = i
        kind = _opt_str(entry.get("kind"))
        if kind and kind not in POLICY_KINDS:
            errors.append(f"{where}.kind: must be one of {', '.join(POLICY_KINDS)}")
        path_val = _opt_str(entry.get("path"))
        path = None
        if path_val:
            path = _resolve_path(base, path_val)
            if not path.is_dir():
                errors.append(f"{where}.path: directory not found: {path}")
            elif not (path / "policy-definition.yaml").is_file():
                errors.append(f"{where}.path: no policy-definition.yaml in {path}")
        policies.append(PolicyRef(name=name, version=_opt_str(entry.get("version")), path=path, kind=kind))

    if errors:
        raise ConfigError(source, errors)

    return Config(
        source=source,
        gateway_version=str(version),
        name=_opt_str(gateway.get("name")),
        image_source=image_source,
        registries=registries,
        image_overrides=overrides,
        base_policies=base_policies,
        upgrade_base_policies=upgrade,
        exclude_base_policies=[str(x) for x in exclude],
        output=output,
        policies=policies,
        warnings=warnings,
    )


# <repository>/<name>-gateway-controller:<tag>, as produced by a gateway build (aigw-builder or `ap`)
BUILT_IMAGE_RE = re.compile(r"^(?P<repo>.+)/(?P<name>[^/:@]+)-gateway-controller:(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]*)$")
BASE_IMAGE_RE = re.compile(r"^(?P<prefix>.+)/gateway-(?P<component>[a-z]+):(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]*)$")


def config_from_image(image: str, base_images: Dict[str, str], base_dir: Path) -> Config:
    """Config that rebuilds an earlier gateway build as is: same name, repository and base images, no extra policies.

    `base_images` maps each component to the full base image reference the earlier build used. The carried-over
    policies are read from `image` itself (see builder.plan_build's from_image).
    """
    source = base_dir / "aigw.yaml"  # nominal; nothing is read from it
    m = BUILT_IMAGE_RE.match(image)
    if not m:
        raise ConfigError(source, [f"{image}: not a gateway build's controller image "
                                   "(<repository>/<name>-gateway-controller:<tag>); pass -f <config>"])
    base = BASE_IMAGE_RE.match(base_images.get("controller", ""))
    if not base:
        raise ConfigError(source, [f"{image}: cannot tell its base controller image "
                                   f"({base_images.get('controller') or 'unknown'}); pass -f <config>"])
    prefix, version = base["prefix"], base["tag"]
    image_source, registries = source_for_prefix(DEFAULT_REGISTRIES, prefix)
    # Only components whose base differs from <prefix>/gateway-<component>:<version> need an override.
    overrides = {c: ref for c, ref in base_images.items()
                 if c in COMPONENTS and ref != f"{prefix}/gateway-{c}:{version}"}
    return Config(
        source=source,
        gateway_version=version,
        name=m["name"],
        image_source=image_source,
        registries=registries,
        image_overrides=overrides,
        base_policies="keep",
        upgrade_base_policies="none",
        exclude_base_policies=[],
        output=OutputConfig(repository=m["repo"], tag=m["tag"]),
        from_image=image,
    )


def load_config(path: Path) -> Config:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise ConfigError(path, ["file not found"])
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ConfigError(path, [f"invalid YAML: {exc}"]) from exc
    return parse_config(raw, path)
