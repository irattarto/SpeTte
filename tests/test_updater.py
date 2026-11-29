"""Updates: choosing a release, refusing anything unchecked, installing, and when the window asks."""

import hashlib
import os
import sys
import time
from types import SimpleNamespace

import pytest

from spette import updater
from spette.updater import Asset, Release, UpdateError


def entry(tag, prerelease=None, draft=False, assets=(), body="notes"):
    return {"tag_name": tag, "prerelease": ("beta" in tag) if prerelease is None else prerelease, "draft": draft,
            "body": body, "html_url": f"https://github.com/irattarto/SpeTte/releases/tag/{tag}",
            "assets": [{"name": n, "browser_download_url": updater.DOWNLOAD_PREFIX + f"{tag}/{n}", "size": 10,
                        "digest": "sha256:" + "0" * 64} for n in assets]}


RELEASES = [entry("test-build-40"), entry("v0.7.0-beta.1"), entry("v0.6.1", assets=[updater.WINDOWS_INSTALLER]),
            entry("v0.6.0"), entry("v0.6.0-beta.2"), entry("v0.8.0", draft=True), entry("v0.5.0")]


# ---------------------------------------------------------------- versions
def test_versions_are_ordered_with_betas_before_their_release():
    order = ["0.5.0", "0.6.0-beta.1", "0.6.0-beta.2", "0.6.0-beta.10", "0.6.0", "0.6.1", "0.10.0"]
    parsed = [updater.parse_version(v) for v in order]
    assert parsed == sorted(parsed)
    assert updater.parse_version("v0.6.0-beta.2") == (0, 6, 0, 0, 2)
    assert updater.parse_version("test-build-12") is None and updater.parse_version("0.6") is None
    assert updater.is_beta("v0.6.0-beta.1") and not updater.is_beta("0.6.0")


def test_the_stable_channel_offers_the_newest_release_only():
    release = updater.pick_release(RELEASES, "0.6.0-beta.2", "stable")
    assert release.version == "0.6.1" and release.tag == "v0.6.1" and not release.beta
    assert release.assets[updater.WINDOWS_INSTALLER].size == 10 and release.notes == "notes"


def test_the_beta_channel_offers_betas_too_but_never_drafts_or_test_builds():
    assert updater.pick_release(RELEASES, "0.6.0", "beta").version == "0.7.0-beta.1"
    assert updater.pick_release(RELEASES, "0.7.0-beta.1", "beta") is None       # v0.8.0 is a draft


def test_nothing_older_or_skipped_is_offered():
    assert updater.pick_release(RELEASES, "0.6.1", "stable") is None
    assert updater.pick_release(RELEASES, "0.6.0", "stable", skipped="0.6.1") is None
    assert updater.pick_release(RELEASES, "0.5.0", "stable", skipped="0.6.1").version == "0.6.0"
    assert updater.pick_release([entry("v9.0.0", prerelease=True)], "0.6.0", "stable") is None   # marked beta


def test_github_failures_are_explained(monkeypatch):
    import requests

    def answer(status, data=None, headers=None):
        return SimpleNamespace(status_code=status, headers=headers or {}, json=lambda: data,
                               raise_for_status=lambda: None if status < 400 else
                               (_ for _ in ()).throw(requests.HTTPError(str(status))))
    monkeypatch.setattr(requests, "get", lambda *a, **k: answer(403, headers={"X-RateLimit-Remaining": "0"}))
    with pytest.raises(UpdateError, match="too many requests"):
        updater.fetch_releases()
    monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("x")))
    with pytest.raises(UpdateError, match="could not be reached"):
        updater.fetch_releases()
    monkeypatch.setattr(requests, "get", lambda *a, **k: answer(200, {"message": "odd"}))
    with pytest.raises(UpdateError, match="could not read"):
        updater.fetch_releases()
    monkeypatch.setattr(requests, "get", lambda *a, **k: answer(200, RELEASES))
    assert updater.check("stable", current="0.6.0").version == "0.6.1"


# ---------------------------------------------------------- this installation
@pytest.mark.parametrize("frozen,platform,uninstaller,appimage,kind", [
    (False, "win32", True, False, "source"),
    (True, "win32", True, False, "installer"),
    (True, "win32", False, False, "portable"),
    (True, "linux", False, True, "appimage"),
    (True, "linux", False, False, "portable"),
])
def test_how_this_copy_was_installed(tmp_path, monkeypatch, frozen, platform, uninstaller, appimage, kind):
    exe = tmp_path / "SpeTte.exe"
    exe.write_bytes(b"")
    if uninstaller:
        (tmp_path / "unins000.exe").write_bytes(b"")
    image = tmp_path / "SpeTte.AppImage"
    image.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(updater.sys, "platform", platform)
    if appimage:
        monkeypatch.setenv("APPIMAGE", str(image))
    else:
        monkeypatch.delenv("APPIMAGE", raising=False)
    assert updater.install_kind() == kind
    assert updater.can_install(kind) == (kind in ("installer", "appimage"))


def test_the_right_file_for_each_kind():
    release = Release("0.6.1", "v0.6.1", False, "", "", {
        updater.WINDOWS_INSTALLER: Asset(updater.WINDOWS_INSTALLER, "u", 1, ""),
        updater.LINUX_APPIMAGE: Asset(updater.LINUX_APPIMAGE, "u", 1, "")})
    assert updater.asset_for(release, "installer").name == updater.WINDOWS_INSTALLER
    assert updater.asset_for(release, "appimage").name == updater.LINUX_APPIMAGE
    assert updater.asset_for(release, "portable") is None and updater.asset_for(release, "source") is None


# ------------------------------------------------------------------ download
PAYLOAD = b"new SpeTte " * 1000


def good_asset(**changes):
    values = dict(name=updater.WINDOWS_INSTALLER, url=updater.DOWNLOAD_PREFIX + "v0.6.1/" + updater.WINDOWS_INSTALLER,
                  size=len(PAYLOAD), digest="sha256:" + hashlib.sha256(PAYLOAD).hexdigest())
    values.update(changes)
    return Asset(**values)


class FakeResponse:
    def __init__(self, body=PAYLOAD, final="https://release-assets.githubusercontent.com/x", status=200):
        self.body, self.url, self.status = body, final, status
        self.history = [SimpleNamespace(url=updater.DOWNLOAD_PREFIX + "v0.6.1/x")]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            import requests
            raise requests.HTTPError(str(self.status))

    def iter_content(self, chunk_size):
        for i in range(0, len(self.body), 4096):
            yield self.body[i:i + 4096]


@pytest.fixture
def serve(monkeypatch):
    import requests
    calls = []

    def set_response(response):
        monkeypatch.setattr(requests, "get", lambda url, **kw: calls.append(url) or response)
        return calls
    return set_response


def test_a_good_download_is_checked_and_kept(tmp_path, serve):
    serve(FakeResponse())
    seen = []
    path = updater.download(good_asset(), tmp_path, progress=lambda done, total: seen.append((done, total)))
    assert path.read_bytes() == PAYLOAD and seen[-1] == (len(PAYLOAD), len(PAYLOAD))
    assert list(tmp_path.iterdir()) == [path]                                   # no .part left behind


@pytest.mark.parametrize("asset,response,message", [
    (good_asset(digest="sha256:" + "1" * 64), FakeResponse(), "failed its checksum"),
    (good_asset(digest=""), FakeResponse(), "no checksum"),
    (good_asset(), FakeResponse(body=PAYLOAD + b"x"), "larger than expected"),
    (good_asset(), FakeResponse(body=PAYLOAD[:-5]), "cut off"),
    (good_asset(), FakeResponse(final="https://evil.example.com/x"), "unexpected address"),
    (good_asset(url="https://github.com/someone/else/releases/download/v1/x.exe"), FakeResponse(), "not one of"),
    (good_asset(url="http://github.com/irattarto/SpeTte/releases/download/v1/x.exe"), FakeResponse(), "unexpected"),
    (good_asset(name="../evil.exe"), FakeResponse(), "file name"),
    (good_asset(size=0), FakeResponse(), "unexpected size"),
])
def test_anything_unchecked_is_refused_and_removed(tmp_path, serve, asset, response, message):
    serve(response)
    with pytest.raises(UpdateError, match=message):
        updater.download(asset, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_download_can_be_cancelled(tmp_path, serve):
    serve(FakeResponse())
    with pytest.raises(UpdateError, match="cancelled"):
        updater.download(good_asset(), tmp_path, should_stop=lambda: True)
    assert list(tmp_path.iterdir()) == []


def test_leftover_updates_are_removed_at_start(data_dir):
    folder = updater.updates_dir()
    (folder / "SpeTte-Setup-x64.exe").write_bytes(b"old")
    (folder / "SpeTte-Setup-x64.exe.part").write_bytes(b"cut")
    updater.clean_updates_dir()
    assert list(folder.iterdir()) == []


# ------------------------------------------------------------------- install
def test_the_windows_setup_waits_for_spette_to_quit_and_restarts_it(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(updater.subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
    setup = tmp_path / "it's a folder" / updater.WINDOWS_INSTALLER
    updater.install(setup, "installer")
    args, kw = started[0]
    assert args[0] == "powershell.exe" and "Wait-Process" in args[-1] and "Start-Process" in args[-1]
    assert str(setup) not in " ".join(args)                          # paths only through the environment
    assert kw["env"]["SPETTE_SETUP"] == str(setup) and kw["env"]["SPETTE_OLD_PID"] == str(os.getpid())
    assert all(f"'{flag}'" in args[-1] for flag in updater.SETUP_ARGS)
    assert kw["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"          # the new SpeTte is not this one's child


def test_without_powershell_the_setup_runs_directly(tmp_path, monkeypatch):
    started = []

    def popen(args, **kw):
        if args[0] == "powershell.exe":
            raise FileNotFoundError("no powershell")
        started.append(args)
    monkeypatch.setattr(updater.subprocess, "Popen", popen)
    setup = tmp_path / updater.WINDOWS_INSTALLER
    updater.install(setup, "installer")
    assert started == [[str(setup), *updater.SETUP_ARGS]]


@pytest.fixture
def appimage(tmp_path, monkeypatch):
    current = tmp_path / "SpeTte-x86_64.AppImage"
    current.write_bytes(b"old")
    download = tmp_path / "data" / "SpeTte-x86_64.AppImage"
    download.parent.mkdir()
    download.write_bytes(b"new")
    monkeypatch.setenv("APPIMAGE", str(current))
    monkeypatch.setenv("APPDIR", "/tmp/.mount_x")
    return current, download


def test_the_appimage_is_prepared_beside_the_old_one_then_replaced_and_started(appimage, monkeypatch):
    current, download = appimage
    started = []
    monkeypatch.setattr(updater.subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
    staged = updater.prepare(download, "appimage")                   # the slow copy, in the download thread
    assert staged == current.with_name(current.name + ".new") and staged.read_bytes() == b"new"
    assert not download.exists() and current.read_bytes() == b"old"
    updater.install(staged, "appimage")                              # at the restart: only a rename
    assert current.read_bytes() == b"new" and not staged.exists()
    if os.name == "posix":
        assert os.access(current, os.X_OK)
    args, kw = started[0]
    assert args == [str(current)] and kw["env"]["SPETTE_WAIT_PID"] == str(os.getpid())
    assert "APPIMAGE" not in kw["env"] and "APPDIR" not in kw["env"] and kw["start_new_session"]


def test_an_appimage_in_a_read_only_folder_is_explained_at_download_time(appimage, monkeypatch):
    current, download = appimage
    monkeypatch.setattr(updater.shutil, "copyfile",
                        lambda *a: (_ for _ in ()).throw(PermissionError(13, "denied")))
    with pytest.raises(UpdateError, match="cannot write into the folder"):
        updater.prepare(download, "appimage")
    assert current.read_bytes() == b"old" and not current.with_name(current.name + ".new").exists()


def test_a_failed_replace_leaves_the_old_appimage(appimage, monkeypatch):
    current, download = appimage
    staged = updater.prepare(download, "appimage")
    monkeypatch.setattr(updater.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError(13, "denied")))
    with pytest.raises(UpdateError, match="cannot replace"):
        updater.install(staged, "appimage")
    assert current.read_bytes() == b"old" and not staged.exists()


def test_a_prepared_appimage_never_installed_is_removed_at_start(appimage, data_dir):
    current, download = appimage
    staged = updater.prepare(download, "appimage")
    updater.clean_updates_dir()
    assert not staged.exists() and current.read_bytes() == b"old"


def test_the_installer_needs_no_preparation(tmp_path):
    setup = tmp_path / updater.WINDOWS_INSTALLER
    setup.write_bytes(b"x")
    assert updater.prepare(setup, "installer") == setup and setup.exists()


def test_portable_copies_do_not_install():
    with pytest.raises(UpdateError, match="cannot update itself"):
        updater.install("x.zip", "portable")


@pytest.mark.skipif(os.name != "posix", reason="only the Linux AppImage restart waits")
def test_the_new_copy_waits_for_the_old_one_to_quit(monkeypatch):
    import main
    monkeypatch.setenv("SPETTE_WAIT_PID", str(os.getpid()))             # "the old one" never quits here
    started = time.monotonic()
    main.wait_for_previous(timeout=0.5)
    assert 0.4 < time.monotonic() - started < 3 and "SPETTE_WAIT_PID" not in os.environ
    monkeypatch.setenv("SPETTE_WAIT_PID", "999999999")                  # long gone
    started = time.monotonic()
    main.wait_for_previous(timeout=5)
    assert time.monotonic() - started < 1


# ---------------------------------------------------------------- settings
def test_update_choices_are_saved(app, settings, tmp_path):
    from PyQt6.QtCore import QSettings
    from spette.settings import Settings
    from spette.settings_dialog import SettingsDialog
    settings.stt.update_check = True
    dialog = SettingsDialog(settings, microphones=[], detect_hardware=False)
    assert dialog.update_check_box.isChecked() and dialog.update_channel_combo.currentData() == "stable"
    dialog.update_check_box.setChecked(False)
    dialog.update_channel_combo.setCurrentIndex(dialog.update_channel_combo.findData("beta"))
    dialog.accept()
    again = Settings(QSettings(str(tmp_path / "spette.ini"), QSettings.Format.IniFormat)).stt
    assert (again.update_check, again.update_channel) == (False, "beta")
    q = QSettings(str(tmp_path / "odd.ini"), QSettings.Format.IniFormat)
    q.setValue("update_channel", "nightly")
    assert Settings(q).stt.update_channel == "stable"


def test_check_now_in_settings_hands_the_release_to_the_window(app, settings, monkeypatch):
    import spette.settings_dialog as sd
    release = Release("0.6.1", "v0.6.1", False, "", "", {})

    class Worker:
        def __init__(self, channel, skipped, parent=None):
            assert channel == "beta" and skipped == ""           # Check now ignores a skipped version
            self.found, self.none, self.error, self.finished = (SimpleNamespace(connect=self._keep(n))
                                                                for n in ("found", "none", "error", "finished"))
            self.slots = {}

        def _keep(self, name):
            return lambda slot: self.slots.__setitem__(name, slot)

        def start(self):
            self.slots["found"](release)
            self.slots["finished"]()

        def isRunning(self):
            return False

        def deleteLater(self):
            pass
    monkeypatch.setattr(sd, "UpdateCheckWorker", Worker)
    monkeypatch.setattr(sd.SettingsDialog, "_track", lambda self, worker: worker.start())
    dialog = sd.SettingsDialog(settings, microphones=[], detect_hardware=False)
    dialog.update_channel_combo.setCurrentIndex(dialog.update_channel_combo.findData("beta"))
    dialog.update_now_button.click()
    assert dialog.update_found is release and "0.6.1" in dialog.update_status.text()
    assert dialog.update_now_button.isEnabled()


# ------------------------------------------------------------------- window
RELEASE = Release("0.6.1", "v0.6.1", False, "What is new", "https://github.com/irattarto/SpeTte/releases/tag/v0.6.1",
                  {updater.WINDOWS_INSTALLER: Asset(updater.WINDOWS_INSTALLER, "u", 5 * 1024 * 1024, "d")})


@pytest.fixture
def window(app, settings, monkeypatch):
    from spette.main_window import MainWindow
    monkeypatch.setattr(updater, "install_kind", lambda: "installer")
    w = MainWindow(settings)
    w.show()
    w.asked, w.downloads = [], []
    w._ask_update = lambda release, asset, kind: w.asked.append((release, asset)) or w.answer
    w._download_update = lambda release, asset: w.downloads.append((release, asset))
    w.answer = "later"
    return w


def test_an_update_is_offered_when_spette_is_idle(window):
    window.answer = "update"
    window._on_update_found(RELEASE)
    assert window.asked == [(RELEASE, RELEASE.assets[updater.WINDOWS_INSTALLER])]
    assert window.downloads == [(RELEASE, RELEASE.assets[updater.WINDOWS_INSTALLER])]


def test_an_update_waits_for_the_recording_to_end(window, app):
    from tests.helpers import wait_until
    window._recording = True
    window._on_update_found(RELEASE)
    assert window.asked == []                                        # never in the middle of a recording
    window._recording = False
    window._refresh_state()
    assert wait_until(app, lambda: window.asked, timeout=2)


def test_skip_this_version_is_remembered(window):
    window.answer = "skip"
    window._on_update_found(RELEASE)
    assert window.settings.stt.update_skipped == "0.6.1" and window.downloads == []


def test_a_hidden_window_notes_it_in_the_tray_and_asks_when_opened(window, app, monkeypatch):
    from tests.helpers import wait_until
    notes = []
    monkeypatch.setattr(window.tray, "showMessage", lambda *a: notes.append(a[1]))
    window._tray_available = True
    window.hide()
    window._on_update_found(RELEASE)
    window._on_update_found(RELEASE)
    assert window.asked == [] and len(notes) == 1 and "0.6.1" in notes[0]
    window.restore_window()
    assert wait_until(app, lambda: window.asked, timeout=2)


def test_a_downloaded_update_asks_before_it_restarts(window, monkeypatch, tmp_path):
    installed, quit_called = [], []
    monkeypatch.setattr(updater, "install", lambda path, kind: installed.append((path, kind)))
    monkeypatch.setattr(window, "quit_app", lambda: quit_called.append(True))
    window._ask_install = lambda release: False
    window._on_update_downloaded(RELEASE, tmp_path / "setup.exe")
    window._offer_update_when_idle()
    assert installed == [] and quit_called == [] and "not installed" in window.statusBar().currentMessage()
    window._ask_install = lambda release: True
    window._on_update_downloaded(RELEASE, tmp_path / "setup.exe")
    window._offer_update_when_idle()
    assert installed == [(tmp_path / "setup.exe", "installer")] and quit_called == [True]


def test_a_recording_started_during_the_restart_question_is_not_killed(window, monkeypatch, tmp_path):
    installed = []
    monkeypatch.setattr(updater, "install", lambda *a: installed.append(a))
    monkeypatch.setattr(window, "quit_app", lambda: installed.append("quit"))

    def answer(release):
        window._recording = True                                    # the shortcut, while the question is open
        return True
    window._ask_install = answer
    window._on_update_downloaded(RELEASE, tmp_path / "setup.exe")
    window._offer_update_when_idle()
    assert installed == [] and window._ready_update is not None     # kept for later, asked again when idle
    assert "when the current work is finished" in window.statusBar().currentMessage()


def test_the_text_in_the_window_survives_the_update_restart(window, monkeypatch, tmp_path, settings, app):
    from spette.main_window import MainWindow
    monkeypatch.setattr(updater, "install", lambda *a: None)
    monkeypatch.setattr(window, "quit_app", lambda: None)
    window.text_edit.setPlainText("a long meeting transcript")
    window._ask_install = lambda release: True
    window._on_update_downloaded(RELEASE, tmp_path / "setup.exe")
    window._offer_update_when_idle()
    restarted = MainWindow(settings)                                 # the new version starts
    assert restarted.text_edit.toPlainText() == "a long meeting transcript"
    assert not restarted._restore_file().exists()                    # read once, then gone
    assert "is back" in restarted.statusBar().currentMessage()


def test_postponing_the_install_deletes_the_download(window, tmp_path):
    download = tmp_path / "setup.exe"
    download.write_bytes(b"x")
    window._ask_install = lambda release: False
    window._on_update_downloaded(RELEASE, download)
    window._offer_update_when_idle()
    assert not download.exists()


def test_the_first_start_asks_once_whether_to_look_for_updates(app, settings, monkeypatch):
    from spette.main_window import MainWindow
    settings.stt.update_asked, settings.stt.update_check = False, False
    window = MainWindow(settings)
    window.show()
    asked = []
    window._ask_update_permission = lambda: asked.append(True) or True
    window._ask_about_updates()
    assert asked == [True] and settings.stt.update_asked and settings.stt.update_check
    assert window._update_first.isActive()                          # the first look comes soon
    window._ask_about_updates()
    assert asked == [True]                                           # never again


def test_no_means_no_contact(app, settings, monkeypatch):
    from spette import workers
    from spette.main_window import MainWindow
    settings.stt.update_asked = False
    window = MainWindow(settings)
    window.show()
    window._ask_update_permission = lambda: False
    window._ask_about_updates()
    monkeypatch.setattr(workers, "UpdateCheckWorker", lambda *a: pytest.fail("GitHub must not be asked"))
    window.check_for_updates()
    assert settings.stt.update_asked and not settings.stt.update_check


def test_the_first_start_question_waits_for_a_recording(app, settings):
    from spette.main_window import MainWindow
    settings.stt.update_asked = False
    window = MainWindow(settings)
    window.show()
    window._ask_update_permission = lambda: pytest.fail("not during a recording")
    window._recording = True
    window._ask_about_updates()
    assert not settings.stt.update_asked and window._update_ask.isActive()


def test_new_settings_start_without_contacting_github(tmp_path):
    from PyQt6.QtCore import QSettings
    from spette.settings import Settings
    fresh = Settings(QSettings(str(tmp_path / "new.ini"), QSettings.Format.IniFormat)).stt
    assert (fresh.update_asked, fresh.update_check, fresh.update_channel, fresh.file_language) == \
        (False, False, "stable", "auto")


def test_changing_the_checkbox_in_settings_answers_the_question(app, settings):
    from spette.settings_dialog import SettingsDialog
    settings.stt.update_asked = False
    dialog = SettingsDialog(settings, microphones=[], detect_hardware=False)
    dialog.update_check_box.setChecked(True)
    dialog.accept()
    assert settings.stt.update_asked and settings.stt.update_check


def test_a_failed_install_keeps_spette_running(window, monkeypatch, tmp_path):
    quit_called = []
    monkeypatch.setattr(updater, "install", lambda *a: (_ for _ in ()).throw(UpdateError("cannot replace it")))
    monkeypatch.setattr(window, "quit_app", lambda: quit_called.append(True))
    window._ask_install = lambda release: True
    window._on_update_downloaded(RELEASE, tmp_path / "x")
    window._offer_update_when_idle()
    assert quit_called == [] and "cannot replace it" in window.statusBar().currentMessage()


def test_portable_copies_get_the_download_page(window, monkeypatch):
    from PyQt6.QtGui import QDesktopServices
    opened = []
    monkeypatch.setattr(updater, "install_kind", lambda: "portable")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    window.answer = "update"
    window._on_update_found(RELEASE)
    assert window.asked == [(RELEASE, None)] and window.downloads == [] and opened == [RELEASE.page_url]


def test_the_automatic_check_follows_the_setting(window, monkeypatch):
    from spette import workers
    made = []

    class Worker:
        def __init__(self, channel, skipped):
            made.append((channel, skipped))
            self.found = self.error = self.finished = SimpleNamespace(connect=lambda slot: None)

        def start(self):
            pass
    monkeypatch.setattr(workers, "UpdateCheckWorker", Worker)
    window.check_for_updates()
    assert made == []                                                # off (the tests' settings)
    window.settings.stt.update_check, window.settings.stt.update_skipped = True, "0.6.1"
    window.check_for_updates()
    window.check_for_updates()                                       # one check at a time
    assert made == [("stable", "0.6.1")]
