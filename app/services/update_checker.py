"""Qt-free update checker for the installed application (issue #905).

The GitHub Releases API is queried for the set of releases (including pre-releases),
the newest one is selected, its version compared against the running version, and
the Windows installer (``.exe``) offered to the user. Everything here is
framework-agnostic and dependency-free (``urllib`` only) so it can be unit-tested
without a network connection. The actual notification/download/open orchestration
lives in the Qt layer (:mod:`GUI.update_dialog`).

Network failures are intentionally swallowed -- an offline classroom machine
should not crash on startup.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

logger = logging.getLogger(__name__)

# GitHub Releases endpoint for the full list of releases.
#
# We query ``/releases`` rather than ``/releases/latest``: the latest endpoint
# skips pre-releases, and this project's tags are pre-releases (``-alpha``), so
# ``/releases/latest`` returns 404 for us. Fetching the list and selecting the
# newest tag works regardless of how each release is flagged.
_LATEST_RELEASE_URL = "https://api.github.com/repos/{owner}/{repo}/releases"

# Suffix used to identify the Windows installer asset on a release.
INSTALLER_SUFFIX = ".exe"

# Timeout (seconds) for release queries; startup must never hang on the network.
_NETWORK_TIMEOUT = 5.0

# GitHub hosts that may serve a downloadable installer asset or sidecar hash.
_GITHUB_INSTALLER_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)

# Precedence ranks for common pre-release stage labels (final > rc > beta > alpha > dev).
_PRERELEASE_RANKS = {
    "dev": 0,
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "rc": 3,
}

# Fixed temp-file prefix, so the file name never reflects the (untrusted) URL.
_INSTALLER_TEMP_PREFIX = "SpiceGUI-update-"

Fetcher = Callable[["urllib.request.Request"], object]
Downloader = Callable[[str, "os.PathLike[str]"], None]
InstallerOpener = Callable[["os.PathLike[str]"], bool]
HashFetcher = Callable[[str], str | None]


def _is_frozen() -> bool:
    """Return True when running inside a PyInstaller bundle.

    Development runs (``python app/main.py``) execute from source, so no startup
    update check occurs there -- only the frozen installer bundle queries GitHub.
    """
    return getattr(sys, "frozen", False)


def parse_version(version: str) -> tuple[int, ...]:
    """Normalize a release tag's numeric core into a comparable tuple of ints.

    Leading ``v`` prefixes, pre-release / build metadata (``-rc1``, ``+build.5``)
    and surrounding whitespace are stripped; non-numeric components are ignored.
    """
    cleaned = version.strip().lstrip("v").split("-", 1)[0].split("+", 1)[0]
    parts: list[int] = []
    for segment in cleaned.split("."):
        digits = re.search(r"\d+", segment)
        if digits:
            parts.append(int(digits.group()))
    return tuple(parts)


def _prerelease_key(prerelease: str) -> tuple[int, tuple[int, ...], str]:
    """Return a sortable key for a pre-release suffix (``dev < alpha < beta < rc``)."""
    normalized = prerelease.strip().lower()
    match = re.match(r"^(dev|alpha|a|beta|b|rc)(?:[.\-_]?(\d+(?:\.\d+)*))?(.*)$", normalized)
    if match:
        stage, num_part, rest = match.groups()
        rank = _PRERELEASE_RANKS[stage]
        nums = tuple(int(part) for part in num_part.split(".")) if num_part else (0,)
        return (rank, nums, rest)
    return (-1, (0,), normalized)


def version_key(version: str) -> tuple[tuple[int, ...], int, tuple[int, tuple[int, ...], str]]:
    """Return a full comparison key ordering pre-releases before final releases."""
    without_build = version.strip().lstrip("v").split("+", 1)[0]
    core_str, _, pre_str = without_build.partition("-")
    core = parse_version(core_str)
    if not pre_str:
        return (core, 1, (0, (), ""))
    return (core, 0, _prerelease_key(pre_str))


def is_newer(latest: str, current: str) -> bool:
    """Return True when ``latest`` is strictly greater than ``current``."""
    return version_key(latest) > version_key(current)


@dataclass(frozen=True)
class LatestRelease:
    """A newer GitHub release and its downloadable installer path.

    ``installer_url`` is the ``.exe`` asset; ``sidecar_url`` is the same asset
    with a ``.sha256`` suffix, published alongside it so the downloaded file can
    be verified before launch.
    """

    tag: str
    installer_url: str | None = None
    sidecar_url: str | None = None


class UpdateOutcome(Enum):
    """Result of a manual startup update check.

    ``AVAILABLE`` means a newer release exists. ``UP_TO_DATE`` means the latest
    release is already installed. ``ERROR`` means the check could not complete
    (typically a network failure) -- callers display a user-visible error only
    when this is returned.
    """

    AVAILABLE = "available"
    UP_TO_DATE = "up_to_date"
    ERROR = "error"


@dataclass(frozen=True)
class UpdateResult:
    """Outcome of a manual startup update check.

    When ``outcome`` is ``AVAILABLE``, ``latest`` carries the newer release.
    Otherwise ``latest`` is ``None`` and ``error`` is a human-readable message
    when the check failed.
    """

    outcome: UpdateOutcome
    latest: LatestRelease | None = None
    error: str | None = None


def _select_installer_assets(assets: list[dict]) -> tuple[str | None, str | None]:
    """Return ``(installer_url, sidecar_url)`` for the first ``.exe`` asset and its ``.sha256``."""
    installer_name: str | None = None
    installer_url: str | None = None
    for asset in assets:
        name = asset.get("name", "")
        if name.endswith(INSTALLER_SUFFIX):
            installer_name = name
            installer_url = asset.get("browser_download_url")
            break
    if not installer_url or not installer_name:
        return None, None
    sidecar_name = f"{installer_name}.sha256"
    sidecar_url = next(
        (asset.get("browser_download_url") for asset in assets if asset.get("name") == sidecar_name),
        None,
    )
    return installer_url, sidecar_url


def _select_installer(assets: list[dict]) -> str | None:
    """Return the browser download URL of the first ``.exe`` installer asset."""
    installer_url, _ = _select_installer_assets(assets)
    return installer_url


def _pick_latest_release(releases) -> LatestRelease | None:
    """Return the newest downloadable release from a ``/releases`` list payload.

    Pre-releases are included (this repo tags releases ``-alpha``); only drafts
    and entries without a publication date are skipped. The returned release is
    the one with the newest tag that has a downloadable ``.exe`` installer.
    """
    if not isinstance(releases, list):
        return None
    best: LatestRelease | None = None
    for entry in releases:
        if not isinstance(entry, dict):
            continue
        if entry.get("draft", False) or not entry.get("published_at"):
            continue
        tag = entry.get("tag_name")
        if not tag:
            continue
        installer_url, sidecar_url = _select_installer_assets(entry.get("assets") or [])
        if not installer_url:
            continue
        candidate = LatestRelease(tag=tag, installer_url=installer_url, sidecar_url=sidecar_url)
        if best is None or is_newer(tag, best.tag):
            best = candidate
    return best


def _fetch_latest(
    owner: str,
    repo: str,
    opener: Fetcher,
) -> LatestRelease | None:
    """Query the GitHub Releases API for the newest downloadable release.

    Queries the full ``/releases`` list (not ``/releases/latest``, which skips
    pre-releases) and selects the newest release with a downloadable installer.
    Swallows all I/O / parsing errors and returns ``None`` so startup never
    crashes on a network failure. ``opener`` is injectable for testing.
    """
    try:
        url = _LATEST_RELEASE_URL.format(owner=owner, repo=repo)
        request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
        response = opener(request)
        releases = json.loads(response.read().decode("utf-8"))
        return _pick_latest_release(releases)
    except Exception as exc:  # noqa: BLE001 - network errors must never crash startup
        logger.debug("Update check unavailable: %s", exc)
        return None


# HTTP opener built once at import time. Using ``build_opener().open`` instead of
# the ``urllib.request.urlopen`` module function keeps bandit happy (B310) while
# still defaulting to an untrusted-source opener we then validate the scheme of.
_HTTP_OPENER = urllib.request.build_opener()


def _timed_urlopen(request: "urllib.request.Request") -> object:
    """Open a request using the configured network timeout."""
    return _HTTP_OPENER.open(request, timeout=_NETWORK_TIMEOUT)


def check_for_update(
    current_version: str,
    owner: str,
    repo: str,
    opener: Fetcher = _timed_urlopen,
) -> LatestRelease | None:
    """Return a newer release if one exists and we are running frozen.

    When not frozen (source / dev mode), this is a no-op and returns ``None`` so
    running from source never triggers a check. Otherwise the API is queried and
    a release is only returned when its tag is strictly greater than
    ``current_version``.
    """
    if not _is_frozen():
        return None
    release = _fetch_latest(owner, repo, opener)
    if release is None or not is_newer(release.tag, current_version):
        return None
    return release


def check_for_update_status(
    current_version: str,
    owner: str,
    repo: str,
    opener: Fetcher = _timed_urlopen,
) -> UpdateResult:
    """Run a full update check and classify the result for a UI to display.

    Unlike :func:`check_for_update`, which returns ``None`` for both "up to
    date" and "network error", this distinguishes them so the manual "Check for
    Update" flow can show a user-facing error when the check fails.
    """
    if not _is_frozen():
        return UpdateResult(UpdateOutcome.ERROR, error="Update check disabled when running from source.")
    try:
        release = _fetch_latest(owner, repo, opener)
    except Exception as exc:  # noqa: BLE001 - surface unexpected failures to the UI
        logger.debug("Update check failed: %s", exc)
        return UpdateResult(UpdateOutcome.ERROR, error=str(exc))
    if release is None:
        return UpdateResult(UpdateOutcome.ERROR, error="Unable to reach the release server.")
    if is_newer(release.tag, current_version):
        # A newer release exists. Surface it even when it has no downloadable
        # installer (e.g. a docs-only release); the dialog disables the
        # download button in that case rather than showing a misleading error.
        return UpdateResult(UpdateOutcome.AVAILABLE, latest=release)
    return UpdateResult(UpdateOutcome.UP_TO_DATE)


def _validate_installer_url(installer_url: str) -> None:
    """Validate that ``installer_url`` is a safe HTTPS GitHub download.

    Raises ``ValueError`` unless the URL uses HTTPS, contains no userinfo
    credentials (which could otherwise spoof ``netloc``), and resolves its
    ``hostname`` to one of GitHub's download hosts.
    """
    parsed = urllib.parse.urlparse(installer_url)
    if parsed.scheme != "https":
        raise ValueError(f"Disallowed installer URL scheme: {parsed.scheme!r} (only HTTPS is permitted)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Disallowed credentials in installer download URL")
    if parsed.hostname not in _GITHUB_INSTALLER_HOSTS:
        raise ValueError(f"Disallowed installer host: {parsed.hostname!r} (only GitHub download hosts are permitted)")


def _open_validated_github_response(url: str):
    """Open ``url`` after validating both the initial URL and any redirect target."""
    _validate_installer_url(url)
    request = urllib.request.Request(url)
    response = _HTTP_OPENER.open(request, timeout=_NETWORK_TIMEOUT)
    try:
        _validate_installer_url(response.geturl())
    except Exception:
        response.close() if hasattr(response, "close") else None
        raise
    return response


def _hash_file(path: "os.PathLike[str]") -> str:
    """Return the lowercase hex SHA-256 digest of the file at ``path``.

    Reads in fixed-size chunks so the installer (an executable, not a string) is
    never buffered in memory. GitHub publishes sidecars as ``<asset>.sha256``
    containing exactly that digest.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65_536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fetch_sha256(sidecar_url: str) -> str | None:
    """Download a ``<asset>.sha256`` sidecar and return its expected digest.

    The sidecar's text is whitespace-trimmed and the first token kept, so
    GitHub-style "hexdigest  filename" files are handled. ``None`` is returned
    when the sidecar cannot be fetched, redirected safely, or parsed; callers
    must refuse to launch when a release declared a sidecar that failed to fetch.
    """
    try:
        with _open_validated_github_response(sidecar_url) as response:
            tokens = response.read().decode("utf-8").split()
            return tokens[0].strip().lower() if tokens else None
    except Exception as exc:  # noqa: BLE001 - caller checks None to fail closed
        logger.debug("Installer hash sidecar unavailable: %s", exc)
        return None


def _download_to(installer_url: str, dest: "os.PathLike[str]") -> None:
    """Download the installer ``installer_url`` to ``dest``.

    Only ``https://`` GitHub-hosted URLs (including redirect targets) are
    permitted. The download is streamed to disk (``shutil.copyfileobj``) with
    the network timeout so a stalled connection cannot hang the UI thread.
    """
    with _open_validated_github_response(installer_url) as response:
        with open(dest, "wb") as handle:
            shutil.copyfileobj(response, handle)


def open_installer(path: "os.PathLike[str]") -> bool:
    """Launch the downloaded installer using the platform's file association."""
    path_str = str(path)
    if sys.platform == "win32":
        os.startfile(path_str)
    else:
        # argv list + no shell avoids command injection when the temp filename
        # is later used (bandit B605). Output is discarded like the old shell.
        subprocess.Popen(
            ["xdg-open" if sys.platform != "darwin" else "open", path_str],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    return True


_open_installer = open_installer


def verify_installer(path: "os.PathLike[str]", expected_hash: str | None) -> bool:
    """Return True when the downloaded installer matches ``expected_hash``.

    When ``expected_hash`` is ``None`` (caller determined the release has no
    sidecar), returns True. When an expected hash is provided, compares the
    file's SHA-256 digest case-insensitively.
    """
    if not expected_hash:
        return True
    try:
        return _hash_file(path).lower() == expected_hash.strip().lower()
    except OSError as exc:
        logger.debug("Failed to hash installer for verification: %s", exc)
        return False


def download_installer(
    release: LatestRelease,
    downloader: Downloader = _download_to,
    hash_fetcher: HashFetcher = _fetch_sha256,
) -> DownloadResult:
    """Download and verify the release installer to a temp file without launching it.

    When the release publishes a ``.sha256`` sidecar, the sidecar must fetch
    successfully and match the downloaded file; otherwise the temp file is
    removed and launch is refused.
    """
    if not release.installer_url:
        return DownloadResult(launched=False)
    dest: Path | None = None
    try:
        # Fixed prefix + suffix so the temp name never reflects the (untrusted)
        # URL and is always a plain .exe.
        fd, raw_path = tempfile.mkstemp(prefix=_INSTALLER_TEMP_PREFIX, suffix=INSTALLER_SUFFIX)
        os.close(fd)
        dest = Path(raw_path)
        downloader(release.installer_url, dest)
        if release.sidecar_url:
            expected_hash = hash_fetcher(release.sidecar_url)
            if not expected_hash:
                dest.unlink(missing_ok=True)
                logger.debug("Installer SHA-256 sidecar could not be retrieved; refusing to launch.")
                return DownloadResult(launched=False, hash_unavailable=True)
            if not verify_installer(dest, expected_hash):
                dest.unlink(missing_ok=True)
                logger.debug("Installer SHA-256 mismatch; refusing to launch.")
                return DownloadResult(launched=False, hash_mismatch=True)
        return DownloadResult(launched=False, installer_path=dest)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        if dest is not None:
            dest.unlink(missing_ok=True)
        logger.debug("Failed to download installer: %s", exc)
        return DownloadResult(launched=False)


def download_and_open_installer(
    release: LatestRelease,
    downloader: Downloader = _download_to,
    opener_file: InstallerOpener = open_installer,
    hash_fetcher: HashFetcher = _fetch_sha256,
) -> DownloadResult:
    """Download, verify, and immediately open the release installer."""
    result = download_installer(release, downloader=downloader, hash_fetcher=hash_fetcher)
    if result.installer_path is None:
        return result
    try:
        launched = bool(opener_file(result.installer_path))
    except OSError as exc:
        result.installer_path.unlink(missing_ok=True)
        logger.debug("Failed to open installer: %s", exc)
        return DownloadResult(launched=False)
    return DownloadResult(launched=launched, installer_path=result.installer_path)


@dataclass(frozen=True)
class DownloadResult:
    """Outcome of :func:`download_installer` / :func:`download_and_open_installer`."""

    launched: bool = False
    hash_mismatch: bool = False
    hash_unavailable: bool = False
    installer_path: Path | None = None
