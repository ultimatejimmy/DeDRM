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
CHECK_INTERVAL = 15 * 60        # minimum seconds between automatic checks (don't hammer GitHub on rapid restarts)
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
    cfg.defaults["notified"] = ""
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


# --- Interactive update (runs in the GUI thread) ---------------------------------

def interactive_update(parent, current_version, silent_if_current=False):
    """
    Check, ask, download, install - with calibre dialogs. Must be called from the GUI thread.
    """
    from calibre.gui2 import error_dialog, question_dialog, info_dialog
    try:
        from qt.core import QApplication, Qt
    except ImportError:
        from PyQt5.Qt import QApplication, Qt

    current_str = version_string(current_version)

    try:
        wait_cursor = Qt.CursorShape.WaitCursor    # Qt6 / PyQt6
    except AttributeError:
        wait_cursor = Qt.WaitCursor                # PyQt5

    def busy(func, *args):
        QApplication.setOverrideCursor(wait_cursor)
        try:
            return func(*args)
        finally:
            QApplication.restoreOverrideCursor()

    try:
        info = busy(check_for_update, current_version)
    except Exception as e:
        _log_exc("update check failed:")
        if not silent_if_current:
            error_dialog(parent, "Update check failed", "Could not check for updates. Are you online?",
                         det_msg=str(e), show=True)
        return False

    if info is None:
        _log("no update available")
        if not silent_if_current:
            info_dialog(parent, "No update available",
                        "You already have the latest version ({0}).".format(current_str), show=True)
        return False

    msg = ("Version {0} is available (you have {1}).\n\n"
           "Install it now? calibre must be restarted afterwards.").format(version_string(info["version"]), current_str)
    if not question_dialog(parent, "DeDRM update available", msg, det_msg=info["notes"]):
        return False

    try:
        path = busy(download_plugin, info)
        busy(install_plugin, path)
    except Exception as e:
        _log_exc("update install failed:")
        error_dialog(parent, "Update failed",
                     "The update could not be installed. You can download it manually from {0}".format(RELEASES_URL),
                     det_msg=str(e), show=True)
        return False
    msg = "DeDRM {0} was installed. calibre must be restarted to start using it.".format(version_string(info["version"]))
    try:
        restart = question_dialog(parent, "Update installed", msg + "\n\nRestart calibre now?",
                                  yes_text="&Restart calibre now", no_text="&Later")
    except TypeError:   # older calibre without custom button text
        restart = question_dialog(parent, "Update installed", msg + "\n\nRestart calibre now?")
    if restart:
        try:
            from calibre.gui2.ui import get_gui
            gui = get_gui()
            if gui is None:
                raise RuntimeError("calibre window not found")
            gui.quit(restart=True)
        except Exception:
            traceback.print_exc()
            info_dialog(parent, "Restart manually", "Please restart calibre manually.", show=True)
    return True


# --- Start-up check and notification ----------------------------------------------

_notifier = None   # keeps the Qt object alive


def log_path():
    try:
        from calibre.utils.config import config_dir
        return os.path.join(config_dir, "plugins", "dedrm_updater.log")
    except Exception:
        return None


def _log(msg):
    # Goes to calibre's debug output and to <calibre config>/plugins/dedrm_updater.log
    line = "{0}  {1}".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print("DeDRM updater: " + line)
    path = log_path()
    if not path:
        return
    try:
        old = ""
        if os.path.exists(path) and os.path.getsize(path) < 20000:
            with io.open(path, "r", encoding="utf-8", errors="replace") as f:
                old = f.read()
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(old + line + "\n")
    except Exception:
        pass


def _log_exc(msg):
    _log(msg + "\n" + traceback.format_exc())


def read_log():
    path = log_path()
    try:
        with io.open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return "(no log yet)"


def _make_notifier_class():
    try:
        from qt.core import QObject, pyqtSignal, pyqtSlot, QTimer
    except ImportError:
        from PyQt5.Qt import QObject, pyqtSignal, pyqtSlot, QTimer

    class Notifier(QObject):
        fire = pyqtSignal(str)

        def __init__(self, current_version):
            QObject.__init__(self)
            self.current_version = current_version
            self.fire.connect(self.show)

        @pyqtSlot(str)
        def show(self, latest):
            # Runs in the GUI thread.
            try:
                from calibre.gui2.ui import get_gui
                gui = get_gui()
                if gui is None or not gui.isVisible():
                    QTimer.singleShot(3000, lambda: self.show(latest))
                    return
                _state()["notified"] = latest    # ask only once per new version
                try:
                    gui.status_bar.show_message("DeDRM {0} is available.".format(latest), 15000)
                except Exception:
                    pass
                interactive_update(gui, self.current_version, silent_if_current=True)
            except Exception:
                _log_exc("showing the notification failed:")

    return Notifier


def _wait_for_gui(timeout=600):
    """Waits (in the background thread) until calibre's main window exists. Returns the QApplication or None."""
    try:
        from qt.core import QApplication
    except ImportError:
        from PyQt5.Qt import QApplication
    deadline = time.time() + timeout
    while time.time() < deadline:
        app = QApplication.instance()
        if app is not None:
            try:
                from calibre.gui2.ui import get_gui
                if get_gui() is not None:
                    return app
            except Exception:
                pass
        time.sleep(2)
    return None


def _notify_gui(current_version, latest):
    global _notifier
    app = _wait_for_gui()
    if app is None:     # not the calibre GUI (command line, worker process, ...)
        _log("no calibre window appeared, not notifying")
        return
    _log("calibre window is up, showing notification")
    time.sleep(5)       # let the main window finish appearing
    _notifier = _make_notifier_class()(current_version)
    # Created in this thread; hand it to the GUI thread so its slot runs there.
    _notifier.moveToThread(app.thread())
    _notifier.fire.emit(latest)


def background_check(current_version):
    """
    Starts a daemon thread that checks (at most every CHECK_INTERVAL), stores the result,
    and - if a newer version than the one we already told the user about exists - shows a
    notification once the calibre window is up. Never raises and never blocks start-up.
    """
    def run():
        try:
            _log("start-up check, installed version {0}".format(version_string(current_version)))
            cfg = _state()
            if not cfg["auto_check"]:
                _log("automatic checks are disabled")
                return
            if time.time() - cfg["last_check"] >= CHECK_INTERVAL:
                info = check_for_update(current_version)
                cfg["last_check"] = time.time()
                cfg["latest"] = version_string(info["version"]) if info else ""
                _log("checked GitHub, newer version: {0}".format(cfg["latest"] or "none"))
            else:
                _log("checked recently, using stored result ({0})".format(cfg["latest"] or "up to date"))
            latest = pending_update(current_version)
            if latest and cfg["notified"] != latest:
                _log("waiting for the calibre window to show the notification for {0}".format(latest))
                _notify_gui(current_version, latest)
            elif latest:
                _log("already notified about {0}".format(latest))
        except Exception:
            # Offline, rate limited, etc. Try again next start.
            _log_exc("update check failed:")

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
