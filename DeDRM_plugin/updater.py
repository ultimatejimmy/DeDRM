#!/usr/bin/env python3
# -*- coding: utf-8 -*-

__license__ = 'GPL v3'

# Self-updater for the DeDRM plugin.
#
# calibre's built-in plugin updater only knows about plugins listed in its
# central index, so this plugin checks its own GitHub releases instead.
#
# Security notes:
#  - Only talks to api.github.com / github.com over HTTPS (certificate verified).
#  - Nothing is ever installed without explicit confirmation from the user.
#  - If GitHub publishes a SHA-256 digest for the release asset, the download
#    is verified against it before installing.

import os, sys, io, json, time, hashlib, traceback, threading
import zipfile

#@@CALIBRE_COMPAT_CODE@@

try:
    from urllib.request import Request, urlopen
except ImportError:  # Python 2
    from urllib2 import Request, urlopen

try:
    from calibre.utils.config import JSONConfig
except Exception:
    JSONConfig = None

REPO = "ultimatejimmy/DeDRM"
API_URL = "https://api.github.com/repos/{0}/releases/latest".format(REPO)
RELEASES_URL = "https://github.com/{0}/releases".format(REPO)
CHECK_INTERVAL = 24 * 60 * 60   # seconds between automatic checks
TIMEOUT = 20                    # seconds
MAX_DOWNLOAD = 50 * 1024 * 1024
ALLOWED_HOSTS = ("https://github.com/", "https://api.github.com/",
                 "https://objects.githubusercontent.com/",
                 "https://release-assets.githubusercontent.com/")
OUTER_ZIP_PREFIX = "DeDRM_tools"
INNER_ZIP = "DeDRM_plugin.zip"


class UpdateError(Exception):
    pass


def parse_version(text):
    """'v26.12.4' -> (26, 12, 4). Returns None if it isn't a plain dotted number."""
    text = (text or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    try:
        return tuple(int(x) for x in text.split("."))
    except ValueError:
        return None


def version_string(vtuple):
    return ".".join(str(x) for x in vtuple)


def _state():
    # Kept in its own file so we never touch (or risk corrupting) the key prefs.
    if JSONConfig is None:
        return {}
    cfg = JSONConfig(os.path.join("plugins", "dedrm_updater.json"))
    cfg.defaults["auto_check"] = True
    cfg.defaults["last_check"] = 0
    cfg.defaults["latest"] = ""
    return cfg


def get_auto_check():
    try:
        return bool(_state()["auto_check"])
    except Exception:
        return False


def set_auto_check(value):
    try:
        cfg = _state()
        cfg["auto_check"] = bool(value)
    except Exception:
        traceback.print_exc()


def _check_url(url):
    if not url.startswith(ALLOWED_HOSTS):
        raise UpdateError("Refusing to contact unexpected URL: " + url)


def _fetch(url, accept, maxbytes):
    _check_url(url)
    req = Request(url, headers={"Accept": accept, "User-Agent": "DeDRM-plugin-updater"})
    resp = urlopen(req, timeout=TIMEOUT)
    try:
        _check_url(resp.geturl())  # after redirects
        data = resp.read(maxbytes + 1)
    finally:
        resp.close()
    if len(data) > maxbytes:
        raise UpdateError("Download is unexpectedly large")
    return data


def check_for_update(current_version):
    """
    Returns None if up to date, otherwise a dict:
      {"version": (y, m, d), "tag": str, "url": asset url, "sha256": hex or None,
       "notes": str, "page": release page url}
    Raises UpdateError / network exceptions on failure.
    """
    release = json.loads(_fetch(API_URL, "application/vnd.github+json", 2 * 1024 * 1024).decode("utf-8"))
    if release.get("draft") or release.get("prerelease"):
        return None
    tag = release.get("tag_name", "")
    latest = parse_version(tag)
    if latest is None:
        raise UpdateError("Unrecognised release tag: " + repr(tag))
    if latest <= tuple(current_version):
        return None
    # Prefer the plain plugin zip; fall back to the bundle that contains it.
    asset = None
    assets = release.get("assets", [])
    for a in assets:
        if a.get("name") == INNER_ZIP:
            asset = a
            break
    if asset is None:
        for a in assets:
            name = a.get("name", "")
            if name.startswith(OUTER_ZIP_PREFIX) and name.endswith(".zip"):
                asset = a
                break
    if asset is None:
        raise UpdateError("Release {0} has no plugin download attached".format(tag))
    digest = asset.get("digest") or ""
    sha = digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else None
    return {
        "version": latest,
        "tag": tag,
        "url": asset["browser_download_url"],
        "sha256": sha,
        "notes": release.get("body") or "",
        "page": release.get("html_url") or RELEASES_URL,
    }


def download_plugin(info, dest_dir=None):
    """
    Downloads and verifies the release, extracts DeDRM_plugin.zip and returns the
    path of that file (to be passed to calibre's add_plugin()).
    """
    data = _fetch(info["url"], "application/octet-stream", MAX_DOWNLOAD)
    if info.get("sha256"):
        if hashlib.sha256(data).hexdigest() != info["sha256"]:
            raise UpdateError("Checksum mismatch - the download was NOT installed.")
    else:
        # No published digest: at least make sure it is the zip layout we expect.
        print("DeDRM updater: release has no published SHA-256 digest; skipping checksum verification.")
    try:
        outer = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipfile:
        raise UpdateError("Downloaded file is not a valid zip archive")
    if "__init__.py" in outer.namelist():
        inner = data    # the plain plugin zip
    elif INNER_ZIP in outer.namelist():
        inner = outer.read(INNER_ZIP)    # the release bundle
    else:
        raise UpdateError("Release archive does not contain " + INNER_ZIP)
    try:
        zf = zipfile.ZipFile(io.BytesIO(inner))
        if "__init__.py" not in zf.namelist() or "plugin-import-name-dedrm.txt" not in zf.namelist():
            raise UpdateError("Plugin archive looks wrong - not installing.")
    except zipfile.BadZipfile:
        raise UpdateError("Plugin archive is not a valid zip file")

    try:
        from calibre.ptempfile import PersistentTemporaryFile
        pt = PersistentTemporaryFile(".zip", "dedrm_update_")
        pt.write(inner)
        pt.close()
        return pt.name
    except ImportError:
        import tempfile
        fd, path = tempfile.mkstemp(".zip", "dedrm_update_", dest_dir)
        with os.fdopen(fd, "wb") as f:
            f.write(inner)
        return path


def install_plugin(zip_path):
    """Install via calibre's own plugin machinery. A calibre restart is required afterwards."""
    from calibre.customize.ui import add_plugin
    return add_plugin(zip_path)


# --- Background check (called when calibre starts) --------------------------------

def background_check(current_version):
    """
    Starts a daemon thread that checks at most once per CHECK_INTERVAL and stores the
    result, so the config dialog can show a notice. Never raises, never blocks, never
    shows UI.
    """
    def run():
        try:
            cfg = _state()
            if not cfg["auto_check"]:
                return
            if time.time() - cfg["last_check"] < CHECK_INTERVAL:
                return
            info = check_for_update(current_version)
            cfg["last_check"] = time.time()
            cfg["latest"] = version_string(info["version"]) if info else ""
        except Exception:
            # Offline, rate limited, etc. Try again next start.
            pass

    try:
        t = threading.Thread(target=run, name="DeDRM-update-check")
        t.daemon = True
        t.start()
    except Exception:
        pass


def pending_update(current_version):
    """Version string found by the last background check if newer than current, else None."""
    try:
        latest = parse_version(_state()["latest"])
        if latest and latest > tuple(current_version):
            return version_string(latest)
    except Exception:
        pass
    return None
