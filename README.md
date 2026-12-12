# Clip Cutter

Drop in an audio or video file and get a word-by-word, timestamped transcript. Highlight the lines you want to keep, play the cut back, and export it as one audio or video file.

Everything runs locally on your Mac. Recordings are never uploaded anywhere.

- **Transcribe:** Whisper large-v3-turbo, running on Apple Silicon through MLX. It times every word and writes out filler words.
- **Edit:** drag over text to highlight or erase it. ⌘Z undoes. Set a target length and watch the cut's length as you go.
- **Play:** click any word or clip to play the cut from there. It plays straight through every clip, with the same edges and fades as the export.
- **Clean up:** filler words (um, uh, hmm) show in grey. **Cut fillers** removes all of them from your clips in one step.
- **Export:** audio (.m4a or .wav), video (.mp4), a cut list (CSV), a script (text) or the full transcript as subtitles (.srt). You can also import a cut list.

---

## Quick start

**Needs:** an Apple Silicon Mac (M1 or later), [Homebrew](https://brew.sh) ffmpeg (`brew install ffmpeg`), and Python 3.10–3.13.

1. Double-click **`Start Clip Cutter.command`**. You can also run it from a terminal:

   ```bash
   ./"Start Clip Cutter.command"
   ```

2. The app opens at http://127.0.0.1:8770. Close the Terminal window to quit.

**First run:**
- The launcher creates a Python environment in `.venv` and installs `requirements.txt`, which takes about a minute.
- The first transcription downloads the Whisper model, about 1.6 GB, into the Hugging Face cache. After that, the app works offline.
- If macOS refuses to open the `.command` file, right-click it, choose **Open**, and confirm.

**Options**, set as environment variables before starting:

| Variable | Default | What it does |
|---|---|---|
| `CLIP_CUTTER_PORT` | `8770` | Port to serve on (always bound to 127.0.0.1) |
| `CLIP_CUTTER_MODEL` | `mlx-community/whisper-large-v3-turbo` | Any MLX Whisper model on Hugging Face. For example, `mlx-community/whisper-large-v3-mlx` is a little more accurate and slower. |
| `CLIP_CUTTER_FILLERS` | `1` | `0` gives a tidy transcript without um and uh |

Pass `--no-browser` to start the server without opening a browser tab.

---

## Architecture

```
┌──────────────────────────── Browser (index.html) ────────────────────────────┐
│  Home: drop zone + project list  →  Processing: progress  →  Editor           │
│  • transcript as clickable word <span>s     • highlight / erase / undo        │
│  • cut playback: <audio> + Web Audio gain   • CSV / text / SRT made in-page   │
└──────────────┬───────────────────────────────────────────────▲───────────────┘
               │ fetch / XHR (JSON, file upload, Range requests)│
┌──────────────▼──────────────────── app.py ─────────────────────┴───────────────┐
│  ThreadingHTTPServer on 127.0.0.1:8770 (Python standard library only)          │
│   ├─ upload → saves source file → starts a background job thread               │
│   ├─ job: ffprobe → ffmpeg (preview.m4a) → mlx-whisper (one job at a time)     │
│   ├─ selection autosave, rename, retry / re-transcribe, delete                 │
│   └─ export: ffmpeg filter graph (trim + fade + concat) → /download/...        │
└──────────────┬─────────────────────────────────────────────────────────────────┘
               ▼
   projects/<id>/   source.*  preview.m4a  meta.json  transcript.json  selection.json  exports
```

### Files

| File | Role |
|---|---|
| `app.py` | HTTP server, transcription jobs and export. Standard library only, apart from `mlx_whisper`, which is imported when a job runs. |
| `index.html` | The whole interface: plain HTML, CSS and JavaScript in one file, with no build step or framework. |
| `Start Clip Cutter.command` | Launcher. Checks for ffmpeg, picks a suitable Python, creates `.venv` on first run, then runs `app.py`. |
| `requirements.txt` | Python dependencies (just `mlx-whisper`). |
| `projects/` | One folder per recording. Git ignores it, so recordings never end up in the repository. |

### What happens to a file

1. **Upload.** The browser streams the file to `POST /api/upload`. The original filename goes in the `X-Filename` header. The server writes it to `projects/<id>/source.<ext>` in 1 MB chunks, saves `meta.json` with status `processing`, and starts a background thread.
2. **Prepare.** `ffprobe` reads the duration and checks for audio and video tracks. `ffmpeg` makes `preview.m4a`, a 64 kbps mono AAC copy with `+faststart`. The editor plays this small copy, and Whisper transcribes it. The original is kept untouched for exports.
3. **Transcribe.** `mlx_whisper.transcribe()` runs with `word_timestamps=True`:
   - A lock (`TX_LOCK`) allows one transcription at a time, so two jobs never compete for the GPU.
   - **Progress:** Whisper reports progress through `tqdm`. The app swaps `tqdm.tqdm` for a subclass that records how far through the audio it is, and the processing page polls that every second.
   - **Filler words:** Whisper normally leaves out "um" and "uh". It copies the style of an example prompt (`initial_prompt`), so the app gives it one full of fillers. That prompt can make Whisper invent "Um." in trailing silence, so words shorter than 20 ms, or starting in the last 50 ms of the file, are discarded.
4. **Save.** The transcript is saved as `transcript.json`:
   ```json
   {"language": "en", "segs": [[[start, end, "word"], ...], ...]}
   ```
   Each inner list is one segment, roughly a sentence. Then `meta.json` changes to `ready`. If the server stops partway, unfinished jobs restart the next time it starts.
5. **Edit.** Highlights are stored as **word numbers**, positions in the flattened word list, in `selection.json`. Consecutive word numbers make one clip. The editor saves 400 ms after your last change.
6. **Re-transcribe.** `POST /api/project/<id>/retranscribe` first backs up the transcript and selection to `*.before-retranscribe.json`. After the new transcription, `remap_selection()` turns the old highlights into time ranges and selects the new words that fall inside them. That way your highlights stay on the same moments in the audio, even though the word numbers have changed.

### Cutting: edges and fades

The export (`padded()` and `export()` in `app.py`) and the editor's playback (`pclips()` in `index.html`) use the same rule:

- Each clip starts **0.06 s** before its first word and ends **0.15 s** after its last. Speech trails off, and Whisper often marks a word's end a little early, which is why the margin after is longer.
- A margin never reaches more than **halfway to the neighbouring clip**, so clips never overlap.
- Every piece fades in and out over **15 ms**, or a quarter of the piece if it's shorter. That's too short to hear as a fade, but it stops the click of a hard cut.

**Export** builds an ffmpeg `-filter_complex_script`. For each clip it runs `atrim → asetpts → afade in → afade out`, plus `trim` on the video for video sources, and then `concat` joins everything.
- Audio is AAC at 192 kbps (.m4a) or PCM (.wav).
- Video is H.264 from the Mac's hardware encoder (`h264_videotoolbox`) at 8 Mbps. If that fails, it falls back to `libx264` at CRF 20.

**Playback** runs a `requestAnimationFrame` loop over the `<audio>` element and always reads the *current* highlights, so edits made while playing take effect immediately.
- The audio passes through a Web Audio `GainNode`.
- Near the end of a clip, the loop works out how much time is left. It schedules a 15 ms fade to reach silence exactly at the clip's end, jumps to the next clip, and fades back in once the jump finishes.

### HTTP API

All routes are local only, on 127.0.0.1.

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | The interface (`index.html`) |
| GET | `/api/projects` | List projects (from each `meta.json`) |
| GET | `/api/project/<id>` | Metadata, job progress, transcript and selection |
| GET | `/media/<id>/preview.m4a` | Playback audio. Supports HTTP Range (206) for seeking. |
| GET | `/download/<id>/<file>` | Download an export (.m4a, .wav or .mp4, sent with `Content-Disposition`) |
| POST | `/api/upload` | Raw file body, with the `X-Filename` header. Returns `{id}`. |
| POST | `/api/project/<id>/selection` | `{selection: [word numbers]}` |
| POST | `/api/project/<id>/rename` | `{name}` |
| POST | `/api/project/<id>/retry` | Run the transcription job again |
| POST | `/api/project/<id>/retranscribe` | Back up, transcribe again, keep the highlights |
| POST | `/api/project/<id>/delete` | Delete the project folder |
| POST | `/api/project/<id>/export` | `{clips: [[start, end], ...], kind: "m4a" or "wav" or "video"}`. Returns a download URL. |

Implementation notes:
- The server speaks HTTP/1.1 with keep-alive. Every POST body except an upload is read in full before routing, so a connection that is reused never sees leftover bytes from the last request.
- Project ids are checked against `[a-z0-9-]{6,40}`, and download names are reduced to their base name, so requests can't reach files outside a project folder.
- The cut list, script and subtitles are built in the browser from the transcript, with no server call.

---

## Tools and libraries

| Tool | Used for |
|---|---|
| [Whisper](https://github.com/openai/whisper) large-v3-turbo (OpenAI) | Speech-to-text with word timestamps and automatic language detection |
| [mlx-whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper) on [MLX](https://github.com/ml-explore/mlx) (Apple) | Runs Whisper on the Apple Silicon GPU. On an M-series Mac, 33 minutes of audio takes about 1.5 minutes. |
| [Hugging Face Hub](https://huggingface.co/mlx-community) | Hosts the converted model (`mlx-community/whisper-large-v3-turbo`), downloaded once and cached |
| [FFmpeg / ffprobe](https://ffmpeg.org) | Reading media, the preview audio, cutting, fades, joining, AAC, WAV and H.264 encoding |
| Python 3 standard library | `http.server`, `threading`, `subprocess` and `json`. No web framework. |
| HTML, CSS and JavaScript | The interface, with no framework or build step: `<audio>`, the Web Audio API (`GainNode`), `fetch` and `XMLHttpRequest` (upload progress), `requestAnimationFrame` |
| tqdm | Whisper's progress bar, which the app taps into to show progress |

## Limits

- Apple Silicon only, because MLX needs it. On an Intel Mac or a PC, swap `mlx_whisper` for [faster-whisper](https://github.com/SYSTRAN/faster-whisper) or openai-whisper in `run_job()`.
- No speaker labels.
- Names, acronyms and jargon can be misspelled.
- Word timings can be off by about a tenth of a second. The edge margins cover that.
- One transcription runs at a time. Other files wait in a queue.
