#!/usr/bin/python3
"""Cut videos to the beat of a song and write an FCPXML timeline for DaVinci Resolve.

Shots are picked automatically: the videos are used in order (A-Z for a folder) and the
moments are spread evenly over all the footage. Source files are never modified.
"""
import argparse, glob, json, os, shutil, subprocess, sys, tempfile
from fractions import Fraction as F
from xml.sax.saxutils import quoteattr as q
from urllib.parse import quote
import numpy as np
import scipy.signal as sg

VIDEO_EXT = ('.mp4', '.mov', '.m4v', '.mts', '.mkv', '.mxf')


def die(msg):
    sys.exit('beat-sync: ' + msg)


def clock(text):
    """'75', '1:15', '1:15.5' -> seconds."""
    sec = 0.0
    for part in str(text).split(':'):
        sec = sec * 60 + float(part)
    return sec


def probe(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-of', 'json', '-show_streams', '-show_format', path],
                         capture_output=True, text=True)
    if out.returncode:
        die('cannot read %s: %s' % (path, out.stderr.strip()))
    info = json.loads(out.stdout)
    video = next((s for s in info['streams'] if s['codec_type'] == 'video'
                  and s.get('disposition', {}).get('attached_pic', 0) == 0), None)
    audio = next((s for s in info['streams'] if s['codec_type'] == 'audio'), None)
    m = dict(path=path, name=os.path.basename(path), dur=float(info['format']['duration']),
             has_audio=audio is not None, arate=int(audio['sample_rate']) if audio else 48000, video=video is not None)
    if video:
        fps = F(video['r_frame_rate'])
        w, h = int(video['width']), int(video['height'])
        rot = 0
        for sd in video.get('side_data_list', []):
            rot = int(sd.get('rotation', rot))
        rot = int(video.get('tags', {}).get('rotate', rot))
        tc = None
        for s in info['streams']:
            tc = tc or s.get('tags', {}).get('timecode')
        tc = tc or info['format'].get('tags', {}).get('timecode')
        frames = int(video['nb_frames']) if video.get('nb_frames', 'N/A').isdigit() else int(m['dur'] * fps)
        m.update(fps=fps, w=w, h=h, disp=(h, w) if abs(rot) % 180 == 90 else (w, h),
                 frames=frames, tc_frames=tc_to_frames(tc, fps) if tc else 0)
    return m


def tc_to_frames(tc, fps):
    drop = ';' in tc
    hh, mm, ss, ff = [int(x) for x in tc.replace(';', ':').split(':')]
    base = int(round(float(fps)))
    n = ((hh * 60 + mm) * 60 + ss) * base + ff
    if drop:
        per = base // 15                      # 2 at 29.97, 4 at 59.94
        minutes = hh * 60 + mm
        n -= per * (minutes - minutes // 10)
    return n


# ---------------------------------------------------------------- beats

def track_beats(song):
    """Beat times (s) over the whole song, plus the index phase (0-3) that carries the downbeat."""
    sr, hop, n = 22050, 256, 1024
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', song, '-ac', '1', '-ar', str(sr), '-f', 's16le', '-'],
                         capture_output=True)
    if raw.returncode or not raw.stdout:
        die('cannot decode the song: ' + raw.stderr.decode()[:300])
    x = np.frombuffer(raw.stdout, dtype=np.int16).astype(np.float32) / 32768
    f, _, Z = sg.stft(x, sr, nperseg=n, noverlap=n - hop, boundary=None)
    M = np.abs(Z)
    flux = np.maximum(0, np.diff(np.log1p(100 * M), axis=1)).sum(0)
    flux = np.maximum(flux - sg.medfilt(flux, 31), 0)
    flux /= flux.std() + 1e-9
    fps = sr / hop
    ac = np.correlate(flux, flux, 'full')[len(flux) - 1:]
    lags = np.arange(len(ac))
    bpms = np.arange(60, 200, 0.25)
    score = [sum(np.interp(k * 60 * fps / b, lags, ac) / k for k in (1, 2, 3, 4))
             * np.exp(-0.5 * np.log2(b / 120) ** 2) for b in bpms]
    bpm = float(bpms[int(np.argmax(score))])
    period = 60 * fps / bpm
    N = len(flux)
    best, back = flux.copy(), -np.ones(N, int)
    lo, hi = int(round(period / 2)), int(round(period * 2))
    for i in range(hi, N):
        prev = np.arange(i - hi, i - lo)
        cand = best[prev] - 100 * np.log((i - prev) / period) ** 2
        j = int(np.argmax(cand))
        best[i], back[i] = flux[i] + cand[j], prev[j]
    i = int(np.argmax(best[-hi:]) + N - hi)
    idx = []
    while i >= 0:
        idx.append(i)
        i = back[i]
    idx = np.array(idx[::-1])
    beats = idx / fps + (n / 2) / sr
    low = M[f < 150].sum(0)
    low = np.maximum(0, np.diff(np.log1p(low), prepend=0))
    strength = np.array([low[max(0, i - 3):i + 4].max() for i in idx])
    phase = int(np.argmax([strength[p::4].mean() for p in range(4)]))
    return beats, bpm, phase


def section_grid(beats, phase, start, length):
    """Beats inside [start, start+length], relative to start, smoothed to a steady grid when the tempo is steady."""
    pick = np.where((beats >= start - 0.02) & (beats <= start + length + 0.02))[0]
    if len(pick) < 8:
        die('fewer than 8 beats in the chosen part of the song; pick a longer part')
    t = beats[pick] - start
    k = np.arange(len(pick))
    slope, icpt = np.polyfit(k, t, 1)
    steady = np.abs(t - (icpt + slope * k)).max() < 0.09
    if steady:
        t = icpt + slope * k
    bar_pos = (pick - phase) % 4                 # 0 = downbeat
    return t, bar_pos, steady, 60 / slope


# ---------------------------------------------------------------- slots

def cut_points(t, bar_pos, total, fps, step):
    """Timeline frames where a cut may fall: every `step` beats, counted from the downbeat."""
    first_down = int(np.argmax(bar_pos == 0))
    margin = int(round(float(fps) * 0.5))
    pts = [int(round(t[j] * float(fps))) for j in range(len(t)) if (j - first_down) % step == 0]
    return [0] + [p for p in pts if margin < p < total - margin] + [total]


def group_units(n_units, pattern):
    sizes, i = [], 0
    while sum(sizes) < n_units:
        sizes.append(min(pattern[i % len(pattern)], n_units - sum(sizes)))
        i += 1
    return sizes


# ---------------------------------------------------------------- FCPXML

def tval(x):
    x = F(x)
    return '0s' if x == 0 else ('%ds' % x.numerator if x.denominator == 1 else '%d/%ds' % (x.numerator, x.denominator))


def file_url(path):
    return 'file://' + quote(path)


def write_fcpxml(out, name, fps, size, slots, song, song_in, total, bars, fade=0):
    """slots: dicts with media (probe dict), sf (source start frame), rec, len (timeline frames), optional speed.
    fade: frames of fade to black (picture) and fade out (song) at the end."""
    fd = 1 / fps
    res = ['<format id="r0" name="FFVideoFormatRateUndefined" frameDuration="%s" width="%d" height="%d"/>'
           % (tval(fd), size[0], size[1])]
    fmt, asset = {}, {}
    for s in slots:
        m = s['media']
        if m['path'] in asset:
            continue
        key = (m['fps'], m['w'], m['h'])
        if key not in fmt:
            fmt[key] = 'r%d' % (len(fmt) + 1)
            res.append('<format id="%s" name="FFVideoFormatRateUndefined" frameDuration="%s" width="%d" height="%d"/>'
                       % (fmt[key], tval(1 / m['fps']), m['w'], m['h']))
        asset[m['path']] = 'a%d' % (len(asset) + 1)
        audio = ' hasAudio="1" audioSources="1" audioChannels="2" audioRate="%d"' % m['arate'] if m['has_audio'] else ''
        res.append('<asset id="%s" name=%s start="%s" duration="%s" hasVideo="1" format="%s"%s>\n'
                   '      <media-rep kind="original-media" src=%s/>\n    </asset>'
                   % (asset[m['path']], q(m['name']), tval(m['tc_frames'] / m['fps']), tval(m['frames'] / m['fps']),
                      fmt[key], audio, q(file_url(m['path']))))
    res.append('<asset id="song" name=%s start="0s" duration="%s" hasAudio="1" audioSources="1" audioChannels="2" '
               'audioRate="%d">\n      <media-rep kind="original-media" src=%s/>\n    </asset>'
               % (q(song['name']), tval(F(int(song['dur'] * fps)) / fps), song['arate'], q(file_url(song['path']))))
    if fade:
        res.append('<effect id="fx" name="Cross Dissolve" uid="FxPlug:4731E73A-8DAC-4113-9A30-AE85B1761265"/>')
    spine = []
    for k, s in enumerate(slots):
        m = s['media']
        speed = s.get('speed', 1)
        t0 = F(m['tc_frames']) / m['fps']                             # file start timecode
        start = t0 + F(s['sf']) / m['fps'] / speed                    # clip-local (retimed) time, anchored at t0
        inner = []
        if m['fps'] != fps:
            inner.append('<conform-rate scaleEnabled="0" srcFrameRate=%s/>' % q('%g' % float(m['fps'])))
        if speed != 1:
            dur = F(m['frames']) / m['fps']
            inner.append('<timeMap>\n              <timept time="%s" value="%s" interp="linear"/>\n'
                         '              <timept time="%s" value="%s" interp="linear"/>\n            </timeMap>'
                         % (tval(t0), tval(t0), tval(t0 + dur / speed), tval(t0 + dur)))
        if k == 0:
            vol = ('>\n              <adjust-volume amount="0dB"><param name="amount"><fadeOut type="easeIn" duration="%s"/>'
                   '</param></adjust-volume>\n            </asset-clip>' % tval(fade * fd)) if fade else '/>'
            inner.append('<asset-clip ref="song" lane="-1" name=%s offset="%s" start="%s" duration="%s" audioRole="dialogue"%s'
                         % (q(song['name']), tval(start), tval(song_in), tval(total * fd), vol))
        for b, frame in enumerate(bars):
            if s['rec'] <= frame < s['rec'] + s['len']:
                inner.append('<marker start="%s" duration="%s" value="Bar %d"/>'
                             % (tval(start + (frame - s['rec']) * fd), tval(fd), b + 1))
        spine.append('<asset-clip ref="%s" name=%s offset="%s" start="%s" duration="%s" format="%s" tcFormat="NDF" '
                     'srcEnable="video" enabled="1">\n            %s\n          </asset-clip>'
                     % (asset[m['path']], q(m['name']), tval(3600 + s['rec'] * fd), tval(start), tval(s['len'] * fd),
                        fmt[(m['fps'], m['w'], m['h'])], '\n            '.join(inner)))
    if fade:
        spine.append('<transition name="Cross Dissolve" offset="%s" duration="%s">\n            '
                     '<filter-video ref="fx" name="Cross Dissolve"/>\n          </transition>'
                     % (tval(3600 + (total - fade) * fd), tval(fade * fd)))
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n<fcpxml version="1.9">\n  <resources>\n    %s\n'
           '  </resources>\n  <library>\n    <event name=%s>\n      <project name=%s>\n'
           '        <sequence format="r0" duration="%s" tcStart="3600s" tcFormat="NDF" audioLayout="stereo" audioRate="48k">\n'
           '          <spine>\n          %s\n          </spine>\n        </sequence>\n      </project>\n    </event>\n'
           '  </library>\n</fcpxml>\n'
           % ('\n    '.join(res), q(name), q(name), tval(total * fd), '\n          '.join(spine)))
    with open(out, 'w') as fh:
        fh.write(xml)


def render_preview(out, fps, slots, song, song_in, total, fade=0):
    """Small MP4 of the cut, for checking before importing into Resolve."""
    tmp = tempfile.mkdtemp()
    try:
        parts = []
        for i, s in enumerate(slots):
            m, part = s['media'], os.path.join(tmp, '%04d.mp4' % i)
            slow = 'setpts=%g*PTS,' % (1 / float(s['speed'])) if s.get('speed', 1) != 1 else ''
            cmd = ['ffmpeg', '-v', 'error', '-y', '-hwaccel', 'videotoolbox', '-ss', '%.4f' % (s['sf'] / float(m['fps'])), '-i', m['path'],
                   '-frames:v', str(s['len']), '-an', '-vf', '%sfps=%s,scale=-2:640' % (slow, fps), '-pix_fmt', 'yuv420p',
                   '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '24', part]
            if subprocess.run(cmd).returncode:
                die('preview failed on ' + m['name'])
            parts.append(part)
        lst = os.path.join(tmp, 'list.txt')
        with open(lst, 'w') as fh:
            fh.write(''.join("file '%s'\n" % p for p in parts))
        cmd = ['ffmpeg', '-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', lst, '-ss', '%.4f' % float(song_in),
               '-i', song['path'], '-t', '%.4f' % (total / float(fps)), '-map', '0:v', '-map', '1:a']
        if fade:
            at, d = (total - fade) / float(fps), fade / float(fps)
            cmd += ['-vf', 'fade=t=out:st=%.4f:d=%.4f' % (at, d), '-af', 'afade=t=out:st=%.4f:d=%.4f' % (at, d),
                    '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '24']
        else:
            cmd += ['-c:v', 'copy']
        cmd += ['-c:a', 'aac', '-b:a', '160k', '-shortest', out]
        if subprocess.run(cmd).returncode:
            die('preview join failed')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_argument_group('footage (one of)')
    src.add_argument('--folder', help='folder of videos, used A-Z')
    src.add_argument('--videos', nargs='+', help='video files, in the order to use them')
    ap.add_argument('--song', required=True, help='song file')
    ap.add_argument('--start', help='where in the song to begin, seconds or m:ss (default 0)')
    ap.add_argument('--length', help='how much of the song to use, seconds or m:ss (default: the whole song, '
                                     'or 80%% of the footage length when the footage is shorter)')
    ap.add_argument('--beats', type=int, choices=(1, 2, 4, 8, 16), help='typical beats per shot (default: about 2 s)')
    ap.add_argument('--even', action='store_true', help='every shot the same length (default: some longer and shorter)')
    ap.add_argument('--end-slow', default='2', help='seconds of 50%% slow motion at the end, snapped to a beat '
                                                    '(default 2; 0 for none)')
    ap.add_argument('--fade-out', default='1', help='seconds of fade to black and song fade-out at the end '
                                                    '(default 1; 0 for none)')
    ap.add_argument('--fps', help='timeline frame rate (default: the footage rate, halved when it is 48 or more)')
    ap.add_argument('--name', help='timeline name (default: "Beat Sync - <song>")')
    ap.add_argument('--out', help='folder for the result (default: next to the footage)')
    ap.add_argument('--preview', action='store_true', help='also render a small preview MP4')
    a = ap.parse_args()
    if bool(a.folder) == bool(a.videos):
        die('give either --folder or --videos')

    if a.folder:
        paths = sorted(p for p in glob.glob(os.path.join(os.path.expanduser(a.folder), '*'))
                       if p.lower().endswith(VIDEO_EXT) and not os.path.basename(p).startswith(('.', '_'))
                       and not p.lower().endswith(' preview.mp4'))      # our own preview renders
        if not paths:
            die('no videos in ' + a.folder)
    else:
        paths = [os.path.expanduser(p) for p in a.videos]
    for p in paths:
        if not os.path.exists(p):
            die('missing file: ' + p)
    media = {p: probe(os.path.abspath(p)) for p in paths}
    for p, m in media.items():
        if not m['video']:
            die('not a video: ' + p)

    song_path = os.path.expanduser(a.song)
    if not os.path.exists(song_path):
        die('missing song file: ' + song_path)
    song = probe(os.path.abspath(song_path))
    if not song['has_audio']:
        die('the song file has no audio: ' + song_path)

    rates = [m['fps'] for m in media.values()]
    common = max(set(rates), key=rates.count)
    fps = F(a.fps).limit_denominator(1001) if a.fps else (common / 2 if common >= 48 else common)
    footage = sum(m['dur'] for m in media.values())

    start = float(F(round(clock(a.start or 0) * fps)) / fps)        # song in-point on a timeline frame
    length = clock(a.length) if a.length else min(song['dur'] - start, footage * 0.8)
    length = min(length, song['dur'] - start)
    if length < 4:
        die('the part of the song to use is under 4 s')

    beats, bpm, phase = track_beats(song['path'])
    t, bar_pos, steady, bpm_here = section_grid(beats, phase, start, length)
    total = int(length * fps)
    period = 60 / bpm_here

    base = a.beats or min((1, 2, 4, 8), key=lambda b: abs(np.log(b * period / 2.0)))
    step = max(1, base // 2)
    pts = cut_points(t, bar_pos, total, fps, step)
    per = base // step
    pattern = [per] if (a.even or base == 1) else [per, per, per * 2, per, per, per, 1, 1]
    sizes = group_units(len(pts) - 1, pattern)
    bounds = np.concatenate([[0], np.cumsum(sizes)])

    slots, warn = [], []
    order = list(media.values())
    tape_end = np.cumsum([m['dur'] for m in order])
    for i in range(len(sizes)):
        rec, ln = pts[bounds[i]], pts[bounds[i + 1]] - pts[bounds[i]]
        need = ln / float(fps)
        centre = (rec + ln / 2) / total * footage
        v = min(int(np.searchsorted(tape_end, centre, side='right')), len(order) - 1)
        if order[v]['dur'] < need:
            fits = [j for j in range(len(order)) if order[j]['dur'] >= need]
            if not fits:
                die('no video is long enough for a %.1f s shot; use --beats with a smaller number' % need)
            v = min(fits, key=lambda j: abs(j - v))
        m = order[v]
        at = centre - (tape_end[v] - m['dur']) - need / 2
        src_frames = int(-(-ln * m['fps'] // fps))
        sf = int(round(at * float(m['fps'])))
        sf = max(0, min(sf, m['frames'] - src_frames))
        if m['fps'] == fps * 2:
            sf -= sf % 2
        slots.append(dict(media=m, sf=sf, rec=int(rec), len=int(ln), frames=src_frames))
    tail = int(round(clock(a.end_slow) * fps))
    if tail:
        half = int(round(float(fps) * 0.5))
        grid = [g for g in (int(round(x * float(fps))) for x in t) if half < g <= total - 2 * half]
        cut = min(grid, key=lambda g: abs(g - (total - tail))) if grid else max(0, total - tail)
        i = next(j for j, s in enumerate(slots) if s['rec'] <= cut < s['rec'] + s['len'])
        s = slots[i]
        if cut - s['rec'] < half:                 # do not leave a sliver before the slow part
            cut = s['rec']
        d, m = cut - s['rec'], s['media']
        need = int(-(-(total - cut) * m['fps'] // fps // 2))          # source frames at 50%
        sf = max(0, min(s['sf'] + int(d * m['fps'] / fps), m['frames'] - need))
        if m['fps'] == fps * 2:
            sf -= sf % 2
        slots = slots[:i] + ([dict(s, len=int(d))] if d else []) + [
            dict(media=m, sf=sf, rec=int(cut), len=int(total - cut), frames=need, speed=F(1, 2))]
    fade = min(int(round(clock(a.fade_out) * fps)), slots[-1]['len'])
    if footage < length:
        warn.append('footage (%.0f s) is shorter than the song part (%.0f s); some moments repeat' % (footage, length))

    first_down = int(np.argmax(bar_pos == 0))
    bars = [int(round(t[j] * float(fps))) for j in range(first_down, len(t), 4) if round(t[j] * float(fps)) < total]
    name = a.name or 'Beat Sync - ' + os.path.splitext(song['name'])[0]
    out_dir = os.path.expanduser(a.out) if a.out else os.path.dirname(order[0]['path'])
    out = os.path.join(out_dir, name + '.fcpxml')
    write_fcpxml(out, name, fps, order[0]['disp'], slots, song, F(round(start * fps)) / fps, total, bars, fade)

    print('song      %s  %.1f BPM%s' % (song['name'], bpm_here, '' if steady else '  (tempo drifts; cuts follow the detected beats)'))
    print('part      %.2f s to %.2f s  (%.2f s, %d beats)' % (start, start + total / float(fps), total / float(fps), len(t)))
    print('timeline  %s  %g fps  %dx%d  %d shots' % (name, float(fps), order[0]['disp'][0], order[0]['disp'][1], len(slots)))
    print('footage   %d file(s), %.1f s' % (len(order), footage))
    print('  # at(s)  len(s) beats  source')
    for i, s in enumerate(slots):
        print('%3d %6.2f %6.2f %5.1f  %s @ %.2f s%s' % (i + 1, s['rec'] / float(fps), s['len'] / float(fps),
              s['len'] / float(fps) / period, s['media']['name'], s['sf'] / float(s['media']['fps']),
              '  SLOW 50%' if s.get('speed', 1) != 1 else ''))
    if fade:
        print('ending    %.2f s fade to black, song fades out' % (fade / float(fps)))
    for w in warn:
        print('WARNING   ' + w)
    print('wrote     ' + out)
    if a.preview:
        prev = os.path.join(out_dir, name + ' preview.mp4')
        render_preview(prev, fps, slots, song, F(round(start * fps)) / fps, total, fade)
        print('preview   ' + prev)


if __name__ == '__main__':
    main()
