"""Record, check and export extended MACA captures.

    maca_profile.py record --library libmaca-capture.so --output DIR -- COMMAND...
    maca_profile.py check capture.PID.jsonl --output quality.json
    maca_profile.py export capture.PID.jsonl DIR

Each command exits with 0 when the capture is complete and 2 otherwise.
"""

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from maca_export import export_rows
from quality import analyze, analyze_bytes
from step_summary import annotate_steps, render_steps

ROOT = Path(__file__).resolve().parents[2]


def save(path, value):
    with Path(path).open('x') as f:
        json.dump(value, f, indent=2)
        f.write('\n')


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def record(args):
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command or args.max_records < 1 or args.timeout <= 0:
        raise ValueError('Command, positive record limit and timeout required')
    library = args.library.resolve(strict=True)
    exe = shutil.which(command[0])
    if not exe:
        raise ValueError('Executable not found: ' + command[0])
    if any(c.isspace() or c == ':' for c in str(library)):
        raise ValueError('LD_PRELOAD library path cannot contain whitespace or colon')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ)
    env.update(
        MACA_CAPTURE_SYNC_AT_STOP='1',
        MACA_CAPTURE_API_MODE=args.api_mode,
        MACA_CAPTURE_PREFIX=str(output / 'capture'),
        MACA_CAPTURE_MAX_RECORDS=str(args.max_records),
        MACA_CAPTURE_EXECUTABLE=str(Path(exe).resolve()),
    )
    env['LD_PRELOAD'] = str(library) + (' ' + env['LD_PRELOAD'] if env.get('LD_PRELOAD') else '')
    info = {
        'api_mode': args.api_mode,
        'command': command,
        'working_directory': str(Path.cwd()),
        'library': str(library),
        'library_sha256': digest(library),
        'accepted': False,
        'timeout_seconds': args.timeout,
    }
    try:
        with (
            (output / 'stdout.log').open('w') as stdout,
            (output / 'stderr.log').open('w') as stderr,
        ):
            child = subprocess.Popen(
                command, env=env, stdout=stdout, stderr=stderr, start_new_session=True
            )
            info['pid'] = child.pid
            try:
                info['returncode'] = child.wait(timeout=args.timeout)
            except subprocess.TimeoutExpired:
                info['timed_out'] = True
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                # Workers may outlive the group leader and ignore SIGTERM.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
                info['returncode'] = child.returncode
    except OSError as error:
        info.update(error=str(error), returncode=127)
    reports = {}
    for path in sorted(output.glob('capture.*.jsonl')):
        report = analyze(path)
        reports[path.name] = report
        save(path.with_suffix('.quality.json'), report)
    expected = f"capture.{info.get('pid')}.jsonl"
    info.update(
        captures=reports,
        accepted=info.get('returncode') == 0
        and not info.get('timed_out', False)
        and expected in reports
        and all(
            q['accepted'] and q.get('api_mode') == args.api_mode
            for q in reports.values()
        ),
    )
    save(output / 'run.json', info)
    summary = {'output': str(output), 'accepted': info['accepted'], 'returncode': info.get('returncode')}
    print(json.dumps(summary))
    return 0 if info['accepted'] else 2


def export(args):
    source = args.capture.resolve(strict=True)
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    # Read one snapshot of the capture and validate, hash and render exactly
    # those bytes. Reading the path again for each step would let a capture that
    # is still being written (or replaced) be validated, hashed and exported as
    # three different files.
    data = source.read_bytes()
    quality, rows = analyze_bytes(data)
    save(out / 'quality.json', quality)
    summary = quality.get('step_summary')
    if summary is not None:
        save(out / 'steps.json', summary)
        (out / 'steps.md').write_text(render_steps(summary))
    manifest = {
        'input': str(source),
        'input_sha256': hashlib.sha256(data).hexdigest(),
        'accepted': False,
    }
    # An incomplete capture (for example a worker that crashed mid-write and
    # left a truncated final line) is still exported so the surviving events can
    # be inspected. A capture that fails validation -- contradictory data or a
    # rejected request attribute on any record -- sets 'error' and is not
    # exported at all, so content the check rejected never reaches the shared
    # trace. Validation and export share the one list of rows decoded above.
    if 'error' not in quality:
        trace = out / 'trace.perfetto.json'
        manifest['export'] = export_rows(rows, trace)
        if summary is not None:
            annotate_steps(trace, summary)
        manifest['accepted'] = quality['accepted']
    else:
        manifest['error'] = quality['error']
    save(out / 'manifest.json', manifest)
    print(json.dumps({'output': str(out), 'accepted': manifest['accepted']}))
    return 0 if manifest['accepted'] else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    p = sub.add_parser('record')
    p.add_argument('--api-mode', choices=('full', 'minimal', 'none'), default='full')
    p.add_argument('--library', required=True, type=Path)
    p.add_argument('--output', required=True, type=Path)
    p.add_argument('--max-records', type=int, default=1000000)
    p.add_argument('--timeout', type=float, default=300)
    p.add_argument('command', nargs=argparse.REMAINDER)
    p = sub.add_parser('check')
    p.add_argument('capture', type=Path)
    p.add_argument('--output', required=True, type=Path)
    p = sub.add_parser('export')
    p.add_argument('capture', type=Path)
    p.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        if args.action == 'record':
            return record(args)
        if args.action == 'export':
            return export(args)
        report = analyze(args.capture)
        save(args.output, report)
        return 0 if report['accepted'] else 2
    except (OSError, ValueError, IndexError) as error:
        # IndexError guards annotate_steps against malformed native trace text:
        # report it and exit non-zero rather than surfacing a raw traceback.
        print(str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
