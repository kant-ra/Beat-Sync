# Beat-Sync

A Claude Code skill that cuts videos to the beat of a song and opens the result in DaVinci Resolve.

You give it a folder of videos and a song. It finds the beats, picks shots spread evenly over the footage, puts every cut on a beat, and writes an `.fcpxml` timeline that Resolve imports with **File > Import > Timeline**. The timeline points at your original files, so you can slip shots, stabilise and colour grade as usual. Source files are never modified.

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

Then in Resolve: **File > Import > Timeline...** and pick the `.fcpxml`.

## Status and limits

- The basic import (cuts, song, length) is confirmed in Resolve free 21.1 with 50 fps portrait footage.
- The ending (slow motion, fade to black, song fade) is correct in the preview render but not yet confirmed to import into Resolve.
- Shots are chosen by position only. The script does not look at the picture; fix a bad moment by slipping the clip in Resolve.
- Beat detection is a small numpy onset tracker tested on few songs. It handles 60-200 BPM and reports when a passage has no steady tempo.

## Licence

MIT. See `LICENSE`.
