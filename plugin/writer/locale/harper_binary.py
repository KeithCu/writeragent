# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Harper-ls binary resolution, download, and install into the user profile."""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import shutil
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from collections.abc import Callable

from plugin.contrib.pooch import HTTPDownloader, Untar, Unzip, retrieve
from plugin.framework.config import atomic_write_text
from plugin.framework.constants import USER_AGENT
from plugin.framework.errors import best_effort
from plugin.framework.i18n import _

log = logging.getLogger("writeragent.grammar")


def _fail(msg: str) -> NoReturn:
    log.error("[harper] %s", msg)
    raise RuntimeError(msg)


_HARPER_RELEASES_API = "https://api.github.com/repos/Automattic/harper/releases/latest"
_DOWNLOAD_MAX_BYTES = 20 * 1024 * 1024
_DOWNLOAD_TIMEOUT_SEC = 120
_RELEASE_CHECK_INTERVAL_SEC = 7 * 24 * 3600
# Two days covers morning-to-morning starts on a firewalled network; 24 h would be a coin toss for daily use.
_RELEASE_FAILURE_BACKOFF_SEC = 2 * 24 * 3600
_RELEASE_CACHE_FILENAME = "harper-ls.release.json"


def emit_progress(heartbeat_fn: Callable[[dict[str, str]], None] | None, message: str) -> None:
    if heartbeat_fn is not None:
        heartbeat_fn({"message": message})


@dataclass(frozen=True)
class HarperReleaseAsset:
    version: str
    asset_name: str
    download_url: str
    sha256: str


def _resolve_harper_asset(system: str, machine: str) -> str:
    is_arm = "arm" in machine or "aarch64" in machine
    if system == "linux":
        return "harper-ls-aarch64-unknown-linux-gnu.tar.gz" if is_arm else "harper-ls-x86_64-unknown-linux-gnu.tar.gz"
    if system == "darwin":
        return "harper-ls-aarch64-apple-darwin.tar.gz" if is_arm else "harper-ls-x86_64-apple-darwin.tar.gz"
    if system == "windows":
        return "harper-ls-x86_64-pc-windows-msvc.zip"
    _fail(f"Unsupported OS: {system}")


def _pick_harper_member(paths: list[str]) -> str:
    for path in paths:
        normalized = path.replace("\\", "/")
        if normalized.endswith("harper-ls.exe") or normalized.endswith("/harper-ls") or normalized == "harper-ls":
            return path
    _fail("harper-ls file not found inside archive")


def _parse_github_digest(digest: str | None) -> str:
    if not digest or not digest.startswith("sha256:"):
        _fail("Harper release asset is missing a sha256 digest")
    return digest.removeprefix("sha256:")


def _github_api_request(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        # 1 MB is enough for the current latest-release JSON; raise or read fully if truncated.
        body = response.read(1024 * 1024)
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        _fail("Unexpected Harper releases API response")
    return payload


def _parse_timestamp(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    ts = float(value)
    return ts if math.isfinite(ts) else None


def _read_release_cache(harper_dir: Path) -> dict[str, Any] | None:
    path = harper_dir / _RELEASE_CACHE_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_persisted_release(harper_dir: Path, asset_name: str) -> HarperReleaseAsset | None:
    data = _read_release_cache(harper_dir)
    if data is None or data.get("asset_name") != asset_name:
        return None
    checked_at = _parse_timestamp(data.get("checked_at"))
    version = data.get("version")
    download_url = data.get("download_url")
    sha256 = data.get("sha256")
    # Malformed or partial cache entries are treated as a miss.
    if checked_at is None:
        return None
    if not isinstance(version, str) or not version.strip():
        return None
    if not isinstance(download_url, str) or not download_url.strip():
        return None
    if not isinstance(sha256, str):
        return None
    if (time.time() - checked_at) >= _RELEASE_CHECK_INTERVAL_SEC:
        return None
    return HarperReleaseAsset(version=version, asset_name=asset_name, download_url=download_url, sha256=sha256)


def _is_release_check_in_backoff(harper_dir: Path) -> bool:
    """Return True when a recent release-check failure is still within the retry backoff window.

    Rejects future timestamps (``elapsed < 0``) so a clock rollback cannot suppress release checks.
    """
    data = _read_release_cache(harper_dir)
    if data is None:
        return False
    last_failed_at = _parse_timestamp(data.get("last_failed_at"))
    if last_failed_at is None:
        return False
    elapsed = time.time() - last_failed_at
    return 0 <= elapsed < _RELEASE_FAILURE_BACKOFF_SEC


def _write_persisted_release(harper_dir: Path, release: HarperReleaseAsset) -> None:
    harper_dir.mkdir(parents=True, exist_ok=True)
    payload = {"checked_at": time.time(), "version": release.version, "asset_name": release.asset_name, "download_url": release.download_url, "sha256": release.sha256}
    atomic_write_text(str(harper_dir / _RELEASE_CACHE_FILENAME), json.dumps(payload))


def _record_release_check_failure(harper_dir: Path) -> None:
    """Record ``last_failed_at`` in the release cache while preserving any existing fields."""

    def _write() -> None:
        payload = _read_release_cache(harper_dir) or {}
        payload["last_failed_at"] = time.time()
        harper_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(str(harper_dir / _RELEASE_CACHE_FILENAME), json.dumps(payload))

    best_effort(_write, "[harper] release failure timestamp write failed")


def _request_latest_release_asset(asset_name: str) -> HarperReleaseAsset:
    try:
        release = _github_api_request(_HARPER_RELEASES_API)
    except Exception as e:
        log.exception("[harper] GitHub releases API request failed")
        raise RuntimeError(f"Harper releases API request failed: {e}") from e
    tag_name = str(release.get("tag_name") or "").strip()
    if not tag_name:
        _fail("Harper releases API returned no tag_name")
    version = tag_name.lstrip("vV")

    assets = release.get("assets")
    if not isinstance(assets, list):
        _fail("Harper releases API returned no assets")

    for asset in assets:
        if not isinstance(asset, dict) or asset.get("name") != asset_name:
            continue
        download_url = str(asset.get("browser_download_url") or "").strip()
        if not download_url:
            _fail(f"Harper asset {asset_name} has no download URL")
        return HarperReleaseAsset(version=version, asset_name=asset_name, download_url=download_url, sha256=_parse_github_digest(asset.get("digest")))

    _fail(f"Harper asset {asset_name} not found in latest release {tag_name}")


def _fetch_latest_release_asset(harper_dir: Path, *, heartbeat_fn: Callable[[dict[str, str]], None] | None = None) -> HarperReleaseAsset:
    """Resolve the latest harper-ls asset for this platform (checked at most once per week)."""
    asset_name = _resolve_harper_asset(platform.system().lower(), platform.machine().lower())

    persisted = _read_persisted_release(harper_dir, asset_name)
    if persisted is not None:
        return persisted

    emit_progress(heartbeat_fn, _("Checking Harper release…"))
    try:
        info = _request_latest_release_asset(asset_name)
    except Exception:
        _record_release_check_failure(harper_dir)
        raise
    _write_persisted_release(harper_dir, info)
    return info


def _read_installed_version(harper_dir: Path) -> str | None:
    sidecar = harper_dir / "harper-ls.version"
    if not sidecar.is_file():
        return None
    try:
        version = sidecar.read_text(encoding="utf-8").strip()
        return version or None
    except (OSError, UnicodeDecodeError):
        return None


def _download_harper_binary(dest_path: Path, release: HarperReleaseAsset, *, heartbeat_fn: Callable[[dict[str, str]], None] | None = None) -> None:
    """Download harper-ls via vendored Pooch retrieve (hash verify, retry, archive extract)."""
    log.info("[harper] Downloading v%s binary (%s) from %s", release.version, release.asset_name, release.download_url)
    emit_progress(heartbeat_fn, _("Downloading harper-ls v{version}…").format(version=release.version))

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    # Extract under TemporaryDirectory so the ~50MB binary is not left twice under harper/.
    is_tarball = release.asset_name.endswith((".tar.gz", ".tgz"))
    extract_suffix = ".untar" if is_tarball else ".unzip"
    downloader = HTTPDownloader(headers={"User-Agent": USER_AGENT}, timeout=_DOWNLOAD_TIMEOUT_SEC, max_bytes=_DOWNLOAD_MAX_BYTES)
    tmp_binary = dest_path.parent / f".{dest_path.name}.download"

    try:
        with tempfile.TemporaryDirectory(prefix="writeragent-harper-") as tmp_dir:
            archive_path = Path(tmp_dir) / release.asset_name
            extract_root = Path(tmp_dir) / f"{release.asset_name}{extract_suffix}"
            processor = Untar(extract_dir=str(extract_root)) if is_tarball else Unzip(extract_dir=str(extract_root))
            retrieve(
                url=release.download_url,
                known_hash=f"sha256:{release.sha256}",
                path=tmp_dir,
                fname=release.asset_name,
                processor=None,
                downloader=downloader,
                retry_if_failed=2,
            )
            emit_progress(heartbeat_fn, _("Extracting harper-ls…"))
            extracted = processor(str(archive_path), "download", None)
            if not isinstance(extracted, list):
                raise RuntimeError("Harper archive extraction did not return file paths")
            source = Path(_pick_harper_member(extracted))
            shutil.copy2(source, tmp_binary)
            os.chmod(tmp_binary, 0o755)  # nosec B103  # nosemgrep: insecure-file-permissions
            # Temp lives beside dest so os.replace is an atomic same-fs swap;
            # a cross-device move would copy over (truncate) a running harper-ls.
            os.replace(tmp_binary, dest_path)
            atomic_write_text(str(dest_path.parent / "harper-ls.version"), release.version)
            log.info("[harper] Binary v%s installed at %s", release.version, dest_path)
    except Exception as e:
        log.exception("[harper] Failed to download and extract binary")
        raise RuntimeError(f"Failed to auto-download Harper binary: {e}") from e
    finally:
        best_effort(lambda: tmp_binary.unlink(missing_ok=True), "[harper] temp binary unlink failed")


def get_harper_binary(user_config_dir: str, *, heartbeat_fn: Callable[[dict[str, str]], None] | None = None) -> str:
    """Resolve path to harper-ls binary, auto-downloading if missing or outdated."""
    emit_progress(heartbeat_fn, _("Resolving harper-ls binary…"))
    sys_path = shutil.which("harper-ls")
    if sys_path:
        emit_progress(heartbeat_fn, _("Using system harper-ls"))
        return sys_path

    harper_dir = Path(user_config_dir) / "harper"
    suffix = ".exe" if os.name == "nt" else ""
    binary_path = harper_dir / f"harper-ls{suffix}"
    installed = _read_installed_version(harper_dir)
    installed_label = f"v{installed}" if installed else binary_path.name

    def _use_installed() -> str:
        if installed:
            emit_progress(heartbeat_fn, _("Using installed harper-ls v{version}").format(version=installed))
        return str(binary_path)

    # A network that drops packets holds the release check for its full timeout,
    # and Harper does not start until it returns. After a failure, start the
    # installed binary without checking. With no binary installed there is
    # nothing to start, so always try.
    if binary_path.is_file() and _is_release_check_in_backoff(harper_dir):
        log.info("[harper] Skipping release check during failure backoff; using installed %s", installed_label)
        return _use_installed()

    try:
        release = _fetch_latest_release_asset(harper_dir, heartbeat_fn=heartbeat_fn)
    except Exception as e:
        if binary_path.is_file():
            log.warning("[harper] Release check failed; continuing with installed %s: %s", installed_label, e)
            return _use_installed()
        raise

    if not binary_path.exists() or installed != release.version:
        try:
            _download_harper_binary(binary_path, release, heartbeat_fn=heartbeat_fn)
        except Exception as e:
            if binary_path.exists() and installed:
                log.warning("[harper] Update to v%s failed; continuing with installed v%s: %s", release.version, installed, e)
            else:
                raise
    elif installed:
        emit_progress(heartbeat_fn, _("Using installed harper-ls v{version}").format(version=installed))

    return str(binary_path)
