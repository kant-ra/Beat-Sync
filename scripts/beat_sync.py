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


# ---------------------------------------------------------------- scan

SHAKE_STEP = 0.1          # % of frame width per 1/10 s for each shake digit
FONT = {'0': '111101101101111', '1': '010110010010111', '2': '111001111100111', '3': '111001111001111',
        '4': '101101111001001', '5': '111100111001111', '6': '111100111101111', '7': '111001001001001',
        '8': '111101111101111', '9': '111101111001111'}


def stamp(img, text, k=3):
    """Write digits in the top left corner of an RGB array."""
    img[0:5 * k + 4, 0:len(text) * 4 * k + 4] = 0
    for i, ch in enumerate(text):
        g = np.array([int(c) for c in FONT[ch]], np.uint8).reshape(5, 3).repeat(k, 0).repeat(k, 1)
        y, x = 2, 2 + i * 4 * k
        img[y:y + 5 * k, x:x + 3 * k][g == 1] = (255, 255, 0)


def shift_between(a, b):
    """Global shift (pixels, sub-pixel) between two gray frames by phase correlation: the camera movement."""
    fa, fb = np.fft.rfft2(a), np.fft.rfft2(b)
    r = fa * np.conj(fb)
    c = np.fft.irfft2(r / (np.abs(r) + 1e-6), s=a.shape)
    y, x = np.unravel_index(int(np.argmax(c)), c.shape)

    def sub(v, n, line):
        l, m, h = line[(v - 1) % n], line[v], line[(v + 1) % n]
        d = l - 2 * m + h
        v = v + (0.5 * (l - h) / d if d else 0)
        return v - n if v > n / 2 else v
    return sub(y, c.shape[0], c[:, x]), sub(x, c.shape[1], c[y, :])


def save_jpg(img, path):
    enc = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s',
                          '%dx%d' % (img.shape[1], img.shape[0]), '-i', '-', '-q:v', '4', path], input=img.tobytes())
    if enc.returncode:
        die('cannot write ' + path)


def scan(order, out_dir, rate=10):
    """Contact sheets (one frame per second, labelled with the second) and per-second focus / camera shake /
    subject action scores, so the shots can be chosen by looking at the footage."""
    os.makedirs(out_dir, exist_ok=True)
    rows = []
    for m in order:
        dw, dh = m['disp']
        w, h = (360, 640) if dh > dw else (640, 360)
        proc = subprocess.Popen(['ffmpeg', '-v', 'error', '-hwaccel', 'videotoolbox', '-i', m['path'], '-an',
                                 '-vf', 'fps=%d,scale=%d:%d' % (rate, w, h), '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                                stdout=subprocess.PIPE)
        thumbs, focus, shake, action, prev, n = [], [], [], [], None, 0
        while True:
            buf = proc.stdout.read(w * h * 3)
            if len(buf) < w * h * 3:
                break
            fr = np.frombuffer(buf, np.uint8).reshape(h, w, 3)
            g = fr.mean(2).astype(np.float32)
            lap = g[1:-1, 1:-1] * 4 - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
            bh, bw = lap.shape[0] // 8, lap.shape[1] // 8
            blocks = lap[:bh * 8, :bw * 8].reshape(8, bh, 8, bw).var((1, 3))
            focus.append(float(np.percentile(blocks, 90)))            # the sharpest parts of the frame
            if prev is None:
                shake.append(0.0)
                action.append(0.0)
            else:
                dy, dx = shift_between(g, prev)
                shake.append(float(np.hypot(dy, dx)) / w * 100)        # % of frame width per sample
                moved = np.roll(prev, (int(round(dy)), int(round(dx))), (0, 1))
                e = 24
                action.append(float(np.abs(g - moved)[e:-e, e:-e].mean()))
            if n % rate == 0:
                thumbs.append(fr[::2, ::2].copy())
            prev, n = g, n + 1
        proc.wait()
        if not n:
            die('cannot scan ' + m['name'])
        if len(shake) > 1:
            shake[0], action[0] = shake[1], action[1]
        secs = len(thumbs)
        for sec in range(secs):
            sl = slice(sec * rate, (sec + 1) * rate)
            rows.append(dict(file=m['name'], sec=sec, focus=float(np.median(focus[sl])),
                             shake=float(np.mean(shake[sl])), action=float(np.mean(action[sl]))))
        tw, th = w // 2, h // 2
        cols = 10 if h > w else 5
        per = cols * (4 if h > w else 6)
        for k, first in enumerate(range(0, secs, per)):
            cells = list(range(first, min(first + per, secs)))
            sheet = np.zeros((int(np.ceil(len(cells) / cols)) * th, cols * tw, 3), np.uint8)
            for i, sec in enumerate(cells):
                cell = thumbs[sec]
                stamp(cell, str(sec))
                sheet[(i // cols) * th:(i // cols + 1) * th, (i % cols) * tw:(i % cols + 1) * tw] = cell
            name = '%s%s.jpg' % (os.path.splitext(m['name'])[0], '' if secs <= per else ' part %d' % (k + 1))
            save_jpg(sheet, os.path.join(out_dir, name))
            print('sheet     %s  (%s, seconds %d-%d)' % (os.path.join(out_dir, name), m['name'], cells[0], cells[-1]))

    def rank(key):                                     # 0-9 rank over all the footage
        v = np.array([r[key] for r in rows])
        return np.minimum(9, (np.searchsorted(np.sort(v), v) / max(1, len(v) - 1) * 10).astype(int))
    for key in ('focus', 'action'):
        for r, d in zip(rows, rank(key)):
            r[key + '_digit'] = int(d)
    for r in rows:
        r['shake_digit'] = int(min(9, r['shake'] / SHAKE_STEP))
    with open(os.path.join(out_dir, 'scan.json'), 'w') as fh:
        json.dump(rows, fh, indent=1)
    print('One digit per second.')
    print('  focus  0-9 rank over all the footage, 9 = sharpest detail (judge within one video; a softer lens scores low)')
    print('  shake  camera movement, absolute: 0 = locked off, 1-2 = steady handheld, 3-5 = noticeable, 6-9 = shaky or a pan')
    print('  action 0-9 rank of movement inside the frame after removing camera movement, 9 = most (a gesture, people passing)')
    for m in order:
        mine = [r for r in rows if r['file'] == m['name']]
        print('%-22s %5.1f s' % (m['name'], m['dur']))
        for key in ('focus', 'shake', 'action'):
            print('  %-6s ' % key + ''.join(str(r[key + '_digit']) for r in mine))


def check(slots, fps, out_dir, n=5):
    """Sheets with n frames across every shot of the cut, large enough to judge focus and whether the movement
    is inside the shot."""
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir)
    dw, dh = slots[0]['media']['disp']
    w, h = (288, 512) if dh > dw else (384, 216)
    per = 3 if dh > dw else 6
    strips = []
    for i, s in enumerate(slots):
        m = s['media']
        t0, span = s['sf'] / float(m['fps']), float(s['need'] / m['fps'])
        strip = np.zeros((h, n * w, 3), np.uint8)
        for k in range(n):
            at = t0 + span * k / (n - 1) - (0.04 if k == n - 1 else 0)
            raw = subprocess.run(['ffmpeg', '-v', 'error', '-hwaccel', 'videotoolbox', '-ss', '%.3f' % max(0, at), '-i', m['path'],
                                  '-frames:v', '1', '-vf', 'scale=%d:%d' % (w, h), '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                                 capture_output=True)
            if len(raw.stdout) == w * h * 3:
                strip[:, k * w:(k + 1) * w] = np.frombuffer(raw.stdout, np.uint8).reshape(h, w, 3)
        stamp(strip, str(i + 1), 5)
        strips.append(strip)
    for k in range(0, len(strips), per):
        path = os.path.join(out_dir, 'shots %02d-%02d.jpg' % (k + 1, min(k + per, len(strips))))
        save_jpg(np.concatenate(strips[k:k + per]), path)
        print('check     %s' % path)
    print('Each row is one shot (number at the left): %d frames from its first to its last frame.' % n)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_argument_group('footage (one of)')
    src.add_argument('--folder', help='folder of videos, used A-Z')
    src.add_argument('--videos', nargs='+', help='video files, in the order to use them')
    ap.add_argument('--song', help='song file')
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
    ap.add_argument('--scan', metavar='DIR', help='write contact sheets and sharpness/movement scores of the footage '
                                                  'into DIR and stop (no song needed)')
    ap.add_argument('--plan', action='store_true', help='print the shot list with the source seconds each shot needs '
                                                        'and write nothing')
    ap.add_argument('--check', metavar='DIR', help='write sheets with 5 frames across every shot into DIR, to judge '
                                                   'the chosen moments; writes no timeline')
    ap.add_argument('--picks', metavar='JSON', help='chosen moments: {"<shot number>": {"file": "name.mp4", "at": 12.5}}; '
                                                    '"at" is the source second where the shot starts; add "speed": 0.5 for slow motion')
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

    if a.scan:
        scan(list(media.values()), os.path.expanduser(a.scan))
        return
    if not a.song:
        die('give --song')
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
    for s in slots:
        s['need'] = s['len'] * s['media']['fps'] / fps * s.get('speed', 1)        # source frames used
    if a.picks:
        by_name = {m['name'].lower(): m for m in order}
        with open(os.path.expanduser(a.picks)) as fh:
            picks = json.load(fh)
        for key, pk in picks.items():
            k = int(key) - 1
            if not 0 <= k < len(slots):
                die('picks: there is no shot %s (the cut has %d shots)' % (key, len(slots)))
            m = by_name.get(os.path.basename(pk['file']).lower())
            if not m:
                die('picks: unknown file %s' % pk['file'])
            s = slots[k]
            if 'speed' in pk:
                sp = F(str(pk['speed'])).limit_denominator(100)
                if not F(1, 10) <= sp <= 1:
                    die('picks: speed for shot %s must be between 0.1 and 1' % key)
                if sp == 1:
                    s.pop('speed', None)
                else:
                    s['speed'] = sp
            need = int(-(-s['len'] * m['fps'] * s.get('speed', 1) // fps))
            if need > m['frames']:
                die('picks: %s is too short for shot %s' % (m['name'], key))
            want = int(round(float(pk['at']) * float(m['fps'])))
            sf = max(0, min(want, m['frames'] - need))
            if m['fps'] == fps * 2:
                sf -= sf % 2
            if abs(sf - want) > float(m['fps']) * 0.25:
                warn.append('shot %s: moved from %.2f s to %.2f s to fit inside %s' % (key, float(pk['at']), sf / float(m['fps']), m['name']))
            s.update(media=m, sf=sf, frames=need, need=need, picked=True)
        used = sorted((s['media']['name'], s['sf'], s['sf'] + s['need'], i + 1) for i, s in enumerate(slots))
        for x, y in zip(used, used[1:]):
            if x[0] == y[0] and y[1] < x[2] - 1:
                warn.append('shots %d and %d show overlapping moments of %s' % (x[3], y[3], x[0]))
    if footage < length:
        warn.append('footage (%.0f s) is shorter than the song part (%.0f s); some moments repeat' % (footage, length))

    first_down = int(np.argmax(bar_pos == 0))
    bars = [int(round(t[j] * float(fps))) for j in range(first_down, len(t), 4) if round(t[j] * float(fps)) < total]
    name = a.name or 'Beat Sync - ' + os.path.splitext(song['name'])[0]
    out_dir = os.path.expanduser(a.out) if a.out else os.path.dirname(order[0]['path'])
    out = os.path.join(out_dir, name + '.fcpxml')
    if not (a.plan or a.check):
        write_fcpxml(out, name, fps, order[0]['disp'], slots, song, F(round(start * fps)) / fps, total, bars, fade)

    print('song      %s  %.1f BPM%s' % (song['name'], bpm_here, '' if steady else '  (tempo drifts; cuts follow the detected beats)'))
    print('part      %.2f s to %.2f s  (%.2f s, %d beats)' % (start, start + total / float(fps), total / float(fps), len(t)))
    print('timeline  %s  %g fps  %dx%d  %d shots' % (name, float(fps), order[0]['disp'][0], order[0]['disp'][1], len(slots)))
    print('footage   %d file(s), %.1f s' % (len(order), footage))
    print('  # at(s)  len(s) beats  needs(s)  source')
    for i, s in enumerate(slots):
        print('%3d %6.2f %6.2f %5.1f  %7.2f   %s @ %.2f s%s%s' % (i + 1, s['rec'] / float(fps), s['len'] / float(fps),
              s['len'] / float(fps) / period, float(s['need'] / s['media']['fps']), s['media']['name'], s['sf'] / float(s['media']['fps']),
              '  SLOW %d%%' % round(float(s['speed']) * 100) if s.get('speed', 1) != 1 else '', '' if not a.picks or s.get('picked') else '  (not picked: by position)'))
    if fade:
        print('ending    %.2f s fade to black, song fades out' % (fade / float(fps)))
    for w in warn:
        print('WARNING   ' + w)
    if a.check:
        check(slots, fps, os.path.expanduser(a.check))
    if a.plan or a.check:
        print('no timeline written')
        return
    print('wrote     ' + out)
    if a.preview:
        prev = os.path.join(out_dir, name + ' preview.mp4')
        render_preview(prev, fps, slots, song, F(round(start * fps)) / fps, total, fade)
        print('preview   ' + prev)


if __name__ == '__main__':
    main()
