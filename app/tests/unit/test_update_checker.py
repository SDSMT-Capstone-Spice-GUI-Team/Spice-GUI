"""Tests for the Qt-free update checker (services.update_checker).

Covers issue #905: startup version check against GitHub Releases, installer
download/open flow, and skip-this-version persistence. The core logic is Qt-free
and network access is injected, so these tests never touch the network.
"""

import hashlib
import json
import sys
from pathlib import Path

import pytest
from services.update_checker import (
    INSTALLER_SUFFIX,
    DownloadResult,
    LatestRelease,
    _fetch_latest,
    _fetch_sha256,
    _pick_latest_release,
    _select_installer,
    _validate_installer_url,
    check_for_update,
    download_and_open_installer,
    download_installer,
    is_newer,
    parse_version,
    verify_installer,
)

CURRENT = "0.1.0"
OWNER = "SDSMT-Capstone-Spice-GUI-Team"
REPO = "Spice-GUI"


class FakeResponse:
    """Minimal stand-in for a urllib response (has .read() and .geturl())."""

    def __init__(self, payload: bytes, url: str = "https://github.com/SpiceGUI.exe") -> None:
        self._payload = payload
        self._url = url

    def read(self, amt: int = -1) -> bytes:
        if amt is None or amt < 0:
            data = self._payload
            self._payload = b""
            return data
        chunk = self._payload[:amt]
        self._payload = self._payload[amt:]
        return chunk

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc) -> None:
        return None


def _fake_opener(payload: bytes, url: str = "https://github.com/SpiceGUI.exe"):
    """Return a fake opener whose ``open`` yields a ``FakeResponse``."""

    class _Opener:
        def open(self, request, timeout=None):  # noqa: ARG003 - signature mirrors urllib
            return FakeResponse(payload, url=url)

    return _Opener()


def _fake_opener_raise(exc: Exception):
    """Return a fake opener whose ``open`` raises ``exc``."""

    class _Opener:
        def open(self, request, timeout=None):  # noqa: ARG003 - signature mirrors urllib
            raise exc

    return _Opener()


class TestParseVersion:
    """parse_version should normalize tags into comparable int tuples."""

    @pytest.mark.parametrize(
        "tag,expected",
        [
            ("0.1.0", (0, 1, 0)),
            ("v1.2.3", (1, 2, 3)),
            ("1.2", (1, 2)),
            ("1.2.3-rc1", (1, 2, 3)),
            ("0.1.0+build.5", (0, 1, 0)),
            ("  2.0.1  ", (2, 0, 1)),
        ],
    )
    def test_variants(self, tag, expected):
        assert parse_version(tag) == expected

    def test_non_numeric(self):
        """Non-numeric components are ignored."""
        assert parse_version("1.x.2") == (1, 2)

    def test_empty(self):
        assert parse_version("") == ()


class TestIsNewer:
    """Semantic comparison of version tuples."""

    def test_strictly_greater(self):
        assert is_newer("0.2.0", "0.1.0") is True

    def test_greater_second_component(self):
        assert is_newer("0.1.1", "0.1.0") is True

    def test_equal(self):
        assert is_newer("0.1.0", "0.1.0") is False

    def test_older(self):
        assert is_newer("0.0.9", "0.1.0") is False

    def test_prefix_tags(self):
        assert is_newer("v1.2.3", "1.2.0") is True

    @pytest.mark.parametrize(
        "newer,older",
        [
            ("v0.1.2-alpha", "0.1.2-dev"),
            ("v0.1.2-alpha.2", "v0.1.2-alpha.1"),
            ("v0.1.2-beta", "v0.1.2-alpha"),
            ("v0.1.2-rc1", "v0.1.2-beta"),
            ("v0.1.2", "v0.1.2-alpha"),
            ("v0.1.2", "v0.1.2-beta"),
            ("v0.1.2", "v0.1.2-rc1"),
            ("v0.1.3-alpha", "v0.1.2"),
        ],
    )
    def test_prerelease_ordering(self, newer, older):
        assert is_newer(newer, older) is True
        assert is_newer(older, newer) is False


class TestSelectInstaller:
    """An installer is the first browser_download_url whose asset name ends .exe."""

    def test_picks_exe(self):
        assets = [
            {"name": "README", "browser_download_url": "https://example/README"},
            {
                "name": "SpiceGUI-0.1.0.exe",
                "browser_download_url": "https://example/SpiceGUI.exe",
            },
        ]
        assert _select_installer(assets) == "https://example/SpiceGUI.exe"

    def test_no_exe_returns_none(self):
        assets = [{"name": "Source.zip"}]
        assert _select_installer(assets) is None

    def test_empty_assets(self):
        assert _select_installer([]) is None

    def test_suffix_constant(self):
        assert INSTALLER_SUFFIX == ".exe"


def _json_response(tag_name: str, assets=None) -> FakeResponse:
    assets = assets or [{"name": "SpiceGUI.exe", "browser_download_url": "https://dl/SpiceGUI.exe"}]
    # ``/releases`` returns a *list* of release objects (not a single object,
    # which is what ``/releases/latest`` returns); each entry needs a tag and a
    # publication date to be selectable by ``_pick_latest_release``.
    payload = json.dumps([{"tag_name": tag_name, "published_at": "2024-01-01T00:00:00Z", "assets": assets}]).encode(
        "utf-8"
    )
    return FakeResponse(payload)


class TestFetchLatest:
    """_fetch_latest parses the GitHub ``/releases`` list payload."""

    def test_fetch_parses_release(self):
        resp = _json_response("0.2.0")
        release = _fetch_latest(OWNER, REPO, lambda req: resp)
        assert release == LatestRelease("0.2.0", "https://dl/SpiceGUI.exe")

    def test_fetch_no_installer(self):
        # A list entry with no ``.exe`` asset is skipped entirely, so nothing is
        # selected and ``_fetch_latest`` returns None (new list-based contract).
        resp = _json_response("0.2.0", assets=[{"name": "a.zip"}])
        assert _fetch_latest(OWNER, REPO, lambda req: resp) is None

    def test_fetch_network_error_returns_none(self):
        """A network failure is swallowed, not raised."""

        def boom(req):
            raise RuntimeError("no network")

        assert _fetch_latest(OWNER, REPO, boom) is None


class TestCheckForUpdate:
    def test_newer_release_when_frozen(self, monkeypatch):
        monkeypatch.setattr("services.update_checker._is_frozen", lambda: True)
        resp = _json_response("0.2.0")
        release = check_for_update(CURRENT, OWNER, REPO, lambda req: resp)
        assert release is not None
        assert release.tag == "0.2.0"

    def test_no_release_when_same_version(self, monkeypatch):
        monkeypatch.setattr("services.update_checker._is_frozen", lambda: True)
        resp = _json_response("0.1.0")
        assert check_for_update(CURRENT, OWNER, REPO, lambda req: resp) is None

    def test_no_release_when_older_version(self, monkeypatch):
        monkeypatch.setattr("services.update_checker._is_frozen", lambda: True)
        resp = _json_response("0.0.1")
        assert check_for_update(CURRENT, OWNER, REPO, lambda req: resp) is None

    def test_no_check_in_dev_mode(self, monkeypatch):
        monkeypatch.setattr("services.update_checker._is_frozen", lambda: False)
        called = []

        def tracer(req):
            called.append(req)
            return _json_response("9.9.9")

        assert check_for_update(CURRENT, OWNER, REPO, tracer) is None
        assert called == []  # never even attempted a request

    def test_network_error_swallowed(self, monkeypatch):
        monkeypatch.setattr("services.update_checker._is_frozen", lambda: True)

        def boom(req):
            raise ConnectionError("offline")

        assert check_for_update(CURRENT, OWNER, REPO, boom) is None


class _FakeDownloader:
    """Captures the downloaded bytes and returns them."""

    def __init__(self, content: bytes = b"PEfakeexe") -> None:
        self.content = content
        self.saved_to = None

    def __call__(self, url, path):
        path.write_bytes(self.content)
        self.saved_to = path


class _FakeInstallerOpener:
    def __init__(self):
        self.opened = None

    def __call__(self, path):
        self.opened = path
        return True


class TestDownloadAndOpenInstaller:
    def test_downloads_and_opens(self, tmp_path):
        downloader = _FakeDownloader()
        opener = _FakeInstallerOpener()
        release = LatestRelease("0.2.0", "https://dl/SpiceGUI.exe")
        result = download_and_open_installer(release, downloader=downloader, opener_file=opener)
        assert result.launched is True
        assert opener.opened is not None
        assert opener.opened.is_file()

    def test_no_installer_url_returns_false(self):
        release = LatestRelease("0.2.0", None)
        downloader = _FakeDownloader()
        opener = _FakeInstallerOpener()
        assert download_and_open_installer(release, downloader=downloader, opener_file=opener) == DownloadResult(
            launched=False
        )

    def test_open_error_returns_false(self, tmp_path):
        def boom(path):
            raise OSError("can't launch")

        release = LatestRelease("0.2.0", "https://dl/SpiceGUI.exe")
        downloader = _FakeDownloader()
        assert download_and_open_installer(release, downloader=downloader, opener_file=boom) == DownloadResult(
            launched=False
        )

    def test_hash_mismatch_refuses_to_launch(self, tmp_path):
        # A released .sha256 that does not match the downloaded bytes must abort
        # the launch rather than run a possibly-malicious installer.
        content = b"PEfakeexe"
        downloader = _FakeDownloader(content)
        opener = _FakeInstallerOpener()
        wrong_hash = "0" * 64
        release = LatestRelease(
            "0.2.0",
            "https://dl/SpiceGUI.exe",
            sidecar_url="https://dl/SpiceGUI.exe.sha256",
        )
        result = download_and_open_installer(
            release,
            downloader=downloader,
            opener_file=opener,
            hash_fetcher=lambda url: wrong_hash,
        )
        assert result.launched is False
        assert result.hash_mismatch is True
        assert opener.opened is None  # never launched

    def test_hash_match_launches(self, tmp_path):
        content = b"PEfakeexe"
        downloader = _FakeDownloader(content)
        opener = _FakeInstallerOpener()
        expected_hash = hashlib.sha256(content).hexdigest()
        release = LatestRelease(
            "0.2.0",
            "https://dl/SpiceGUI.exe",
            sidecar_url="https://dl/SpiceGUI.exe.sha256",
        )
        result = download_and_open_installer(
            release,
            downloader=downloader,
            opener_file=opener,
            hash_fetcher=lambda url: expected_hash,
        )
        assert result.launched is True
        assert result.hash_mismatch is False
        assert opener.opened is not None

    def test_missing_sidecar_still_launches(self, tmp_path):
        # A release without a .sha256 sidecar is unverifiable but not rejected.
        content = b"PEfakeexe"
        downloader = _FakeDownloader(content)
        opener = _FakeInstallerOpener()
        release = LatestRelease("0.2.0", "https://dl/SpiceGUI.exe", sidecar_url=None)
        result = download_and_open_installer(release, downloader=downloader, opener_file=opener)
        assert result.launched is True


class TestFetchSha256:
    """_fetch_sha256 reads a sidecar and returns just the expected digest."""

    def test_reads_single_hash(self, monkeypatch):
        import services.update_checker as uc

        # Sidecar text may be "hexdigest filename"; only the digest is returned.
        monkeypatch.setattr(uc, "_HTTP_OPENER", _fake_opener(b"<sha>  SpiceGUI.exe\n"))
        assert uc._fetch_sha256("https://github.com/x.sha256") == "<sha>"

    def test_missing_sidecar_returns_none(self, monkeypatch):
        import services.update_checker as uc

        monkeypatch.setattr(uc, "_HTTP_OPENER", _fake_opener_raise(RuntimeError("404")))
        assert uc._fetch_sha256("https://github.com/missing.sha256") is None


class TestVerifyInstaller:
    """verify_installer compares the file's digest to the expected hash."""

    def test_no_expected_hash_is_true(self, tmp_path):
        path = tmp_path / "installer.exe"
        path.write_bytes(b"PEfakeexe")
        assert verify_installer(path, None) is True

    def test_matching_hash(self, tmp_path):
        content = b"PEfakeexe"
        path = tmp_path / "installer.exe"
        path.write_bytes(content)
        assert verify_installer(path, hashlib.sha256(content).hexdigest()) is True

    def test_mismatched_hash_is_false(self, tmp_path):
        content = b"PEfakeexe"
        path = tmp_path / "installer.exe"
        path.write_bytes(content)
        assert verify_installer(path, "0" * 64) is False


class TestPickLatestAndSidecarEndToEnd:
    """Verify _pick_latest_release populates sidecar_url and orders prereleases."""

    def test_pick_latest_prefers_final_over_prerelease_regardless_of_order(self):
        releases = [
            {
                "tag_name": "v0.1.2-alpha",
                "published_at": "2026-01-01T00:00:00Z",
                "assets": [{"name": "SpiceGUI.exe", "browser_download_url": "https://github.com/a.exe"}],
            },
            {
                "tag_name": "v0.1.2",
                "published_at": "2026-01-03T00:00:00Z",
                "assets": [{"name": "SpiceGUI.exe", "browser_download_url": "https://github.com/final.exe"}],
            },
            {
                "tag_name": "v0.1.2-beta",
                "published_at": "2026-01-02T00:00:00Z",
                "assets": [{"name": "SpiceGUI.exe", "browser_download_url": "https://github.com/b.exe"}],
            },
        ]
        best = _pick_latest_release(releases)
        assert best is not None
        assert best.tag == "v0.1.2"

    def test_payload_sidecar_rejects_tampered_installer_end_to_end(self):
        payload = json.dumps(
            [
                {
                    "tag_name": "v0.2.0",
                    "published_at": "2026-01-01T00:00:00Z",
                    "assets": [
                        {"name": "SpiceGUI-0.2.0.exe", "browser_download_url": "https://github.com/SpiceGUI-0.2.0.exe"},
                        {
                            "name": "SpiceGUI-0.2.0.exe.sha256",
                            "browser_download_url": "https://github.com/SpiceGUI-0.2.0.exe.sha256",
                        },
                    ],
                }
            ]
        ).encode("utf-8")
        release = _fetch_latest(OWNER, REPO, lambda req: FakeResponse(payload))
        assert release is not None
        assert release.sidecar_url == "https://github.com/SpiceGUI-0.2.0.exe.sha256"

        opener = _FakeInstallerOpener()
        result = download_and_open_installer(
            release,
            downloader=_FakeDownloader(b"tampered-bytes"),
            opener_file=opener,
            hash_fetcher=lambda url: "0" * 64,
        )
        assert result.launched is False
        assert result.hash_mismatch is True
        assert opener.opened is None

    def test_failed_sidecar_fetch_refuses_launch(self):
        opener = _FakeInstallerOpener()
        release = LatestRelease(
            "0.2.0",
            "https://github.com/SpiceGUI.exe",
            sidecar_url="https://github.com/SpiceGUI.exe.sha256",
        )
        result = download_and_open_installer(
            release,
            downloader=_FakeDownloader(b"PEfakeexe"),
            opener_file=opener,
            hash_fetcher=lambda url: None,
        )
        assert result.launched is False
        assert result.hash_unavailable is True
        assert opener.opened is None

    def test_download_installer_separates_download_from_launch(self):
        release = LatestRelease("0.2.0", "https://github.com/SpiceGUI.exe")
        result = download_installer(release, downloader=_FakeDownloader(b"PEfakeexe"))
        assert result.launched is False
        assert result.installer_path is not None
        assert result.installer_path.is_file()
        result.installer_path.unlink(missing_ok=True)


class TestUrlAndRedirectSecurity:
    """Host validation must reject userinfo bypasses, wrong hosts, and unsafe redirects."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/org/repo/releases/download/v1/SpiceGUI.exe",
            "https://objects.githubusercontent.com/github-production-release-asset/x.exe",
            "https://release-assets.githubusercontent.com/github-production-release-asset/x.exe",
        ],
    )
    def test_accepts_allowed_github_hosts(self, url):
        _validate_installer_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "http://github.com/org/repo/SpiceGUI.exe",
            "https://github.com:x@evil.example/x.exe",
            "https://user@github.com/x.exe",
            "https://release-assets.github.com/x.exe",
            "https://evil.example/SpiceGUI.exe",
            "file:///C:/temp/SpiceGUI.exe",
        ],
    )
    def test_rejects_disallowed_or_bypass_urls(self, url):
        with pytest.raises(ValueError):
            _validate_installer_url(url)

    def test_download_rejects_redirect_to_untrusted_host(self, monkeypatch, tmp_path):
        import services.update_checker as uc

        monkeypatch.setattr(
            uc,
            "_HTTP_OPENER",
            _fake_opener(b"evil-exe", url="https://evil.example/payload.exe"),
        )
        dest = tmp_path / "out.exe"
        with pytest.raises(ValueError):
            uc._download_to("https://github.com/org/repo/releases/download/v1/SpiceGUI.exe", dest)
        assert not dest.exists() or dest.read_bytes() == b""

    def test_fetch_sha256_rejects_redirect_to_untrusted_host(self, monkeypatch):
        import services.update_checker as uc

        monkeypatch.setattr(
            uc,
            "_HTTP_OPENER",
            _fake_opener(b"abcd  SpiceGUI.exe\n", url="https://evil.example/x.sha256"),
        )
        assert uc._fetch_sha256("https://github.com/org/repo/releases/download/v1/SpiceGUI.exe.sha256") is None
