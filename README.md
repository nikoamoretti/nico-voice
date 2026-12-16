# voice-os

A voice assistant that works your Mac (Apple Silicon, 16 GB). Press a key, talk, and it sees the screen, answers aloud and
does the thing: opens apps and sites, clicks, types, scrolls, closes tabs, runs a command. There is also a fully offline mode
for on-device commands. The default mode is called **Skydive**.

## Quick start

Once, to set up:

```bash
cd ~/voice-os
scripts/bootstrap.sh          # brew deps (llama.cpp, ripgrep, uv) + models into ~/.voice-os/models
scripts/setup-dev-cert.sh     # creates the persistent VoiceOSDevCert signing identity
scripts/build-daemon.sh       # swift build -c release + codesign (never ad-hoc); again after any Swift change
```

**Start it** (easiest — runs in the background with a waveform icon in your top bar):

```bash
scripts/install-app.sh        # once: installs ~/Applications/VoiceOS.app + ~/.local/bin/voiceos
voiceos                       # start in background (or open "VoiceOS" from Spotlight / Dock)
voiceos login on              # optional: appear in the top bar automatically at macOS login
```

Or run in the foreground in a terminal (Ctrl-C stops everything):

```bash
scripts/run.sh                # waits, microphone closed, for the toggle
scripts/run.sh --autostart    # or: already in a conversation
```

It needs `GEMINI_LIVE_API_KEY` (or `GEMINI_API_KEY`); `run.sh` and `voiceos` read it with `key` when it is not already set.

**Top-bar icon:** shows at a glance whether the mic is open — monochrome `waveform` when ready (mic off), bright red circle when **Live (Listening)**, purple when **Speaking**, teal when **Acting**, orange on **Confirm**, red octagon when **Stopped**. Click the icon to **Start / Stop Skydive**, open the activity log, or **Quit VoiceOS**. Opening `VoiceOS.app` again while it is running toggles Skydive live on/off.

**Talk:** click **Start Skydive** in the top bar, or double-tap **Right Option** (or **⌃⌥Space**) to start a conversation, and again to end it. Saying "goodbye",
"go to sleep" or "stop listening" ends it too, as does locking the Mac, or five minutes of quiet. While a conversation is on,
**everything said in the room goes to Gemini**, along with pictures of your screen.

**Take over or stop it:**

| You do | What happens |
|---|---|
| Talk over it, or say "stop" | it stops speaking and drops the actions it had not started |
| Move the mouse or click while it is working | what it is doing is cancelled; the conversation stays on |
| Double-tap **Escape**, or **⌃⌥⌘K** | emergency stop: everything ends, nothing more runs until you start it again |

**Risky actions** (pay, send, delete, `rm`, most scripts and commands) put an orange question on screen and wait. Say
**"confirm"** or press **Return** to allow it; say **"cancel"** to drop it. The answer is heard by the recogniser on your Mac,
not by the model. (If that recogniser cannot load, the conversation's transcript answers: the exact words, on their own.)

**Offline:**

```bash
scripts/run.sh --local-only   # no network, no API key read: on-device speech, short commands, always listening
```

Also `scripts/run.sh --check` (start, verify, stop; opens the conversation microphone for a moment and sends nothing) and
`--text` (type instead of speaking).

## One-time macOS permissions

Open **System Settings → Privacy & Security** and switch **`voiceos-daemon`** on in:

| Pane | Why |
|---|---|
| **Accessibility** | read the AX tree, press buttons, install the double-Escape kill switch |
| **Microphone** | the audio pipeline (prompted the first time audio starts) |
| **Screen Recording** | local OCR fallback for apps with no AX tree (`RecognizeTextRequest`) |

Because the daemon is signed with the persistent `VoiceOSDevCert` and launched as a LaunchAgent, the grant is
attached to the daemon itself and survives rebuilds. Until Accessibility is granted the daemon keeps retrying
every 3 s and installs the kill switch the moment you toggle it, with no restart needed.

## Optional environment

| Variable | Effect |
|---|---|
| `GEMINI_LIVE_API_KEY` | the Skydive conversation (`GEMINI_API_KEY` and `GOOGLE_API_KEY` also work) |
| `VOICE_OS_LIVE_MODEL` | another Live model id than `gemini-4-live` |
| `ANTHROPIC_API_KEY` | cloud planning for typed requests that need it (`--text`, `voice-os say`) |
| `DEEPGRAM_API_KEY` | cloud speech recognition for the old `speech.engine: sherpa` pipeline |
| `VOICEOS_OFFLINE=1` | airplane mode: no cloud at all |
| `VOICEOS_EOU_LLM=1` | a SmolLM2-135M end-of-sentence model for the sherpa pipeline |

The first time it closes a browser tab, macOS asks whether `voiceos-daemon` may control that browser.

## Safety model (short)

* **Kill switch**: double-Escape within 300 ms, or ⌃⌥⌘K. Kills every child process, cancels tasks, pauses actuation; no LLM involved.
* **Tier 0** reversible/read-only runs immediately. **Tier 1** file mutations run after an APFS `cp -cR` snapshot in
  `~/.voice-os/snapshots/<task>`; say **"undo last"** to restore. **Tier 2** (irreversible, outbound, destructive) hard-pauses
  until you say **"confirm"** or press Return.
* **Two modes** (`policy_mode` in `config/permissions.yaml`). In a session you are driving (`run`, `say`) under `interactive`, any
  app except password managers can be controlled, what is on your screen is not treated as hostile, and web addresses open.
  Payments, sends, deletes, `rm`, network and unrecognised commands, and most model-written scripts still ask. Set `strict` to go
  back to the app allow-list with everything on screen untrusted; unattended runs are always strict.
* **Taint tracking**: anything a tool reads from a web page or file (in strict mode, the screen too) is untrusted. Model-written
  arguments that came from it can never reach a sink (network, mail, clipboard write, `git push`, `rm`…) without confirmation.
* Allow-lists and deny-lists live in `config/permissions.yaml`. `~/.ssh`, keychains, browser profiles, `.env`, the daemon socket
  and password managers are denied in both modes.
* The daemon socket is `0600` in a `0700` directory, JSON-RPC over a Unix socket only. There is no TCP or WebSocket server.
* Outside a conversation it is silent (sounds and an on-screen pill).
* Memory budget: ≤ 1.5 GB active, ≤ 2.0 GB peak across all voice-os processes.

## Tests and evals

```bash
cd orchestrator
uv run pytest                                # unit and integration tests, under a minute, no network
uv run python ../evals/run_evals.py          # IPC · 30 tasks · injections · compiler · offline · memory, no cloud
key run GEMINI_LIVE_API_KEY -- uv run python ../evals/skydive_e2e.py              # real Gemini, real daemon, real screen
key run GEMINI_LIVE_API_KEY -- uv run python ../evals/skydive_e2e.py --live-safe  # also a few harmless real actions
cd ../macos-daemon && .build/out/Products/Release/voiceos-daemon --selftest
```

`skydive_e2e.py` speaks requests with `say` into a real `gemini-4-live` session with real screenshots (they are sent to
Google), and records what the model tries to do without doing it. It reports latency and memory. The Mac must be unlocked.
`--live-safe` also plays the replies, opens and closes example.com and scrolls a test page of its own (Chrome must be your
default browser).
See `AGENTS.md` for the architecture and the rules a contributor must keep.

## Inside Skydive

One continuous `gemini-4-live` session hears you through an echo-cancelled microphone, answers aloud (`live.voice_name`) and
gets a picture whenever the screen changes (at most one a second, none while it is still). It reconnects by itself. The tools
are `open_app`, `open_url`, `close_tab` (Chrome, Safari, Brave, Arc), `list_controls`, `ax_action`, `click_xy`, `drag_xy`,
`scroll_xy`, `type_text`, `press_hotkey`, `wait_ms`, `jxa_run`, `cli_run`, `undo_last` and `end_session`; every action goes
through the same host `PolicyGate`. Settings are under `live:` in `config/models.yaml`: `thinking_level: MINIMAL` is what
makes it act within about a second, and `voice_replies: false` leaves only the on-screen pill and sounds.

## The offline mode

`scripts/run.sh --local-only`. The daemon runs FluidAudio (Parakeet TDT 0.6B v3 and Silero VAD on the Neural Engine) with your
app names boosted, and acts only on sentences shaped like commands:

```
mic ─► VAD ─► speech recognition ─► Tier 0 aliases (no model)
                                   └► Tier 1 Qwen3-0.6B on llama-server (confidence 0.92, else it says it does not know)
every step ─► PolicyGate ─► driver (AX, JXA, terminal, Chrome DevTools, LSP) ─► check
```

The browser driver of this side uses its own Chrome profile (`~/.voice-os/chrome-profile`), never your normal one.
