#!/usr/bin/env python3
"""loom2game: turn an AuraLoom score (.loom.txt) into a game's own song format.

Games play note data through their own built-in synths, not WAV files, and an AuraLoom
score is note data too. This keeps the score as the source of truth and lets the game's
synth play it, so the game file stays small.

    python3 tools/loom2game.py scores/peepers.loom.txt --target gattonia [--out song.json]
    python3 tools/loom2game.py scores/peepers.loom.txt --target gattonia --check

Targets: gattonia (format gattonia-audio/1). More targets get added as games need them.

Game-only settings go in comments, so AuraLoom ignores them and the score still weaves:
    # game: song zone4                which game song this scores (shown in the report)
    # game: oneshot                   play once instead of looping (stings, rescues, game over)
    # game: loopstart 33              loop back to this step (1-based) instead of the start
    # game: fmLead=brass-lead         map an AuraLoom voice to a game instrument
    # game: pluck=watch-pluck         default instrument for a thread (tone, pluck, kick, ...)
and per event:  9 tone E5 4 70 inst=ghost-sine

Nothing is approximated silently. Anything the game can't play (quarter-tones, glides,
loudness, reverb, grit, notes out of range, more voices than channels) is listed in the
report: as an ERROR if the song would be wrong, as a NOTE if it's only a lost nuance.
"""
import argparse, json, re, sys

THREADS = ['tone', 'pluck', 'kick', 'snare', 'hat', 'openhat', 'noise', 'erase']
VOICES = ['pure', 'flute', 'string', 'reed', 'organ', 'bell',
          'fmLead', 'fmBass', 'fmKeys', 'fmBrass', 'fmBell', 'fmClang']
NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B']


def parse_note(tok):
    m = re.match(r'^([A-Ga-g])([#♯b♭]?)(-?\d)(q?)$', tok)
    if not m:
        return None
    pc = {'c': 0, 'd': 2, 'e': 4, 'f': 5, 'g': 7, 'a': 9, 'b': 11}[m.group(1).lower()]
    pc += 1 if m.group(2) in ('#', '♯') else -1 if m.group(2) in ('b', '♭') else 0
    return (int(m.group(3)) + 1) * 12 + pc + (0.5 if m.group(4) else 0)


def parse_where(tok, max_step):
    out = []
    for part in tok.split(','):
        m = re.match(r'^(\d+)\.(\d+)(?:\.(\d+))?$', part)
        if m:
            out.append((int(m.group(1)) - 1) * 16 + (int(m.group(2)) - 1) * 4 + (int(m.group(3)) if m.group(3) else 1)); continue
        m = re.match(r'^(\d+)-(\d+)(?:/(\d+))?$', part)
        if m:
            a, b, k = int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)
            if k < 1 or b < a:
                return None
            out.extend(range(a, b + 1, k)); continue
        if re.match(r'^\d+$', part):
            out.append(int(part)); continue
        m = re.match(r'^(\d+(?:\.\d+)?)s$', part)
        if m:
            out.append(float(m.group(1))); continue
        return None
    return [x for x in out if 1 <= x <= max_step]


def parse_score(text):
    """Same grammar as AuraLoom's weaveScore (index.html). Returns settings, events, game directives, errors."""
    st = {'bpm': 104, 'bars': 2, 'voice': 'string', 'ring': 4}
    game, events, errs = {'map': {}}, [], []
    for n, raw in enumerate(text.splitlines(), 1):
        g = re.match(r'^\s*#\s*game:\s*(.+)$', raw)
        if g:
            d = g.group(1).strip()
            if '=' in d:
                k, v = [x.strip() for x in d.split('=', 1)]
                game['map'][k] = v
            else:
                tk = d.split()
                if tk[0] == 'song': game['song'] = tk[1] if len(tk) > 1 else None
                elif tk[0] == 'oneshot': game['oneshot'] = True
                elif tk[0] == 'loopstart' and len(tk) > 1 and tk[1].isdigit(): game['loopstart'] = int(tk[1])
                else: errs.append(f'{n}: unknown game directive "{d}"')
            continue
        line = re.sub(r'(^|\s)#.*', '', raw).strip()
        if not line:
            continue
        tk = line.split()
        head = tk[0].lower()
        if head in ('bpm', 'bars', 'ring', 'space', 'crunch'):
            try:
                st[head] = float(tk[1])
            except (IndexError, ValueError):
                errs.append(f'{n}: {head} needs a number')
            continue
        if head == 'voice':
            st['voice'] = tk[1] if len(tk) > 1 else st['voice']; continue
        if head in ('key', 'mode'):
            st[head] = ' '.join(tk[1:]); continue
        thread = tk[1].lower() if len(tk) > 1 else ''
        if thread not in THREADS:
            errs.append(f'{n}: expected "<where> <thread> ...", e.g. "5 snare"'); continue
        opts, pos = {}, []
        for t in tk[2:]:
            kv = re.match(r'^(\w+)=(.+)$', t)
            if kv: opts[kv.group(1).lower()] = kv.group(2)
            else: pos.append(t)
        events.append({'n': n, 'where': tk[0], 'thread': thread, 'pos': pos, 'opts': opts})
    st['bpm'] = int(round(st['bpm']))
    st['bars'] = int(st['bars'])
    return st, game, events, errs


def notes_from(st, events, errs):
    """Expand events into note hits: (step0, midi, ticks, thread, voice, loud, event line, glide)."""
    max_step = st['bars'] * 16
    hits = []
    for ev in events:
        steps = parse_where(ev['where'], max_step)
        if steps is None:
            errs.append(f'{ev["n"]}: can\'t read the position "{ev["where"]}"'); continue
        if not steps:
            errs.append(f'{ev["n"]}: position is outside the {st["bars"]}-bar loop'); continue
        nums = [float(t) for t in ev['pos'] if re.match(r'^\d+(\.\d+)?$', t)]
        words = [t for t in ev['pos'] if not re.match(r'^\d+(\.\d+)?$', t)]
        th = ev['thread']
        pitched = th in ('tone', 'pluck', 'noise', 'erase')
        ln = float(ev['opts']['len']) if 'len' in ev['opts'] else (nums[0] if pitched and nums else None)
        loud = float(ev['opts']['loud']) if 'loud' in ev['opts'] else (nums[1] if pitched and len(nums) > 1 else (nums[0] if not pitched and nums else 80))
        voice = ev['opts'].get('voice', st['voice'])
        notes, glide = None, None
        if pitched and words:
            w = words[0]
            if '>' in w:
                a, b = (parse_note(x) for x in w.split('>', 1))
                if a is None or b is None:
                    errs.append(f'{ev["n"]}: can\'t read the glide "{w}"'); continue
                notes, glide = [a], (a, b)
            else:
                notes = [parse_note(x) for x in w.split('+')]
                if any(x is None for x in notes):
                    errs.append(f'{ev["n"]}: can\'t read the note "{w}"'); continue
        if th in ('tone', 'pluck') and not notes:
            errs.append(f'{ev["n"]}: {th} needs a note'); continue
        if th == 'erase':
            hits.append({'erase': True, 'steps': steps, 'n': ev['n']}); continue
        default_len = {'tone': 1, 'pluck': st['ring'], 'noise': 2, 'kick': 1, 'snare': 1, 'hat': 1, 'openhat': 2}[th]
        ticks = ln if ln else default_len
        for s in steps:
            for m in (notes or [None]):
                hits.append({'step': s - 1, 'midi': m, 'ticks': ticks, 'thread': th, 'voice': voice,
                             'loud': loud, 'n': ev['n'], 'glide': glide, 'inst': ev['opts'].get('inst')})
    return hits


# ---------------------------------------------------------------- target: gattonia
GAT = {
    'format': 'gattonia-audio/1',
    'max_channels': 8,          # GATAudio engine: maxChannels 8 (index.html)
    'midi': (21, 108),          # GATAudio.parseToken range
    'instruments': ['brass-lead', 'parlor-pulse', 'ferret-pulse', 'watch-pluck', 'pipe-organ', 'gallery-strings',
                    'ferry-horn', 'boss-saw', 'bass-tri', 'bass-saw', 'hearth-bell', 'ghost-sine',
                    'noise-hat', 'noise-snare', 'kick-tri', 'clap-snap'],
    # Starting points for each AuraLoom voice; any score can override with "# game: voice=instrument".
    'voice': {'pure': 'ghost-sine', 'flute': 'ghost-sine', 'string': 'gallery-strings', 'reed': 'brass-lead',
              'organ': 'pipe-organ', 'bell': 'hearth-bell', 'fmLead': 'brass-lead', 'fmBass': 'bass-tri',
              'fmKeys': 'parlor-pulse', 'fmBrass': 'ferry-horn', 'fmBell': 'hearth-bell', 'fmClang': 'boss-saw'},
    # Drums use the same pitches the shipped songs use for them.
    'drum': {'kick': ('kick-tri', 'C2'), 'snare': ('noise-snare', 'C5'), 'hat': ('noise-hat', 'C6'),
             'openhat': ('noise-hat', 'C6')},
    'noise': 'noise-hat',
}


def gat_instrument(h, game):
    if h.get('inst'):
        return h['inst']
    th = h['thread']
    if th in game['map']:
        return game['map'][th]
    if th in GAT['drum']:
        return GAT['drum'][th][0]
    if th == 'noise':
        return GAT['noise']
    v = h['voice']
    if v in game['map']:
        return game['map'][v]
    if th == 'pluck' and v in ('pure', 'flute', 'string', 'reed', 'organ', 'fmLead', 'fmBrass'):
        return 'watch-pluck'   # a pluck on a held voice: use the game's plucked instrument
    return GAT['voice'].get(v, 'parlor-pulse')


def token(midi, ticks):
    return f'{NAMES[midi % 12]}{midi // 12 - 1}:{ticks}'


def to_gattonia(text):
    st, game, events, errs = parse_score(text)
    notes = []   # NOTE lines: lost nuance only
    hits = notes_from(st, events, errs)
    total = st['bars'] * 16
    if any(h.get('erase') for h in hits):
        errs.append('erase strokes can\'t be translated: remove them from the score, or delete the notes they rub out')
    hits = [h for h in hits if not h.get('erase')]
    if not (40 <= st['bpm'] <= 240):
        errs.append(f'bpm {st["bpm"]} is outside 40-240')
    for k in ('space', 'crunch'):
        if st.get(k):
            notes.append(f'{k} {st[k]:g}: the game\'s synth has no {"reverb" if k == "space" else "grit"}; ignored')
    if any(h['loud'] != 80 for h in hits):
        notes.append('loudness: the game\'s synth plays every note at its instrument\'s level, so per-note loudness is ignored'
                     ' (a quiet ghost note plays at full level)')
    lanes_in = []
    for h in hits:
        where = f'line {h["n"]}'
        if isinstance(h['step'], float) and not float(h['step']).is_integer():
            errs.append(f'{where}: off-grid step {h["step"] + 1}s: the game plays on 16th notes only'); continue
        step = int(h['step'])
        inst = gat_instrument(h, game)
        if inst not in GAT['instruments']:
            errs.append(f'{where}: "{inst}" is not a Gattonia instrument ({", ".join(GAT["instruments"])})'); continue
        if h['thread'] in GAT['drum'] and not h.get('inst') and h['thread'] not in game['map']:
            midi = parse_note(GAT['drum'][h['thread']][1])
        elif h['midi'] is None:
            midi = parse_note('C6')
        else:
            midi = h['midi']
        if midi != int(midi):
            errs.append(f'{where}: quarter-tone note: the game plays semitones only'); continue
        midi = int(midi)
        if not (GAT['midi'][0] <= midi <= GAT['midi'][1]):
            errs.append(f'{where}: {token(midi, 1).split(":")[0]} is outside the game\'s range (A0-C8)'); continue
        if h['glide']:
            notes.append(f'{where}: glide plays as its first note (the game has no per-note glide)')
        ticks = h['ticks']
        if ticks != int(ticks) or ticks < 1:
            errs.append(f'{where}: length {ticks:g} must be a whole number of 16ths'); continue
        ticks = int(ticks)
        if step + ticks > total:
            notes.append(f'{where}: note at step {step + 1} rings past the loop end; cut to fit')
            ticks = total - step
        lanes_in.append((step, ticks, midi, inst, h['n']))
    # Exact duplicates (same instrument, step and pitch) would need two channels to say nothing new.
    seen, uniq = set(), []
    for e in lanes_in:
        key = (e[0], e[2], e[3])
        if key in seen:
            notes.append(f'line {e[4]}: duplicate of an earlier note at step {e[0] + 1}; played once')
            continue
        seen.add(key); uniq.append(e)
    # Each channel is monophonic: give every note the first free lane of its instrument.
    lanes = []   # [inst, [(step, ticks, midi)], end]
    for step, ticks, midi, inst, n in sorted(uniq, key=lambda e: (e[3], e[0], -e[2])):
        for ln in lanes:
            if ln[0] == inst and ln[2] <= step:
                ln[1].append((step, ticks, midi)); ln[2] = step + ticks; break
        else:
            lanes.append([inst, [(step, ticks, midi)], step + ticks])
    if len(lanes) > GAT['max_channels']:
        counts = {}
        for ln in lanes: counts[ln[0]] = counts.get(ln[0], 0) + 1
        errs.append(f'{len(lanes)} voices sound at once but the game has {GAT["max_channels"]} channels '
                    f'(per instrument: {counts}); thin a chord or shorten notes that overlap')
    channels = []
    for inst, evs, _ in lanes:
        pat, t = [], 0
        for step, ticks, midi in evs:
            if step > t: pat.append(f'R:{step - t}')
            pat.append(token(midi, ticks)); t = step + ticks
        if t < total: pat.append(f'R:{total - t}')
        channels.append({'instrument': inst, 'pattern': pat})
    song = {'title': game.get('song') or '', 'bpm': st['bpm'], 'loop': not game.get('oneshot'), 'channels': channels}
    if game.get('loopstart'):
        song['loopStart'] = game['loopstart'] - 1
    return song, errs, notes


def gattonia_events(song):
    """Read a gattonia song back into (step, midi, ticks, instrument) for round-trip checks."""
    out = set()
    for ch in song['channels']:
        t = 0
        for tok in ch['pattern']:
            if tok.startswith('R:'):
                t += int(tok[2:]); continue
            m = re.match(r'^([A-G]#?)(\d+):(\d+)$', tok)
            midi = (int(m.group(2)) + 1) * 12 + NAMES.index(m.group(1))
            out.add((t, midi, int(m.group(3)), ch['instrument'])); t += int(m.group(3))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('score'); ap.add_argument('--target', default='gattonia', choices=['gattonia'])
    ap.add_argument('--out'); ap.add_argument('--check', action='store_true', help='report only, write nothing')
    a = ap.parse_args()
    text = open(a.score, encoding='utf-8').read()
    song, errs, notes = to_gattonia(text)
    for e in errs: print('ERROR', e)
    for n in notes: print('NOTE ', n)
    tot = sum(1 for _ in gattonia_events(song))
    print(f'{len(song["channels"])} channels, {tot} notes, bpm {song["bpm"]}, '
          f'{"loop" if song["loop"] else "one-shot"}' + (f' from step {song["loopStart"] + 1}' if 'loopStart' in song else ''))
    for ch in song['channels']:
        print(f'  {ch["instrument"]:<16} {len(ch["pattern"])} tokens')
    if errs:
        print('NOT WRITTEN: fix the errors above.'); sys.exit(1)
    if not a.check:
        out = a.out or re.sub(r'\.loom\.txt$', '', a.score) + '.gattonia.json'
        json.dump(song, open(out, 'w'), separators=(',', ':')); print('wrote', out)


if __name__ == '__main__':
    main()
