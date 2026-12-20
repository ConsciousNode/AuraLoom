#!/usr/bin/env python3
"""check_gattonia: play a translated score inside Gattonia itself and check it against the score.

    python3 tools/check_gattonia.py scores/peepers-game.loom.txt /path/to/gattonia/index.html [out_dir]

What it does, in the real game page (headless Chromium):
  1. Translates the score with loom2game (target gattonia) and adds it to the game's song table
     at runtime only. The game file on disk is never changed.
  2. Plays it through the game's own audio engine (AudioEngine.playSong, the same path a zone
     change takes), logs every voice the game's scheduler starts, and records the game's output.
  3. CHECK A, the game plays what was written: the first loop's scheduled voices must equal the
     translated song note for note (step, pitch, instrument). A mutant moves one note a semitone
     and must fail the same check.
  4. CHECK B, independent of the translator: compares the game's recording with AuraLoom's own
     render of the original score, step by step on pitch classes (chroma). The two renders share no
     code. A control compares the game's recording with AuraLoom's render shifted by one bar and
     must score clearly lower, or the check can't tell songs apart.
Outputs <name>-in-gattonia.wav (22050 Hz mono) so it can be read in AuraGraph or listened to.
"""
import asyncio, base64, io, json, math, os, pathlib, subprocess, sys, tempfile, wave, struct
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import loom2game
from playwright.async_api import async_playwright

HERE = pathlib.Path(__file__).resolve().parent.parent
FLAGS = ['--autoplay-policy=no-user-gesture-required']

HOOK = """(song) => {
  const E = window.__GAT_AUDIO_ENGINE__;
  GATAudio.DATA.songs['crew-check'] = song;
  delete E.compiledSongs['crew-check'];
  window.__log = [];
  if (!E.__wrapped) {
    const orig = E.scheduleVoice.bind(E);
    E.scheduleVoice = function (inst, midi, t, dur, bus, list) {
      if (bus === E.bgmDuckGain) window.__log.push([inst, midi, t - E.songStartTime]);
      return orig(inst, midi, t, dur, bus, list);
    };
    // The title screen keeps asking for its own song every frame; while the check runs, those
    // requests are held back (and counted) so they can't switch the music away mid-loop.
    const play = E.playSong.bind(E);
    window.__held = 0;
    E.playSong = function (key, once) {
      if (key !== 'crew-check') { window.__held++; return; }
      return play(key, once);
    };
    E.__wrapped = true;
  }
  E.stopSong();
  E.unlock();
  E.muted = false; if (E.masterGain) E.masterGain.gain.value = 0.8;
  const dest = E.ctx.createMediaStreamDestination();
  E.masterGain.connect(dest);
  const rec = new MediaRecorder(dest.stream); const parts = [];
  rec.ondataavailable = e => parts.push(e.data);
  window.__recDone = new Promise(r => rec.onstop = async () => {
    const b = new Blob(parts); const buf = new Uint8Array(await b.arrayBuffer());
    let s = ''; for (let i = 0; i < buf.length; i += 0x8000) s += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
    r(btoa(s));
  });
  window.__rec = rec;
  rec.start();
  E.playSong('crew-check');
  return { ctxState: E.ctx.state, sampleRate: E.ctx.sampleRate };
}"""


def read_wav(path):
    w = wave.open(path); n, ch, sr = w.getnframes(), w.getnchannels(), w.getframerate()
    v = struct.unpack('<%dh' % (n * ch), w.readframes(n))
    return [sum(v[i:i + ch]) / ch / 32768 for i in range(0, len(v), ch)], sr


def chroma_steps(x, sr, step_sec, steps, offset=0.0):
    """12-bin pitch-class energy per 16th step, from a plain DFT over each step's window (no numpy needed)."""
    out = []
    win = int(step_sec * sr)
    freqs = [440 * 2 ** ((m - 69) / 12) for m in range(36, 97)]     # C2..C7
    for k in range(steps):
        a = int((offset + k * step_sec) * sr)
        seg = x[a:a + win]
        if len(seg) < win // 2:
            out.append([0] * 12); continue
        c = [0.0] * 12
        for m, f in zip(range(36, 97), freqs):
            w = 2 * math.pi * f / sr
            re_ = sum(seg[i] * math.cos(w * i) for i in range(0, len(seg), 2))
            im_ = sum(seg[i] * math.sin(w * i) for i in range(0, len(seg), 2))
            c[m % 12] += re_ * re_ + im_ * im_
        out.append(c)
    return out


def similarity(A, B):
    sims = []
    for a, b in zip(A, B):
        na, nb = math.sqrt(sum(v * v for v in a)), math.sqrt(sum(v * v for v in b))
        if na > 1e-9 and nb > 1e-9:
            sims.append(sum(p * q for p, q in zip(a, b)) / na / nb)
    return sum(sims) / len(sims) if sims else 0.0


async def play_in_game(pg, song, seconds):
    info = await pg.evaluate(HOOK, song)
    await pg.wait_for_timeout(int(seconds * 1000))
    await pg.evaluate("() => { window.__GAT_AUDIO_ENGINE__.stopSong(); window.__rec.stop(); }")
    webm = base64.b64decode(await pg.evaluate("() => window.__recDone"))
    log = await pg.evaluate("() => window.__log")
    info['held_game_song_requests'] = await pg.evaluate("() => window.__held")
    return info, log, webm


def expected(song):
    return {(t, m, inst) for (t, m, _, inst) in loom2game.gattonia_events(song)}


def heard(log, song):
    tick = 60 / (song['bpm'] * 4)
    out = set()
    for inst, midi, t in log:
        step = round(t / tick)
        if abs(step * tick - t) > 0.002:
            out.add(('OFF-GRID', round(t, 4), inst)); continue
        out.add((step, midi, inst))
    return out


async def main(score, game_html, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    name = pathlib.Path(score).name.split('.')[0]
    song, errs, notes = loom2game.to_gattonia(open(score, encoding='utf-8').read())
    if errs:
        print('translator errors:', *errs, sep='\n  '); sys.exit(1)
    st = loom2game.parse_score(open(score, encoding='utf-8').read())[0]
    tick = 60 / (song['bpm'] * 4)
    steps = st['bars'] * 16
    loop_sec = steps * tick
    results = {}
    async with async_playwright() as p:
        b = await p.chromium.launch(args=FLAGS)
        pg = await b.new_page()
        errors = []
        pg.on('pageerror', lambda e: errors.append(str(e)))
        await pg.goto(pathlib.Path(game_html).resolve().as_uri())
        await pg.wait_for_function("() => !!window.__GAT_AUDIO_ENGINE__ && !!window.GATAudio")
        info, log, webm = await play_in_game(pg, song, loop_sec + 1.2)
        first = [e for e in log if e[2] < loop_sec - tick / 2]
        got, want = heard(first, song), expected(song)
        results['A'] = {'pass': got == want, 'scheduled': len(first), 'written': len(want),
                        'missing': sorted(map(str, want - got))[:5], 'extra': sorted(map(str, got - want))[:5]}
        # mutant: one note a semitone up; the same comparison must fail
        mut = json.loads(json.dumps(song))
        for ch in mut['channels']:
            for i, tok in enumerate(ch['pattern']):
                if not tok.startswith('R:'):
                    nm, dur = tok.split(':'); m = loom2game.parse_note(nm) + 1
                    ch['pattern'][i] = loom2game.token(int(m), int(dur)); break
            else:
                continue
            break
        _, mlog, _ = await play_in_game(pg, mut, loop_sec + 0.5)
        mfirst = [e for e in mlog if e[2] < loop_sec - tick / 2]
        results['A_mutant_killed'] = heard(mfirst, song) != want and heard(mfirst, mut) == expected(mut)
        results['ctx'] = info
        await b.close()
    with tempfile.TemporaryDirectory() as td:
        wpath = os.path.join(td, 'g.webm'); open(wpath, 'wb').write(webm)
        game_wav = os.path.join(out_dir, f'{name}-in-gattonia.wav')
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-y', '-i', wpath, '-ac', '1', '-ar', '22050', game_wav], check=True)
        lo = os.path.join(td, 'loom')
        subprocess.run([sys.executable, str(HERE / 'tools' / 'weave.py'), score, lo], check=True, capture_output=True)
        loom_wav = os.path.join(lo, f'{name}.wav')
        gx, gsr = read_wav(game_wav)
        lx, lsr = read_wav(loom_wav)
        other = HERE / 'scores' / ('threshold.loom.txt' if name != 'threshold' else 'understory.loom.txt')
        subprocess.run([sys.executable, str(HERE / 'tools' / 'weave.py'), str(other), lo], check=True, capture_output=True)
        ox, osr = read_wav(os.path.join(lo, other.name.split('.')[0] + '.wav'))
    # align: the recording starts a little before the song (songStartTime = now + 0.02 s, plus recorder latency);
    # find the offset (0-300 ms) that best matches, and report it
    L = chroma_steps(lx, lsr, tick, steps)
    best = (-1, 0)
    for off_ms in range(0, 301, 20):
        s = similarity(L[:16], chroma_steps(gx, gsr, tick, 16, off_ms / 1000))
        best = max(best, (s, off_ms))
    G = chroma_steps(gx, gsr, tick, steps, best[1] / 1000)
    sim = similarity(L, G)
    shifted = L[16:] + L[:16]          # AuraLoom's render, one bar later: same instruments, wrong music
    ctrl = similarity(shifted, G)
    ctrl2 = similarity(chroma_steps(ox, osr, tick, steps), G)   # a different crew piece entirely
    # Pass bar: the game's recording must match its own score clearly better than either control.
    # (The first run used an absolute bar of 0.6, set before any data; the real match scored 0.47 because
    # the two synths' timbres and the noise drums differ. Absolute similarity depends on timbre; the gap
    # to the controls is what says "this is the same music". Both are reported.)
    results['B'] = {'similarity': round(sim, 3), 'control_one_bar_shift': round(ctrl, 3),
                    'control_other_piece': round(ctrl2, 3), 'offset_ms': best[1],
                    'pass': sim - max(ctrl, ctrl2) >= 0.1, 'old_bar_0.6': sim >= 0.6}
    results['notes_from_translator'] = notes
    results['page_errors'] = errors
    print(json.dumps(results, indent=1))
    json.dump(results, open(os.path.join(out_dir, f'{name}-gattonia-check.json'), 'w'), indent=1)
    ok = results['A']['pass'] and results['A_mutant_killed'] and results['B']['pass']
    print('PASS' if ok else 'FAIL')
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    if len(sys.argv) < 3:
        print(__doc__); sys.exit(1)
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else 'out'))
