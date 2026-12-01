"""Tests for the manual "Check for Update" status dialog (issue #905).

Verifies that ``CheckUpdateDialog`` shows a checking indicator, drives a
``_CheckUpdateWorker`` to completion, and displays the correct message for each
``UpdateOutcome`` with a Download button that is only enabled when a release is
``AVAILABLE``. The worker's network call is monkeypatched so no real request is
made.
"""

import threading
from unittest.mock import MagicMock, patch

import pytest
from GUI.update_dialog import CheckUpdateDialog, UpdateDialog, _CheckUpdateWorker, schedule_update_check
from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QMessageBox, QWidget
from services.update_checker import DownloadResult, LatestRelease, UpdateOutcome, UpdateResult

OWNER = "SDSMT-Capstone-Spice-GUI-Team"
REPO = "Spice-GUI"


class TestCheckUpdateWorker:
    def test_worker_runs_to_completion(self, qtbot, monkeypatch):
        result = UpdateResult(UpdateOutcome.UP_TO_DATE)
        monkeypatch.setattr("GUI.update_dialog.check_for_update_status", lambda current_version, owner, repo: result)

        worker = _CheckUpdateWorker(owner=OWNER, repo=REPO, current_version="0.1.0")
        received: list = []
        worker.finished_check.connect(received.append)
        worker.start()
        qtbot.waitUntil(lambda: worker._finished, timeout=5000)
        QCoreApplication.processEvents()
        assert received == [result]

    def test_worker_passes_version_owner_repo(self, qtbot, monkeypatch):
        captured = {}

        def fake_status(current_version, owner, repo):
            captured.update(current_version=current_version, owner=owner, repo=repo)
            return UpdateResult(UpdateOutcome.ERROR, error="x")

        monkeypatch.setattr("GUI.update_dialog.check_for_update_status", fake_status)
        worker = _CheckUpdateWorker(owner="acme", repo="app", current_version="9.9.9")
        worker.start()
        qtbot.waitUntil(lambda: worker._finished, timeout=5000)
        assert captured == {"current_version": "9.9.9", "owner": "acme", "repo": "app"}


class TestCheckUpdateDialog:
    def test_initially_shows_checking(self, qtbot, monkeypatch):
        monkeypatch.setattr(
            "GUI.update_dialog.check_for_update_status",
            lambda current_version, owner, repo: UpdateResult(UpdateOutcome.ERROR, error="x"),
        )
        dialog = CheckUpdateDialog(parent=None)
        dialog.start()
        qtbot.addWidget(dialog)
        assert dialog._status_label.text() == "Checking for updates…"
        # No result visible until the worker finishes.
        assert not dialog._result_text.isVisible()
        # join the worker so the process can exit (avoid hanging on interpreter shutdown)
        qtbot.waitUntil(lambda: dialog._worker._finished, timeout=5000)

    def test_available_shows_download(self, qtbot, monkeypatch):
        monkeypatch.setattr(
            "GUI.update_dialog.check_for_update_status",
            lambda current_version, owner, repo: UpdateResult(
                UpdateOutcome.AVAILABLE, latest=LatestRelease("1.2.0", "https://dl/SpiceGUI.exe")
            ),
        )
        dialog = CheckUpdateDialog(parent=None)
        dialog.start()
        qtbot.addWidget(dialog)
        worker = dialog._worker
        qtbot.waitUntil(lambda: worker._finished, timeout=5000)
        QCoreApplication.processEvents()
        assert "1.2.0 is available" in dialog._result_text.text()
        assert dialog._download_btn.isEnabled()
        assert not dialog._download_btn.isHidden()
        assert dialog._download_btn._release == LatestRelease("1.2.0", "https://dl/SpiceGUI.exe")

    def test_up_to_date_hides_download(self, qtbot, monkeypatch):
        monkeypatch.setattr(
            "GUI.update_dialog.check_for_update_status",
            lambda current_version, owner, repo: UpdateResult(UpdateOutcome.UP_TO_DATE),
        )
        dialog = CheckUpdateDialog(parent=None)
        dialog.start()
        qtbot.addWidget(dialog)
        worker = dialog._worker
        qtbot.waitUntil(lambda: worker._finished, timeout=5000)
        QCoreApplication.processEvents()
        assert "up to date" in dialog._result_text.text().lower()
        assert not dialog._download_btn.isEnabled()
        assert dialog._download_btn.isHidden()

    def test_error_shows_message_no_download(self, qtbot, monkeypatch):
        monkeypatch.setattr(
            "GUI.update_dialog.check_for_update_status",
            lambda current_version, owner, repo: UpdateResult(UpdateOutcome.ERROR, error="Offline"),
        )
        dialog = CheckUpdateDialog(parent=None)
        dialog.start()
        qtbot.addWidget(dialog)
        worker = dialog._worker
        qtbot.waitUntil(lambda: worker._finished, timeout=5000)
        QCoreApplication.processEvents()
        assert "Offline" in dialog._result_text.text()
        assert not dialog._download_btn.isEnabled()
        assert dialog._download_btn.isHidden()

    def test_download_runs_on_worker_and_quits_on_success(self, qtbot, tmp_path):
        # The download runs on a background worker; launch happens on the UI thread.
        installer_file = tmp_path / "SpiceGUI.exe"
        installer_file.write_bytes(b"PEfake")
        with (
            patch(
                "GUI.update_dialog.download_installer",
                MagicMock(return_value=DownloadResult(launched=False, installer_path=installer_file)),
            ),
            patch("GUI.update_dialog.open_installer", MagicMock(return_value=True)) as opener,
            patch("GUI.update_dialog._quit_after_launch"),
        ):
            dialog = CheckUpdateDialog(parent=None)
            dialog.start()
            qtbot.addWidget(dialog)
            qtbot.waitUntil(lambda: dialog._worker._finished, timeout=5000)
            result = UpdateResult(UpdateOutcome.AVAILABLE, latest=LatestRelease("1.2.0", "https://dl/SpiceGUI.exe"))
            dialog._on_check_finished(result)
            assert dialog._download_btn.isEnabled()
            assert not dialog._download_btn.isHidden()
            dialog._on_download()
            # The download happened on a worker; the buttons are disabled while it runs.
            assert not dialog._download_btn.isEnabled()
            qtbot.waitUntil(lambda: dialog._worker._finished, timeout=5000)
            QCoreApplication.processEvents()
            opener.assert_called_once_with(installer_file)
            # After a successful download the app quits via _quit_after_launch.
            assert dialog._status_label.text() == "The installer has launched. Quitting to let it install…"

    def test_download_reports_failure_and_reenables_buttons(self, qtbot):
        with patch(
            "GUI.update_dialog.download_installer",
            MagicMock(return_value=DownloadResult(launched=False)),
        ):
            dialog = CheckUpdateDialog(parent=None)
            dialog.start()
            qtbot.addWidget(dialog)
            qtbot.waitUntil(lambda: dialog._worker._finished, timeout=5000)
            dialog._on_check_finished(
                UpdateResult(UpdateOutcome.AVAILABLE, latest=LatestRelease("1.2.0", "https://dl/SpiceGUI.exe"))
            )
            dialog._on_download()
            qtbot.waitUntil(lambda: dialog._worker._finished, timeout=5000)
            QCoreApplication.processEvents()
            assert dialog._status_label.text() == "Download failed. You can try again."
            assert dialog._download_btn.isEnabled()
            assert dialog._dismiss_btn.isEnabled()

    def test_uses_versioned_release_url(self, qtbot, monkeypatch):
        monkeypatch.setattr(
            "GUI.update_dialog.check_for_update_status",
            lambda current_version, owner, repo: UpdateResult(
                UpdateOutcome.AVAILABLE, latest=LatestRelease("1.2.0", None)
            ),
        )
        dialog = CheckUpdateDialog(parent=None)
        dialog.start()
        qtbot.addWidget(dialog)
        worker = dialog._worker
        qtbot.waitUntil(lambda: worker._finished, timeout=5000)
        QCoreApplication.processEvents()
        assert "1.2.0" in dialog._result_text.text()
        # A release with no installer URL should be handled gracefully.
        assert not dialog._download_btn.isEnabled()
        assert dialog._download_btn.isHidden()


class TestUpdateDialogSkip:
    """The "Skip this version" button must not trigger a download (issue #1).

    Regression test: the Skip button used to share the ``Open`` standard button
    whose accept role also fired ``accepted`` and started a download. Skip is now
    a separate ``ActionRole`` button so clicking it neither downloads nor
    reports success.
    """

    def test_skip_does_not_download_installer(self, qtbot, monkeypatch):
        # If Skip were still wired to download, this assertion would fail: the
        # installer must never be fetched when the user chooses to skip.
        with (
            patch(
                "GUI.update_dialog.download_installer", MagicMock(return_value=DownloadResult(launched=False))
            ) as download,
            patch("GUI.update_dialog.open_installer", MagicMock(return_value=True)) as opener,
        ):
            dialog = UpdateDialog(LatestRelease("1.2.0", "https://dl/SpiceGUI.exe"), parent=None)
            qtbot.addWidget(dialog)
            # Patch settings so _skip can record the skip without real I/O.
            monkeypatch.setattr("controllers.settings_service.settings", MagicMock())
            dialog._skip()
            QCoreApplication.processEvents()
            download.assert_not_called()
            opener.assert_not_called()
            # Skip must not run a background worker either.
            assert dialog._worker is None

    def test_skip_still_downloads_when_download_pressed(self, qtbot, monkeypatch, tmp_path):
        # Sanity check: the download path itself still works — only Skip is
        # exempt — so the Skip test above is meaningful.
        installer_file = tmp_path / "SpiceGUI.exe"
        installer_file.write_bytes(b"PEfake")
        with (
            patch(
                "GUI.update_dialog.download_installer",
                MagicMock(return_value=DownloadResult(launched=False, installer_path=installer_file)),
            ),
            patch("GUI.update_dialog.open_installer", MagicMock(return_value=True)) as opener,
            patch("GUI.update_dialog._quit_after_launch"),
        ):
            dialog = UpdateDialog(LatestRelease("1.2.0", "https://dl/SpiceGUI.exe"), parent=None)
            qtbot.addWidget(dialog)
            monkeypatch.setattr("controllers.settings_service.settings", MagicMock())
            dialog._accept()
            qtbot.waitUntil(lambda: dialog._worker is None or dialog._worker._finished, timeout=5000)
            QCoreApplication.processEvents()
            opener.assert_called_once_with(installer_file)
            assert dialog._status_label.text() == "The installer has launched. Quitting to let it install…"
            assert not dialog._accept_btn.isEnabled()
            assert not dialog._dismiss_btn.isEnabled()
            assert not dialog._skip_btn.isEnabled()


class TestScheduleUpdateCheck:
    """Startup update check keeps worker alive, runs check, and honors skipped versions."""

    def test_schedule_update_check_keeps_worker_alive_and_opens_dialog(self, qtbot, monkeypatch):
        monkeypatch.setattr("GUI.update_dialog._is_frozen", lambda: True)
        done = threading.Event()

        def slow_check(current_version, owner, repo):
            done.wait(timeout=1.0)
            return LatestRelease("9.9.9", "https://github.com/SpiceGUI.exe")

        monkeypatch.setattr("GUI.update_dialog.check_for_update", slow_check)
        monkeypatch.setattr("GUI.update_dialog._is_version_skipped", lambda tag: False)

        shown = []
        fake_dialog = MagicMock()
        fake_dialog.exec.side_effect = lambda: shown.append(True)
        monkeypatch.setattr("GUI.update_dialog.UpdateDialog", lambda release, parent=None: fake_dialog)

        parent = QWidget()
        qtbot.addWidget(parent)
        schedule_update_check(parent)
        worker = getattr(parent, "_update_worker", None)
        assert worker is not None
        done.set()
        qtbot.waitUntil(lambda: worker.isFinished(), timeout=5000)
        QCoreApplication.processEvents()
        assert shown == [True]

    def test_schedule_update_check_ignores_skipped_version(self, qtbot, monkeypatch):
        monkeypatch.setattr("GUI.update_dialog._is_frozen", lambda: True)
        monkeypatch.setattr(
            "GUI.update_dialog.check_for_update",
            lambda current_version, owner, repo: LatestRelease("1.2.0", "https://github.com/SpiceGUI.exe"),
        )
        fake_settings = MagicMock()
        fake_settings.get_str.return_value = "1.2.0"
        monkeypatch.setattr("controllers.settings_service.settings", fake_settings)

        dialog_cls = MagicMock()
        monkeypatch.setattr("GUI.update_dialog.UpdateDialog", dialog_cls)

        parent = QWidget()
        qtbot.addWidget(parent)
        schedule_update_check(parent)
        worker = getattr(parent, "_update_worker", None)
        assert worker is not None
        qtbot.waitUntil(lambda: worker.isFinished(), timeout=5000)
        QCoreApplication.processEvents()
        dialog_cls.assert_not_called()

    def test_schedule_update_check_noop_when_not_frozen(self, qtbot, monkeypatch):
        monkeypatch.setattr("GUI.update_dialog._is_frozen", lambda: False)
        check_spy = MagicMock()
        monkeypatch.setattr("GUI.update_dialog.check_for_update", check_spy)

        parent = QWidget()
        qtbot.addWidget(parent)
        schedule_update_check(parent)
        assert getattr(parent, "_update_worker", None) is None
        check_spy.assert_not_called()


class TestDownloadCancelAndUnsavedPrompt:
    """Esc mid-download must cancel safely and unsaved work must prompt before quit."""

    def test_esc_mid_download_cancels_without_launching_or_quitting(self, qtbot, tmp_path):
        installer_file = tmp_path / "SpiceGUI.exe"
        started = threading.Event()
        gate = threading.Event()

        def slow_download(release):
            installer_file.write_bytes(b"PEfake")
            started.set()
            gate.wait(timeout=2.0)
            return DownloadResult(launched=False, installer_path=installer_file)

        with (
            patch("GUI.update_dialog.download_installer", side_effect=slow_download),
            patch("GUI.update_dialog.open_installer") as opener,
            patch("GUI.update_dialog._quit_after_launch") as quitter,
        ):
            dialog = UpdateDialog(LatestRelease("1.2.0", "https://github.com/SpiceGUI.exe"), parent=None)
            qtbot.addWidget(dialog)
            dialog._accept()
            assert started.wait(timeout=2.0)
            dialog.reject()  # Simulates pressing Esc mid-download
            gate.set()
            qtbot.waitUntil(lambda: not dialog._downloading, timeout=5000)
            opener.assert_not_called()
            quitter.assert_not_called()
            assert not installer_file.exists()

    def test_check_update_dialog_esc_mid_download_cancels(self, qtbot, tmp_path):
        installer_file = tmp_path / "SpiceGUI.exe"
        started = threading.Event()
        gate = threading.Event()

        def slow_download(release):
            installer_file.write_bytes(b"PEfake")
            started.set()
            gate.wait(timeout=2.0)
            return DownloadResult(launched=False, installer_path=installer_file)

        with (
            patch("GUI.update_dialog.download_installer", side_effect=slow_download),
            patch("GUI.update_dialog.open_installer") as opener,
            patch("GUI.update_dialog._quit_after_launch") as quitter,
        ):
            dialog = CheckUpdateDialog(parent=None)
            qtbot.addWidget(dialog)
            dialog._on_check_finished(
                UpdateResult(UpdateOutcome.AVAILABLE, latest=LatestRelease("1.2.0", "https://github.com/SpiceGUI.exe"))
            )
            dialog._on_download()
            assert started.wait(timeout=2.0)
            dialog.reject()
            gate.set()
            qtbot.waitUntil(lambda: not dialog._downloading, timeout=5000)
            opener.assert_not_called()
            quitter.assert_not_called()
            assert not installer_file.exists()

    @pytest.mark.parametrize(
        "choice,save_clears_dirty,expect_save,expect_launch",
        [
            (QMessageBox.StandardButton.Cancel, False, False, False),
            (QMessageBox.StandardButton.Save, False, True, False),
            (QMessageBox.StandardButton.Save, True, True, True),
            (QMessageBox.StandardButton.Discard, False, False, True),
        ],
    )
    def test_unsaved_changes_prompt(
        self,
        qtbot,
        monkeypatch,
        tmp_path,
        choice,
        save_clears_dirty,
        expect_save,
        expect_launch,
    ):
        installer_file = tmp_path / "SpiceGUI.exe"
        installer_file.write_bytes(b"PEfake")

        parent = QWidget()
        qtbot.addWidget(parent)
        parent._dirty = True
        parent._on_save = MagicMock(
            side_effect=(lambda: setattr(parent, "_dirty", False)) if save_clears_dirty else None
        )

        monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *args, **kwargs: choice))

        with (
            patch(
                "GUI.update_dialog.download_installer",
                return_value=DownloadResult(launched=False, installer_path=installer_file),
            ),
            patch("GUI.update_dialog.open_installer", return_value=True) as opener,
            patch("GUI.update_dialog._quit_after_launch"),
        ):
            dialog = UpdateDialog(LatestRelease("1.2.0", "https://github.com/SpiceGUI.exe"), parent=parent)
            qtbot.addWidget(dialog)
            dialog._accept()
            qtbot.waitUntil(lambda: dialog._worker is None or dialog._worker.isFinished(), timeout=5000)
            QCoreApplication.processEvents()

            assert parent._on_save.called is expect_save
            assert opener.called is expect_launch
            if not expect_launch:
                assert not installer_file.exists()


def test_close_event_waits_for_running_update_worker(qtbot):
    from GUI.main_window_settings import SettingsMixin
    from PyQt6.QtGui import QCloseEvent

    class Host(SettingsMixin, QWidget):
        def __init__(self):
            super().__init__()
            self.splash_screen = None
            self.file_ctrl = MagicMock()
            self._update_worker = MagicMock()
            self._update_worker.isRunning.return_value = True

        def _save_settings(self):
            return None

    host = Host()
    qtbot.addWidget(host)
    event = QCloseEvent()
    host.closeEvent(event)
    host._update_worker.stop.assert_called_once_with()
    host._update_worker.wait.assert_called_once()


def test_check_for_update_shows_dialog(qtbot, monkeypatch):
    """Clicking "Check for Update" must display the dialog (issue #905).

    Regression test: the HelpMixin hook used to create the dialog and start the
    worker but never call ``show()``, so in dev mode (where the worker returns an
    error immediately) the user saw nothing.
    """
    from GUI.main_window_help import HelpMixin
    from GUI.update_dialog import CheckUpdateDialog

    monkeypatch.setattr(
        "GUI.update_dialog.check_for_update_status",
        lambda current_version, owner, repo: UpdateResult(UpdateOutcome.ERROR, error="x"),
    )

    class Host(HelpMixin):
        pass

    host = Host()
    with patch("GUI.update_dialog.CheckUpdateDialog") as dialog_cls:
        fake_dialog = MagicMock()
        fake_dialog._worker = MagicMock()
        fake_dialog._worker._finished = True
        dialog_cls.return_value = fake_dialog

        host._check_for_update()

        dialog_cls.assert_called_once_with(host)
        fake_dialog.show.assert_called_once_with()
        fake_dialog.start.assert_called_once_with()
