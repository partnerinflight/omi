# Second Brain — Omi to Obsidian

A local pipeline for one paired Omi and a Windows PC. The old Omi desktop,
mobile, cloud and web applications have been removed from this fork.

New agents: read [SYSTEM.md](SYSTEM.md) for the complete system contract,
implemented Hermes integration, operational boundaries, and known gaps.

For a fresh machine, use [single-checkout Windows setup](docs/install-windows.md).
`windows/setup.ps1` builds the app and MOSS, downloads configured engine/model
dependencies, verifies the installed packages, and installs the service.

```text
Omi CV1 → authenticated Wi-Fi upload :7331 → durable .opus recordings
  → SQLite queue → MOSS speech recognition + speaker labels
  → adaptive durable-memory scoring → selective VibeVoice refinement
  → final memory gate → source-linked Obsidian notes
                         ↘ filtered transcripts remain in the private archive
```

**SecondBrain** is a native Windows service with automatic delayed startup and
crash recovery. It supervises a Python worker and model subprocesses in a Windows
Job Object. It runs in Session 0 under a virtual service account, without login.
The separate **SecondBrain.Tray** app starts at user login. Hovering the icon
shows a compact status card; clicking it opens the Second Brain window with
**Overview** (health, receiver, queue, current stage, recent results),
**Speakers**, **People** and **Activity** pages. It follows the Windows light/dark
theme. Closing the window or exiting the tray leaves the service running. A stale
heartbeat is shown as stopped rather than falsely reporting idle.

The **Speakers** page lets you play snippets, replace anonymous labels with names,
and build local voice profiles for future recordings.
Name narrators `[AudioBook] - SpeakerName` to exclude conversation windows with
their confirmed or voice-matched identity from future vault publication and routing.
See [speaker review and setup](docs/speakers.md) for model setup and correction controls.

## Repository

| Path | Purpose |
|---|---|
| `omi/firmware/` | CV1 firmware, build tools, local receiver/BLE CLI and tests |
| `src/second_brain/adaptive/` | Imported v3 policy and MOSS/VibeVoice runners |
| `src/second_brain/` | Persistent queue, receiver integration, worker and vault writer |
| `windows/` | Native service, tray UI, installer, build and SCM smoke test |
| `config/` | Service/model configuration examples; no secrets |
| `tests/` | Policy, recovery, publication and full-loop contract tests |

The imported ZIP and modifications are recorded in [provenance](docs/import-provenance.md).
See [architecture](src/second_brain/ARCHITECTURE.md) for durability boundaries.

## Build on Windows

Requires Python 3.12+, .NET 10 SDK, and ffmpeg/ffprobe for tests/processing.
The resulting Windows x64 executables are self-contained; no .NET runtime is
needed on the target PC. Python and model runtimes are separate prerequisites.

```powershell
python -m pip install .\omi\firmware\scripts\omi-local .
python scripts\test.py
.\windows\build.ps1
```

The bundle is written to `dist\windows` (service, tray, Python wheels, install
scripts and examples). CI runs Linux receiver/native tests and a real Windows
Service Control Manager smoke test using synthetic audio and a deterministic
ASR fixture. Fixture success does **not** measure speech recognition accuracy.
To stage the full installer payload, see [Build the installer](docs/install-windows.md#build-the-installer-windows-box).

## Configure the engines

Copy `config\pipeline.example.json` to a private configuration file, then set
MOSS binary/model paths and VibeVoice's environment/local model directory to
match the Windows machine. `windows\setup-engines.ps1 -Config <file>` builds
pinned MOSS source (or accepts `-MossBinaryDir`), downloads its Q5_K model, and
prepares VibeVoice's environment and checkpoint. Model weights are downloaded
outside Git before unattended service use; use a **local directory** for
`vibe_7b_model`. The service runs with Hugging Face offline mode enabled.

The imported policy uses MOSS for the first pass, optional Hermes scoring
(disabled by default), and selective VibeVoice 7B refinement. `-SkipVibe7` can
be used when installing an initial MOSS-only service. Model IDs, device, dtype,
thresholds, threads and hotwords remain configurable.

Speaker linking (opt-in) gives each person one label across a recording instead of
one per chunk: `speaker_linking_command` (JSON list, the `nemo-speech` executable),
`speaker_linking_model` (Nemotron-3-Diarization GGUF; both `null` = off) and
`speaker_linking_max_seconds` (default 7200; longer recordings keep chunk labels) and
`speaker_linking_timeout_seconds` (optional; default 300 s plus half the recording length).
`windows\setup.ps1 -SpeakerLinking` builds NeMo-Speech.cpp and fetches the model; it needs
Visual Studio 2022 Build Tools (C++ workload), CMake 3.26+, Ninja and Git. Any linking
failure or timeout keeps chunk labels. See SYSTEM.md for cost and limits. The service's vault path
overrides the pipeline example's path. Its engine processes need no GUI.

## Install on the Windows receiver

Use an elevated PowerShell after building and configuring the engines. First
stop the old standalone `omi-local serve` process so port 7331 is available.
The installer refuses an occupied port; it never kills the old receiver.

```powershell
.\dist\windows\install.ps1 `
  -Python 'C:\Program Files\Python312\python.exe' `
  -PipelineConfig 'C:\SecondBrainConfig\pipeline.json' `
  -SecretFile "$env:USERPROFILE\.omi-local\upload-secret.hex" `
  -FfmpegDir 'C:\ffmpeg\bin' `
  -Vault 'C:\Users\Eugene\SecondBrain' `
  -IncomingDir 'D:\SecondBrain-Audio\incoming'
```

Replace paths with the actual installed paths. `IncomingDir` should be the
**same destination directory used by the existing receiver** to preserve resume
state and import completed recordings. It defaults to ProgramData for a fresh
install. Import the **existing pairing key**: the service must use the same key
already configured on Omi. The installer does not print it or generate a new
one. No firmware update/re-pairing is required for this service integration.

The installer creates `NT SERVICE\SecondBrain`, installs code under Program
Files and private state under `C:\ProgramData\SecondBrain`, grants read access
to the configured models/vault and modify access to `Omi\Conversations`, and
adds a TCP 7331 rule restricted to Private networks and LocalSubnet. It uses no
stored user password. Prefer machine-wide Python; Windows Store aliases and
mapped drive letters are unsuitable. The vault must be a local filesystem
folder available before login. Obsidian itself does not need to be open; any
separate sync client has its own login requirements.

In a normal (non-elevated) PowerShell for your own account:

```powershell
.\dist\windows\register-tray.ps1
```

The status card reads sanitized operational status. Speaker review separately
reads private snippets and submits naming commands through a user-restricted
local mailbox. It cannot read the pairing key or stop the service.

## Notes, archives and recovery

- Closed, checkpointed recordings are queued; a completed upload alone does
  not close a still-active recording. VOX/end markers remain authoritative.
- Durable windows create one deterministic Markdown note each under
  `Omi/Conversations`. Notes contain recording time, audio link, window offsets,
  engine, speaker-labelled transcript, content type and filtering reason.
- Anonymous speaker labels are scoped to chunks/windows (recording-wide with opt-in speaker linking). Confirmed voice profiles
  can attach names to future recordings with sufficiently strong evidence;
  ambiguous voices remain unidentified. VibeVoice's approximate timing cannot
  provide word-accurate boundaries or clean voice-enrollment samples.
- This is an additive vault writer, not a semantic merger into existing people,
  project or task notes. Existing notes are only read for novelty/hotwords.
- Filtered conversation remains in private job results and is not published.
- `meetings_enabled` (false): process Mac meeting captures from `incoming/meetings/` into one note
  each under `meetings_vault_folder` (default `Omi/Meetings`). The capture's microphone channel is
  attributed to `owner_name`; the meeting app's channel is diarized and voice-matched like Omi
  speakers. Meetings are never dropped by the memory gate; `[AudioBook]` speaker
  exclusions still apply. Meeting audio is retained.
  Captures uploaded before enabling are processed on the next scan.
  When an Omi recording overlaps a finished capture, the Omi segments the meeting already holds
  are dropped from its note; other speech the Omi heard (someone in the room) is kept. Room speech
  the Mac's microphone also picked up can instead appear in the meeting note, under `owner_name`
  (the mic channel is the owner), and is then dropped from the Omi note. An Omi
  recording whose meeting is still uploading waits for it (up to 24 hours). Dedupe needs the
  Omi's clock within 10 seconds of the Mac's; keep it synced (`omi-local time-sync`, also done on
  every `omi-local` Bluetooth connect), otherwise both notes keep the speech.
  `meetings_enabled`, `meetings_vault_folder` and `owner_name` survive a reinstall, and the
  installer grants the service write access to `meetings_vault_folder`.
- **Lecture mode** (firmware triple-click, solid yellow LED). The receiver tags those recordings
  `"mode": "lecture"`. The service transcribes them with MOSS only (no VibeVoice refinement, no
  Hermes scoring, no meeting dedupe) and writes `<job>.md` under `lectures_vault_folder` (default
  `Omi/Lectures`): the whole transcript with one `### m:ss` section per conversation window. The
  memory gate never filters a lecture; `[AudioBook]` exclusions still apply, and a recording with
  no speech publishes nothing. When Hermes is usable (`hermes_url` set and `no_hermes` off; the
  knowledge router need not be enabled) the service also writes `<job> Summary.md`: Hermes
  summarizes each section, then combines them. The result is saved in the job's
  `lecture-summary.json` before the note, so replays are identical; a Hermes outage only delays
  the summary, and `retry` requeues summaries that exhausted their attempts. Lectures recorded
  while Hermes is off are summarized once it is enabled. Lectures never reach the knowledge
  router, daily notes or the bridge export. Lecture audio is deleted after processing like other Omi
  audio. The installer grants the service write access to `lectures_vault_folder`.
- **Audio is deleted after processing** (`delete_audio_after_processing`, on by
  default). Once a recording's note is published, its job is complete and the
  knowledge router has finished its windows (it cuts each new task's audio clip
  first; see below), the service deletes the original Omi recording, its sidecar and receipt, and all
  working audio (chunk/window WAVs). Transcripts, manifests and logs are kept;
  notes say "Audio deleted after processing" instead of linking a file. Failed or
  pending recordings keep their audio for retry, and speaker-review clips stay
  until you name or discard the speaker. A startup sweep finishes deletions
  interrupted by a crash and applies the policy to recordings completed earlier.
  Deleted audio cannot be reprocessed. Meeting captures are not deleted: Omi
  dedupe needs their audio. Set the option to `false` in `service.json` to
  keep audio (for example while debugging a recording).
- SQLite records jobs, attempts, errors and operations. Interrupted jobs resume
  after service restart. Failed jobs retry with backoff, then stay visible.
  A completed manifest is reused after a publication failure, avoiding another
  expensive model run. Notes are published atomically without replacing edits.
- A conflicting human-edited note causes a visible failure and remains intact.
  Resolve that conflict before retrying; the service never overwrites it.
- **Shadow export to the mobile server** (`bridge_url`, off by default). When set,
  the service sends completed conversations (only published windows, excerpts up to
  4000 characters, shortened evenly when a long conversation would exceed the server's
  64 kB record limit), router extractions, people and speaker assignments to the
  selfhosted server over outbound HTTPS every `bridge_seconds` (60). It also fetches
  speaker and clarification changes made on the phone and applies them like tray
  changes (`docs/speakers.md`), and uploads review clips of speakers still waiting for
  a name. Memories you save in the app are written to managed notes under
  `Mobile/` in the vault; existing notes are never changed. If you edit a `Mobile/`
  note by hand, it is left alone and the app's version is saved beside it as
  `<name> (conflict from app).md` until you delete your edited copy. No recordings,
  voice embeddings or filtered transcripts leave the machine, and nothing listens
  for inbound connections. Create the token on the server with
  `python -m sb_server add-producer "Home PC"`, save it to `bridge_token_file` (an
  absolute path readable only by the service account, separate from the upload
  secret), and restart the service. A server outage only delays export: each cycle
  compares local state with what the server acknowledged (`data\bridge.sqlite3`) and
  resends what is missing. The vault and tray stay authoritative; see
  `docs/mobile/`. Router facts and decisions that the router dropped as duplicates
  are not exported, and tasks routed after the bridge first ran with this version
  are marked for promotion when `owner_name` is among their owners ("Eugene",
  "Dillon Liu and Eugene"; not a colleague's, "Eugene's team" or unowned): the server
  makes each one an open todo (after the todo cutover only), so new tasks reach the
  phone within a minute of routing. Set `owner_name` to the name your speaker profile
  carries; with the default `Me` no routed task matches. A task that stops being
  promoted withdraws its todo while nobody has touched it; the other tasks stay in
  `Projects/_Tasks.md` for Hermes's selection.
  Earlier tasks can be backfilled once, after deploying, from an elevated prompt:
  `second-brain promote-tasks --config <service.json> --since YYYY-MM-DD` (the next
  bridge tick re-sends only those tasks; todos already completed or dismissed stay so).
- **Fact tidy-up** (`consolidate_calls_per_hour`, default 10; 0 turns it off). While
  routing is enabled and idle, the service asks Hermes, a few entities per hour, to
  merge restated facts and shorten wordy ones: in the vault's `## Router Inbox`
  bullets of People/Projects/Topics notes (backed up under
  `System/Router/Consolidation/`, merged bullets keep every hidden marker) and in the
  phone's Inbox (duplicates archived, never deleted; memories a person edited,
  saved or archived are never touched). See `src/second_brain/consolidate.py`.

Administrator commands:

```powershell
$python = 'C:\Program Files\SecondBrain\python\Scripts\python.exe'
$config = 'C:\ProgramData\SecondBrain\config\service.json'
& $python -m second_brain.cli check --config $config
& $python -m second_brain.cli status --config $config
& $python -m second_brain.cli retry --config $config
Restart-Service SecondBrain
```

Private service logs rotate under `ProgramData\SecondBrain\data`; each job's
attempt contains its own `pipeline.log`, configuration, transcripts and report.
Model output and transcripts never enter the public status file. Current upload
session counters reset when the worker restarts; job history persists.

`windows\uninstall.ps1` removes the service and its firewall rule while retaining
all recordings, keys, history, notes and binaries. Run `register-tray.ps1
-Unregister` as your normal user to disable tray autostart. For upgrades, stop
and uninstall the service, rebuild/reinstall with the same paths/key, then
restart the tray. No data directory should be deleted during an upgrade.
Reinstall keeps every `service.json` setting the installer does not own; see
[existing installations](docs/install-windows.md#existing-installations-and-individual-steps).

## Firmware

The last verified deployment is `3.0.22-localwifi.13`: 30-second VOX with PCM
threshold 300, brief wake vibration, button pause/resume, red paused flashes,
and a 20-second setup hold. See [Mac build](omi/firmware/MAC_BUILD.md),
[provisioning](omi/firmware/PROVISIONING.md), and
[validation history](omi/firmware/VALIDATION_MAC.md).
