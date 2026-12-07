---
name: beat-sync
description: Cut videos to the beat of a song and hand the result to DaVinci Resolve as a timeline file - the user gives videos (a folder or files) and a song, the script finds the beats, Claude looks at the footage and picks the best moment for each shot, every cut lands on a beat, and writes an .fcpxml they import with File > Import > Timeline. Use when the user types /beat-sync, or asks to cut, edit or sync videos to a song, to the beat or to music in DaVinci Resolve.
---

# /beat-sync <videos> <song> - videos and a song to a beat-matched Resolve timeline

Built 2026-12-07.

```
PY=/usr/bin/python3            # needs numpy + scipy, which this Python has
B=$HOME/.claude/skills/beat-sync/scripts/beat_sync.py
```

Source files are never modified. The result is `<name>.fcpxml`, written next to the footage (or `--out`). A run with the same name overwrites the earlier file.

## Steps

### 1. Get the inputs
- Footage: a folder (videos directly in it, A-Z, names starting with `.` or `_` skipped, and the script's own `... preview.mp4` renders skipped) or a list of files in the order to use them.
- Song: one audio file. If the footage folder holds exactly one audio file and the user named no song, use it and say so; with several, ask which.
- Missing footage or song: ask. Do not guess paths.

### 2. Settle the song part and pace - ask only for what was not said
- Which part of the song: `--start` and `--length` (seconds or `m:ss`). Unsaid: start 0 and the whole song, capped at 80% of the footage length so shots do not repeat. A song intro is often not what they want, so state the part chosen.
- Ending: by default the last 2 s play at 50% slow motion (the start of the slow part is snapped to a beat, so it is 2 s give or take a beat) and the last 1 s fades to black with the song fading out. `--end-slow SECONDS` and `--fade-out SECONDS` change it; `0` turns either off.
- Pace: default is about 2 s per shot with some shots twice as long and a few half as long. `--beats 1|2|4|8|16` sets the typical beats per shot; `--even` makes every shot the same length.

### 3. Look at the footage and pick the shots

Do this every time unless the user asks for a quick or automatic cut (then skip to step 4 without `--picks`; shots are spread evenly by position). `<work>` is a temporary folder (the session scratchpad), never the footage folder.

1. Scan the footage:
   ```
   $PY $B --folder "<folder>" --scan "<work>/scan"
   ```
   It writes one contact sheet per video (one frame per second, the yellow number is the second) and prints two digit rows per video: `sharp` and `move`, 0-9 per second, ranked over all the footage. Takes about as long as the footage runs. Read every sheet with the Read tool.
2. Get the shot list:
   ```
   $PY $B --folder "<folder>" --song "<song>" [--start ..] [--length ..] [--beats ..] --plan
   ```
   `needs(s)` is how many source seconds each shot uses (the slow-motion shot needs half its length). Nothing is written.
3. Choose a moment for every shot and write `<work>/picks.json`:
   ```
   {"1": {"file": "A001.MP4", "at": 4.0}, "2": {"file": "A003.MP4", "at": 15.2}}
   ```
   `at` is the source second where the shot starts; the shot then runs for `needs` seconds, so check on the sheet that the whole run is good, not only its first frame. Shots left out fall back to position.

How to choose:
- Take moments where the subject faces the camera, smiles, or does something (a wave, a gesture, a pose, a laugh). Skip backs of heads, looking down or away, eyes closed, people walking through the frame, something blocking the subject, and the first and last second of a recording.
- Start a shot a few tenths before the action peaks so the gesture happens inside the shot.
- Use `sharp` and `move` to break ties and to avoid trouble: a run of low `sharp` is out of focus; high `move` with nothing happening in the picture is camera shake. They are ranks across the footage, so a whole video can score low just because it was shot softer; judge within a video.
- Give the longest shots to the best and longest-lasting moments, the short shots to single clear gestures.
- First shot: a clear, welcoming moment. Last shot (slow motion): one that suits an ending, such as a wave or a smile to camera; it uses only about 1 s of source.
- Vary it: do not put two near-identical moments next to each other, and do not use two picks that follow each other directly in the same video (the cut would be invisible). Never overlap picks.
- Keep the story order of the footage unless a better moment clearly belongs elsewhere.
- The script cannot hear speech or know who matters; if the footage has several people and the user has not said who the subject is, ask.

### 4. Run
```
$PY $B --folder "<folder>" --song "<song>" [--start 1:03.5] [--length 49] [--beats 4] [--even] [--end-slow 2] [--fade-out 1] [--picks "<work>/picks.json"] [--name "<timeline name>"] --preview
```
Use the same song options as in the `--plan` run, or the shot numbers will not match. `--videos f1 f2 ...` instead of `--folder` for named files. `--preview` also renders `<name> preview.mp4` (640 px high, about 1.5x the clip length to render for 4K50 HEVC); use it unless the user only wants the timeline. Give the run a 10 minute timeout.

Read the printed table. Stop and tell the user instead of handing over when:
- it prints `tempo drifts` - the song has no steady tempo (live take, rubato); cuts follow detected beats and may feel loose,
- it prints a `WARNING` (footage shorter than the song part means repeated moments; a pick was moved to fit; two picks overlap) - fix the picks and rerun where that is the cause,
- the BPM is plainly double or half what the song feels like - rerun with `--beats` doubled or halved.

Then check your own picks: scan the preview and read the sheet.
```
$PY $B --videos "<name> preview.mp4" --scan "<work>/check"
```
Replace any shot that turned out weak (edit `picks.json`, rerun). One round of fixes is enough.

### 5. Hand over
Tell the user, in this order:
1. Watch the preview file (give the full path).
2. In Resolve: File > Import > Timeline..., pick the `.fcpxml` (full path), accept the dialog. Dragging the file into the Media Pool also works. The new timeline lands in the open bin; nothing existing is changed.
3. What to check after import: clips play at normal speed, the frame is the right way up, the video ends where the song ends, the last clip is in slow motion and shows the same moment as the preview, the picture fades to black, the song fades out.

Report tempo, song part, shot count and timeline frame rate from the script output, and say in a line or two what kind of moments you picked and anything you could not find a good shot for.

## What the timeline contains
- V1: the shots. A1: camera audio, linked to the shots (the first import came in with A1 muted; if it is not, mute A1). A2: the song.
- A marker on every bar.
- Ending: the last clip retimed to 50% (`timeMap`), a Cross Dissolve transition at the end of the last clip (fade to black), and a volume fade-out on the song (`adjust-volume` / `fadeOut`). The preview MP4 shows all three.
- Frame rate: the footage rate, halved when it is 48 fps or more (50 -> 25, 60 -> 30), so 50/60 fps footage plays evenly and can be slowed to 50% cleanly. `--fps` overrides.

## Changing things afterwards, in Resolve, without losing the sync
- Different moment in a shot: slip it (trim mode, drag the clip body). The cut points do not move.
- Slow motion on a shot: right-click > Change Clip Speed, 50%, untick "Ripple timeline". Then slip if needed. Below 50% on a half-rate timeline stutters.
- Stabilise after the cuts and speed are final (Inspector > Video > Stabilization); re-run it on a clip that was slipped.

## Known limits (2026-12-07)
- Resolve here is the free edition, 21.1.1. It refuses outside control: the Python scripting API and `fuscript` return no connection, and a Lua script placed in `Fusion/Scripts/Edit` did not run. The .fcpxml import is the route that works. Do not go back to scripts without new evidence.
- Do not read `Project.db` to learn what is on a timeline. After a real save Resolve packs the project into one blob and the timeline tables are empty; they only held rows on 2026-12-06 because the project had never been fully saved.
- Verified in Resolve: a 24 fps timeline from 50 fps portrait Canon clips (22 clips, song as a connected clip, correct length). Not yet confirmed in Resolve: that a 25 fps file keeps 25 fps inside a 24 fps project, and that markers come through. If the imported timeline is the wrong length or stutters, rerun with `--fps` set to the project's rate.
- The ending (slow motion, fade to black, song fade) was added 2026-12-07 and is correct in the preview. First attempt at the retime imported as a still frame in Resolve: it used a time map through zero with the clip start at source timecode divided by speed. Changed the same day to anchor the map at the file's start timecode T0: points (T0 -> T0) and (T0 + dur/speed -> T0 + dur), clip start = T0 + (in - T0)/speed (the form another exporter reports working on Resolve 21.1 free). The new form is not yet confirmed in Resolve, nor the fade to black and song fade. If the slow clip is still wrong, rerun with `--end-slow 0` and have the user do it by hand (Change Clip Speed 50% without ripple), then ask them to export that timeline as FCPXML so the script can copy Resolve's own form. Update this entry once they report.
- Picking is done from one small frame per second plus sharpness and movement scores. That is enough to see pose, expression and obstruction, but not fine focus, blinks between samples, or sound. The user fixes the rest by slipping. Without `--picks`, shots are spread evenly by position and nothing looks at the picture.
- `srcEnable="video"` in the file does not stop Resolve bringing the camera audio in.
- Beat detection is a numpy onset/DP tracker tested on one 136 BPM pop track. Tempo outside 60-200 BPM is not detected.
