"""Updates from SpeTte's GitHub releases: finding a newer version, downloading it safely and installing it.

Only this repository's releases are used. A download must come from GitHub over HTTPS and match the exact size and
SHA-256 digest that GitHub's API gives for the file, otherwise it is refused. How an update is installed depends on
how SpeTte was installed:

- Windows installer: the new installer runs silently over the old program and starts SpeTte again.
- Linux AppImage: the AppImage file is replaced and started again.
- Portable folders (Windows zip, Linux tar.gz) and source checkouts cannot replace themselves safely while they
  run: they are told about the new version and get its download page.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from spette.logger import get_logger
from spette.version import __version__

logger = get_logger("updater")

REPO = "irattarto/SpeTte"
API_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=30"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
DOWNLOAD_HOSTS = frozenset({"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"})
WINDOWS_INSTALLER = "SpeTte-Setup-x64.exe"
LINUX_APPIMAGE = "SpeTte-x86_64.AppImage"
MAX_DOWNLOAD = 1024 ** 3               # no SpeTte release is anywhere near 1 GB
CHANNELS = ("stable", "beta")
KINDS = ("installer", "appimage", "portable", "source")
_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?$")
_DIGEST = re.compile(r"^sha256:([0-9a-f]{64})$")


class UpdateError(Exception):
    """An error whose text can be shown to the user as is."""


# ---------------------------------------------------------------- versions
def parse_version(text: str) -> Optional[Tuple[int, int, int, int, int]]:
    """'v0.6.0-beta.2' -> (0, 6, 0, 0, 2); '0.6.0' -> (0, 6, 0, 1, 0): a release comes after all its betas.
    None for anything else (such as test-build-12)."""
    match = _VERSION.match((text or "").strip())
    if not match:
        return None
    major, minor, patch, beta = match.groups()
    return int(major), int(minor), int(patch), 0 if beta else 1, int(beta or 0)


def is_beta(text: str) -> bool:
    version = parse_version(text)
    return bool(version and version[3] == 0)


@dataclass
class Asset:
    name: str
    url: str
    size: int
    digest: str                         # "sha256:<hex>" as GitHub gives it ("" when GitHub gave none)


@dataclass
class Release:
    version: str                        # "0.6.0-beta.2"
    tag: str                            # "v0.6.0-beta.2"
    beta: bool
    notes: str
    page_url: str
    assets: Dict[str, Asset] = field(default_factory=dict)


def pick_release(releases: List[dict], current: str = __version__, channel: str = "stable",
                 skipped: str = "") -> Optional[Release]:
    """The newest release newer than ``current`` that the channel allows (stable: final releases only; beta: betas
    too), leaving out drafts, tags that are not versions and a version the user chose to skip."""
    now = parse_version(current) or (0, 0, 0, 0, 0)
    best, best_version = None, None
    for entry in releases or []:
        tag = str(entry.get("tag_name") or "")
        version = parse_version(tag)
        if entry.get("draft") or version is None or version <= now:
            continue
        beta = bool(entry.get("prerelease")) or version[3] == 0
        if beta and channel != "beta":
            continue
        if skipped and tag.lstrip("v") == skipped.lstrip("v"):
            continue
        if best_version is None or version > best_version:
            best, best_version = entry, version
    if best is None:
        return None
    assets = {}
    for item in best.get("assets") or []:
        try:
            assets[str(item["name"])] = Asset(str(item["name"]), str(item["browser_download_url"]),
                                              int(item.get("size") or 0), str(item.get("digest") or ""))
        except (KeyError, TypeError, ValueError):
            continue
    tag = str(best["tag_name"])
    return Release(tag.lstrip("v"), tag, is_beta(tag) or bool(best.get("prerelease")),
                   str(best.get("body") or "").strip(), str(best.get("html_url") or RELEASES_PAGE), assets)


def _headers() -> dict:
    return {"Accept": "application/vnd.github+json", "User-Agent": f"SpeTte/{__version__}"}


def fetch_releases(timeout: float = 15) -> List[dict]:
    """The repository's releases from GitHub's API (no account needed; 60 requests an hour per address)."""
    import requests
    try:
        response = requests.get(API_URL, headers=_headers(), timeout=timeout)
        if response.status_code == 403 and response.headers.get("X-RateLimit-Remaining") == "0":
            raise UpdateError("GitHub refused to answer right now (too many requests). Try again later.")
        response.raise_for_status()
        data = response.json()
    except UpdateError:
        raise
    except requests.exceptions.RequestException as e:
        raise UpdateError(f"GitHub could not be reached ({type(e).__name__}). Check the internet connection.")
    except ValueError:
        raise UpdateError("GitHub gave an answer SpeTte could not read. Try again later.")
    if not isinstance(data, list):
        raise UpdateError("GitHub gave an answer SpeTte could not read. Try again later.")
    return data


def check(channel: str = "stable", skipped: str = "", current: str = __version__) -> Optional[Release]:
    """A newer release for this channel, or None. Raises UpdateError."""
    return pick_release(fetch_releases(), current, channel, skipped)


# --------------------------------------------------------- this installation
def install_kind() -> str:
    """How this copy was installed: 'installer' (Windows setup), 'appimage', 'portable' (zip, tar.gz) or 'source'."""
    if not getattr(sys, "frozen", False):
        return "source"
    if sys.platform == "win32":
        return "installer" if (Path(sys.executable).parent / "unins000.exe").is_file() else "portable"
    appimage = os.environ.get("APPIMAGE", "")
    return "appimage" if appimage and Path(appimage).is_file() else "portable"


def can_install(kind: str) -> bool:
    return kind in ("installer", "appimage")


def asset_for(release: Release, kind: str) -> Optional[Asset]:
    name = {"installer": WINDOWS_INSTALLER, "appimage": LINUX_APPIMAGE}.get(kind)
    return release.assets.get(name) if name else None


def describe_kind(kind: str) -> str:
    return {
        "installer": "installed with the Windows installer: it can update itself",
        "appimage": "an AppImage: it can update itself",
        "portable": "a portable copy: updates are downloaded from the release page",
        "source": "run from the source code: update it with git",
    }.get(kind, kind)


def updates_dir() -> Path:
    from spette.paths import get_data_dir
    path = get_data_dir() / "updates"
    path.mkdir(parents=True, exist_ok=True)
    return path


def clean_updates_dir() -> None:
    """Downloaded updates are only needed until they are installed; leftovers (a cut-off download, an installer that
    has run) go at the next start."""
    try:
        folder = updates_dir()
        leftovers = list(folder.iterdir())
        appimage = os.environ.get("APPIMAGE", "")
        if appimage:                                         # an AppImage prepared but never installed (Later)
            leftovers.append(_staged_appimage(Path(appimage)))
        for item in leftovers:
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass                    # still in use (the installer that has just started us): next time
    except OSError as e:
        logger.debug(f"Cleaning the updates folder: {type(e).__name__}")


# ------------------------------------------------------------------ download
def _check_url(url: str, first: bool) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in DOWNLOAD_HOSTS:
        raise UpdateError("The update download was sent to an unexpected address and was refused.")
    if first and not url.startswith(DOWNLOAD_PREFIX):
        raise UpdateError("The update is not one of SpeTte's own releases and was refused.")


def download(asset: Asset, folder: Optional[Path] = None, progress: Optional[Callable[[int, int], None]] = None,
             should_stop: Optional[Callable[[], bool]] = None) -> Path:
    """Download a release file and check its size and SHA-256 digest. Returns the file; raises UpdateError."""
    import requests
    match = _DIGEST.match(asset.digest or "")
    if not match:
        raise UpdateError("GitHub gave no checksum for this update, so it cannot be checked and is not installed.")
    if not 0 < asset.size <= MAX_DOWNLOAD:
        raise UpdateError("The update has an unexpected size and was refused.")
    if Path(asset.name).name != asset.name:
        raise UpdateError("The update has an unexpected file name and was refused.")
    _check_url(asset.url, first=True)
    folder = folder or updates_dir()
    target = folder / asset.name
    partial = folder / (asset.name + ".part")
    digest, done = hashlib.sha256(), 0
    try:
        with requests.get(asset.url, headers=_headers(), stream=True, timeout=60) as response:
            for hop in list(response.history) + [response]:     # every redirect stays on GitHub
                _check_url(hop.url, first=False)
            response.raise_for_status()
            with open(partial, "wb") as out:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if should_stop and should_stop():
                        raise UpdateError("The update download was cancelled.")
                    done += len(chunk)
                    if done > asset.size:
                        raise UpdateError("The update download is larger than expected and was stopped.")
                    out.write(chunk)
                    digest.update(chunk)
                    if progress:
                        progress(done, asset.size)
        if done != asset.size:
            raise UpdateError("The update download was cut off. Try again.")
        if digest.hexdigest() != match.group(1):
            raise UpdateError("The downloaded update failed its checksum and was discarded.")
        os.replace(partial, target)
    except requests.exceptions.RequestException as e:
        raise UpdateError(f"The update could not be downloaded ({type(e).__name__}). Check the internet connection.")
    except OSError as e:
        raise UpdateError(f"The update could not be saved ({type(e).__name__}).")
    finally:
        partial.unlink(missing_ok=True)
    return target


# ------------------------------------------------------------------- install
def _child_environment(extra: Optional[dict] = None) -> dict:
    """The environment for the new SpeTte: without this bundle's library paths and AppImage variables, and with
    PyInstaller told that the new program is independent of this one."""
    from spette.envutil import clean_environment
    env = clean_environment({"PYINSTALLER_RESET_ENVIRONMENT": "1", **(extra or {})})
    for name in ("APPIMAGE", "APPDIR", "ARGV0", "OWD"):
        env.pop(name, None)
    return env


SETUP_ARGS = ("/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", "/RESTARTAPP=1")


def _staged_appimage(current: Path) -> Path:
    return current.with_name(current.name + ".new")        # same folder: the final rename is instant and atomic


def prepare(path: Path, kind: str) -> Path:
    """The slow part of installing, done right after the download (off the window's thread), so that the restart
    itself is instant: an AppImage is copied next to the running one. Returns the file to install."""
    path = Path(path)
    if kind != "appimage":
        return path
    current = Path(os.environ.get("APPIMAGE", ""))
    if not current.is_file():
        raise UpdateError("The running AppImage was not found, so it cannot be replaced.")
    staged = _staged_appimage(current)
    try:
        shutil.copyfile(path, staged)
        staged.chmod(0o755)
    except OSError as e:
        staged.unlink(missing_ok=True)
        raise UpdateError(f"SpeTte cannot write into the folder of {current.name} ({type(e).__name__}). Download "
                          "the new version from the release page instead.")
    path.unlink(missing_ok=True)                            # the copy in the data folder is no longer needed
    return staged


def discard(path) -> None:
    """An update that will not be installed now (Later): its file goes."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as e:
        logger.debug(f"Could not delete an update that was not installed: {type(e).__name__}")


def install(path: Path, kind: str) -> None:
    """Start installing the prepared file. The caller quits SpeTte right after; the new version starts by itself.
    Raises UpdateError."""
    if kind == "installer":
        _install_windows(Path(path))
    elif kind == "appimage":
        _install_appimage(Path(path))
    else:
        raise UpdateError("This copy of SpeTte cannot update itself. Download the new version from the release page.")


def windows_update_command(installer: Path, pid: int) -> Tuple[List[str], dict]:
    """The command that installs an update on Windows: PowerShell waits until this SpeTte (``pid``) has quit, then
    runs the setup silently (it starts SpeTte again, /RESTARTAPP=1). Without the wait the setup could find the old
    program still running. The paths go through the environment, never into the command text, so no character in
    them (a space, an apostrophe) can break it. Returns (arguments, extra environment)."""
    setup_args = ",".join(f"'{a}'" for a in SETUP_ARGS)
    script = ("$ErrorActionPreference = 'SilentlyContinue'; "
              "Wait-Process -Id ([int]$env:SPETTE_OLD_PID) -Timeout 120; "
              f"Start-Process -FilePath $env:SPETTE_SETUP -ArgumentList {setup_args}")
    return (["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
            {"SPETTE_OLD_PID": str(int(pid)), "SPETTE_SETUP": str(installer)})


def _install_windows(installer: Path) -> None:
    """The setup runs silently over the old program (the same folder, no administrator rights) once SpeTte has quit,
    and starts the new one (see packaging/windows/installer.iss)."""
    args, extra = windows_update_command(installer, os.getpid())
    try:
        subprocess.Popen(args, env=_child_environment(extra), close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return
    except OSError as e:                                     # no PowerShell (very rare): the setup closes SpeTte
        logger.warning(f"PowerShell could not be started ({type(e).__name__}); running the setup directly")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen([str(installer), *SETUP_ARGS], env=_child_environment(), creationflags=flags,
                         close_fds=True)
    except OSError as e:
        raise UpdateError(f"The installer could not be started ({type(e).__name__}).")


def _install_appimage(staged: Path) -> None:
    """The running AppImage file is replaced by the prepared one (Linux allows that; the running copy keeps its old
    file) and the new one is started; it waits until this one has quit (SPETTE_WAIT_PID) before it takes over."""
    current = Path(os.environ.get("APPIMAGE", ""))
    if not current.is_file():
        raise UpdateError("The running AppImage was not found, so it cannot be replaced.")
    if staged != _staged_appimage(current):
        staged = prepare(staged, "appimage")
    try:
        os.replace(staged, current)
    except OSError as e:
        staged.unlink(missing_ok=True)
        raise UpdateError(f"SpeTte cannot replace {current.name} in its folder ({type(e).__name__}). Download the "
                          "new version from the release page instead.")
    try:
        subprocess.Popen([str(current)], env=_child_environment({"SPETTE_WAIT_PID": str(os.getpid())}),
                         start_new_session=True, close_fds=True, cwd=str(current.parent))
    except OSError as e:
        raise UpdateError(f"The new version is in place but could not be started ({type(e).__name__}). "
                          "Start SpeTte again.")
