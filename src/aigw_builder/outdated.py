"""`brew outdated`-style comparison of a policy set, and of the base images, against the newest published releases."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .config import COMPONENTS, LOCAL_REPOSITORIES
from .hub import PolicySummary
from .image_inspect import ImageInventory
from .registry import RegistryAuthError, RegistryError, RegistryNotFound, split_reference, split_repository
from .resolver import POLICY_REPO, ResolvedPolicy, Resolver, parse_version


@dataclass
class OutdatedRow:
    name: str
    current: str
    patch: Optional[str] = None
    minor: Optional[str] = None
    latest: Optional[str] = None
    origin: str = "base"
    note: str = ""

    @property
    def status(self) -> str:
        newest = self.latest or self.minor or self.patch
        cur = parse_version(self.current) if self.current else None
        if cur is None:
            return "unknown" if self.note else "up to date"
        if not newest:
            return "up to date"
        new = parse_version(newest) or cur
        if new[0] > cur[0]:
            return "major"
        return "minor" if new[1] > cur[1] else "patch"

    @property
    def outdated(self) -> bool:
        return self.status in ("patch", "minor", "major")

    def to_dict(self) -> Dict[str, object]:
        d = asdict(self)
        d["status"] = self.status
        return d


def rows_for_policies(resolver: Resolver, policies: List[ResolvedPolicy]) -> List[OutdatedRow]:
    rows: List[OutdatedRow] = []
    for p in sorted(policies, key=lambda p: p.name):
        if p.kind == "local" or POLICY_REPO not in p.ref:
            rows.append(OutdatedRow(p.name, p.version, origin=p.origin, note="not a Policy Hub policy; skipped"))
            continue
        targets = resolver.upgrade_targets(p.name, p.version)
        rows.append(OutdatedRow(p.name, p.version, origin=p.origin, note="; ".join(p.notes), **targets))
    return rows


def rows_for_image(resolver: Resolver, inventory: ImageInventory) -> List[OutdatedRow]:
    """Compare the versions recorded in the image (as installed, even if that release is no longer tagged)."""
    rows: List[OutdatedRow] = []
    for p in inventory.policies:
        if p.kind == "local" or (p.ref and POLICY_REPO not in p.ref):
            rows.append(OutdatedRow(p.name, p.version, note="not a Policy Hub policy; skipped"))
            continue
        spec = parse_version(p.version) if p.version else None
        if not spec or len(spec) != 3:
            rows.append(OutdatedRow(p.name, p.version, note="no exact version recorded in the image"))
            continue
        rows.append(OutdatedRow(p.name, p.version, **resolver.upgrade_targets(p.name, p.version)))
    return sorted(rows, key=lambda r: r.name)


# ---------------------------------------------------------------------------------------------- base images

_NUMERIC_TAG_RE = re.compile(r"^v?\d+(?:\.\d+)+$")


def numeric_tag(tag: str) -> Optional[Tuple[int, ...]]:
    """'1.2.0.37' -> (1, 2, 0, 37), '2026.09.24' -> (2026, 9, 24). None for anything else (rc, dates with -, latest)."""
    if not _NUMERIC_TAG_RE.match(tag):
        return None
    return tuple(int(p) for p in tag.lstrip("v").split("."))


def base_image_targets(current: str, tags: Iterable[str]) -> Dict[str, Optional[str]]:
    """Newest tags above `current` at each level, among numeric tags with as many parts as `current`.

    patch  - same first two parts (1.2.*, 1.2.*.*, 2026.10.*)
    minor  - same first part
    latest - any
    The tag schemes differ per image source (1.2.1 public, 1.2.0.37 LTS, 2026.10.0 STS), so a tag with another
    number of parts is never compared.
    """
    cur = numeric_tag(current)
    none: Dict[str, Optional[str]] = {"patch": None, "minor": None, "latest": None}
    if cur is None:
        return none
    newer = [(v, t) for t in tags for v in [numeric_tag(t)] if v and len(v) == len(cur) and v > cur]

    def best(pred: Callable[[Tuple[int, ...]], bool]) -> Optional[str]:
        hits = [(v, t) for v, t in newer if pred(v)]
        return max(hits)[1] if hits else None

    return {"patch": best(lambda v: v[:2] == cur[:2]), "minor": best(lambda v: v[0] == cur[0]),
            "latest": best(lambda v: True)}


@dataclass
class BaseImageRow:
    component: str  # builder | controller | runtime
    repository: str
    current: str
    patch: Optional[str] = None
    minor: Optional[str] = None
    latest: Optional[str] = None
    note: str = ""
    tags: List[str] = field(default_factory=list, repr=False)  # the repository's tags, when they could be listed

    @property
    def status(self) -> str:
        cur = numeric_tag(self.current) if self.current else None
        if cur is None or (self.note and not self.tags):
            return "unknown"
        newest = self.latest or self.minor or self.patch
        if not newest:
            return "up to date"
        new = numeric_tag(newest) or cur
        if new[0] > cur[0]:
            return "major"
        return "minor" if new[1] > cur[1] else "patch"

    @property
    def outdated(self) -> bool:
        return self.status in ("patch", "minor", "major")

    @property
    def image(self) -> str:
        return f"{self.repository}:{self.current}" if self.current else self.repository

    def to_dict(self) -> Dict[str, object]:
        d = asdict(self)
        del d["tags"]
        d["status"] = self.status
        return d


TagLister = Callable[[str], List[str]]


def _registry_note(exc: RegistryError, repository: str, engine_name: str) -> str:
    host = split_repository(repository)[0]
    if isinstance(exc, RegistryAuthError):
        if str(exc) == "login refused":
            return f"cannot list tags: {host} refused the {engine_name} login; run `{engine_name} login {host}` again"
        return f"cannot list tags: not logged in to {host}; run `{engine_name} login {host}`"
    if isinstance(exc, RegistryNotFound):
        return f"cannot list tags: {repository} not found on {host}"
    return f"cannot list tags: {exc}"


def _in_local_store(repository: str) -> bool:
    """localhost/x, local/x, docker.io/local/x: images only in the local store (localhost:5000/x is a registry)."""
    return any(repository.lower().startswith(f"{r}/") for r in LOCAL_REPOSITORIES)


def rows_for_base_images(images: Dict[str, str], list_tags: TagLister, engine_name: str = "docker") -> List[BaseImageRow]:
    """Compare each base image's tag with the tags in its repository. Each repository is listed once."""
    listed: Dict[str, Tuple[List[str], str]] = {}
    rows: List[BaseImageRow] = []
    for component in COMPONENTS:
        image = images.get(component)
        if not image:
            continue
        repository, tag = split_reference(image)
        if tag is None:
            rows.append(BaseImageRow(component, repository, "", note="pinned by digest; not checked"))
            continue
        if _in_local_store(repository):
            rows.append(BaseImageRow(component, repository, tag, note="local image; not checked"))
            continue
        if numeric_tag(tag) is None:
            rows.append(BaseImageRow(component, repository, tag,
                                     note=f"tag {tag} is not a numeric version; cannot compare"))
            continue
        if repository not in listed:
            try:
                listed[repository] = (list_tags(repository), "")
            except RegistryError as exc:
                listed[repository] = ([], _registry_note(exc, repository, engine_name))
        tags, note = listed[repository]
        rows.append(BaseImageRow(component, repository, tag, note=note, tags=tags,
                                 **base_image_targets(tag, tags)))
    return rows


def base_upgrade_tag(rows: List[BaseImageRow]) -> Optional[str]:
    """A tag to pass to `upgrade --base`: the newest same-major release of the controller, if every checked base
    image has that tag (--base moves all three to one tag). Falls back to the newest patch release."""
    checked = [r for r in rows if r.tags]
    ctrl = next((r for r in checked if r.component == "controller"), None)
    if ctrl is None:
        return None
    for tag in (ctrl.minor, ctrl.patch):
        if tag and all(tag in r.tags for r in checked):
            return tag
    return None


def new_policies(resolver: Resolver, present: Iterable[str]) -> List[PolicySummary]:
    """Policies published on the Policy Hub (latest versions) whose names are not in `present`."""
    have = set(present)
    return sorted((p for p in resolver.hub.list_policies() if p.name not in have), key=lambda p: p.name)
