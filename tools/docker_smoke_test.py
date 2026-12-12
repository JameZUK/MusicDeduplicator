#!/usr/bin/env python3
"""Tests the Docker image end to end, the way it's meant to be run.

    python3 tools/docker_smoke_test.py IMAGE

Makes a small library of synthesised music (inside the image, with its own numpy and
ffmpeg), then checks with real bind mounts:
  - scan; apply to a quarantine on a separate mount of the same disk; undo
  - files are written as the --user given, including a uid with no /etc/passwd entry
  - the default command: the dashboard starts, creates its quarantine inside the library,
    passes its health check, refuses an unknown host name, rescans (in its child
    process), applies and undoes from the dashboard, and stops promptly
Needs docker and Python 3.10+. Leaves nothing behind.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

# Runs inside the image: seeded random notes with harmonics, so each seed is a different
# song (as in tests/test_integration.py), encoded to FLAC and to MP3.
MAKE_LIBRARY = r'''
import os, subprocess, wave
import numpy as np
RATE = 22050
def melody(seed, seconds=40.0):
    rng = np.random.default_rng(seed)
    out = []
    while sum(len(n) for n in out) < seconds * RATE:
        freq = 110 * 2 ** (rng.integers(0, 36) / 12)
        t = np.arange(int(rng.uniform(0.15, 0.6) * RATE)) / RATE
        note = sum(np.sin(2 * np.pi * freq * k * t) / k for k in (1, 2, 3, 4))
        out.append(note * np.minimum(1, np.minimum(t, t[::-1]) * 40))
    return np.concatenate(out)[:int(seconds * RATE)]
def write(path, seed, codec):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    s = melody(seed)
    with wave.open('/tmp/x.wav', 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes((s / abs(s).max() * 20000).astype('<i2').tobytes())
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-y', '-i', '/tmp/x.wav', *codec, path], check=True)
band = '/music/Test Bänd'
for i in (1, 2, 3):
    write(f'{band}/Första Album/{i:02d} - Sång {i}.flac', i, ['-c:a', 'flac'])
    write(f'{band}/Första Album [MP3]/{i:02d} - Sång {i}.mp3', i, ['-c:a', 'libmp3lame', '-b:a', '128k'])
write(f'{band}/Andra Album/01 - Något annat.flac', 7, ['-c:a', 'flac'])
open(f'{band}/Första Album [MP3]/cover.jpg', 'wb').write(b'jpeg')
'''

KEEP, DUP = 'Test Bänd/Första Album', 'Test Bänd/Första Album [MP3]'


def run(*args: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    r = subprocess.run(['docker', *args], capture_output=True, text=True, **kw)
    if check and r.returncode:
        sys.exit(f"FAILED: docker {' '.join(args)}\n{r.stdout}{r.stderr}")
    return r


def snapshot(root: str) -> dict[str, int]:
    return {os.path.relpath(os.path.join(d, f), root): os.path.getsize(os.path.join(d, f))
            for d, dirs, fs in os.walk(root) for f in fs if '.musicdedup-quarantine' not in d}


def check(ok: bool, what: str) -> None:
    if not ok:
        sys.exit(f"FAILED: {what}")
    print(f"  ok  {what}")


def call(base: str, path: str, body=None, token=None, host=None):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['X-CSRF-Token'] = token
    if host:
        headers['Host'] = host
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                 method='GET' if body is None else 'POST', headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'{}')


def wait(what: str, ready, seconds: float = 120):
    end = time.time() + seconds
    while time.time() < end:
        try:
            value = ready()
            if value:
                return value
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    sys.exit(f"FAILED: timed out waiting for {what}")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    image = sys.argv[1]
    user = f'{os.getuid()}:{os.getgid()}'
    tmp = tempfile.mkdtemp(prefix='musicdedup-docker-test-')
    music, data, quarantine = (os.path.join(tmp, d) for d in ('music', 'data', 'quarantine'))
    for d in (music, data, quarantine):
        os.mkdir(d)
    mounts = ['-v', f'{music}:/music', '-v', f'{data}:/data', '-v', f'{quarantine}:/quarantine']
    name = f'musicdedup-test-{os.getpid()}'
    try:
        print(f"Testing {image} as uid:gid {user}")
        r = run('run', '--rm', '--user', user, '--entrypoint', 'python', *mounts, image, '-c', MAKE_LIBRARY)
        before = snapshot(music)
        check(len(before) == 8, "made a library of 7 tracks and a cover")

        # -- the command line ------------------------------------------------------
        print("Command line:")
        r = run('run', '--rm', '--user', user, *mounts, image, 'scan', '/music', '-o', '/data/plan.json')
        plan = json.load(open(os.path.join(data, 'plan.json'), encoding='utf-8'))
        groups = [(os.path.relpath(g['keep'], '/music'), [os.path.relpath(x['folder'], '/music') for x in g['remove']])
                  for g in plan['groups']]
        check(groups == [(KEEP, [DUP])], "scan: the MP3 album is a duplicate of the FLAC one, nothing else")
        check(snapshot(music) == before, "scan changed nothing")
        check(os.path.isfile(os.path.join(data, 'cache', 'musicdedup', 'fingerprints.db')),
              "the fingerprint cache is in /data")

        r = run('run', '--rm', '--user', user, *mounts, image, 'apply', '/data/plan.json',
                '--move-to', '/quarantine', '--yes')
        check(not os.path.exists(os.path.join(music, DUP)), "apply moved the duplicate album out")
        moved = os.path.join(quarantine, 'music', DUP)
        check(sorted(os.listdir(moved)) == ['01 - Sång 1.mp3', '02 - Sång 2.mp3', '03 - Sång 3.mp3', 'cover.jpg'],
              "... into a quarantine on a separate mount of the same disk")
        check(os.stat(moved).st_uid == os.getuid(), "... owned by the --user given")
        [journal] = [f for f in os.listdir(quarantine) if f.startswith('musicdedup-journal-')]
        run('run', '--rm', '--user', user, *mounts, image, 'undo', f'/quarantine/{journal}')
        check(snapshot(music) == before, "undo put everything back")

        r = run('run', '--rm', '--user', '4321:4321', '--mount', 'type=tmpfs,destination=/data,tmpfs-mode=1777',
                '-v', f'{music}:/music:ro', '--entrypoint', 'sh', image, '-c',
                'musicdedup scan /music -q -o /data/p.json && '
                'musicdedup apply /data/p.json --move-to /data/q --dry-run --yes')
        check('[dry run] 4 moved' in r.stdout, "a uid with no /etc/passwd entry can scan and apply")

        # -- the dashboard (the default command) ----------------------------------
        print("Dashboard:")
        run('run', '-d', '--name', name, '--user', user, '-p', '127.0.0.1::8650',
            '-v', f'{music}:/music', '-v', f'{data}:/data', image)
        port = run('port', name, '8650').stdout.split(':')[-1].strip()
        base = f'http://127.0.0.1:{port}'
        status, session = wait("the dashboard", lambda: call(base, '/api/session'), 30)
        check(status == 200, f"answers on port {port} (version {session.get('version')})")
        check(os.path.isdir(os.path.join(music, '.musicdedup-quarantine')),
              "created its quarantine inside the library")
        check(call(base, '/api/session', host='dedup.example.com')[0] == 403,
              "refuses a host name it wasn't given (DNS rebinding)")
        token = session['csrf']

        check(call(base, '/api/scan', {}, token)[0] == 202, "rescan started")
        state = wait("the rescan", lambda: (s := call(base, '/api/scan')[1])['state'] != 'running' and s)
        check(state['state'] == 'done', f"rescan finished ({state['state']}: {state.get('error', '')})")
        status, overview = call(base, '/api/plan')
        check(status == 200 and len(overview['groups']) == 1, "the new plan has the one duplicate")

        decisions = {'groups': {str(overview['groups'][0]['id']): 'accept'}}
        status, started = call(base, '/api/apply', {'decisions': decisions, 'mode': 'move'}, token)
        job = wait("the apply", lambda: (j := call(base, f"/api/jobs/{started['job']}")[1])['state'] != 'running' and j)
        check(job['state'] == 'done' and job['counts'].get('moved') == 4, "apply from the dashboard moved 4 files")
        check(os.path.isdir(os.path.join(music, '.musicdedup-quarantine', 'music', DUP)),
              "... into the quarantine in the library")
        status, started = call(base, '/api/undo', {'journal': job['journal']}, token)
        job = wait("the undo", lambda: (j := call(base, f"/api/jobs/{started['job']}")[1])['state'] != 'running' and j)
        check(job['counts'].get('restored') == 4 and snapshot(music) == before, "undo from the dashboard")

        health = wait("the health check", lambda: (h := run('inspect', '-f', '{{.State.Health.Status}}', name)
                                                   .stdout.strip()) != 'starting' and h, 60)
        check(health == 'healthy', "health check passes")
        t = time.time()
        run('stop', name)
        check(time.time() - t < 5, f"docker stop took {time.time() - t:.1f}s")
        logs = run('logs', name).stdout + run('logs', name).stderr
        check('Traceback' not in logs, "no errors in the log")
        print("All passed.")
    finally:
        run('rm', '-f', name, check=False)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    main()
