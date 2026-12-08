# Beat-Sync

A Claude Code skill that cuts videos to the beat of a song and opens the result in DaVinci Resolve.

You give it a folder of videos and a song. It finds the beats, Claude looks through the footage and picks the moment for each shot, aiming for steady camera, sharp focus and a gesture that is fully caught inside the shot (not a shaky stretch, a back of a head or a blocked view), every cut lands on a beat, and it writes an `.fcpxml` timeline that Resolve imports with **File > Import > Timeline**. The timeline points at your original files, so you can slip shots, stabilise and colour grade as usual. Source files are never modified.

It exists because DaVinci Resolve free cannot be driven by scripts from outside; importing a timeline file is the route that works.

## Install as a Claude Code skill

```
git clone https://github.com/kant-ra/Beat-Sync ~/.claude/skills/beat-sync
```

Start a new Claude Code session, then type `/beat-sync` with your footage and song in plain words:

```
/beat-sync ~/Movies/my-clips, song chorus.mp3, start at 1:03, use 49 seconds, cut every 4 beats
```

Claude runs the script, tells you the tempo and shot list, and gives you the preview and the `.fcpxml` to import. `SKILL.md` holds the instructions Claude follows.

## How to use it

### 1. Prepare

Put the videos you want to use in one folder. They are used in A-Z order, so rename them if you want a different order. The song can be anywhere.

### 2. Ask for the cut

In Claude Code, type `/beat-sync`, then the folder and the song. Add anything else in plain words:

| What you want | Say something like |
|---|---|
| A specific part of the song | "start at 1:03, use 49 seconds" |
| Faster or slower cuts | "cut every 2 beats", "cut every 8 beats" |
| All shots the same length | "even cuts" |
| Only some videos, in your order | list the file names instead of the folder |
| A different ending | "3 seconds slow, 2 second fade" |
| Slow motion on some shots | "50% slow on some clips" |
| No slow motion or fade at the end | "no slow ending", "no fade" |

If you say nothing about the song part, it starts at the beginning and uses the whole song, or 80% of your footage length if that is shorter. Claude first scans the footage and looks at it, so a run takes a few minutes for 4K footage. Say "quick cut" to skip the picking and spread shots evenly instead. If several people are in frame, say who the subject is.

### 3. Check the preview

Two files appear next to your footage:

- `<name> preview.mp4` - a small, low quality render of the cut. Watch this first.
- `<name>.fcpxml` - the timeline for Resolve.

If the cut is not what you want, ask again with a different song part or pace. Each run with a new name leaves the earlier files in place.

If Claude reports that the tempo drifts, that part of the song has no steady beat and the cuts may feel loose. Try a part of the song where the drums are steady.

### 4. Import into DaVinci Resolve

1. Open your project in Resolve.
2. **File > Import > Timeline...** and pick the `.fcpxml`. Dragging the file into the Media Pool also works.
3. Accept the dialog. A new timeline appears in the open bin; nothing existing is changed.

The timeline has the shots on V1, the camera audio on A1 (mute it if it is not already), the song on A2, and a marker on every bar.

### 5. Finish in Resolve

Do these in this order, because a new beat-sync run arrives as a fresh timeline without your changes:

1. **Adjust moments.** Claude picks from one small frame per second, so it can miss a blink or soft focus. To change what a shot shows without moving the cut, slip it: press **T** for trim mode and drag the clip body left or right.
2. **Slow motion on a shot.** Right-click the clip > **Change Clip Speed...**, set 50%, untick **Ripple timeline**. Slower than 50% stutters on a half-rate timeline.
3. **Stabilise.** Select a clip, open the **Inspector** (top right), **Video > Stabilization > Stabilize**. Redo it on any clip you slip afterwards.
4. **Colour grade** on the Color page, then export from the Deliver page.

Do not move the files after importing, or Resolve shows the clips as offline until you relink them.

## Requirements

- Python 3.9+ with `numpy` and `scipy`
- `ffmpeg` and `ffprobe` on the PATH
- DaVinci Resolve (developed against the free edition, 21.1)

## Use without Claude

```
python3 scripts/beat_sync.py --folder "/path/to/videos" --song "/path/to/song.mp3" --preview
```

| Option | Meaning |
|---|---|
| `--folder DIR` or `--videos f1 f2 ...` | footage: a folder (used A-Z) or files in your order |
| `--song FILE` | the song |
| `--start 1:03.5` | where in the song to begin (seconds or m:ss) |
| `--length 49` | how much of the song to use |
| `--beats 1\|2\|4\|8\|16` | typical beats per shot (default: about 2 s) |
| `--even` | every shot the same length |
| `--end-slow 2` | seconds of 50% slow motion at the end (0 for none) |
| `--fade-out 1` | seconds of fade to black and song fade-out at the end (0 for none) |
| `--fps 25` | timeline frame rate (default: footage rate, halved when 48 or more) |
| `--name`, `--out` | timeline name and output folder |
| `--preview` | also render a small MP4 of the cut for checking |
| `--scan DIR` | write contact sheets (one frame per second) and per-second camera shake, focus and action scores into DIR; no song needed |
| `--plan` | print the shot list and how many source seconds each shot needs; write nothing |
| `--check DIR` | with `--picks`: write sheets with 5 frames across every shot into DIR, to judge the chosen moments; no timeline |
| `--picks FILE` | JSON of chosen moments: `{"1": {"file": "A001.MP4", "at": 4.0}}` (`at` = source second where the shot starts; add `"speed": 0.5` for slow motion on that shot) |

Then in Resolve: **File > Import > Timeline...** and pick the `.fcpxml`.

## Status and limits

- The basic import (cuts, song, length) is confirmed in Resolve free 21.1 with 50 fps portrait footage.
- The ending (slow motion, fade to black, song fade) is correct in the preview render but not yet confirmed to import into Resolve.
- Shot picking is done by Claude from one frame per second, five larger frames per chosen shot, and measured camera shake, focus and action. It sees pose, expression, obstruction and gross focus, not a blink between samples, slight softness or sound. Run without Claude and without `--picks`, the script spreads shots evenly by position.
- Beat detection is a small numpy onset tracker tested on few songs. It handles 60-200 BPM and reports when a passage has no steady tempo.

## Licence

MIT. See `LICENSE`.
