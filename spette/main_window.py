"""The SpeTte window: record, clear, copy, and a text box."""

import threading
from typing import Optional

from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtGui import QAction, QGuiApplication, QKeySequence, QShortcut, QTextCursor
from PyQt6.QtWidgets import (
    QApplication, QFileDialog, QHBoxLayout, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSystemTrayIcon, QVBoxLayout, QWidget,
)

from spette import resources, transcript
from spette.audio_recording import AudioRecordingThread, microphone_support_status
from spette.hotkeys import GlobalHotkey, MODE_PUSH, backend_status, combo_to_text, parse_combo
from spette.logger import get_logger
from spette.settings import Settings
from spette.version import APP_NAME
from spette.workers import stop_workers

RECORD_TEXT = "🎤 Record"
STOP_TEXT = "🔴 Stop"
CANCEL_FILE_TEXT = "✖ Cancel"
FILE_TEXT = "📂 Transcribe file..."


class MainWindow(QMainWindow):
    def __init__(self, settings: Optional[Settings] = None):
        super().__init__()
        self.settings = settings or Settings()
        self.logger = get_logger('main_window')
        self._recording = False
        self._busy = False                      # transcribing or downloading
        self._recording_thread: Optional[AudioRecordingThread] = None
        self._transcription_worker = None
        self._file_worker = None                # an audio or video file being transcribed
        self._file_queue = []                   # further dropped or chosen files, done one after another
        self._file_failures = []                # why files of the current batch could not be transcribed
        self._choosing_files = False            # the open-file dialog is showing
        self._file_text_in_window = False       # a file transcript was added (dictation then never replaces it)
        self._file_result_received = False
        self._overwrite_warned = False          # the one-time note about that was shown for this document
        self._cuda_worker = None
        self._gpu_download_failed = False
        self._quitting = False
        self._recording_cut = False             # the microphone stopped by itself during the last recording
        self._background_recording = False      # the current recording was started while SpeTte was in the background
        self._tray_hint_shown = False
        self._tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        self.idle_unload_ms = 5 * 60 * 1000     # free the graphics memory this long after the last use
        self.idle_retry_ms = 60 * 1000          # a model was being loaded at that moment: try again this much later
        self._settings_open = False             # the tray menu still works while the modal dialog is open
        self._icon_idle = resources.icon("app_icon.png")
        self._icon_recording = resources.icon("icon_recording.png")
        self._tray_idle = resources.icon("tray_idle.png")
        self._tray_recording = resources.icon("tray_recording.png")
        self._icon_done = resources.icon("icon_done.png")
        self._tray_done = resources.icon("tray_done.png")
        self.blink_ms = 500                     # transcribing: the icon alternates red and blue
        self.done_flash_ms = 2500               # the text is ready (and copied): the icon is green for a moment
        self._blink_red = False
        self._done_tip = ""
        self._blink = QTimer(self)
        self._blink.timeout.connect(self._on_blink)
        self._done_flash = QTimer(self)
        self._done_flash.setSingleShot(True)
        self._done_flash.timeout.connect(self._refresh_state)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self._on_timeout)

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(self._icon_idle)
        self.resize(640, 460)
        self._setup_ui()
        self._setup_tray()
        self.hotkey = GlobalHotkey(self)
        self.hotkey.triggered.connect(self._on_hotkey)
        saved = self.settings.geometry()
        if saved:
            self.restoreGeometry(saved)
        self.apply_settings()
        self._refresh_state()
        if not self.statusBar().currentMessage():
            self.statusBar().showMessage("Ready. Press Record and speak.")
        self._whisper_idle = QTimer(self)
        self._whisper_idle.setSingleShot(True)
        self._whisper_idle.timeout.connect(self._unload_whisper)
        self._prefetch_hardware()
        for delay in (3000, 10000, 30000):      # a tray that starts later than SpeTte (some desktops)
            QTimer.singleShot(delay, self._recheck_tray)
        self._setup_updates()

    # ------------------------------------------------------------------ UI
    def _setup_ui(self):
        central = QWidget()
        layout = QVBoxLayout(central)
        row = QHBoxLayout()

        self.record_button = QPushButton(RECORD_TEXT)
        self.record_button.setToolTip("Start recording; press again to stop and turn the speech into text")
        self.record_button.clicked.connect(self.toggle_recording)
        row.addWidget(self.record_button)

        self.file_button = QPushButton(FILE_TEXT)
        self.file_button.setToolTip("Turn the speech of audio or video files into text (MP3, WAV, M4A, OGG, MP4, "
                                    "WEBM such as Jitsi recordings, MKV...). You can also drop files onto the window.")
        self.file_button.clicked.connect(self.choose_files)
        row.addWidget(self.file_button)

        self.folder_button = QPushButton("📁")
        self.folder_button.setToolTip("Open the folder where file transcripts are saved (Settings can change it)")
        self.folder_button.setAccessibleName("Open the transcripts folder")
        self.folder_button.clicked.connect(self.open_transcripts_folder)
        row.addWidget(self.folder_button)

        self.clear_button = QPushButton("Clear text")
        self.clear_button.setToolTip("Remove all text (Ctrl+Z brings it back)")
        self.clear_button.clicked.connect(self.clear_text)
        row.addWidget(self.clear_button)

        self.copy_button = QPushButton("Copy to clipboard")
        self.copy_button.setToolTip("Copy the selected text, or all the text when nothing is selected (Ctrl+Shift+C)")
        self.copy_button.clicked.connect(self.copy_text)
        row.addWidget(self.copy_button)

        row.addStretch()
        self.settings_button = QPushButton("⚙ Settings")
        self.settings_button.clicked.connect(lambda: self.open_settings())
        row.addWidget(self.settings_button)
        layout.addLayout(row)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText("The recognised text appears here. You can also type or edit it.")
        self.text_edit.textChanged.connect(self._on_text_changed)
        layout.addWidget(self.text_edit, 1)
        self.setCentralWidget(central)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setMaximumWidth(160)
        self.progress_bar.setVisible(False)
        self.statusBar().addPermanentWidget(self.progress_bar)

        # files dropped anywhere on the window are transcribed; the text box would otherwise insert their paths
        self.setAcceptDrops(True)
        self.text_edit.viewport().installEventFilter(self)

        QShortcut(QKeySequence("Ctrl+Shift+C"), self, activated=self.copy_text)

    # -------------------------------------------------------- tray and state
    def _setup_tray(self):
        self.tray = QSystemTrayIcon(self._tray_idle, self)
        menu = QMenu(self)
        self.tray_show_action = QAction("Show SpeTte", self)
        self.tray_show_action.triggered.connect(self.toggle_window)
        self.tray_record_action = QAction("Start recording", self)
        self.tray_record_action.triggered.connect(self.toggle_recording)
        self.tray_file_action = QAction("Transcribe file...", self)
        self.tray_file_action.triggered.connect(self.choose_files)
        self.tray_folder_action = QAction("Open saved transcripts", self)
        self.tray_folder_action.triggered.connect(self.open_transcripts_folder)
        self.tray_settings_action = QAction("Settings...", self)
        self.tray_settings_action.triggered.connect(lambda: self.open_settings())
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.quit_app)
        for action in (self.tray_show_action, self.tray_record_action, self.tray_file_action,
                       self.tray_folder_action, self.tray_settings_action):
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self.tray_menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        menu.aboutToShow.connect(self._refresh_tray_menu)
        if self._tray_available:
            self.tray.show()

    def _recheck_tray(self):
        if not self._tray_available and QSystemTrayIcon.isSystemTrayAvailable():
            self._tray_available = True
            self.tray.show()

    def _prefetch_hardware(self):
        """Look for the graphics card in the background, so the first recording does not wait for it."""
        if self.settings.stt.provider != "whisper":
            return
        try:
            from spette import local_stt
            local_stt.prefetch_hardware()
        except Exception as e:
            self.logger.debug(f"Hardware prefetch skipped: {e}")

    def _unload_whisper(self):
        """The model leaves the memory (and the graphics card) when idle. While a model is being loaded the lock is
        busy, possibly for minutes: the window does not wait for it and tries again later."""
        from spette import local_stt
        if not local_stt.clear_cache(blocking=False):
            self._whisper_idle.start(self.idle_retry_ms)

    def _refresh_tray_menu(self):
        self.tray_show_action.setText("Hide SpeTte" if self.isVisible() and not self.isMinimized() else "Show SpeTte")
        self.tray_record_action.setText("Stop recording" if self._recording else "Start recording")
        self.tray_record_action.setEnabled((self._recording or not self._busy) and not self._settings_open)
        self.tray_settings_action.setEnabled(not self._settings_open)
        self.tray_file_action.setEnabled(not self._settings_open and not self._recording)
        if self._file_worker is not None:
            self.tray_record_action.setText("Cancel the file")
            self.tray_record_action.setEnabled(True)

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.toggle_window()

    def _refresh_state(self):
        """Blue icons when idle, red while recording, red/blue blinking while transcribing, green when the text is
        ready."""
        if self._recording:
            state, tip = "recording", f"{APP_NAME} - recording..."
        elif self._busy:
            state, tip = "busy", f"{APP_NAME} - transcribing..."
        elif self._done_flash.isActive():
            state, tip = "done", f"{APP_NAME} - {self._done_tip}"
        else:
            state, tip = "idle", APP_NAME
        self.tray_state = state
        if state == "busy":
            if not self._blink.isActive():
                self._blink_red = True
                self._blink.start(self.blink_ms)
        else:
            self._blink.stop()
        self._show_icons()
        self.tray.setToolTip(tip)
        # more files can be queued while files are transcribed, but not during a recording or its transcription
        self.file_button.setEnabled(not self._recording and not self._settings_open
                                    and (not self._busy or self._file_worker is not None))
        # an update waiting for SpeTte to be idle: look again once this change has settled
        if getattr(self, "_pending_update", None) is not None or getattr(self, "_ready_update", None) is not None:
            QTimer.singleShot(0, self._offer_update_when_idle)

    def _show_icons(self):
        """The tray and window icons for the current state."""
        state = self.tray_state
        if state == "recording" or (state == "busy" and self._blink_red):
            tray, window = self._tray_recording, self._icon_recording
        elif state == "done":
            tray, window = self._tray_done, self._icon_done
        else:
            tray, window = self._tray_idle, self._icon_idle
        self.tray.setIcon(tray)
        self.setWindowIcon(window)

    def _on_blink(self):
        self._blink_red = not self._blink_red
        self._show_icons()

    def _flash_done(self, copied: bool):
        """Green for a moment: the text is ready (and on the clipboard when it was copied)."""
        self._done_tip = "text ready, copied to the clipboard" if copied else "text ready"
        self._done_flash.start(self.done_flash_ms)
        self._refresh_state()

    def toggle_window(self):
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.restore_window()

    def restore_window(self):
        self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()

    def _hide_to_tray(self):
        self.hide()
        self._tray_hint()

    def _tray_hint(self):
        if not self._tray_hint_shown and self._tray_available:
            self._tray_hint_shown = True
            self.tray.showMessage(APP_NAME, "SpeTte keeps running in the tray. Click the icon to open it.",
                                  QSystemTrayIcon.MessageIcon.Information, 4000)

    def quit_app(self):
        self._quitting = True
        self.close()

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, "_pending_update", None) is not None or getattr(self, "_ready_update", None) is not None:
            QTimer.singleShot(0, self._offer_update_when_idle)     # an update noted in the tray while hidden

    def changeEvent(self, event):
        if (event.type() == QEvent.Type.WindowStateChange and self.isMinimized()
                and self.settings.stt.minimize_to_tray and self._tray_available):
            QTimer.singleShot(0, self._hide_to_tray)
        super().changeEvent(event)

    # ---------------------------------------------------- global shortcut
    def apply_settings(self):
        """Start or stop the system-wide shortcut according to the settings."""
        s = self.settings.stt
        self.hotkey.stop()
        if not s.hotkey_enabled:
            self.record_button.setToolTip("Start recording; press again to stop and turn the speech into text")
            return
        combo = parse_combo(s.hotkey)
        ok, message = self.hotkey.start(combo, s.hotkey_mode)
        text = combo_to_text(combo)
        how = "hold to record" if s.hotkey_mode == MODE_PUSH else "press to start and stop"
        if ok:
            note = backend_status()[1]
            self.record_button.setToolTip(f"Start or stop recording. Shortcut anywhere: {text} ({how})")
            self.statusBar().showMessage(f"Ready. Shortcut anywhere: {text} ({how})." + (f" {note}" if note else ""))
        else:
            self.record_button.setToolTip("Start recording; press again to stop and turn the speech into text")
            self.statusBar().showMessage(f"The shortcut {text} is not active. {message}", 10000)

    def _on_hotkey(self, action: str):
        if self._file_worker is not None:        # never cancel hours of file work by a dictation key
            if action != "stop":
                self.statusBar().showMessage("A file is being transcribed. Recording works again when it is done "
                                             "(or press Cancel).", 5000)
            return
        if action == "toggle":
            self.toggle_recording()
        elif action == "start":
            if not self._recording and not self._busy and not self._settings_open:
                self._start_recording()
        elif action == "stop":
            if self._recording:
                self._stop_recording()

    # -------------------------------------------------------------- text
    def clear_text(self):
        if not self.text_edit.toPlainText():
            self.statusBar().showMessage("Nothing to clear.", 3000)
            return
        cursor = self.text_edit.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.removeSelectedText()                # stays in the undo history, unlike clear()
        self.statusBar().showMessage("Text cleared (Ctrl+Z to bring it back).", 5000)

    def copy_text(self):
        """Copy the selected text, or all of it when nothing is selected."""
        text = self.text_to_copy()
        if not text.strip():
            self.statusBar().showMessage("Nothing to copy.", 3000)
            return
        QGuiApplication.clipboard().setText(text)
        self.statusBar().showMessage(f"Copied {len(text)} characters to the clipboard.", 5000)

    def text_to_copy(self) -> str:
        """The selected text, or all the text when nothing is selected."""
        selected = self.text_edit.textCursor().selectedText().replace("\u2029", "\n").strip()
        return selected or self.text_edit.toPlainText()

    def is_in_background(self) -> bool:
        """Hidden in the tray, minimized, or simply not the window that has the focus."""
        return not self.isVisible() or self.isMinimized() or not self.isActiveWindow()

    def replace_text(self, text: str):
        """Replace all text with the recognised text (one undo step brings the old text back)."""
        cursor = self.text_edit.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.insertText(text + "\n")
        self.text_edit.setTextCursor(cursor)
        self.text_edit.moveCursor(QTextCursor.MoveOperation.End)

    def append_text(self, text: str):
        """Add recognised text at the end, on a new line when there is text already."""
        cursor = self.text_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        existing = self.text_edit.toPlainText()
        cursor.beginEditBlock()                               # one Ctrl+Z takes the whole recording away
        if existing and not existing.endswith("\n"):
            cursor.insertText("\n")
        cursor.insertText(text + "\n")
        cursor.endEditBlock()
        self.text_edit.setTextCursor(cursor)
        self.text_edit.ensureCursorVisible()

    def insert_text(self, text: str):
        """Put a recording's text where the cursor is, like typing: selected text is replaced (Ctrl+Z brings it
        back), spaces are added where words would touch. With the cursor at the very end (where it is after a
        file transcript, or by default) each recording goes on a new line, as before. A whole selected text that
        holds a file transcript is never replaced: the recording goes after it."""
        cursor = self.text_edit.textCursor()
        document = self.text_edit.document()
        last = document.characterCount() - 1                  # the position after the last character
        if cursor.hasSelection():
            whole = cursor.selectionStart() == 0 and cursor.selectionEnd() >= last
            if whole and self.holds_file_transcript():
                cursor.clearSelection()
                cursor.movePosition(QTextCursor.MoveOperation.End)
        if not cursor.hasSelection() and cursor.position() >= last:   # at the end: a new line, as before
            self.text_edit.setTextCursor(cursor)
            self.append_text(text)
            return
        cursor.beginEditBlock()                               # replacing a selection: one Ctrl+Z restores it
        if cursor.hasSelection():
            cursor.removeSelectedText()
        position = cursor.position()
        before = document.characterAt(position - 1) if position > 0 else ""
        after = document.characterAt(position) if position < document.characterCount() - 1 else ""
        space_before = bool(before) and not before.isspace() and before not in "([{\"'„« "
        space_after = bool(after) and not after.isspace() and after not in ".,;:!?)]}\"'» "
        cursor.insertText((" " if space_before else "") + text + (" " if space_after else ""))
        cursor.endEditBlock()
        self.text_edit.setTextCursor(cursor)
        self.text_edit.ensureCursorVisible()

    # --------------------------------------------------------- settings
    def open_settings(self, tab: Optional[int] = None):
        if self._settings_open:                  # asked again from the tray: the dialog is already there
            self.restore_window()
            return
        if self._recording or self._busy:
            self.statusBar().showMessage("Finish the current recording first.", 3000)
            return
        from spette.settings_dialog import SettingsDialog
        self.restore_window()
        self.hotkey.stop()                       # no recording while the keys are being chosen
        self._settings_open = True
        self._refresh_state()
        found = None
        try:
            dialog = SettingsDialog(self.settings, self, file_transcript_open=self.holds_file_transcript())
            if tab is not None:
                dialog.tabs.setCurrentIndex(tab)
            if dialog.exec():
                found = getattr(dialog, "update_found", None)      # Check now found a newer version
        finally:
            self._settings_open = False
        if not self._quitting:                   # Quit from the tray while the dialog was open: stay stopped
            self.apply_settings()
            if found is not None and self._ready_update is None and self._update_download is None:
                self._pending_update = found
        self._refresh_state()                    # also offers that update, now that SpeTte is idle

    # -------------------------------------------------------- recording
    def toggle_recording(self):
        if self._file_worker is not None:        # the Record button is the Cancel button during a file job
            self.cancel_files()
            return
        if self._busy or self._settings_open:    # no recording while the settings are half changed
            return
        if self._recording:
            self._stop_recording()
        else:
            self._start_recording()

    def _set_idle_buttons(self):
        self.record_button.setText(RECORD_TEXT)
        self.record_button.setEnabled(True)

    def _start_recording(self):
        available, reason = microphone_support_status()
        if not available:
            self.statusBar().showMessage(f"❌ {reason}", 8000)
            return
        if self._recording_thread is not None and self._recording_thread.isRunning():
            self.statusBar().showMessage("The previous recording is still closing, try again in a moment.", 4000)
            return
        stt = self.settings.stt
        self._whisper_idle.stop()                # the model is about to be used: do not unload it meanwhile
        self._background_recording = self.is_in_background()
        self._recording = True
        self.record_button.setText(STOP_TEXT)
        self._refresh_state()
        limit = stt.recording_limit()
        self.statusBar().showMessage(f"🎤 Recording... press Stop when done (stops by itself after {limit} s)")
        self._recording_thread = AudioRecordingThread(device_index=stt.device_index, device_name=stt.device_name)
        self._recording_thread.recording_finished.connect(self._on_recording_finished)
        self._recording_thread.recording_error.connect(self._on_recording_error)
        self._recording_thread.start()
        self._timeout.start(limit * 1000)
        self._preload_local_model()

    def _stop_recording(self):
        if not self._recording:
            return
        self._timeout.stop()
        self._recording = False
        if self._recording_thread and self._recording_thread.isRunning():
            self._recording_thread.stop_recording()
        self.record_button.setEnabled(False)
        self.record_button.setText("⏳ Finishing...")
        self._refresh_state()

    def _on_timeout(self):
        if self._recording:
            self._stop_recording()
            self.statusBar().showMessage("Longest recording time reached, transcribing...", 3000)

    def _preload_local_model(self):
        """Load the local model while the user is still speaking (in the background: it can take seconds)."""
        stt = self.settings.stt
        if stt.provider != "whisper":
            return
        threading.Thread(target=self._preload_worker, args=(stt.whisper_model, stt.whisper_device,
                                                            stt.gpu_prompt_declined), daemon=True,
                         name="stt-preload").start()

    def _preload_worker(self, model: str, device: str, declined: bool):
        try:
            from spette import local_stt
            if device != "cpu" and not declined and local_stt.gpu_libs_missing():
                return   # the GPU libraries are offered first; do not load a CPU model meanwhile
            plan = local_stt.resolve_plan(model, device)
            local_stt.preload(plan)
        except Exception as e:
            self.logger.debug(f"Model preload skipped: {e}")

    def _on_recording_finished(self, audio_data):
        self._timeout.stop()
        self._recording = False
        self._recording_cut = bool(self._recording_thread is not None and self._recording_thread.interrupted)
        self._refresh_state()
        if not audio_data or len(audio_data.frame_data) == 0:
            self._set_idle_buttons()
            self.statusBar().showMessage("❌ No audio was captured. Check the microphone in Settings.", 6000)
            return
        self._start_transcription(audio_data)

    def _on_recording_error(self, message: str):
        self._timeout.stop()
        self._recording = False
        self._set_idle_buttons()
        self._refresh_state()
        self.logger.error(f"Recording error: {message}")
        self.statusBar().showMessage(f"❌ Recording failed: {message}", 8000)

    # ---------------------------------------------------- transcription
    def _set_busy(self, busy: bool):
        self._busy = busy
        self.record_button.setEnabled(not busy)
        self.record_button.setText("⏳ Working..." if busy else RECORD_TEXT)
        self._refresh_state()

    def _start_transcription(self, audio_data):
        from spette.workers import TranscriptionWorker
        stt = self.settings.stt
        if self._offer_gpu_libraries(audio_data):
            return                                  # the transcription starts after the download
        worker = TranscriptionWorker(audio_data, stt.provider, stt.language, stt.whisper_model, stt.whisper_device)
        worker.status.connect(self.statusBar().showMessage)
        worker.result_ready.connect(self._on_transcription_ready)
        worker.error.connect(lambda msg: self.statusBar().showMessage(f"❌ {msg}", 10000))
        worker.finished.connect(lambda w=worker: self._on_transcription_finished(w))
        self._transcription_worker = worker
        self._set_busy(True)
        worker.start()

    def _on_transcription_ready(self, text: str):
        if not text:
            self.statusBar().showMessage("❌ Could not understand the audio.", 6000)
            return
        stt = self.settings.stt
        background = self._background_recording
        kept = ""
        if background and stt.background_replace and self.holds_file_transcript():
            # a file transcript (maybe hours of work) is never replaced by a dictation: inserted into it instead
            self.insert_text(text)
            if not self._overwrite_warned:          # said once per document (until the window is emptied)
                self._overwrite_warned = True
                kept = (" The window holds a file transcript, so the recording was inserted at the cursor instead "
                        "of replacing the text.")
        elif background and stt.background_replace:
            self.replace_text(text)
        else:
            self.insert_text(text)
        copied = background and stt.background_copy
        if copied:
            QGuiApplication.clipboard().setText(text)
        note = (" The microphone stopped early: the end may be missing." if self._recording_cut else "") + kept
        self.statusBar().showMessage("✅ Done." + (" Copied to the clipboard." if copied else "") + note,
                                     10000 if note else 5000)
        self._flash_done(bool(copied))             # green for a moment, whether the window is in front or not
        if not self.isVisible() and self._tray_available:
            note = "Copied to the clipboard." if copied else "Open SpeTte to copy it."
            self.tray.showMessage(APP_NAME, f"Text added ({len(text)} characters). {note}" + kept,
                                  QSystemTrayIcon.MessageIcon.Information, 6000 if kept else 4000)

    def holds_file_transcript(self) -> bool:
        """The window holds a file transcript: one was added (until the window is emptied), or its heading is in
        the text (also after Clear text and Ctrl+Z)."""
        return self._file_text_in_window or transcript.holds_transcript(self.text_edit.toPlainText())

    def _on_text_changed(self):
        if self.text_edit.document().isEmpty():     # a new document: protection and its one-time note start over
            self._file_text_in_window = False
            self._overwrite_warned = False

    def _on_transcription_finished(self, worker):
        if self._transcription_worker is worker:
            self._transcription_worker = None
            self._set_busy(False)
            self._whisper_idle.start(self.idle_unload_ms)
        worker.deleteLater()

    # ------------------------------------------------- audio and video files
    def choose_files(self):
        """Pick one or more audio or video files and transcribe them one after another."""
        if self._choosing_files:                 # asked again from the tray: the dialog is already open
            self.restore_window()
            return
        if not self._can_take_files():
            return
        self.restore_window()
        self._choosing_files = True
        try:
            paths, _ = QFileDialog.getOpenFileNames(self, "Transcribe audio or video files",
                                                    self.settings.last_folder(), transcript.file_filter())
        finally:
            self._choosing_files = False
        if paths and not self._quitting:
            import os
            self.settings.set_last_folder(os.path.dirname(paths[0]))
            self.transcribe_files(paths)

    def _can_take_files(self) -> bool:
        if self._settings_open:
            return False
        if self._recording or (self._busy and self._file_worker is None):
            self.statusBar().showMessage("Finish the current recording first.", 3000)
            return False
        return True

    def transcribe_files(self, paths):
        """Queue files; the first starts at once when nothing else runs."""
        if not paths or not self._can_take_files():
            return
        self._file_queue.extend(str(p) for p in paths)
        if self._file_worker is None:
            self._file_failures = []
            self._next_file()
        else:
            self.statusBar().showMessage(f"{len(paths)} more file(s) queued; they follow the current one.", 4000)

    def _next_file(self):
        from spette.workers import FileTranscriptionWorker
        path = self._file_queue.pop(0)
        stt = self.settings.stt
        self._whisper_idle.stop()                # the model is in use: do not unload it meanwhile
        from spette.settings import transcript_folder
        language = None if stt.file_language == "auto" else stt.language     # None: Whisper detects it
        folder = transcript_folder(stt) if stt.save_transcripts else None     # saved by the worker, off this thread
        worker = FileTranscriptionWorker(path, language, stt.whisper_model, stt.whisper_device,
                                         stt.file_timestamps, save_folder=folder)
        worker.status.connect(self._on_file_status)
        worker.progress.connect(self.progress_bar.setValue)
        worker.result_ready.connect(self._on_file_ready)
        worker.saved.connect(self._on_file_saved)
        worker.save_failed.connect(self._on_file_save_failed)
        worker.error.connect(self._on_file_error)
        worker.finished.connect(lambda w=worker: self._on_file_finished(w))
        self._file_worker = worker
        self._file_result_received = False      # a cancelled job may still deliver the part already finished
        self._set_busy(True)
        self.record_button.setText(CANCEL_FILE_TEXT)
        self.record_button.setEnabled(True)
        self.record_button.setToolTip("Stop transcribing the file (and the queued ones)")
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        worker.start()

    def _on_file_status(self, message: str):
        waiting = len(self._file_queue)
        self.statusBar().showMessage(message + (f" ({waiting} more waiting)" if waiting else ""))

    def cancel_files(self):
        if self._file_worker is None:
            return
        answer = QMessageBox.question(self, "Cancel the transcription?",
                                      "Stop transcribing the file" + (" and the queued ones" if self._file_queue
                                                                      else "") + "?\n\nThe parts already finished "
                                      "(every 15 minutes of the file) are kept and saved; the rest is not "
                                      "transcribed.")
        worker = self._file_worker                  # the next file may have started while the question was open
        if answer != QMessageBox.StandardButton.Yes or worker is None:
            return
        self._file_queue.clear()
        worker.requestInterruption()
        self.record_button.setEnabled(False)
        self.record_button.setText("⏳ Cancelling...")
        self.statusBar().showMessage("Cancelling...")

    def _on_file_ready(self, text: str):
        self.append_text(text)
        self._file_text_in_window = True            # from now on a dictation never replaces the window's text
        self._file_result_received = True
        self._flash_done(False)
        if not self.isVisible() and self._tray_available:
            self.tray.showMessage(APP_NAME, "A file's transcript was added. Open SpeTte to see it.",
                                  QSystemTrayIcon.MessageIcon.Information, 4000)

    def _on_file_saved(self, path: str):
        from pathlib import Path
        self.statusBar().showMessage(f"✅ Transcript saved as {Path(path).name} (📁 opens the folder).", 8000)

    def _on_file_save_failed(self, reason: str):
        self.statusBar().showMessage(f"⚠ The transcript is in the window but could not be saved to the folder "
                                     f"({reason}). Copy it, or choose another folder in Settings.", 15000)

    def open_transcripts_folder(self):
        from pathlib import Path
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        from spette.settings import transcript_folder
        folder = Path(transcript_folder(self.settings.stt))
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.statusBar().showMessage(f"❌ The transcripts folder cannot be created ({type(e).__name__}). Choose "
                                         "another one in Settings.", 10000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _on_file_error(self, message: str):
        self._file_failures.append(message)
        self.statusBar().showMessage(f"❌ {message}", 10000)

    def _on_file_finished(self, worker):
        if self._file_worker is worker:
            self._file_worker = None
            cancelled = worker.isInterruptionRequested()
            if self._file_queue and not cancelled and not self._quitting:
                self._next_file()
            else:
                self.progress_bar.setVisible(False)
                self.record_button.setToolTip("Start recording; press again to stop and turn the speech into text")
                self._set_busy(False)
                self._whisper_idle.start(self.idle_unload_ms)
                if cancelled:
                    self.statusBar().showMessage(
                        "File transcription cancelled." + (" The part already finished was added and saved."
                                                          if self._file_result_received else ""), 8000)
                elif self._file_failures:          # later files may have covered the message: all of them again
                    self.statusBar().showMessage("❌ " + " · ".join(self._file_failures), 15000)
        worker.deleteLater()

    @staticmethod
    def _media_paths(mime) -> list:
        if mime is None or not mime.hasUrls():
            return []
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and transcript.is_media_file(u.toLocalFile())]

    def _handle_drag(self, event) -> bool:
        """Drag and drop of audio or video files; True when the event was about such files."""
        paths = self._media_paths(event.mimeData())
        if not paths:
            return False
        event.acceptProposedAction()
        if event.type() == QEvent.Type.Drop:
            self.transcribe_files(paths)
        return True

    def eventFilter(self, obj, event):
        if (obj is self.text_edit.viewport()
                and event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop)
                and self._handle_drag(event)):
            return True
        return super().eventFilter(obj, event)

    def dragEnterEvent(self, event):
        if not self._handle_drag(event):
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        if not self._handle_drag(event):
            super().dropEvent(event)

    # ------------------------------------------------------------- updates
    def _setup_updates(self):
        """A first look shortly after the start, then once a day; only with "look for a new version" on."""
        self.update_first_check_ms = 20 * 1000
        self.update_interval_ms = 24 * 60 * 60 * 1000
        self._update_worker = None              # asking GitHub
        self._update_download = None            # downloading an update
        self._pending_update = None             # a newer release, offered once SpeTte is idle
        self._ready_update = None               # (release, file) downloaded and checked, installed once idle
        self._offering_update = False           # an update question is showing
        self._update_note_for = ""              # the release the tray already told about
        self._update_first = QTimer(self)
        self._update_first.setSingleShot(True)
        self._update_first.timeout.connect(self.check_for_updates)
        self._update_first.start(self.update_first_check_ms)
        self._update_daily = QTimer(self)
        self._update_daily.timeout.connect(self.check_for_updates)
        self._update_daily.start(self.update_interval_ms)
        self._update_ask = QTimer(self)             # the one-time question whether to look for updates at all
        self._update_ask.setSingleShot(True)
        self._update_ask.timeout.connect(self._ask_about_updates)
        if not self.settings.stt.update_asked:
            self._update_ask.start(3000)
        QTimer.singleShot(0, self._clean_updates)
        self._restore_text_after_update()

    # the text in the window survives the restart of an update (it is the user's work, maybe a long transcript)
    @staticmethod
    def _restore_file():
        from spette.paths import get_data_dir
        return get_data_dir() / "text-before-update.txt"

    def _save_text_for_restart(self) -> None:
        text = self.text_edit.toPlainText()
        if text.strip():
            try:
                self._restore_file().write_text(text, encoding="utf-8")
            except OSError as e:
                self.logger.warning(f"The text could not be kept for the restart: {type(e).__name__}")

    def _restore_text_after_update(self) -> None:
        path = self._restore_file()
        try:
            if not path.is_file():
                return
            text = path.read_text(encoding="utf-8")
            path.unlink()                               # read once, then gone: it is the user's private text
        except OSError as e:
            self.logger.warning(f"The text from before the update could not be read: {type(e).__name__}")
            return
        if text and not self.text_edit.toPlainText():
            self.text_edit.setPlainText(text)
            self.text_edit.moveCursor(QTextCursor.MoveOperation.End)
            self.statusBar().showMessage("Updated. The text from before the update is back.", 8000)

    def _ask_about_updates(self):
        """Once, at the first start: may SpeTte contact GitHub at all? (Nothing is contacted before the answer.)"""
        stt = self.settings.stt
        if stt.update_asked:
            return
        if not self._is_idle() or not self.isVisible():
            self._update_ask.start(30 * 1000)          # later, when nothing else goes on and the window is seen
            return
        self._offering_update = True
        try:
            allowed = self._ask_update_permission()
        finally:
            self._offering_update = False
        stt.update_asked, stt.update_check = True, allowed
        self.settings.save()
        if allowed:
            self._update_first.start(3000)

    def _ask_update_permission(self) -> bool:
        answer = QMessageBox.question(
            self, "Look for updates?",
            "Should SpeTte look for new versions on GitHub?\n\nIt asks github.com for SpeTte's list of releases when "
            "it starts and once a day. Nothing else is sent, your speech never leaves the computer, and it always "
            "asks before downloading anything.\n\nYou can change this in Settings > Window and shortcut.")
        return answer == QMessageBox.StandardButton.Yes

    def _clean_updates(self):
        from spette import updater
        updater.clean_updates_dir()

    def check_for_updates(self):
        """The automatic look (Settings > Check now has its own). Quiet when nothing is found or GitHub fails."""
        stt = self.settings.stt
        if (not stt.update_check or self._quitting or self._update_worker is not None
                or self._update_download is not None or self._ready_update is not None):
            return
        from spette.workers import UpdateCheckWorker
        worker = UpdateCheckWorker(stt.update_channel, stt.update_skipped)
        worker.found.connect(self._on_update_found)
        worker.error.connect(lambda message: self.logger.info(f"Update check: {message}"))
        worker.finished.connect(lambda w=worker: self._on_update_check_finished(w))
        self._update_worker = worker
        worker.start()

    def _on_update_check_finished(self, worker):
        if self._update_worker is worker:
            self._update_worker = None
        worker.deleteLater()

    def _on_update_found(self, release):
        self._pending_update = release
        self._offer_update_when_idle()

    def _is_idle(self) -> bool:
        """Nothing the user is doing would be disturbed by a question (or interrupted by a restart)."""
        return not (self._recording or self._busy or self._settings_open or self._choosing_files or self._quitting
                    or self._offering_update or self._file_worker is not None)

    def _offer_update_when_idle(self):
        if (self._pending_update is None and self._ready_update is None) or not self._is_idle():
            return                              # asked again when the state changes (_refresh_state)
        if not self.isVisible():                # in the tray: a note now, the question when the window is opened
            release = self._ready_update[0] if self._ready_update else self._pending_update
            if self._tray_available and self._update_note_for != release.tag:
                self._update_note_for = release.tag
                self.tray.showMessage(APP_NAME, f"SpeTte {release.version} is available. Open SpeTte to update.",
                                      QSystemTrayIcon.MessageIcon.Information, 5000)
            return
        if self._ready_update is not None:
            self._offer_install()
        else:
            self._offer_update()

    def _offer_update(self):
        from spette import updater
        release, self._pending_update = self._pending_update, None
        kind = updater.install_kind()
        asset = updater.asset_for(release, kind)
        self._offering_update = True
        try:
            choice = self._ask_update(release, asset, kind)
        finally:
            self._offering_update = False
        if choice == "update" and asset is not None:
            self._download_update(release, asset)
        elif choice == "update":
            from PyQt6.QtCore import QUrl
            from PyQt6.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl(release.page_url))
        elif choice == "skip":
            self.settings.stt.update_skipped = release.version
            self.settings.save()
            self.statusBar().showMessage(f"SpeTte {release.version} will not be offered again (newer versions will).",
                                         6000)
        else:
            self.statusBar().showMessage("Update postponed. Settings > Check now offers it again.", 5000)

    def _ask_update(self, release, asset, kind) -> str:
        """'update', 'later' or 'skip'."""
        from spette import updater
        from spette.version import __version__
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Update available")
        box.setText(f"SpeTte {release.version}{' (beta)' if release.beta else ''} is available. "
                    f"You have {__version__}.")
        if asset is not None:
            box.setInformativeText(f"Update now downloads it ({asset.size // (1024 * 1024)} MB) from GitHub, checks "
                                   "it and asks before it restarts SpeTte to install it. You can keep working "
                                   "meanwhile.")
        else:
            box.setInformativeText(f"This copy is {updater.describe_kind(kind)}, so it cannot install the update "
                                   "itself. Open the download page to get the new version.")
        if release.notes:
            box.setDetailedText(release.notes[:4000])
        update = box.addButton("Update now" if asset is not None else "Open download page",
                               QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        skip = box.addButton("Skip this version", QMessageBox.ButtonRole.DestructiveRole)
        box.exec()
        clicked = box.clickedButton()
        return "update" if clicked is update else "skip" if clicked is skip else "later"

    def _download_update(self, release, asset):
        from spette.workers import UpdateDownloadWorker
        worker = UpdateDownloadWorker(asset)
        worker.progress.connect(
            lambda share, v=release.version: self.statusBar().showMessage(f"Downloading SpeTte {v}: {share}%"))
        worker.done.connect(lambda path, r=release: self._on_update_downloaded(r, path))
        worker.error.connect(lambda message: self.statusBar().showMessage(f"❌ {message}", 10000))
        worker.finished.connect(lambda w=worker: self._on_update_download_finished(w))
        self._update_download = worker
        self.statusBar().showMessage(f"Downloading SpeTte {release.version}...")
        worker.start()

    def _on_update_downloaded(self, release, path):
        self._ready_update = (release, path)
        self.statusBar().showMessage(f"SpeTte {release.version} is downloaded and checked.", 5000)

    def _on_update_download_finished(self, worker):
        if self._update_download is worker:
            self._update_download = None
        worker.deleteLater()
        self._offer_update_when_idle()

    def _offer_install(self):
        from spette import updater
        release, path = self._ready_update
        self._ready_update = None
        self._offering_update = True
        try:
            restart = self._ask_install(release)
        finally:
            self._offering_update = False
        if not restart:
            updater.discard(path)
            self.statusBar().showMessage("The update was not installed. Settings > Check now offers it again.", 6000)
            return
        if not self._is_idle():                 # a recording started (shortcut, tray) while the question was open
            self._ready_update = (release, path)
            self.statusBar().showMessage("The update installs when the current work is finished.", 6000)
            return
        self._save_text_for_restart()
        try:
            updater.install(path, updater.install_kind())
        except updater.UpdateError as e:
            self._restore_file().unlink(missing_ok=True)
            self.statusBar().showMessage(f"❌ {e}", 12000)
            return
        self.logger.info(f"Installing the update to {release.version}")
        self.quit_app()                         # the installer (or the new AppImage) starts SpeTte again

    def _ask_install(self, release) -> bool:
        answer = QMessageBox.question(
            self, "Install the update?",
            f"SpeTte {release.version} is downloaded and checked. Restart SpeTte now to install it?\n\n"
            "The text in the window is kept.")
        return answer == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------ GPU libraries
    def _offer_gpu_libraries(self, audio_data) -> bool:
        """Offer (once) the one-time NVIDIA library download. True when a download was started."""
        stt = self.settings.stt
        if (stt.provider != "whisper" or stt.whisper_device == "cpu" or stt.gpu_prompt_declined
                or self._gpu_download_failed):
            return False
        try:
            from spette import local_stt
            hardware = local_stt.cached_hardware()      # never wait for the detection here
            if hardware is None or not hardware.libs_missing:
                return False
            gpu = hardware.gpu_name
        except Exception as e:
            self.logger.debug(f"GPU library check skipped: {e}")
            return False
        self._set_busy(True)            # the recording waits for this answer: no new recording meanwhile (shortcut, tray)
        answer = QMessageBox.question(
            self, "Use the graphics card?",
            f"Your {gpu} can transcribe much faster than the processor, but it needs NVIDIA's CUDA libraries "
            "(about 1 GB, downloaded once from PyPI, checksum-verified).\n\nDownload them now?\n\n"
            "Choosing No keeps using the processor and will not ask again.")
        self._set_busy(False)
        if self._quitting:              # Quit from the tray while the question was open: start nothing
            return True
        if answer != QMessageBox.StandardButton.Yes:
            stt.gpu_prompt_declined = True
            self.settings.save()
            return False
        from spette.workers import CudaDownloadWorker
        worker = CudaDownloadWorker(self)
        worker.status.connect(self.statusBar().showMessage)
        worker.done.connect(lambda: self._after_gpu_download(audio_data, None))
        worker.error.connect(lambda msg: self._after_gpu_download(audio_data, msg))
        worker.finished.connect(worker.deleteLater)
        self._cuda_worker = worker
        self._set_busy(True)
        worker.start()
        return True

    def _after_gpu_download(self, audio_data, error: Optional[str]):
        if error:
            self.statusBar().showMessage(f"❌ {error} Transcribing on the processor instead.", 8000)
            self._gpu_download_failed = True
        self._set_busy(False)
        self._start_transcription(audio_data)

    # ------------------------------------------------------------ closing
    def closeEvent(self, event):
        if not self._quitting and self.settings.stt.close_to_tray and self._tray_available:
            event.ignore()                      # keep running in the tray
            self._hide_to_tray()
            return
        self.hotkey.stop()
        self.tray.hide()
        if self._recording:
            self._timeout.stop()
            self._recording = False
            if self._recording_thread:
                self._recording_thread.stop_recording()
        self._file_queue.clear()
        stop_workers([self._recording_thread, self._transcription_worker, self._file_worker, self._cuda_worker,
                      self._update_worker, self._update_download], 2000)
        self.settings.set_geometry(self.saveGeometry())
        super().closeEvent(event)
        QApplication.quit()
