# voice-os: architecture and operating spec

A voice assistant for macOS on Apple Silicon (M2, 16 GB). The default mode, Skydive, is one `gemini-4-live` conversation that
hears, talks, watches the screen and works the Mac through gated tools. The offline mode compiles spoken commands on the device
into a few deterministic calls. The sections on tiers and speed below describe that offline and typed pipeline.

## Why it is fast
1. **Abstraction compression**: 15 to 100 GUI clicks become 1 to 4 CLI, API, JXA, LSP, Accessibility (DMI) or extension-free CDP calls.
2. **Parallel concurrency**: several spoken tasks queue and run in isolated background workers without taking foreground focus.
3. **Tiered latency**: warm app and window state (IPC lookup 5 ms or less; the tree of controls is read when asked for), Tier-0 aliases and compiled DAGs (under 10 ms), Tier-1 local router (200 ms or less), Tier-2 cloud with 5 to 10 speculative steps (TTFT 750 ms or less). Mutations are verified by OS events (AXObserver, CDP DOM observers, FSEvents, tile hashes), not by screenshots.

## Processes and budget (all voice-os processes: 1.5 GB active, 2.0 GB peak)
| Process | Budget |
|---|---|
| `macos-daemon` (Swift 6) | 120 MB |
| VAD (Silero ONNX) + EOU | 140 MB |
| Streaming ASR (sherpa-onnx offline, or Deepgram Nova-3 when `DEEPGRAM_API_KEY` is set) | 260 MB |
| Tier-1 `llama-server` (Qwen3-0.6B or 1.7B, Q4_K_M, Metal) | 1.1 GB |
Skydive runs only the daemon and the orchestrator: about 100 to 120 MB resident together when last measured (16 Dec 2026) by `evals/skydive_e2e.py` in its dry mode, so without the audio engine (under 400 MB is the check). Never load a 4B+ model or a local VLM. Tier-1 prompts are capped at 2,048 tokens: a locked static prefix (KV reuse) plus an active-window AX delta of at most 150 elements. If unplugged and battery is under 10%, Tier-1 skips Metal and goes to Tier-0 rules or the regional cloud API.

## Tiers
- **Tier 0**: `config/aliases.yaml`, trie plus fuzzy match, compiled DAGs.
  App names are cleaned and sound-encoded once, when the index is built (`PhoneticAppIndex._form`, keyed by the string, so never
  out of date): do not call `_clean` or `phrase_codes` per name per request. Same answers, 5 to 11 times faster (24 Dec 2026,
  `evals/app_match_bench.py`, load 17, 288 apps): "open safary" 6.1 to 1.2 ms, "open" plus 100 words 52 to 4.9 ms; index build
  0.4 to 4.9 ms. Still over 10 ms at 1,500 apps for a long sentence (13 ms at 30 words, 26 at 100). An exact name never scanned.
- **Tier 1**: local router, `json_schema` constrained decoding, calibrated confidence. Escalate to Tier 2 if confidence < 0.92 or the JSON fails validation.
- **Tier 2**: cloud (Anthropic `claude-sonnet-5-5`, or OpenAI-compatible endpoint). Emits 5 to 10 steps with preconditions.
- **Tier 3**: escalation to `claude-opus-5-5` when Tier 2 fails or a precondition breaks.
- Learning (typed and offline mode only, never in a Skydive conversation): a command that worked is logged, and its intent is compiled
  at 3 traces and at every 5th. The traces are counted in SQL (`TraceStore.count`), never by loading them: 0.2 ms instead of 7 at 1,000
  traces of one intent, 1 instead of 87 at 10,000 (25 Dec 2026). Compiling still loads them all, since every one has to agree:
  124 ms at 10,000, one command in five. `tests/test_learning.py` compares with the old way over random histories.

## Action ladder
Rung 1: CLI, API, JXA, LSP. Rung 2: DMI (`AXUIElementPerformAction`) and extension-free CDP in an isolated profile. Rung 4: foreground fallback. No Space switching. Never rely on `CGEvent.postToPid` for Chrome. `SLEventPostToPid` stays behind `enable_private_skylight: false`.

## macOS rules (non-negotiable)
1. Sign `macos-daemon` with the persistent `VoiceOSDevCert`, never ad-hoc (`--sign -`), so TCC grants survive rebuilds.
2. Chromium and Electron: set `AXManualAccessibility = true` per PID, re-applied when the PID changes. Never touch `AXEnhancedUserInterface`.
3. OCR uses the macOS 15+ `RecognizeTextRequest`, not `VNRecognizeTextRequest`.
4. Silent outside a conversation. Earcons (`ack`, `exec`, `done`, `error`, `confirm`) plus the HUD; a Skydive conversation talks
   to answer, not to report an action that worked. TTS in the offline pipeline is only for disambiguation or confirmation, ducked on VAD speech onset.
   The earcons' engine is let go 5 s after a beep (`EarconPlayer`, 25 Dec 2026): left on, one beep cost about 7 ms/s here and 75 in coreaudiod for good, and a new
   output device silenced every later one, `confirm` included. A beep after a rest starts 55 to 80 ms later. `evals/earcon_rest.swift` measures it without a sound.
   Microphone setup also holds the engine through overlapping starts. Keep beginMicSetup paired with a deferred endMicSetup.
   Not while a microphone is open (`mayRest`: conversation, recogniser or `audio.start`): the start of an output engine may make the microphone's engine
   re-attach, 0.4 s deaf (not measured: it needs a microphone). The engine is then kept, and let go within 5 s of the microphone closing.
5. Pre-EOU speculation is read-only Tier-0 prefetch. A mutating call never runs before confirmed end of utterance. For the quick
   commands of a conversation (below) the end is 0.2 s of quiet and nobody speaking again by the time the clip has been read.

## Security (enforced in host code, outside any LLM)
- IPC: Unix socket `~/Library/Application Support/VoiceOS/daemon.sock`, mode 0600, newline-delimited JSON-RPC 2.0. No TCP or WebSocket server is ever bound. The only loopback port is the Tier-1 llama-server on 127.0.0.1:8089 (a client of it, not ours to expose) and CDP in the isolated profile.
- `config/permissions.yaml`: `policy_mode`, `denied_apps` / `denied_bundle_ids`, `allowed_apps`, `allowed_paths`, `denied_paths` (`~/.ssh`, `~/.aws`, Keychain), `allowed_domains`, taint sinks.
- Two policy modes. **Interactive** (`policy_mode: interactive` and a session started by `voice-os run`/`say`, i.e. `supervised`): any app but `denied_apps` can be controlled, what is on screen (frames, AX tree) does not taint the turn, any http(s) address opens in the user's browser, and `rm` asks. **Strict** (everything else, including the injection evals): `allowed_apps`, `allowed_domains`, everything seen is untrusted. The Swift daemon only knows the config mode.
- Denied in both modes: `denied_paths`, `denied_apps` (password managers, Keychain Access, Passwords; their windows and controls are also left out of screenshots and the AX tree), non-http(s) addresses, JS exfiltration, `key` and `security`, typing while secure input is on.
- Model-written JXA and terminal input run unasked only in recognised harmless shapes (`harmless_script`, `risky_shell_line`). Do not turn either back into a list of bad patterns.
- Commands run through `sandbox-exec` (`cli_driver.py`: denied paths, no network unless allowed). There is no check beforehand and no
  way round it: if the sandbox cannot start, the command does not run. Only `CLIDriver(sandbox=False)`, used by tests, goes without.
  Keep /etc/localtime denied. The time alias passes the current UTC offset to date because the sandbox otherwise reports UTC.
- Browser automation: isolated profile `~/.voice-os/chrome-profile`, debugging pipe or loopback port for that profile only.
- What macOS itself asks (`ActionExecutor.askers`: permissions, passwords, "open this download?") is the user's to answer. The
  daemon refuses a click on such a window, and any key while one is on the screen: it takes the keyboard without being the app in
  front, and Return presses its first button. A test click aimed at a button under one had answered it (24 Dec 2026).
- Reversibility gate: Tier 0 read-only auto-runs. Tier 1 reversible mutation auto-runs after an APFS snapshot into `~/.voice-os/snapshots/<task_id>`; "undo last" is a Tier-0 alias. Tier 2 (irreversible, or tainted data reaching a sink) hard-pauses, shows the diff in the HUD, plays the confirm earcon, and needs a spoken "confirm" or physical Return.
- Snapshots (`safety/apfs_rollback.py`, typed and offline commands only, not the Skydive conversation): one clonefile(2) of the
  whole tree, then the folders' times put back (clonefile stamps them "now"). 10,000 files, the whole call under load: snapshot
  3.2 s with `cp -cRp` -> 0.33 s, undo 2.6 -> 0.35 s; 10 files 13 -> 2 ms (`evals/snapshot_speed.py`, 25 Dec 2026). `cp -cRp`
  still copies whatever one clone would copy otherwise (`_plain`), and on any error. Do not drop those checks: with another volume
  mounted inside, clonefile succeeds and leaves that folder empty; it also loses a folder's ACL and setgid, gives folders their
  parent's group and copies sockets. copyfile(3) clones file by file, as slow as cp. Old snapshots are renamed away and deleted
  by a background thread (10,000 files had cost the next command 0.9 s).
- Kill switch (`KillSwitch.swift`): double-tap Escape within 300 ms or ⌃⌥⌘K. Clears actuation queues, SIGTERM then SIGKILL on children, pauses the orchestrator, red HUD banner. No LLM involved.
- Mouse takeover (`Takeover.swift`): while the agent is operating the desktop (or `takeover.arm` is on), moving the real mouse more than 90 points or clicking cancels what is running and refuses new actuation until 1.5 s after the mouse stops. Not a pause: listening continues. Every event the daemon synthesizes goes through `emit` and carries the `VOS1` tag; a confirmation Return must be untagged and from the keyboard.

## Run modes (`scripts/run.sh`, `main.py`)
- Default is Skydive (`run_skydive`): no microphone is open until the toggle (or `--autostart`), and nothing but the conversation acts on speech, except the few quick commands the Mac runs itself (see "Quick commands"). The on-device recogniser is loaded with `mic: false`, only to hear the answer to a question; the daemon plays it that audio instead of the model. If it will not load, `model_hears_answers` lets the conversation's transcript answer (exact words, said after a second, on their own, and judged only once 1.2 s pass with nothing following: "confirm the booking" is not a confirmation).
- `--local-only` is the old on-device hands-free loop (Tier 0/1, llama-server). Skydive starts no llama-server. A missing key is an error, never a silent fall back to an always-open microphone.
- While a question is up no new tool call runs. A conversation ends by the toggle, "goodbye" / "go to sleep" / "stop listening" as a whole sentence, or the `end_session` tool.
- Gemini is not offered the hidden CDP browser. `close_tab` works on Chrome, Safari, Brave and Arc (`drivers/tabs.py`), only those the gate allows. If the browser in front cannot be read, nothing is closed elsewhere.
- `voice-os say` does not wait for what is not there (25 Dec 2026, whole processes, `evals/typed_waits.py`). No daemon: one try at the
  socket, then `daemon_starting` (is a process of that name running?), and only then the 5 s of tries: 5.9 -> 0.45 s. A
  daemon that has just been launched is seen before its socket exists. One that is about to be launched is not: that `say` runs without
  it, and says so. Every other mode keeps its tries. A command Tier 0 knows is run without loading google-genai: 0.56 -> 0.32 s.
- A Gemini that failed once in a typed request (`say`, `--text`) is not dialled again in that request, only in the next one: a line
  that accepts and never answers costs 21.2 -> 11.3 s. The 10 s it is given is unchanged.

## Live conversation (`LiveAudioIO.swift`, `live_audio.*`)
- One `AVAudioEngine` with voice processing for mic (16 kHz, 40 ms chunks) and playback (24 kHz), so the Mac does not hear itself. On this Mac it only initialises with the mixer connected to the output as mono at the mic's rate, and it stops once just after starting: restart the same engine, never build a new one for that.
- Keep the input AGC on: with it off the residual echo was worse.
- While it runs the local recogniser gives up the mic. While a question is on screen the model is muted and the mic goes to the local recogniser (when one is running) only, so a model can never answer its own confirmation. Keep both.
- `session.toggle` (double-tap Right Option, or ⌃⌥Space, which is only taken over while something subscribes) is sent to the orchestrator; hold-to-talk stays on until `speech.configure {hold_to_talk: false}`, which both run modes send.
- `live/session_manager.py` owns the conversation: `session.toggle` starts and stops it, mic chunks are queued for at most one second, playback and HUD never block the receive loop, and nothing is drawn while a question is on screen (any other HUD update disarms it).
- `thinking_level: MINIMAL` (16 Dec 2026): at LOW the first tool call came about 3 s after the user stopped talking, at MINIMAL
  about 0.8 s, with the same commands understood. Tools are then BLOCKING: no `interaction_status` is ever sent (a
  `turn_complete` without one ends the request, once, after all its calls), and speech over a running tool brings
  `tool_call_cancellation` and `interrupted`, so only the call already in flight completes.
- `silence_duration_ms: 500` (22 Dec 2026, Nico's call): first action about 0.83 s after the last sound, against 1.0 s at 700 and
  1.3 s at 1000; 300 is no faster than 500. A sentence is cut in two by a pause about
  0.2 s longer than the setting: at 500, never at 0.6 s, always from 0.7 s; at 600, from 0.8 s; at 700, not at 0.8 s.
- Telling Gemini sooner that the sentence is over gains little (23 Dec 2026, made-up audio, free key): automatic detection off
  and `activity_end` sent 0.1 to 0.2 s after the last sound gave a first action at 0.62 to 0.76 s, against 0.77 to 0.83 s with
  the 500 ms setting; `audio_stream_end` and a burst of silence did the same. Gemini needs about 0.5 s after the end is known,
  so under about 0.6 s needs the Mac to recognise and run the command itself. Not built.
- Quiet after actions (`quiet_actions`, 23 Dec 2026, Nico: "gemini answers or interrupts me all the time"): when every tool of
  the request only does something (`DOING`) and all of it worked, what Gemini says is not played and the `exec` tick stands
  for it. Still spoken: anything read for the user (read_page, list_tabs, a desktop task), a failure, a sentence with a
  question in it (`wants_words`), an action no words were heard for. A reply to "okay, cool" alone is not played either,
  unless the last thing said aloud was a question. The prompt asks for the same silence; the host is what guarantees it.
- Remarks (`proactive_audio` plus the prompt's "you hear the whole room"): with the option alone Gemini answered 4 of 5 remarks
  and opened Downloads on "hmm, where did I put that file"; with the prompt rule it left about 4 in 5 alone (21 of 25).
- A pause in a sentence (`hold_unfinished_s`): at 0.8 s Gemini began "Could you please specify…" over the user in 4 of 8
  sentences, 1 of 8 with the prompt rule. When the words so far stop where a sentence cannot (`unfinished`: "open the", "click
  on", a bare "open") and no tool was called, the reply waits 1 s and is dropped if the user goes on; the rest of the sentence
  joins the first half as one request, so the gate reads "Delete the first email", not "the first email".
- `evals/live_e2e.py smooth` replays all of this with a pretend Chrome: commands done without a word, remarks left alone,
  questions answered aloud, nothing said over a paused sentence (12, 14 and 13 of 14 on 23 Dec 2026).
- A request that starts with "close" and gets a reply claiming something is closed, gone or not open, with no tool called, is an
  answer from memory: the reply is held, never spoken, and Gemini is sent back once to look (`_look_again`, `stats.rechecks`). It
  still makes the call itself, through the gate. The prompt rule alone left about 1 in 7 (22 Dec 2026). Never have the host close.
- A network that hands out IPv6 addresses with no route behind them (23 Dec 2026) kept every conversation from starting:
  Gemini's name has both kinds of address, IPv6 was tried first and never answered ("timed out during opening handshake").
  `dial_both_routes` tries the other address 0.25 s later; google-genai drops that option when it is passed as a setting, so it
  is given where the library dials. `tests/test_stalled_line.py` has such a network.
- A dead line looks open. `LINE_CHECK` (ping every 2 s, 4 s to answer, 1 s to close) notices a frozen one in 6 s and resumes the
  conversation; the library's own timers took 49 s. A good line answers in 32 ms, at worst 1.5 s with frames going up: do not go
  below 3 s. `tests/test_stalled_line.py` freezes a real socket, at no cost.
- A slow uplink (24 Dec 2026): voice and pictures share one socket and a send returns once the bytes are buffered, so pictures
  piled up in front of the voice. A ping goes behind each picture (`ping_behind`, the SDK's private `_ws`; `live/uplink.py`)
  and while the line is behind no new automatic one is captured: it uses none of the cap and is not marked seen, so the
  newest screen goes next. Forced frames and tool pictures are never held (they are counted). Far is not slow: a second may
  be out while the last round trip, and the wait for this one, are within `BEHIND_S` (0.25 s) of the best seen on the
  socket (holding on one outstanding ping alone halved the pictures on a 300 ms line that was never behind). Nothing waits
  for a ping: it is a task, so one that hangs or raises holds up no picture and no tool answer. A new socket, a closed one
  or `FRAME_ACK_S` (10 s) releases it.
  `evals/slow_uplink.py` (stand-in Gemini and relay, no compression: Google's endpoint takes none), 100 ms round trip, 100 KB
  pictures at the burst rate, microphone delay median before -> after: 1 Mbit/s 5.5 -> 0.74 s (and 2 false reconnects -> 0),
  2 Mbit/s 2.4 -> 0.21 s, 5 Mbit/s and up unchanged. The price: fewer pictures while the line is busy (93 -> 63 a minute at
  2 Mbit/s, each 0.7 s old instead of 2.5 s); with a 300 ms round trip, 5 Mbit/s and up lose none. A picture in a tool
  answer costs the voice too: one every 4 s at 2 Mbit/s, median 361 ms uncounted and 268 ms counted. Do not hold tool
  pictures, and do not replace the ping with the socket's write buffer (the kernel hides the backlog).
- "Prepayment credits are depleted" (1011 at connect) means the Gemini balance is empty. The live evals spend that same balance:
  do not loop them (22 Dec 2026: a day of repeats emptied it).
- Free tier (a key from a project with no billing), 22 Dec 2026: gemini-4-live understood and acted as on the paid key, and five
  minutes of a screen changing 45 times a minute used about 45,000 of its 65,000 tokens a minute, never refused. The desktop
  model gets 20 requests a day there and was often overloaded, so a used-up limit is reported at once and names the other tools.
  Once they are used up Google does not refuse, it never answers: 15 s without an answer (`answer_timeout_seconds`) ends the wait and
  the desktop model is left alone for 10 minutes.
- Tabs beside the one in front go through `switch_tab {direction}`, never a click on the tab strip or ctrl+tab: with 35 tabs a tab
  shows three letters, and the model clicked where it thought one was, then said it had switched. Several tabs of the site named
  are gone through one by one ("the other one"). `evals/live_e2e.py tour` replays that session (22 Dec 2026) with a pretend Chrome
  and Claude, and free-tier keys can run it.
- read_page's answer carries the user's own sentence as a host note, so a French page asked about in English is told in English;
  the prompt rule alone lost one time in three.
- An "ignored" line in activity.log says whether it was answered, and a mouse takeover says which action it stopped.
- Speech arrives at about the speed it is played, so there is little buffered to cut off; `interrupted` follows the user's
  first words by about 0.2 s.
- Words that have neither been answered nor acted on survive an `interrupted`, and a call talked over while it is being
  prepared never starts. Measured order: cancellation and `interrupted` first, the transcript after the user stops.
- When speech cancels pending actions and the words are only "stop" or "never mind", no tool call runs for that turn (host
  code, `bare_stop`): told to stop, the model sometimes called all the cancelled ones again.
- A locked screen ends the conversation (`system.status.screen_locked`, looked at once a second): an open microphone behind the
  lock would still run commands and open addresses.
  The look asks `system.status {only: ["screen_locked"]}`. In full it asks macOS about the microphone and screen-recording
  permissions, on the daemon's main thread: 35 to 38 ms a time, 2 s of every minute, so every other request waited behind it
  (24 Dec 2026, `evals/status_bench.py`: now 0.6 to 1.6 ms; tccd about 950 to 1,300 ms of CPU a minute before, 180 to 250 after,
  170 with no look at all). Keys and clicks never waited: the event taps have their own thread. Do not poll the full status.
- gemini-4-live, as measured at LOW (15 Dec 2026): `interaction_status` arrives only with `turn_complete`; speech over a pending tool sends `tool_call_cancellation` without `interrupted`; a `realtime_input` text makes it speak, `send_client_content(turn_complete=False)` does not; its call ids are longer than a step id may be.
- A dropped line (25 Dec 2026) is redialled one try at a time, the first at once, for `reconnect_window_s` = 30 s (before: three
  tries, so a 3 s outage of failing dials ended the conversation at 1.75 s). A try gets 5 s at most, and after one that hung
  the next starts at once. An empty balance, a refused key or a used-up quota ends it at once (`hopeless`). One try goes
  without the resume handle: after two refusals, or at the very end. Do not shorten the 30 s: where packets vanish the old
  tries of 10 s each survived outages up to 28.5 s, and these survive up to 29.75 s. Compared at every quarter second, none is
  lost, returns are 0.46 s sooner on average, and 44 of 114 lengths are up to 0.75 s later (where a try happens to fall).
  A given-up conversation now ends at 30.5 s (before: 31.7 s). "Not hearing you" is redrawn every 4 s until the line is back.
- What is said while the line is down is sent on the new one, all at once, only if the gap was 2 s or less (`GAP_KEEP_S`):
  later it would be a command run late. A longer gap drops all of it, and the rest of a sentence under way until a pause, so
  that the end of a sentence is never acted on alone; the HUD says "not hearing you", then "say that again".
- Losing a sentence is what a dropped line always cost; doing one twice is not. So the sentence under way at the drop is sent
  again only if it was still being said (a sound within `RESEND_S` = 0.3 s: Gemini needs 0.5 s of quiet to take it as over),
  whole, under 2.2 s, and nothing was answered, queued, running or read by the Mac since it began. Dropped too: two sentences
  together (the second may take the first back), anything for a new line with no resume handle, what a second drop finds
  still waiting, and what has a hole (the microphone's queue overflowed). A chunk is sent late once, never twice. A replay
  cut short closes its line: the quiet that follows would have Gemini act on the part it has. The Mac does not run a sentence
  that is half way to Gemini. "A sound" here is over a floor that speech never raises (`ShortUtterance.sound_at`): the
  quick commands' own room level takes a sentence past 3 s for the room. Sounds closer than `JOIN_S` = 0.7 s are one sentence. `tests/test_dropped_line_random.py` checks 2,000 random conversations (seeds reproduce; run
  `SEED=10000 CASES=10000` after a change here): do not loosen a rule because one test still passes without it.
- Never kept or sent later (`_forget_audio`): after the kill switch, a mouse takeover, the end of the conversation, a locked
  screen, or with a question put during the gap (the model must not hear the answer to its own). The quick commands keep
  working in a gap, and Gemini's call for the same words is answered "already done" as always. The 2 s limit keeps that call
  inside `QUICK_KEEP_S`.
- Not tried against the real service: speech sent faster than real time after a gap, and whether a resumed session remembers
  half a sentence. If Gemini ignores the burst those words are lost, as they all were before; nothing is sent twice after a
  send fails. Not covered: what went into a frozen line in the 6 s before it was noticed. `evals/dropped_line.py` measures it.
- Video (`_current_video_interval`): `video_fps` idle, `video_burst_fps` for `video_burst_window_s` after speech, a tool call
  or a mutation, and a sliding cap of `video_max_frames_per_minute` automatic frames (checked before any capture is asked
  for; forced frames and the pictures that answer a tool bypass it). The FrameGate still sends nothing for an unchanged screen.
- "Unchanged" is measured against the picture the caller last saw (`since_hash`) and with a tolerance (`ScreenCapture.noise`):
  macOS scales a still screen slightly differently each time, so exact hashes never matched at 1440 wide (22 Dec 2026).
- Pictures while nobody speaks or acts (`Pace` in `live/frames.py`, 25 Dec 2026): a spinner or a caret sent a whole picture a
  second, 45 a minute, and used up the cap, so the picture at the next sentence could be 10 s old. Now the video loop's looks
  are 4, 8, 16, then 20 s apart after the last picture; a change on a screen that had been still still goes within a second.
  As a sentence begins one fresh picture goes at once (`_speech_look_loop`), held back by neither the pacing nor the cap, and
  while someone talks, acts or has just done so the loop looks as often as it did. `evals/idle_pictures.py` (made-up
  screens and voices, clock that jumps), pictures a minute before -> after: spinner in silence 45 -> 3.2, a sentence every 60 s
  45 -> 12, every 20 s 45 -> 30, every 8 s unchanged, a blinking caret 10 -> 3. Age of the newest picture 0.3 s into a sentence (every 20 s), median / p95: 0.81 / 8.85 -> 0.24 / 0.26 s;
  at the instant it begins it is older than before (0.76 -> 3.89 s median), which is why the look at the onset must stay.
- What keeps that safe, do not undo: speech is found by loudness (`ShortUtterance`, its own copy, so it works without quick
  commands), and a voice it does not notice would leave the model with an old picture. So nothing is spaced out until words
  from Gemini have followed a noticed sound within 3 s, and words that come unannounced end it again (`notices`). After three
  sounds without words the room counts as noisy: a sound must last 0.4 s to be taken for talk, and the cap holds for it too.
  Long sounds without words (music) cost what they did before. The price: with something else moving, a notice that comes and
  goes in silence can fall between two pictures. Real model, drawn screen with a spinner, a
  square that changes just before the question (25 Dec 2026, one run each): 5 of 6 right, 3 of 6 without the pacing, where the
  cap had left the model with pictures 10 and 14 s old. Not yet tried with a real microphone.
- The overlay (`VirtualCursorOverlay.swift`) is one panel per display, rebuilt when displays change; `overlay.highlight`
  takes global top-left points, so a display left of or above the main one has negative coordinates. Screen capture leaves
  out the daemon's own windows, so neither the overlay nor the HUD is ever in a frame. It is cleared on stop, takeover and abort.
- A HUD title never widens the panel (left to itself it ran 3,000 points past the screen during a long reply). While Gemini speaks
  the start is cut and the newest words show. Only a question and the stop banner may grow, up to the edge: never cut what is asked.
- Keep these (each was a real defect in review): taint from pages and files lasts the whole conversation; the kill switch calls `live.halt()` before anything that yields; no code path draws on the HUD while `confirmer.pending`; a new session waits for the old one's teardown; a tool call after IDLE or a barge-in never borrows the previous sentence's words.
- Echo cancellation holds (none of a played clip came back through the mic); speech or TV in the room does come through and is acted on.

## Daemon and orchestrator (each was a real defect, 22 Dec 2026)
- The daemon starts one client's requests in the order they were sent (`UnixSocketServer.begin`); answers go out through the outbox.
- A request is read in pieces of 8 KB at most, and `readLoop` searches only the piece that has just arrived for its newline (24 Dec
  2026). Searching all it had kept after each piece made a request cost its square: the daemon's CPU for 115 KB (a 2.7 s quick-command
  clip) 4.2 ms, for 900 KB 198 ms; now 0.5 and 3.7 ms (`evals/ipc_bench.py`, on a busy Mac). A line that passes 1 MiB without its
  newline still ends the connection. `tests/test_ipc_framing.py` has the framing and the growth.
- Clicks, typing and hotkeys are judged on controls read at that moment (`world.get_snapshot fresh`), since scrolling sends no
  notification. `ax.perform` with `expect_label` refuses a control whose number has been handed to another one.
- The tree of controls is walked when a caller asks for it and something may have changed it, not at every notification (25
  Dec 2026). Before, a Chromium app in front gave 70 to 90 walks a minute with no conversation open: daemon 1.6 to 2.1 s of
  CPU a minute, and about 96 ms of the front app's per walk. A notification now only marks the tree out of date
  (`world.changed` comes as before); `get_snapshot` without the tree never walks, and then gives no `tree_count` if the tree
  is out of date. The mark is made again 120 ms after the last notification, so what was read while an app was settling is
  read again: keep that. Who gets what: a caller that asks for the tree gets one read at that moment, or one at most 250 ms
  old with nothing heard since (`shortAgeMs`; apps notify late, twice or never, so silence proves nothing). Never serve an
  older one, and never keep one warm for later. Retry a walk interrupted by a change once. A snapshot invalidated
  before delivery must omit the controls and report an incomplete tree. Callers who wait together share one walk; `ax.perform` does not read again (an
  element's number means what its caller saw, `expect_label` checks the name, and `ax_action` refuses a number that had
  another name when it was listed). The price: a read waits for the walk (tens of ms; a hung front app, up to about 0.5 s),
  also on a screen that has not changed, and `world.changed` now comes about a walk sooner. Chromium, read in its source (25
  Dec): querying the app turns accessibility on and idleness does not turn it off by default (`AutoDisableAccessibility`, up
  to Chromium 14x, is off unless a field trial sets it); not yet checked on a real app. Both the initial walk and the retry after a long pause
  use the browser family. Chrome refuses `AXManualAccessibility`, so its result cannot identify Chromium. A Chromium walk after 30 s with
  no read that finds under 5 controls is walked again 150 ms later. `--selftest` counts the walks. `evals/world_random.sh`
  drives the old and new reader through thousands of made-up sequences and fails on an out-of-date tree. Measured on made-up
  apps only, never on the owner's everyday apps: idle cost on real apps and a real Chromium after a long quiet are not
  measured, and a check of either uses a test app or test browser, never the owner's.
- The daemon leaves only when no picture is being taken (`Capturing.finish`). Stopped in the middle of one, macOS cannot tell who
  asked and shows the user "allow … to record the screen" (24 Dec 2026).
- Typing and hotkeys that press no button leave the controls unread (25 Dec 2026): the reading (40 to 150 ms) only told the gate
  which button has the keyboard focus. The gate itself says when that can matter: `presses_focus` is where `focused_button` is
  judged and where the host asks (`PolicyGate.focus_matters`), so keep it the one rule. Read as before: Return, Enter, space, a
  key not in `PLAIN_KEYS`, a tainted or strict turn, and whatever would be asked or refused, so a question still names the
  button. The app in front and its title are then read by themselves, never from the 0.3 s memory, and nothing may wait between
  the gate's two answers. From Gemini's call to the key leaving: 71 to 1.6 ms with a pretend reading of 70 ms, of the 0.8 to
  0.9 s the user waits (not measured on a real app); typing with Enter, the usual case, gains nothing. `evals/plain_keys.py same` runs the old and new code on made-up cases: 0 of 300,000
  differ in answer, question or what reaches the daemon, and breaking the rule on purpose shows.
- If the daemon goes away the orchestrator says so and exits. File locks are held for one step, never for a whole task.
- The kill switch stops the child processes of every orchestrator connected at that moment (`ChildRegistry`): one pid per connection, dropped
  as it closes. Never keep one longer: macOS gives pids out anew.

## The warm script host (`ScriptHost.swift`, 24 Dec 2026)
A new `osascript` costs 190 ms for one Chrome request, a running one 8 ms, and every browser command started two or three.
`jxa.run` with `isolated` and `warm` runs in one `osascript` the daemon keeps. Only `drivers/tabs.py` sends `warm`, for its own
fixed scripts. Real tab switches in an isolated Chrome for Testing profile took 473 ms before and 70 ms after
(median of six next-tab calls each, three tabs, no app activation). Verify the selected tab independently.
For back/forward checks use real page loads because Chromium may skip scripted history entries.
`evals/script_host_speed.py` measures the process overhead alone.
- Never for a model's script, and no argument of one may set it: a script can change the interpreter the next one runs in.
- The vetting, pause, takeover, kill switch, timeout and error text are those of a process of its own. One script at a time:
  busy, starting or gone, the call starts its own process, so a browser that does not answer holds up nobody. A script that
  ends the host (timeout, crash, stop) is an error and is never run a second time.
- The child is absent, idle or claimed by one call, and changes only under the lock. Nothing but its own call's timeout, a
  failed script, a stop (takeover, kill switch, daemon leaving) or its own death ends it. There is no timer: the thread that
  reads the answer gives up at the deadline itself, so nothing can end the child under the next command. After a failed
  script the next call gets a new child.
- A call is answered by its own `timeout_ms` whatever a child does (`Bounded.swift`, for the host and the one-off process):
  SIGTERM, SIGKILL 0.3 s later, never a blocking read or write. A new host gets 3 s of that at most, and half, to say hello,
  and the process of its own that follows gets only what is left. The first command on a new host costs what a process of its
  own does (54 against 51 ms for a script that does nothing, 40 each, load 46).
- No idle timer and no watching of apps: each was one more way to end a child under a command. A kept `osascript` reaches an
  app that quit and started again, by name and through an object it held (tried with System Events, 25 Dec 2026). Kept for
  as long as the daemon runs it holds 25 to 45 MB, no more after 3,000 requests than after 100.
- `--selftest` walks the states and the children that do not cooperate (24 checks, nothing asked of any app).
- In JXA `NSData.length` is a string: `!d.length` is false for "0", and the host span at full speed after its daemon died.
- Never `Process.waitUntilExit` on a background thread in the daemon: it can miss the end. Under load about 1 call in 30 to 90
  of the old daemon was never answered, past its own timeout, with no `osascript` left. `terminationHandler` now.
- Never replay a navigation with a hotkey after an ambiguous error, timeout, or Automation refusal.
  The Safari shortcut is reserved for an explicit refusal to execute page JavaScript.
- tabs.py asks less: back/forward read the address and navigate in one script and look again 30 ms later (1.5 s in all, as
  before); next/previous/first/last read only the front window, in one script and one check, with the words of before (157 synthetic
  cases against the old scripts, 25 Dec 2026).

## Speed against OpenAI's Skydive (explored 23 Dec 2026)
What OpenAI says of its own Skydive (ChatGPT voice computer control, 14 Dec 2026): a live video of the desktop instead of
screenshots; it starts on the first step while the user is still talking; about 2 minutes for a benchmark task instead of 11.
No API. Not offered on Pro plans in the EEA. Its speed figures are in the "Skydive evaluation video" on its page, a test where
one square of a grid lights up and a new one appears each time it is clicked, 60 seconds: old ChatGPT computer use 12 hits
(4,656 ms a click), Skydive Default 210 hits (276 ms), Skydive Fastest 322 hits (178 ms). That is the "17×" and "26×" it quotes.
- Open-source clones (about 190 on GitHub by 23 Dec 2026; 17 read): every figure under half a second is a command the device
  runs itself with no cloud model (23 to 42 ms after a talk key, 266 ms for a spoken "scroll down", 0.3 to 0.5 s after the last
  word), or a small local model made for one job (357 to 434 ms to click an unnamed icon). Where a general cloud model looks and
  clicks they report 1.2 to 2.9 s; one measured gemini-4-live at 1.91 s to a first click. Under 0.3 s for look-and-click needs a
  model on a large GPU (219 ms a click on a server card). Several name the target and check the point with Accessibility
  before clicking, because models "name things well but point at them badly" (32 of 64 squares, 58 with the check).
  Nico's "330 ms" is from one of these clones; which one was not found.
- The same test here (`evals/click_test.py`, real model, real screen, real clicks inside its own window, 23 Dec 2026): 2 hits in
  60 s when asked once to keep going (45 clicks, one every 1.26 s, 12 aimed outside the window), 1 hit of 11 when every click was
  asked for by voice. Both times the first click was exact (1 unit off) and later ones were not aimed at the new square: the
  model clicked where the first one had been, or walked away in steps of 50 units. The pictures it was sent were right (the
  capture saw every move as changed in about 0.1 s, and the square is plain to see in them). So gemini-4-live aims well from
  the picture it has when a request starts and does not aim from the pictures that follow. Why, and whether a picture inside
  the tool's answer would fix it, is not known. This, not speed, is what multi-step "computer use" fails on.
- Aiming, three tries on that test (24 Dec 2026, `each`, 40 s, real model and screen; flags of `evals/click_test.py`):
  `--picture`, the screen after a click also inside that click's answer (`picture_in_answer`; the Live API takes a JPEG in
  `FunctionResponse.parts`): 1 hit. It stopped clicking the old spot and aimed at the new square, x right, y 60 to 180 points
  off, then drifted away. `--bounce`, a click on nothing answered "nothing is at that point" with the picture (the test knows
  the truth; the host does not yet): 1 hit. It moved to about 30 points from the new square (968,737 for 1000,741; the square
  is 40 wide) and repeated that near miss twelve times. `--low`, LOW thinking: no click asked for at all in five requests.
  So the first picture is aimed from within 2 points and later ones within about 30 at best, and only once it is told it
  missed. Nothing in how the picture is sent changes that: it is the model. What the host does about it, with a test of
  its own on real controls, is in "Clicking on a point".
  `picture_in_answer` stays off. A test rig that wraps `_respond` must pass extra arguments through: the first `--picture` run
  dropped the picture and answered every click with an error.
- Actions asked for together ("click this, then that, then that") came from Gemini as several calls at once or 0.1 s apart, and
  the host put 0.78 s between them, all its own waiting for a picture nobody needed. Now the next one follows after
  `chain_settle_ms` (120 ms): 0.13 s between clicks, measured with the real model. Only for actions that find their own place
  (`FOLLOWS_AT_ONCE`); typing, reading, and anything after an app or page is opened (`LOADS`) wait for the screen as before.
  Words that are not on screen yet in such a chain are looked for once more after the usual wait (`ToolResult.absent`).
- First action after a sentence: 0.8 s, of which 0.5 s is waiting to be sure the sentence is over; with Gemini 0.6 s is the floor.
- Under that, the Mac recognises and runs simple commands itself: built 24 Dec 2026, see "Quick commands". What led to it: the
  on-device recogniser needs 0.08 to 0.12 s for a short command, 12 of 12 right in an American test voice, 11 in a British one, 9
  in a French-accented one ("next tab" → "Next time", "open Claude" → "Open Cloud"). In Nico's sessions to 23 Dec, opening an app,
  scrolling, opening a site and tabs were 55% of all actions, and 3 requests in 4 were one action.
- A step that needs a look at the new screen first costs about 0.4 s of settling plus Gemini's 0.3 to 0.5 s. Not measured closer.

## Quick commands (`live/quick.py`, 24 Dec 2026)
"Scroll down/up", "next/previous tab", "go back/forward" and "open <app>" are run by the Mac about 0.3 s after the last sound; Gemini
alone needs 0.8 to 1.1 s. Nico's own design: the Tier-0 alias list and the on-device recogniser, now also used in a conversation.
- `ShortUtterance` finds the end of a short sentence (0.24 to 2.5 s of speech, then `quick_silence_ms` = 200 ms of quiet) in the
  conversation's own 40 ms microphone chunks, by loudness. Loudness is the level or the sample-to-sample change, whichever is
  larger: by level alone "open notes" ended at "note" and "next tab" fell in two. The room's level is learnt only from what is
  not speech (learnt from the first word, it raised the bar for the rest of the sentence).
- The clip goes to the daemon (`speech.transcribe_pcm`, base64 PCM over the socket, never a file) and is read in about 70 ms.
- The recogniser is slow after a pause (24 Dec 2026): the first read after some seconds of nothing takes several times a
  warm one, 75 ms to over 1 s, and commands are usually further apart than that, so the Mac answered no sooner than Gemini.
  As speech starts, with nothing read for `WAKE_IDLE_S` (5 s), `_wake_ear` has it read 0.3 s of silence. Its text is never
  looked at; one at a time, about 12 a minute at the most; none with a question up, halted, paused or with no recogniser.
  The real clip does not queue behind it: sent 250 to 800 ms after the wake-up began it was as fast as warm when the wake-up
  was quick, and on a loaded Mac finished about when the wake-up did (15 of 18 no slower than the cold read beside it).
  On a very busy Mac (load to 162, 25 Dec) a slow wake-up and the clip held each other up: 4 of 16 clips missed the 1.5 s
  limit, 1 of 16 with no wake-up. Every read is a full 15 s encoder pass (FluidAudio pads any clip to that), so a wake-up
  costs as much as the read it saves, and the Neural Engine does one and then the other. So after a wake-up slower than
  `WAKE_SLOW_S` (0.8 s) speech starts none; it is tried again in silence every 30 s, and once as a conversation starts
  (after `ocr.warm`). The first one after the Mac turns busy can still collide. A clip missed beside a wake-up does not count
  towards giving the recogniser up. Same script, load 5 to 57, 28 a side: missed 2 (both with no wake-up) against 3 with
  no change at all, last sound to action median 620 ms against 1185. Load over 57 was not measured with this rule.
  With the 1-minute load at 2 per core or more (`BUSY_LOAD_PER_CORE`; unreadable counts as busy) there is no wake-up at all.
  From those samples and earlier ones: below 24 on 12 cores, 0 of 48 clips missed with the wake-up (2 of 44 without) and the
  median was far better; from 24 to 48, 4 of 8 missed (1 of 12 without).
  With the limit in (25 Dec, load 6 to 37, 30 a side alternating): missed 0 against 2 without, median 342 ms against 484,
  p95 1230 against 1178. The load average lags by up to a minute, and one wake-up took 1.6 s at load 10: that clip was
  late in coming back (0.9 s), not lost.
  Not used: a read of silence every 7 s instead (0 of 14 missed, median 553 ms, but it holds the model's 468 MB on the
  Neural Engine for the whole conversation and cost 1.2 s of CPU a minute; macOS drops the model within 8 to 20 s unread).
  Do not make the clip wait for the wake-up: slower (0.5 s) and no safer.
  A ping or `system.status` did not wake it (2 tries each). It costs the daemon about 0.13 s of CPU a wake-up (one run).
  `evals/wake_bench.py` (real daemon, `say` clips, 12 s pauses, load 7 to 26): read median 229 ms (p95 825) → 76 (p95 110),
  last sound to action 435 ms (p95 1036) → 287 (p95 344), 16 each. Made-up voice, not the real microphone.
- `quick_command`: the whole sentence must be one of those aliases in `config/aliases.yaml`, exactly; an app only by "open" or
  "launch" plus its exact name or a synonym. No fuzzy phrase, no app that sounds alike, no site, nothing that closes, deletes or
  sends. "Chrome" alone, "scroll down to the", and anything the gate would refuse are not quick commands. Keep the list to
  actions that are harmless when done too early: it acts on the first half of a sentence if the pause after it is over 0.3 s.
- Nothing is done if the user is speaking again by the time the clip is read, while a question is on screen, while an action is
  running or queued, after a takeover or the kill switch, after a bare "stop", or during a typed request.
- It runs as a call in the same queue, through the same gate, as the same request Gemini's words then join (`_quick_words`).
- Gemini hears the same words and asks for the same action 0.5 s later: `_done_already` answers that call "already done" with
  the screen as it is now, and nothing is run twice. One answer per thing done, for 5 s. A scroll further than 1,000 is another
  request ("to the bottom") and is run. If the Mac's try fails it leaves no trace and Gemini's call runs as before.
- What Gemini says about it is not played (quiet actions); the tick comes when the Mac has done it, not again at the end.
- activity.log: the request's line says "on the Mac N ms after the last sound"; a short sentence the Mac read that was no command
  is a `quick` line with a word count.
- Measured with the real model and a pretend Chrome (`evals/live_e2e.py quick`, 24 Dec 2026): by the Mac 0.27 to 0.38 s after the
  last sound, 5 of 5 done once and in silence, and Gemini's own call answered 6 of 6 times; left to Gemini 0.82 to 1.15 s, 4 of 5
  (it scrolled twice once, by itself). "Scroll down | and open Safari" with a 0.35 s pause: scrolled once at the pause, Safari
  opened by Gemini. `smooth`: 14 of 14. Made-up voices only: not yet heard with Nico's voice through the real microphone, where
  the room's noise and his accent decide how often the Mac recognises the command (a miss costs nothing: Gemini does it).
- Seen in the same runs, not fixed: with a 0.8 s pause in "Scroll down and then | open Safari" Gemini scrolled at the pause and
  again with the second half (Gemini's own two calls; the Mac's path was not involved). And never say "to the bottom of the
  page" to a pretend page that does not move: Gemini kept scrolling through the next three sentences.

## Clicking on words (`click_text`, 23 Dec 2026)
From Nico's sessions: 6 of 12 clicks on words failed, and of the 4 points the model then guessed, one landed. Real sessions never
called `run_desktop_task` (0 times in activity.log to 23 Dec): the conversation's own clicks are the computer use.
- The reader (Vision) is loaded when a conversation starts (`ocr.warm`, on a picture of our own words, nothing of the screen).
  Unloaded, the first search took 3.5 s on a quiet Mac and more than the 8 s a click waits in a conversation, and came back as an
  empty error. Loaded: 0.1 to 0.5 s, still 0.5 s after four idle minutes. A search that runs out of time now says so.
- Which line (`pick_match`): the model often asks for one word of what was said ("Recommended" for "Recommended, plugging into AC
  power now"). The rest of the user's sentence chooses between the lines that have it; after that a line that is exactly the words
  wins. With nothing to choose by nothing is clicked: the answer names the lines, and the model gives more words or asks which.
  A line with at most half the words asked for (score under 300: "Howard Stern" for "Howard Lutnick") is not a match.
- One reading answers both sets of words (25 Dec 2026): `also` carries the user's own, answered beside `query`; an older daemon
  gives no "also" and is asked again. A miss with a dialog up was four readings of the screen and is one
  (`evals/find_text_speed.py`: same answers on 800 window layouts; times and counts there).
- Where in the line (25 Dec 2026): the middle of the words asked for (`LocalOCR.place`), since a row of links is read as one line and
  its middle is some other link; the middle of the line only when Vision gives the words no box. A word that is twice in a line: the
  first one. The answer's text stays the whole line, never cut to those words: `pick_match` and the gate's label read it.
- Not found by reading: a control with that accessibility name (`named_controls`: a magnifier shows no words), then the user's own
  words. Then "not found", and the answer no longer suggests click_xy. Never a guessed point.
- `ocr.find_text` reads the largest window (cached), or, when the app shows other windows that are not hidden behind it (a dialog,
  a menu, a second window), only one picture of all of them as they overlap on the display (`readShown`; listed first, so the
  window's own reading is not made and thrown away), so words under a dialog are not found and the dialog's own are. Never a menu window on its own: its picture is its parent window, scaled, and the points
  come out wrong. Three browser windows of the same size on top of each other are one window (`alsoShowing`).
- `evals/live_e2e.py clicks` replays it on a pretend question card with the real model: 7, 8 and 7 of 8. The misses: it picked
  one of three "recommended" options (before the prompt rule to ask), and a French line read by the English test voice, where
  nothing was clicked.

## Clicking by number (`live/marks.py`, 24 Dec 2026)
Things without words (icons, small buttons, tick boxes, empty fields) are clicked by name, then by number, and no longer by a
point (`click_numbers: true`; false gives the points of the next section back). Nico's order: "build the numbers version".
- `click_control {what}`: if exactly one control has that accessibility name it is clicked at once. Otherwise the answer is the
  picture with a random two-digit tag beside every control, plus the same controls as a list, row by row ("Row 1: 12 “Search”,
  55 button blue"). `click_number {number}` clicks the middle of that control, where it is now, through the same gate, which is
  given the control's own name. The tags are never on the user's screen and never in the running video.
- A number is good for the request whose answer showed it, and only while the same control is still there. One control is
  pressed once a request, unless the user's words ask for more ("twice", "keep clicking"): in one run the model pressed the
  right button dozens of times.
- What did not work, each measured with the real model. Tags on the running video: the model does not look, it says its last
  number again, the next one of a row, or any; with 32 tags on screen a guess is a real control one time in three (once a
  delete cross). The numbered picture put in every action's answer, ready for the next request: 5 of 12, worse than without.
  Three digits: misread half the time. The picture alone, without the list: 7 of 12, at any detail (`DETAIL`), because it takes
  56 for 86 or the icon beside the one it means. Names in the list without colours: "the blue button" 2 of 12, as it went by
  the name of one that had been blue. So the list says colours and "on" too.
- Results (one or two runs each, pretend screens, made-up voice). Blue button moving after each hit (`aim`): 11, then 12 of 12 after the
  review; by points with the second look 6 to 11, by points alone 1. Twelve different requests, another layout before each
  (`icons --move`): 11, then 12 of 12 by number, 5 of 12 by points. The same with the screen standing still (`icons`): 12 of 12 by number, 11 of 12 by points.
  With no control having a name at all (`icons --move --nameless`): 10 of 12.
- The price is time: 1.6 to 2.2 s to the click, against 0.7 to 1.0 s by a point, because the model answers twice. On a screen that
  stands still points are as good and twice as fast; the numbers are for everything that moves.
- An app that does not tell the Mac its controls gets no numbers: the answer says so and click_xy is used.
- The reader behind it (`AXTreeBridge.buildTree`) stopped 14 levels down and saw 3 of the 108 controls in the Claude window; now
  it goes 60 down, reads attributes in bulk and leaves out what is scrolled away or squeezed flat: 108 of 108 in 40 to 70 ms.
  The gate's labels and `click_text`'s named controls come from the same tree.
- "It is already clicked", said with no tool called, is sent back once to look, as for "already closed" (`_look_again`).
- `end_session` after something was done, or in place of an action asked for, needs a word of leaving in what the user said
  (`LEAVING`, accents aside): after a hit the model twice hung up by itself. Said on its own, any wording ends it.
- Evals: `aim`, `icons`, `clicks`, with `--nonumbers` for the points, `--move`, `--nameless`; about 100 s and 80,000 tokens each. When
  the free key is used up Google goes silent, nothing is even heard: that run is void, wait some minutes.
- Real screen, real buttons (`evals/click_test.py each 40 --buttons`): seven clicks of eight on the blue button, one on the button
  that had been blue before. By points, the best run was 4 hits and 4 misses. About 5 s a request, speech included. Of the
  two runs before it, one asked again too early (its four clicks were right) and one had a macOS question over the window.
- `each` waits for the click before it asks again. Asking over the numbered answer is a new request, and the numbers are gone.

Found in review (`tests/test_marks.py` has the ones in Python; the reader's frames and focus were only run on real apps):
- The whole name is looked for before "icon" or "button" is dropped from it: "Insert image" had clicked "Insert".
- One name counts as the only one only if the reader got to the end (`tree_complete`): it stops at 150 controls or 150 ms.
- A control's frame is the part of it that shows. The middle of a button half scrolled away was on the button below.
- The gate is given the name of what lies under the point as well as the name asked for: another button may be on top.
- The control with the keyboard focus is always in the tree, with no size when it is scrolled away: the gate reads its name
  before Return or space. Other controls out of view are not in the tree, so the offline mode no longer presses them by name.
- Numbers end with a scroll, a key, another app; a nameless control also when the list around it is no longer the same.
- A right-click or double-click asked of `click_control` holds for the `click_number` that follows, which says "left" by habit.
- "Next, then Finish" are two buttons in one place: the second is clicked if the user said its name. "Unmute" after "mute" is not.

## Clicking on a point (`live/aim.py`, 24 Dec 2026)
This is what happens with a point from the model: places inside a picture or a map, apps with no controls to number, or
`click_numbers: false`.

gemini-4-live's first point in a conversation is exact. After that it sends an earlier click's numbers again, whatever it has
been shown since: on a pretend palette of 19 buttons with no words, the blue one moving after each hit (`evals/live_e2e.py aim`,
"Click the blue button" twelve times), 1 of 12, the other eleven on the first button's spot; on the real screen with real
buttons (`evals/click_test.py each 40 --buttons --nosnap`) 1 hit, then five clicks on that spot. Sending the picture again
after every answer (`--resend`) changed nothing, so it is not when the picture arrives. The host looks again (`click_recheck`):
- The same place again (within 8 points, or on the same control) where the screen has changed since that click: not clicked.
  The answer carries the screen as it is now and the few small places that changed, in the model's 0..1000. It copies numbers
  far better than it reads a picture: nearly every such answer was followed by another click in the same request, and the
  ones aimed at the new place were within 20 points of its middle.
- Only places inside the front window count. On the real screen the menu bar's clock changes every second, was among the
  places, and the model clicked at the clock's x with the button's y, six times, outside the window.
- The same place again where that earlier click changed nothing in the window, and nothing has since: not clicked, same answer.
- Told once: the same place again within 20 s is the model's answer and is clicked (a switch pressed twice costs a round trip).
- A click after which the window is exactly as it was says so in its own answer, with the picture, once a request. Only on
  proof (two readable pictures, no 16-pixel cell of the window different), never because a picture is missing: told "nothing
  changed" after a click that worked, a model clicks Send again.
- A request's points are questioned only until its first click, and twice at most. After a hit the model sometimes sends the
  same call again; told then to click where the screen changed, it clicked on through ten buttons in one request. What a
  click has just changed is not somewhere the user asked to click.
- It cannot tell an old number from a right one: a correct click on a place that changed since an earlier click there is
  stopped once too (the model sends it again and it goes).
- Measured with the real model on the pretend palette, four runs as the code grew: first click on the blue button 11, 9, 11
  and 6 of 12; the request ending on it 11, 12, 12 and 9 of 12. What is left is a wrong point never clicked before (nothing
  tells the host it is wrong) and requests where the model does nothing.
- The snap (`click_snap`, off): a point on no control, nothing drawn under it, one enabled control within 24 points and the
  next at least 10 further: the click goes onto that control, and the gate is given its name. It never fired on the pretend
  palette and fired twice on the real screen, both times onto a wrong button: the model's point was not a near miss of its
  target, it was nowhere. Leave it off until a run shows it landing right. "Nothing drawn" is judged by brightness: a
  saturated edge 10 points away bleeds 30 levels into a JPEG's blue.
- A look is 115 ms on this Mac (capture) plus 7 ms (reading it): one before each click on a point, one after it.
- `evals/click_test.py each 40 --buttons` is the real screen: a window of real buttons (`click_test_buttons.swift`), real
  clicks let through only inside it. It needs the Mac to itself: it stops at once if another app is in front, and a hand on
  the mouse cancels what runs. With the checks, before the clock was kept out: 2 hits in 40 s, then the clicks at the clock's x.
  With the clock kept out and the snap off: 4 hits and 4 misses in 40 s (a wrong neighbour three times, nothing once), no
  click outside the window, and the second look never had to act: no point was sent twice in that run, so those four hits
  are the model's own. One run each; without the second look it was 1 hit.
- The host's own looks are taken without the mouse pointer (`shows_cursor: false`), one before every click on a point. With
  the pointer in them, that run found no click to have "changed nothing", four misses included: after a click the pointer
  rests on the very place that is compared. Tested on drawn screens only; three real clicks to check it on the real screen
  were cancelled by Nico's hand on the mouse. The pictures sent to the model still show the pointer.
- `click_recheck: false` turns the second look off. Do not make the host choose a point by itself from the places that changed.
- A screen that keeps moving (a spinner, a video) is never "unchanged" for the daemon:
  `test_a_still_screen_is_still_at_the_size_the_conversation_uses` and skydive_e2e's "an unchanged screen is not sent again"
  then fail, with or without this code (seen 24 Dec with an app animating on screen).

## Layout
`macos-daemon/` Swift 6 package. `orchestrator/` Python 3.12 (uv). `config/` YAML. `scripts/` bootstrap, cert, build, run. `evals/` tasks, injections, runner.

## Operating notes
- Keys come from the environment only. Nothing secret is logged. `trajectories.db` is 0600.
- Tests: `cd orchestrator && uv run pytest`; evals: `uv run python ../evals/run_evals.py`.
- Run `scripts/setup-dev-cert.sh` once, then `scripts/build-daemon.sh` after every Swift change.

## Voice behaviour rules (Dec 2026, learned from real use)
- The open microphone acts only on sentences shaped like commands (`brain/hands_free.py`). Everything else is dropped with no sound, HUD, model or network. Hands-free speech never reaches a cloud model. A Skydive conversation, which the user starts and ends with the toggle, does: while it is on, all room audio goes to Gemini and local transcripts only answer confirmations.
- In strict mode `allowed_apps` limits *control* (clicks, typing, scripts); in interactive mode only `denied_apps` does. Any other installed app can be *opened*, in the foreground, through `app.open` (NSWorkspace). Never `open -g`, never JXA `activate()`.
- Never call `send_context_update(system_instruction=...)`: it replaces the rules. Screen state goes in the turn as labelled, untrusted text.
- In `--local-only` an abort keeps the microphone on, so "resume" works. In Skydive it closes it; the toggle starts again.
- `~/.voice-os/activity.log` (0600) has one line per thing heard: commands in full, other speech as a word count.
- `key run GEMINI_LIVE_API_KEY -- uv run python ../evals/live_e2e.py handsfree|talk|close|tour|smooth|clicks|quick|aim|icons` (from `orchestrator/`) tests the real audio and Gemini path with actions recorded, not performed. Run it after any voice change. Add misheard sentences to `tests/hands_free_samples.py`.
- A web site the user names out loud opens without a question (`safety/spoken_site.py` compares the address with the transcript, in host code). In strict mode a plain home page nobody named is asked and an address that could carry screen data is refused; in interactive mode any http(s) address opens. `allowed_domains` is for the background browser and searches, not for this.
- While a question is on screen, only "confirm"/Return accepts and only "cancel"/"no"/"stop" drops it. Talk in the room does neither.
- A conversation does not hold tools back for the transcript. In real runs the words arrive first; when they do not, the check that asks before an unlabelled delete/send/pay click has nothing to read.
- Tabs are closed and switched by `drivers/tabs.py` (Apple Events to the user's own Chrome, Safari, Brave, Arc): by name in any window, then checked. Pressing a tab only selects it. close_tab and switch_tab give no titles or addresses to a model; list_tabs and read_page do, and the gate marks the turn tainted (`web_page`, which interactive mode does not exempt), so a page cannot steer a send, a command or an address. Addresses go out only as host and a short path (`_safe_url_label`); nothing of a page is logged. Read tabs per window in bulk, never tab by tab (3.3 s for 73 tabs, against 0.3 s).
- read_page reads `document.body.innerText` through Apple Events. Chrome ships with "Allow JavaScript from Apple Events" off; then the front window is read by OCR instead. A browser is brought forward by the daemon's `app.open`, never JXA `activate()`.
- "Done" needs proof: the step the user asked for must have worked, not just the last call. A tool call the user talked over (barge-in, cancellation, takeover) never starts. A request with a refusal or failure in it is never shown as done.
- An unlabelled click asks first when the user's own words are a delete/send/pay kind of sentence.
- `evals/live_e2e.py close` replays closing tabs with a pretend Chrome.
- `run_desktop_task` (`live/computer_use_worker.py`) hands a multi-step goal to Gemini Computer Use (`computer_use.model`,
  Interactions API). Each action it returns becomes a hid Step with the host's own front app, window title, label under the
  point and focused button, and runs through `Orchestrator.run_step`; the worker never calls `hid.*` itself. The model's
  `safety_decision` only adds checks ("blocked" ends the task; "require_confirmation" asks once, the gate's question when it
  would ask anyway). A denial, decline, takeover, pause or talk-over ends the whole task: the model never retries around it.
  Function results must carry PNG (the API refuses JPEG there; the first screenshot may be JPEG). Measured 16 Dec 2026:
  gemini-4-hydrogen filled a two-field form and pressed Subscribe in 5 actions, and the gate asked before Subscribe.
- `key run GEMINI_LIVE_API_KEY -- uv run python ../evals/skydive_e2e.py` (real model, real daemon, real screen; dry by default, `--live-safe` for harmless real actions) must pass after any change to the conversation, the tools or the gate.
