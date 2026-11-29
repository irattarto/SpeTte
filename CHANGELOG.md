# Changelog

## [Unreleased]

## [0.6.0-beta.5] - 2026-11-29

### Fixed
- **A cancelled or failed file job no longer loses everything**: the parts already finished (every 15 minutes of the file) are kept, saved and added to the window, with "cancelled at …" or "stopped by an error at …, the rest is not transcribed" in the heading.
- **Saving a transcript can no longer freeze the window**: it happens in the transcription's own thread (a slow or unreachable network folder used to hold the window), and before the text is handed over, so it is on disk whatever happens next.
- **A graphics card with little memory is no longer given up for the session** because of the faster batched mode for files: it is tried again with one window at a time first. The batch size follows the card's memory; on the processor only 2 windows go together, so the progress bar and Cancel react within a minute or so.
- **A full stop before a lowercase word no longer starts a new line.** 0.6.0-beta.4 did that on long lines, but in a real Hungarian recording it cut a sentence in two: Whisper had put a full stop inside it ("a válasza. arra, hogy"). Long lines are still cut at commas.
- **Sentence lines in other languages**: Japanese and Chinese came out as one endless line (`。` was not known as a sentence end, and the words have no spaces between them); a Spanish question after a sentence (`Hola. ¿Qué tal?`) stayed on the same line; abbreviations and initials split a sentence ("Dr. Smith", "z. B.", "J. K. Rowling", Hungarian "pl.", "ld.").

## [0.6.0-beta.4] - 2026-11-29

### Added
- **File transcripts are saved at once** as text files (`<file name> - transcript <date> <time>.txt`, never overwriting one) in `Documents\SpeTte transcripts`. The new **📁** button next to Transcribe file and the tray menu open the folder; Settings can choose another folder or switch saving off.

### Changed
- **A recording goes where the cursor is**, like typing: click into the text and dictate there; selected text is replaced by the recording. With the cursor at the end (where it is after a file transcript, or by default) each recording starts a new line, as before. Each recording is one Ctrl+Z step (before, a recording on a new line took two).

### Fixed
- **A recording no longer overwrites a file transcript.** With "each new recording replaces the previous text" on, a recording made while SpeTte was in the background replaced the whole window, file transcript included. While the window holds a file transcript, recordings now go to the cursor instead, whatever the setting says (selecting the whole transcript does not let one replace it either); SpeTte says so the first time per document, and Settings explains it under that option (and warns while a transcript is in the window). Clear text starts a new document; Ctrl+Z after it brings the protection back with the transcript.
- **Words split between two lines** ("nehézség" / "Gek" for "nehézségek") and **sentences cut into several lines**: Whisper decoded a file in 30-second windows one after another, and a window could end inside a word. Files are now cut at the pauses of the speech first (faster-whisper's batched mode), and the lines are rebuilt from the words: one line per sentence, timed by its first word, a piece of a word joined to the word it continues, dates such as "2024. november 29." kept together, and long sentences cut at commas. Measured on test recordings with short pauses: lines starting in the middle of a sentence went from 17 of 18 to none, and the file was transcribed faster (7.1 s instead of 8.9 s for 91 s of speech).

## [0.6.0-beta.3] - 2026-11-29

### Added
- **Build attestations**: every release file comes with a signed record that it was built by this repository's GitHub workflow from a given commit (`gh attestation verify <file> --repo irattarto/SpeTte`). The files are not code-signed yet.

### Fixed
- **Long files no longer need memory in proportion to their length**: a file is read and transcribed in pieces of about 15 minutes, each ending at the quietest moment of its last 20 seconds (never inside a word), with the timecodes running on across the pieces. Measured: a 1-hour file needed 673 MB just for its sound, now 84 MB, the same for 2 hours. The progress bar follows the whole file (also for browser recordings such as Jitsi's, which state no length), and a detected language is taken from the first piece with speech and kept for the rest.
- **Timecodes in file transcripts are more exact**: with timestamps on, each line gets the time of its first word (Whisper's word timing) instead of Whisper's estimate for the whole line, which could be 2–3 seconds off. Measured on a test recording: the largest error went from 3 s to under 1 s.

## [0.6.0-beta.2] - 2026-11-29

Versions before this one cannot update themselves: install this one by hand once, later versions are offered by SpeTte.

### Added
- **Updates from GitHub**: at the first start SpeTte asks once whether it may look for new versions (nothing is contacted before the answer). Then it looks 20 seconds after it starts and once a day, for stable releases only (default) or beta releases too (Settings > Window and shortcut > Updates, with **Check now**). It asks first (**Update now**, **Later**, **Skip this version**, with the release notes), never during a recording or a transcription, and notes it in the tray when hidden. The Windows installer version and the AppImage download the update, check its size and SHA-256 checksum against GitHub's, ask before restarting (again later if a recording started meanwhile), install it and start again, with the text in the window kept. On Windows the setup starts only once SpeTte has quit. Portable copies and source checkouts get the download page.
- **Language of files**: Whisper detects the language of each file by default (a meeting in another language is no longer forced into the recording language); Settings can keep the recording language instead.

### Changed
- `spette/version.py` holds the full release name (`0.6.0-beta.2`), so a beta knows it is a beta; the build requires the release tag to be exactly that version.
- The Windows installer can run as an update: with `/RESTARTAPP=1` it starts SpeTte again after a silent install, and it closes a running SpeTte first. The build tests exactly that: a silent update over a running SpeTte.

### Fixed
- A test that should simulate a slow model download made a real 3 GB download in its throwaway process (it still replaced the function that "Download now" no longer calls).

## [0.6.0-beta.1] - 2026-11-29

### Added
- **Transcribe audio and video files**: the 📂 Transcribe file button, the tray menu or dropping files onto the window. MP3, WAV, M4A, OGG, Opus, FLAC and more, and the sound of MP4, WEBM (Jitsi recordings), MKV, MOV and AVI videos. Several files are done one after another, with a progress bar and a Cancel button (it asks first; the recording shortcut never cancels a file). Always local Whisper. The text is added under a line with the file's name and length, with `[00:01:15]` timestamps or as paragraphs (a new Settings checkbox). Files without sound, files that are not audio or video and damaged files are explained in plain words; when only the end of a file is damaged, the transcript of the readable part is kept and its heading says so. The log never holds a file's name.

### Fixed
- A failed GPU run no longer turns the graphics card off for the whole session when the error was not the card's (for example no internet while a model downloads): the GPU is only given up when the CPU then succeeds. The message no longer blames the CUDA libraries.
- Switching to another model releases the old one first, so two models never share the graphics memory (which could run out and push the transcription onto the CPU).
- The window no longer freezes when the idle unload comes while a model is downloading: it tries again a minute later.
- **Download now** only downloads the model; it no longer loads it into the memory or the graphics card and keeps it there.
- System-wide shortcuts with Ctrl+Alt and a letter now work on keyboard layouts with AltGr (Hungarian, German, ...), where Ctrl+Alt+V types "@".
- An unplugged microphone stays chosen in Settings as "(not connected)": before, its old number could point at another device, and OK saved that one.
- While Settings is open, the tray menu can no longer open a second Settings window or start a recording, and Quit from the tray no longer restarts the shortcut listener.
- Google errors are recognised by whole words, so a message such as "could not generate an accurate result" is no longer reported as "too many requests".
- The log shows the real length of a recording (it assumed 16 kHz and showed about three times too much).
- While the "Use the graphics card?" question is open, the shortcut or the tray can no longer start a second recording.
- The Settings window asks the system keyring only once Google is chosen: a locked keyring on Linux can no longer hold the window for Whisper users.
- A GPU library download cut off by a crash or a forced exit no longer leaves a file of up to 700 MB in the data folder.
- The shortcut field in Settings names keys the same way as the system-wide listener, so they agree on AltGr layouts.
- An 8 GB graphics card is shown as 8 GB (cards report 8188 MB, which was rounded down to 7).
- A CUDA error that mentions "resolve" is no longer reported as a download problem.
- `--selfcheck` also checks that the bundled audio decoders (Opus, AAC, MP3, Vorbis, FLAC, WAV) are there.

### Changed
- The recording is handed to Whisper in memory instead of through a temporary WAV file, which a crash or a forced exit could leave behind in the temp folder.
- The Google key field says that only a Chromium Speech API key works there, not a Google Cloud key.
- Linux build: PyQt6 6.11 as on Windows (it was 6.9). Both builds: PyAV 18.1.1, because 18.1.0 was withdrawn from PyPI for a memory corruption bug when decoding audio.

## [0.5.0] - 2026-10-12

SpeTte is a speech-to-text program only again. Text to speech and the live voice transform were removed; the older history of the project was squashed into one commit.

### Removed
- **Text to speech** (system voices, the XTTS-v2 voice engine, My voices, audition clips, saving speech as audio) and the **live voice transform** (Seed-VC and the test effect). The code is kept outside this repository.
- The settings of the removed parts (`tts_*`, `live_*`) are no longer read or written; old values stay unused in the settings file. The `soundfile` dependency and the Qt Multimedia module are no longer needed. If you installed the voice engines earlier, their folders (`voice-engine`, `seedvc-engine`, `my_voices`, `auditions`, `live_test`) in SpeTte's data folder are no longer used and can be deleted.

### Added
- Google recognition: a clear **warning** in Settings (the audio goes to Google; the free shared key can be limited or switched off at any time) and plain **error messages** that tell apart: no connection, too many requests, a refused key (the shared one or yours), and audio that could not be understood. Each suggests local Whisper.
- An **optional Google API key** field in Settings. The key is kept only in the system keyring (Windows Credential Manager, Linux Secret Service): never in the settings file, the log or an error message. Without a keyring the field is disabled instead of storing the key in a file. "Remove key" deletes it.

### Fixed
- If the microphone stops by itself during a recording (for example a USB microphone is unplugged), the result now says that the end may be missing, instead of silently using the shorter recording.
- The model is no longer unloaded by the idle timer right after you start a new recording.
- The recognised text is no longer written to the log file when a segment is dropped as noise.

### Security
- The GPU library download now checks the files against fixed versions, SHA-256 hashes and sizes built into the program (before, the hash came from the same PyPI answer as the download address), only accepts the download address from `files.pythonhosted.org`, and refuses a download or an unpacked file that is larger than expected.
- Build: a release must now match the version in the program however it is started (before, only version tags were checked); a failed release creation or upload now fails the build; the tag name is no longer pasted into a script; tests are no longer a runtime dependency (`requirements-dev.txt`).

## [0.4.0-beta.14] - 2026-10-11

### Added
- Text to speech: **reading aloud starts with the first finished part** (XTTS voices): the text is made in parts, and each part is played as soon as it is ready while the next is made, so a long text no longer has to be finished first. The whole speech is still checked part by part as before; saving to a file is unchanged. If a part is not ready when the previous one ends, the playing waits for it.

## [0.4.0-beta.13] - 2026-10-11

### Added
- Text to speech: the **voice preparation is remembered** (last 8 voice samples, until the voice engine stops). The same sample always gives the same result, so a repeated speech no longer analyses it again (about 0.8 s saved per speech or per text part). A changed or replaced sample is analysed again.

## [0.4.0-beta.12] - 2026-10-11

### Added
- Text to speech: **faster speech generation** (experimental, graphics card only, on by default; Settings > Text to speech > Speech quality). The speech model's token-by-token decoding is redone with a fixed-size cache and recorded as a CUDA graph; sampling is the library's own (repetition penalty, temperature, top-k, top-p, in the same order). Tested on the processor against the library with a small random model: identical tokens, identical stop-token handling, identical filtered scores. On the graphics card it checks itself against the library's generation when the voice engine starts (greedy, same tokens) and falls back by itself; the speed test shows the times with and without it.
- Text to speech: **MP3** as a format for saving the speech (Settings > Text to speech > format, and in the Save audio dialog), next to WAV, FLAC and OGG. Variable bitrate, high quality, same sample rate as the speech.

## [0.4.0-beta.11] - 2026-10-11

### Added
- Text to speech: **Test speed...** (Settings > Text to speech > Speech quality). The voice engine makes a sentence a few times with the voice chosen in the main window and says how many seconds of speech it makes per second, where the time goes (preparing the voice, the speech model, the decoder, everything else), how many sound tokens per second the speech model writes, and how long the model needed to load. It is the measurement for deciding what to speed up.

## [0.4.0-beta.10] - 2026-10-11

### Fixed
- Seed-VC: loud moments of the converted voice had flat (clipped) tops, because the vocoder cuts its output at 0.99 and the soft limiter then only lowered that flat top. The vocoder's cut is lifted, and a block whose peak would be too high is turned down as a whole (smoothly), so there are no flat tops.

## [0.4.0-beta.9] - 2026-10-11

### Changed
- Seed-VC: the loudness of the converted voice now follows the loudness of the input a little (soft input such as a whisper or a laugh no longer comes out as loud as normal speech).

## [0.4.0-beta.8] - 2026-10-11

### Changed
- Live transform: it now changes into the voice chosen in the voice list of the main window (one list for speech and for the live transform). Your own voices use their sample; a built-in XTTS voice (about 50) uses its audition clip (press ▶ Audition once, or make the clips of all voices at once in Settings > Text to speech). Settings > Live transform can still set a different voice ("the voice chosen in the main window" is the default); an older plain voice name in the settings is converted.

## [0.4.0-beta.7] - 2026-10-10

### Fixed
- Seed-VC: in quiet moments the model turned background noise into loud speech-like babble (measured: input -93 dB, output -26 dB). Where the input block is only quiet noise (below about -44 dB, fully muted below -58 dB) the converted sound is now turned down smoothly.
- Seed-VC: the first moments after starting still held the warm-up noise (the gate was open and the buffers were not empty); the stream is now reset after the warm-up.

## [0.4.0-beta.6] - 2026-10-10

### Fixed
- Live transform: a stall at the first words (1.5 s of speech dropped): the first speech blocks were checked against the normal path, which costs a block's time each. The check now runs during the warm-up (it catches the same problems, because it runs after the graph is recorded), not while you speak.
- Loud peaks of the converted voice (the model can be louder than the input) are rounded off smoothly instead of being cut flat at full scale.

## [0.4.0-beta.5] - 2026-10-10

### Fixed
- Seed-VC faster mode produced loud, saturated noise that ignored the voice. Cause: the step sizes and the sequence length that the recorded CUDA graph reads were temporary variables that were freed after the recording, so later work overwrote their memory and the graph ran with garbage. They are kept for as long as the graph lives. (This was the real cause of the scraping sound; the drift fix of beta.4 was a separate, smaller problem.)
- The faster mode now computes the first three real speech blocks both ways and compares them. If the faster mode disagrees, it is switched off at once (with a message in the status bar) and the normal result is used, so a wrong graph can no longer produce garbage.

## [0.4.0-beta.4] - 2026-10-10

### Fixed
- Live transform: a continuous scraping sound with the faster mode. The clock-drift correction of the output stretched every 20 ms piece of sound on its own, which made a small jump 50 times a second (a pure tone came out only about 40 dB cleaner than the artifacts). It now stretches continuously across the pieces and only when the reserve is really off its target (a pure tone stays 60-100 dB above the artifacts).
- Seed-VC faster mode: the check at the start now also replays the graph with new input and refuses a graph that only repeats what it recorded.

### Added
- Live transform: **Save a test recording** (Settings > Live transform): keeps the first minute of what goes into the converter and what comes out, plus the settings, in the data folder (live_test), for finding sound problems.
- Seed-VC faster mode now also covers the speech encoder and the vocoder (measured on an RTX 4060 before this: model 543 -> about 35 ms, encoder about 25 ms and vocoder about 65 ms were left). The encoder normalises its input on the graphics card instead of copying it to the processor and back, and the vocoder no longer copies from the processor's memory or waits for the card (its inverse FFT is replaced by an equivalent that is checked against the original). Each part is recorded and checked separately and falls back by itself; the speed test says which parts are on.

## [0.4.0-beta.3] - 2026-10-10

### Fixed
- Settings: the window could become taller than the screen (the OK button out of reach). Every tab now scrolls and the window never opens taller than the screen.

### Added
- Seed-VC **Faster mode** (experimental, same quality): the diffusion loop is recorded as a CUDA graph and replayed, and a mask function that made the processor wait for the graphics card at every step is replaced. It checks itself against the normal result and falls back by itself; the speed test shows the times with and without it. Also no more progress-bar line per block in the worker log.

### Changed
- The Seed-VC speed test also shows the shortest block length each quality can comfortably handle.

## [0.4.0-beta.2] - 2026-10-10

### Fixed
- Live transform: gaps that happened even in silence (the microphone and the output device run on different clocks, so the waiting sound slowly ran out). The output keeps a reserve that grows after each gap and is held steady by playing a hair slower or faster.
- Live transform (Seed-VC): speech starts and ends were cut by the loudness gate, which is now much less strict (−62 dB, stays open 0.9 s).

### Added
- Live transform: **Speed / quality** (Fast, Balanced, Best) for Seed-VC and a **Test speed** button that measures the three on your graphics card, shows the time of each stage and selects the best one that is fast enough in real time.
- **Better XTTS speech:** long text is cut into short parts (XTTS swallows words beyond its per-sentence limit, 224 characters for Hungarian), every part is checked and made again with another seed when it sounds wrong, and the parts are joined with real pauses, short fades, an even volume and a peak limiter. New *Speech quality* settings: voice stability (very steady / steady / lively), the two helpers on or off, a *What sounds wrong?* guide that applies the matching settings, and *Make comparison clips...* to hear the three stability levels side by side.

## [0.4.0-beta.1] - 2026-10-10

### Added
- *Beta: the Seed-VC engine has only been tried with random weights so far; real-voice results on an NVIDIA card are still to be confirmed.*
- **Live transform with Seed-VC** (AI voice conversion without training): install it from Settings > Live transform > Install Seed-VC... (private Python environment with PyTorch, a few checksum-verified Seed-VC source files and the models, about 8 GB in all, NVIDIA graphics card needed). The live transform then changes your voice into one of your own voices with a delay of about half a second. Whisper and the XTTS engine only step aside from the graphics card if they would not fit together with it.

## [0.3.1] - 2026-10-10

### Fixed
- On silence or background noise (record, say nothing) the recognition no longer writes an invented phrase such as "thank you very much": text that Whisper itself rates as probably not speech is dropped
- Windows: the test run no longer aborts (a reference cycle around the single-instance sockets), and the voice-engine info file is replaced reliably when Windows briefly refuses
- Switching between speech to text and text to speech reloaded the XTTS model every time: the two engines now stay on the graphics card together when the free graphics memory allows, and one steps aside only when both do not fit.
- Settings window became sluggish once the XTTS voice engine was installed: every opening counted the tens of thousands of files of the engine on the window's thread. The size is now stored and, when missing, counted in the background; the voice count no longer waits for the Windows voice list either.

### Added
- My voices: a livelier reading text (statements, a question, an exclamation, a calm ending; about 25 seconds) in Hungarian, English and German, for a clone with more natural intonation. Any other text works too: only the recording matters
- **My voices:** record a sample of your own voice (a short text is shown to read) or add a sound file, and speak with it through XTTS (no training; Hungarian included). The sample is checked for length, volume, distortion and noise, the voice is named and needs a consent tick, and it appears first in the voice list. Samples live in the data folder, so removing the voice engine keeps them.
- Status icon (tray, taskbar and window): blue when idle, red while recording, **red and blue blinking while the speech is being turned into text**, and **green for about 2.5 seconds when the text is ready** (the tooltip then says whether it was also copied to the clipboard). Works whether the window is in front or not.

### Fixed (analysis of 0.3.0)
- Closing the Settings window or quitting no longer crashes or freezes while a background job runs; a second start of SpeTte only shows the running window.
- The voice-engine installation can be retried after a failure; engine and app dependencies are pinned and hash-checked; the engine's Python and Linux's library path no longer disturb each other.
- The shortcut handles AltGr, key repeat, lost key releases and Settings being open; the first recording no longer freezes the window; the graphics memory is handed over between recognition and XTTS.
- The Windows voice list is read correctly (byte order mark); voices load in the background; the microphone is remembered by name; Copy copies the selection; temporary speech files are deleted; audition clips ignore the speed setting; a failed engine removal is reported; the graphics card can be checked again; shortcut hints in Settings.
- Data folder is `%LOCALAPPDATA%\SpeTte` on Windows (moved once from the old place); the uninstaller asks whether to delete it; third-party licence notices added; `--selfcheck` for built packages.

### Added
- System tray: minimize to the tray and closing keeps SpeTte running in the tray, two separate options in Settings, both on by default. The tray icon (and the window icon) is blue when idle and red while recording; the tray menu shows or hides the window, starts or stops recording, opens the settings and quits.
- A system-wide recording shortcut (works while any program has the focus): any key, key combination or modifier-only combination such as Ctrl+Shift, chosen in Settings by pressing the keys; either press-to-start/press-to-stop or hold-to-record (push to talk). Default: F9.
- New application and tray icons.
- Background behaviour: when SpeTte is hidden in the tray, minimized or not the window in front, each new recording replaces the previous text (one undo step brings it back) and the recognised text is copied to the clipboard automatically. Two separate options in Settings, both on by default.

- Text to speech: a voice row with a voice drop-down, ▶ Audition, 🔊 Speak and 💾 Save audio (WAV, FLAC, OGG). Reads the selected text or all text, only when you press a button, never split. System voices (Windows speech, espeak-ng on Linux) work without any download. Audition clips are made once and kept; voices can be labelled and a male/female guess comes from the sample's pitch. New Text to speech tab in Settings (the settings window now has three tabs).

- Optional XTTS-v2 voice engine for high-quality voices (Hungarian and 16 other languages, many built-in voices without reference clips): installed from Settings > Text to speech by SpeTte itself (uv from PyPI creates a private Python environment with PyTorch and the XTTS library, then the model is downloaded; the non-commercial Coqui licence must be accepted). Runs in a separate process, needs an NVIDIA graphics card (otherwise the system voices stay in use), can be removed again. Audition clips for all voices in one go and an editor for voice labels (gender, age, accent, favourite, note).

### Changed
- The in-window F9 shortcut is replaced by the system-wide shortcut (same default key).

### Added
- First version: a window with Record, Clear text, Copy to clipboard and Settings; local Whisper recognition (GPU or CPU) and an optional Google recognizer; Windows installer and Linux AppImage builds.
