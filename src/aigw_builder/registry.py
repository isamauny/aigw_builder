"""List the tags of an image repository with the registry's HTTP API (OCI distribution `/v2/<name>/tags/list`).

Used by `outdated` to find newer base images. Registry auth reuses the login already made with the container
engine (`docker login`, `podman login`): the credentials are read from the engine's auth file or credential helper
when a registry asks for them, sent only over HTTPS to that registry's token service, and never stored or printed.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

from . import __version__

Credentials = Tuple[str, str]  # (username, password or token)

DOCKER_HUB = "docker.io"
DOCKER_HUB_API = "registry-1.docker.io"
# Keys under which docker (and podman) record a Docker Hub login.
DOCKER_HUB_KEYS = ("docker.io", "index.docker.io", "registry-1.docker.io", "https://index.docker.io/v1/")
PAGE_SIZE = 1000
MAX_PAGES = 50

_CHALLENGE_PARAM_RE = re.compile(r'(\w+)="([^"]*)"')


class RegistryError(Exception):
    pass


class RegistryAuthError(RegistryError):
    pass


class RegistryNotFound(RegistryError):
    pass


def split_repository(repository: str) -> Tuple[str, str]:
    """'ghcr.io/wso2/api-platform/gateway-runtime' -> ('ghcr.io', 'wso2/api-platform/gateway-runtime').

    A reference without a registry host is on Docker Hub, where official images live under library/.
    """
    first, sep, rest = repository.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        host, path = first, rest
    else:
        host, path = DOCKER_HUB, repository
    if host in ("docker.io", "index.docker.io") and "/" not in path:
        path = f"library/{path}"
    return host, path


def split_reference(image: str) -> Tuple[str, Optional[str]]:
    """'host:5000/a/b:1.0' -> ('host:5000/a/b', '1.0'). The tag is None for a digest or untagged reference."""
    ref, digest, _ = image.partition("@")
    head, _, last = ref.rpartition("/")
    name, sep, tag = last.partition(":")
    repo = f"{head}/{name}" if head else name
    return repo, (tag if sep and not digest else None)


# ---------------------------------------------------------------------------------------------- credentials


def _normalize_key(key: str) -> str:
    """Auth file key -> 'host[/path]': drops the scheme and a trailing /v1/ or /v2/ (docker's old key style)."""
    key = key.strip()
    if "://" in key:
        parts = urlsplit(key)
        key = parts.netloc + parts.path
    key = re.sub(r"/v[12]/?$", "", key).rstrip("/")
    return DOCKER_HUB if key in DOCKER_HUB_KEYS else key


def _docker_config_path() -> Path:
    return Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker") / "config.json"


def _containers_auth_paths() -> List[Path]:
    """podman / buildah auth files, in the order they look them up (docker's config.json comes last)."""
    paths: List[Path] = []
    if os.environ.get("REGISTRY_AUTH_FILE"):
        paths.append(Path(os.environ["REGISTRY_AUTH_FILE"]))
    if os.environ.get("XDG_RUNTIME_DIR"):
        paths.append(Path(os.environ["XDG_RUNTIME_DIR"]) / "containers" / "auth.json")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    paths.append(config_home / "containers" / "auth.json")
    return paths


def auth_files(engine_kind: str) -> List[Path]:
    """Auth files the engine would read, most specific first."""
    if engine_kind == "docker":
        return [_docker_config_path()]
    return _containers_auth_paths() + [_docker_config_path()]


HelperRunner = Callable[[str, str], Optional[Credentials]]


def run_credential_helper(helper: str, server: str) -> Optional[Credentials]:
    """`docker-credential-<helper> get` for a server. None if the helper is missing or has no login for it."""
    try:
        proc = subprocess.run([f"docker-credential-{helper}", "get"], input=server, capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    user, secret = data.get("Username") or "", data.get("Secret") or ""
    if not secret or user == "<token>":  # "<token>" marks an identity token, which needs an OAuth exchange
        return None
    return user, secret


def _decode_auth(entry: Dict[str, object]) -> Optional[Credentials]:
    if entry.get("username") and entry.get("password"):
        return str(entry["username"]), str(entry["password"])
    raw = entry.get("auth")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        user, _, secret = base64.b64decode(raw).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return None
    return (user, secret) if secret else None


def _matching_keys(keys: Iterable[str], host: str, path: str) -> List[str]:
    """Keys that apply to host/path, most specific first: podman allows per-namespace logins (host/namespace)."""
    target = f"{host}/{path}"
    hits = [k for k in keys if _normalize_key(k) == host or target.startswith(_normalize_key(k) + "/")]
    return sorted(hits, key=lambda k: len(_normalize_key(k)), reverse=True)


def credentials_from_file(config: Dict[str, object], host: str, path: str,
                          run_helper: HelperRunner = run_credential_helper) -> Optional[Credentials]:
    """Login for host/path in one docker config.json / containers auth.json document, as the engines resolve it:
    a per-registry credential helper, then the default credential store, then the inline `auths` entry."""
    helpers = config.get("credHelpers") if isinstance(config.get("credHelpers"), dict) else {}
    auths = config.get("auths") if isinstance(config.get("auths"), dict) else {}
    server = "https://index.docker.io/v1/" if host == DOCKER_HUB else host
    for key in _matching_keys(helpers, host, path):
        creds = run_helper(str(helpers[key]), server)
        if creds:
            return creds
    store = config.get("credsStore")
    if isinstance(store, str) and store:
        creds = run_helper(store, server)
        if creds:
            return creds
    for key in _matching_keys(auths, host, path):
        entry = auths[key]
        if isinstance(entry, dict):
            creds = _decode_auth(entry)
            if creds:
                return creds
    return None


def find_credentials(repository: str, engine_kind: str, files: Optional[List[Path]] = None,
                     run_helper: HelperRunner = run_credential_helper) -> Optional[Credentials]:
    """The engine's login for the registry of `repository`, or None if there is none."""
    host, path = split_repository(repository)
    for f in files if files is not None else auth_files(engine_kind):
        try:
            config = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(config, dict):
            creds = credentials_from_file(config, host, path, run_helper)
            if creds:
                return creds
    return None


# ---------------------------------------------------------------------------------------------- registry API


def parse_challenge(header: str) -> Tuple[str, Dict[str, str]]:
    """'Bearer realm="https://x/token",service="x"' -> ('bearer', {'realm': ..., 'service': ...})."""
    scheme, _, rest = header.strip().partition(" ")
    return scheme.lower(), dict(_CHALLENGE_PARAM_RE.findall(rest))


class RegistryClient:
    """Lists tags, logging in with `credentials(repository)` only when a registry asks for it."""

    def __init__(self, credentials: Optional[Callable[[str], Optional[Credentials]]] = None,
                 timeout: float = 30.0, transport: Optional[httpx.BaseTransport] = None) -> None:
        self._credentials = credentials or (lambda repository: None)
        # Our own User-Agent: registry.wso2.com sits behind Cloudflare, which answers httpx's default one with a
        # bot challenge (HTTP 403, no WWW-Authenticate) instead of the registry's auth challenge.
        self._http = httpx.Client(timeout=timeout, follow_redirects=True, transport=transport,
                                  headers={"User-Agent": f"aigw-builder/{__version__}"})

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "RegistryClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @staticmethod
    def _base_url(host: str) -> str:
        api = DOCKER_HUB_API if host == DOCKER_HUB else host
        local = api.split(":", 1)[0] in ("localhost", "127.0.0.1")
        return f"{'http' if local else 'https'}://{api}"

    def _authorize(self, repository: str, path: str, challenge: str) -> Tuple[Dict[str, str], bool]:
        """Authorization header for a 401 challenge, and whether a login was used to get it."""
        scheme, params = parse_challenge(challenge)
        creds = self._credentials(repository)
        if scheme == "basic":
            if not creds:
                raise RegistryAuthError("not logged in")
            token = base64.b64encode(f"{creds[0]}:{creds[1]}".encode()).decode()
            return {"Authorization": f"Basic {token}"}, True
        if scheme != "bearer" or not params.get("realm"):
            raise RegistryError(f"unsupported authentication scheme {scheme or '(none)'!r}")
        realm = params["realm"]
        if urlsplit(realm).scheme != "https":
            creds = None  # never send a login in clear text
        query = {"scope": params.get("scope") or f"repository:{path}:pull"}
        if params.get("service"):
            query["service"] = params["service"]
        try:
            resp = self._http.get(realm, params=query, auth=creds)
        except httpx.HTTPError as exc:
            raise RegistryError(f"token service unreachable ({urlsplit(realm).netloc})") from exc
        if resp.status_code in (401, 403):
            raise RegistryAuthError("login refused" if creds else "not logged in")
        if resp.status_code >= 400:
            raise RegistryError(f"token service answered HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RegistryError("token service sent no token") from exc
        token = data.get("token") or data.get("access_token")
        if not token:
            raise RegistryError("token service sent no token")
        return {"Authorization": f"Bearer {token}"}, bool(creds)

    def list_tags(self, repository: str) -> List[str]:
        """Every tag of the repository (all pages)."""
        host, path = split_repository(repository)
        base = self._base_url(host)
        url: Optional[str] = f"{base}/v2/{path}/tags/list?n={PAGE_SIZE}"
        headers: Dict[str, str] = {}
        logged_in = False
        tags: List[str] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            try:
                resp = self._http.get(url, headers=headers)
                if resp.status_code == 401 and not headers and resp.headers.get("www-authenticate"):
                    headers, logged_in = self._authorize(repository, path, resp.headers["www-authenticate"])
                    resp = self._http.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise RegistryError(f"{host} is unreachable") from exc
            if resp.status_code == 403 and not headers:
                # Refused before any auth challenge: a proxy or firewall in front of the registry, not a login problem
                raise RegistryError(f"{host} refused the request (HTTP 403) without asking for a login")
            if resp.status_code in (401, 403):
                raise RegistryAuthError("login refused" if logged_in else "not logged in")
            if resp.status_code == 404:
                raise RegistryNotFound(f"{repository} not found")
            if resp.status_code >= 400:
                raise RegistryError(f"{host} answered HTTP {resp.status_code}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise RegistryError(f"{host} sent an invalid tag list") from exc
            tags.extend(str(t) for t in data.get("tags") or [])
            nxt = resp.links.get("next", {}).get("url")
            url = urljoin(base, nxt) if nxt else None
        return tags
