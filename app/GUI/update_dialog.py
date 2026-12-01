"""Notification dialog for in-app update (issue #905).

Presents a newer GitHub release to the user with three choices: download the
installer, dismiss the notification now, or skip reminders for this version.
All update *logic* lives in the Qt-free :mod:`services.update_checker`; this
module only renders it and reports the user's choice.
"""

import logging

from cli import __version__
from PyQt6.QtCore import QSize, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)
from services.update_checker import (
    DownloadResult,
    LatestRelease,
    UpdateResult,
    _is_frozen,
    check_for_update,
    check_for_update_status,
    download_installer,
    open_installer,
)

logger = logging.getLogger(__name__)

# Keeps in-flight QThreads alive even if a dialog closes or is garbage-collected.
_ACTIVE_WORKERS: set[QThread] = set()


def _track_worker(worker: QThread) -> None:
    """Retain a strong Python reference to ``worker`` until Qt finishes it."""
    _ACTIVE_WORKERS.add(worker)
    worker.finished.connect(lambda w=worker: _ACTIVE_WORKERS.discard(w))


def _quit_after_launch(parent=None) -> None:
    """Close the main window and quit the app so the installer can replace files."""
    if parent is not None and hasattr(parent, "close"):
        parent.close()
    app = QApplication.instance()
    if app is not None:
        app.quit()


def _is_version_skipped(tag: str) -> bool:
    """Return True when the user has already dismissed this release."""
    from controllers.settings_service import settings

    return settings.get_str("update/skipped_version", "") == tag


def _confirm_save_before_update(parent) -> bool:
    """Prompt to save unsaved circuit changes before launching the installer and quitting.

    Returns True when it is safe to proceed (no unsaved changes, saved
    successfully, or user chose Discard). Returns False if the user cancelled or
    saving left the document dirty.
    """
    if not getattr(parent, "_dirty", False):
        return True
    reply = QMessageBox.question(
        parent,
        "Unsaved Changes",
        "You have unsaved changes. Save before launching the installer and quitting?",
        QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
        QMessageBox.StandardButton.Save,
    )
    if reply == QMessageBox.StandardButton.Cancel:
        return False
    if reply == QMessageBox.StandardButton.Save:
        on_save = getattr(parent, "_on_save", None)
        if callable(on_save):
            on_save()
        if getattr(parent, "_dirty", False):
            return False
    return True


def _maybe_show_update(release: "LatestRelease | None", parent) -> None:
    """Show the update dialog when a non-skipped newer release is found."""
    if release is None or _is_version_skipped(release.tag):
        return
    UpdateDialog(release, parent=parent).exec()


def schedule_update_check(parent) -> None:
    """Run the startup update check on a background thread when running frozen.

    A strong reference to the worker is retained on ``parent._update_worker``
    (and in ``_ACTIVE_WORKERS``) so Python never destroys the ``QThread`` while
    it is still running.
    """
    if not _is_frozen():
        return
    worker = _UpdateCheckWorker(
        owner="SDSMT-Capstone-Spice-GUI-Team",
        repo="Spice-GUI",
        current_version=__version__,
    )
    _track_worker(worker)
    if parent is not None:
        parent._update_worker = worker
    worker.finished_check.connect(lambda release: _maybe_show_update(release, parent))
    worker.start()


class _UpdateCheckWorker(QThread):
    """Runs a one-shot startup update check on a background thread."""

    finished_check = pyqtSignal(object)

    def __init__(self, owner: str, repo: str, current_version: str):
        super().__init__()
        self._owner = owner
        self._repo = repo
        self._current_version = current_version
        self._finished = False
        self._stopped = False

    def stop(self) -> None:
        """Request the worker to abort as soon as convenient."""
        self._stopped = True

    def run(self) -> None:
        if self._stopped:
            self._finished = True
            self.finished_check.emit(None)
            return
        result = check_for_update(
            current_version=self._current_version,
            owner=self._owner,
            repo=self._repo,
        )
        self._finished = True
        self.finished_check.emit(result)


class _DownloadWorker(QThread):
    """Downloads and verifies an installer on a background thread without launching it."""

    downloading = pyqtSignal(str)
    done = pyqtSignal(object)

    def __init__(self, release: LatestRelease):
        super().__init__()
        self._release = release
        self._finished = False
        self._stopped = False

    def stop(self) -> None:
        """Request the worker to abort as soon as convenient."""
        self._stopped = True

    def run(self) -> None:
        if self._stopped:
            self._finished = True
            self.done.emit(DownloadResult(launched=False))
            return
        self.downloading.emit("Downloading the installer…")
        result = download_installer(self._release)
        self._finished = True
        self.done.emit(result)


class _BaseUpdateDialog(QDialog):
    """Shared download/launch/cancellation lifecycle for update dialogs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker: QThread | None = None
        self._downloading = False
        self._cancelled = False
        self._status_label: QLabel

    def _begin_download(self, release: LatestRelease) -> None:
        """Start ``_DownloadWorker`` after subclasses disable their action buttons."""
        self._downloading = True
        self._cancelled = False
        self._status_label.show()
        self._status_label.setText("Downloading the installer…")

        worker = _DownloadWorker(release)
        _track_worker(worker)
        worker.done.connect(self._on_download_done)
        self._worker = worker
        worker.start()

    def _on_download_done(self, result: DownloadResult) -> None:
        """Handle download completion on the UI thread, checking cancellation and unsaved work."""
        self._downloading = False
        if self._cancelled:
            if result.installer_path is not None:
                result.installer_path.unlink(missing_ok=True)
            return

        if result.installer_path is not None:
            if not _confirm_save_before_update(self.parent()):
                result.installer_path.unlink(missing_ok=True)
                self._status_label.setText("Update cancelled. You can try again.")
                self._restore_buttons_after_failure(allow_retry=True)
                return

            try:
                launched = bool(open_installer(result.installer_path))
            except OSError as exc:
                logger.debug("Failed to open downloaded installer: %s", exc)
                result.installer_path.unlink(missing_ok=True)
                launched = False

            if launched:
                self._status_label.setText("The installer has launched. Quitting to let it install…")
                QTimer.singleShot(1000, self._quit_now)
                return

        if result.hash_mismatch:
            self._status_label.setText(
                "Installer checksum did not match; refusing to launch. Please report this to the maintainers."
            )
            self._restore_buttons_after_failure(allow_retry=False)
        elif result.hash_unavailable:
            self._status_label.setText("Could not verify installer checksum; refusing to launch. You can try again.")
            self._restore_buttons_after_failure(allow_retry=True)
        else:
            self._status_label.setText("Download failed. You can try again.")
            self._restore_buttons_after_failure(allow_retry=True)

    def _restore_buttons_after_failure(self, allow_retry: bool) -> None:
        """Restore dialog buttons after a failed or cancelled download."""
        raise NotImplementedError

    def _quit_now(self) -> None:
        """Close the dialog and quit the application."""
        self.done(0)
        _quit_after_launch(self.parent())

    def _cancel_active_download(self) -> None:
        """Mark any in-flight download as cancelled so it never launches on completion."""
        if self._downloading:
            self._cancelled = True
            if isinstance(self._worker, _DownloadWorker):
                self._worker.stop()

    def reject(self) -> None:
        self._cancel_active_download()
        super().reject()

    def closeEvent(self, event) -> None:
        self._cancel_active_download()
        super().closeEvent(event)


class UpdateDialog(_BaseUpdateDialog):
    """Three-button dialog offering to download a newer release's installer."""

    def __init__(self, release: LatestRelease, parent=None):
        super().__init__(parent)
        self._release = release
        self.setWindowTitle("Update Available")
        self.resize(QSize(480, 200))
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        title = QLabel(f"Version {self._release.tag} is available!")
        title.setWordWrap(True)
        layout.addWidget(title)

        message = QLabel(
            "A new version of SDM Spice is available. "
            "Click <b>Download</b> to fetch the installer, "
            "<b>Dismiss</b> to be reminded later, or "
            "<b>Skip this version</b> to stop being asked about it."
        )
        message.setWordWrap(True)
        layout.addWidget(message)

        self._status_label = QLabel()
        self._status_label.setWordWrap(True)
        self._status_label.hide()
        layout.addWidget(self._status_label)

        # "Skip this version" is added as a separate button with an explicit
        # ActionRole (not the ``Open`` standard button, whose accept role would
        # also emit ``accepted`` and trigger a download).
        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        )
        self._accept_btn = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._accept_btn.setText("Download")
        self._dismiss_btn = self._buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self._dismiss_btn.setText("Dismiss")
        self._skip_btn = self._buttons.addButton("Skip this version", QDialogButtonBox.ButtonRole.ActionRole)
        self._skip_btn.clicked.connect(self._skip)
        self._buttons.accepted.connect(self._accept)
        self._buttons.rejected.connect(self._reject)
        layout.addWidget(self._buttons)

    def _accept(self):
        """Download and verify the installer on a background thread."""
        self._accept_btn.setDisabled(True)
        self._dismiss_btn.setDisabled(True)
        self._skip_btn.setDisabled(True)
        self._begin_download(self._release)

    def _restore_buttons_after_failure(self, allow_retry: bool) -> None:
        self._accept_btn.setDisabled(not allow_retry)
        self._dismiss_btn.setDisabled(False)
        self._skip_btn.setDisabled(False)

    def _reject(self):
        """Dismiss — close without doing anything."""
        self._cancel_active_download()
        self.done(0)

    def _skip(self):
        """Skip reminders for this version, then close."""
        from controllers.settings_service import settings

        settings.set("update/skipped_version", self._release.tag)
        self.done(0)


class _CheckUpdateWorker(QThread):
    """Runs the manual update check on a background thread to avoid freezing the UI."""

    checking = pyqtSignal()
    finished_check = pyqtSignal(object)

    def __init__(self, owner: str, repo: str, current_version: str):
        super().__init__()
        self._owner = owner
        self._repo = repo
        self._current_version = current_version
        self._finished = False

    def run(self) -> None:
        self.checking.emit()
        result = check_for_update_status(
            current_version=self._current_version,
            owner=self._owner,
            repo=self._repo,
        )
        self._finished = True
        self.finished_check.emit(result)


class CheckUpdateDialog(_BaseUpdateDialog):
    """Non-modal dialog that runs a manual update check and reports the outcome.

    Shows a "Checking…" indicator while the worker queries GitHub, then renders
    one of three outcomes: an update is available (with a Download button), the
    app is up to date, or the check failed with an error message.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._result_text: QLabel
        self._download_btn: QPushButton
        self._dismiss_btn: QPushButton
        self._build_ui()

    def start(self) -> None:
        """Start the background worker. Call this after constructing the dialog."""
        self._start_worker()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        self.setWindowTitle("Check for Updates")
        self.resize(QSize(480, 240))

        self._status_label = QLabel("Checking for updates…")
        self._status_label.setWordWrap(True)
        layout.addWidget(self._status_label)

        self._result_text = QLabel()
        self._result_text.setWordWrap(True)
        self._result_text.hide()
        layout.addWidget(self._result_text)
        layout.addStretch(1)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self._download_btn = QPushButton("Download")
        self._download_btn.setDisabled(True)
        self._download_btn.clicked.connect(self._on_download)
        self._download_btn.hide()
        button_row.addWidget(self._download_btn)
        self._dismiss_btn = QPushButton("Dismiss")
        self._dismiss_btn.clicked.connect(self._dismiss)
        self._dismiss_btn.hide()
        button_row.addWidget(self._dismiss_btn)
        layout.addLayout(button_row)

    def _start_worker(self):
        worker = _CheckUpdateWorker(
            owner="SDSMT-Capstone-Spice-GUI-Team",
            repo="Spice-GUI",
            current_version=__version__,
        )
        _track_worker(worker)
        self._worker = worker
        worker.finished_check.connect(self._on_check_finished)
        worker.start()

    def _on_check_finished(self, result: UpdateResult) -> None:
        self._status_label.hide()
        self._result_text.show()
        self._dismiss_btn.show()

        if result.outcome.value == "available":
            if result.latest is None or result.latest.installer_url is None:
                # We found a newer release but it has no downloadable installer
                # asset. Still surface the version so the user knows it exists, but
                # leave the Download button hidden and disabled.
                if result.latest is not None:
                    self._result_text.setText(
                        f"Version {result.latest.tag} is available, but no installer could be downloaded."
                    )
                else:
                    self._result_text.setText("Couldn't check for updates: no release information available.")
                return
            self._download_btn.setEnabled(True)
            self._download_btn.show()
            self._download_btn._release = result.latest  # type: ignore[attr-defined]
            self._result_text.setText(f"Version {result.latest.tag} is available. Click Download to get the installer.")
        elif result.outcome.value == "up_to_date":
            self._result_text.setText("You're all set — this app is up to date.")
        else:
            self._result_text.setText(f"Couldn't check for updates: {result.error}")

    def _on_download(self) -> None:
        release = self._download_btn._release  # type: ignore[attr-defined]
        self._download_btn.setDisabled(True)
        self._dismiss_btn.setDisabled(True)
        self._begin_download(release)

    def _restore_buttons_after_failure(self, allow_retry: bool) -> None:
        self._download_btn.setDisabled(not allow_retry)
        self._dismiss_btn.setDisabled(False)

    def _dismiss(self):
        self._cancel_active_download()
        self.done(0)
