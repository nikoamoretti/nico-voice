# voice-os

A local-first, voice-driven operating layer for macOS (Apple Silicon, 16 GB). You speak; a hybrid of
**macOS-native** actuation (AX, JXA, scripting) and **terminal / Chrome-DevTools / LSP** drivers does the work.
Everything runs on-device unless you opt into a cloud tier.

```
mic ─► Silero VAD ─► streaming ASR ─► EOU ─► Tier 0 aliases (<50 ms, no model)
                                            └► Tier 1 Qwen3-0.6B on llama-server (~200 ms, τ = 0.92)
                                                └► Tier 2 cloud planner (Claude) ─► Tier 3 deep re-plan ─► ask the user
every step ─► PolicyGate (taint + 3 reversibility tiers) ─► driver ─► post-assertion
daemon (Swift): AX world state · OCR · HUD · earcons · kill switch · owner-only Unix socket
```

## Quick start

```bash
cd ~/voice-os
scripts/bootstrap.sh          # brew deps (llama.cpp, ripgrep, uv) + models into ~/.voice-os/models   (once)
scripts/setup-dev-cert.sh     # creates the persistent VoiceOSDevCert signing identity                 (once)
scripts/build-daemon.sh       # swift build -c release + codesign (never ad-hoc)
scripts/run.sh                # Skydive: daemon + orchestrator, all stopped on Ctrl-C
```

Then double-tap **Right Option** (or ⌃⌥Space) to start talking, and again to stop. Other modes: `--autostart` (already talking),
`--local-only` (offline, on-device commands), `--text` (type instead of speak), `--check` (start, verify, stop).
One-off command through the full pipeline: `cd orchestrator && uv run voice-os say "git status"`.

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
| `ANTHROPIC_API_KEY` | enables Tier 2/3 cloud planning (without it, unknown requests ask you instead) |
| `DEEPGRAM_API_KEY` | cloud ASR (Nova-3, keyterm-boosted); default is on-device sherpa-onnx |
| `VOICEOS_OFFLINE=1` | airplane mode: no cloud tier, on-device ASR only |
| `VOICEOS_EOU_LLM=1` | add a SmolLM2-135M semantic end-of-utterance model (heuristic EOU works without it) |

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
* Chrome runs from an isolated profile (`~/.voice-os/chrome-profile`) over a pipe; your normal Chrome is never touched.
* Silent by default (earcons + HUD); speech only to disambiguate or confirm.
* Memory budget: ≤ 1.5 GB active, ≤ 2.0 GB peak across all voice-os processes.

## Tests and evals

```bash
cd orchestrator
uv run pytest                                # 140 unit/integration tests (about 12 s)
uv run python ../evals/run_evals.py          # IPC · 30 tasks · 28 injections · compiler · pre-EOU · offline · memory
cd ../macos-daemon && .build/out/Products/Release/voiceos-daemon --selftest
```

`run_evals.py` starts its own daemon on a temporary socket, never calls a cloud API (Tier-2 answers are canned), and writes
`evals/last_report.json`. See `AGENTS.md` for the architecture and the rules a contributor must keep.

## The two voice modes

**`--local-only` (offline, always listening).** `macos-daemon` runs FluidAudio: Parakeet TDT 0.6B v3 (`speech.model_version: v3|ultra`) and Silero VAD on Core ML / the Neural Engine, with the installed-app names and alias words boosted at decode time. Transcripts go to Tier 0 (exact + phonetic aliases: "open crumb" / "open comb" resolve to Google Chrome), then the optional Qwen3 router (`tier1.enable_local_llm`, tau 0.92, skipped on battery under 10 % unplugged).

**Skydive (default).** No microphone is open until you double-tap Right Option (or ⌃⌥Space). One continuous `gemini-4-live` session (`VOICE_OS_LIVE_MODEL` overrides the id) hears you through an echo-cancelled mic, answers aloud (`live.voice_name`), and gets a frame whenever the screen changes (at most one a second, none while it is still). Talk over it to interrupt; grab the mouse to cancel what it is doing; double-tap again, or say "goodbye", "go to sleep" or "stop listening", to end. It reconnects by itself and ends after 5 minutes of quiet. While it is on, **everything said in the room goes to Gemini**. Every tool call (`open_app`, `list_controls`, `ax_action`, `click_xy`, `drag_xy`, `scroll_xy`, `type_text`, `press_hotkey`, `open_url`, `close_tab` in Chrome, Safari, Brave or Arc, `wait_ms`, `jxa_run`, `cli_run`, `undo_last`, `end_session`) goes through the same host `PolicyGate` as Tier 1; a confirmation is answered by saying "confirm" or "cancel", heard by the on-device recogniser and not the model, or by pressing Return; the kill switch ends the session. A typed request that needs the screen uses a short session without the microphone. Settings are in `config/models.yaml` under `live:` (`voice_replies: false` for HUD and earcons only).

```bash
scripts/run.sh                # Skydive; needs GEMINI_LIVE_API_KEY (read with `key` when not already set)
scripts/run.sh --autostart    # Skydive, already in a conversation
scripts/run.sh --local-only   # fully offline, no API key read
scripts/run.sh --check        # health check; opens the conversation mic for a moment, sends nothing
```
