"""Capture one vLLM generation in every GPU worker with the extended MACA capture."""

import argparse
import json
import os
from pathlib import Path
import time
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', required=True)
    parser.add_argument('--library')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--execution', choices=('eager', 'graphs'), default='eager')
    parser.add_argument('--tensor-parallel-size', type=int, default=1)
    parser.add_argument('--api-mode', choices=('full', 'minimal', 'none'), default=None)
    parser.add_argument(
        '--request-tracks',
        action='store_true',
        help='Capture anonymous per-request scheduled participation',
    )
    parser.add_argument(
        '--no-capture',
        action='store_true',
        help='Run the same workload without an MCPTI subscriber',
    )
    args = parser.parse_args()
    if args.tensor_parallel_size < 1:
        parser.error('--tensor-parallel-size must be positive')
    if not args.no_capture and not args.library:
        parser.error('--library is required for capture')
    if args.api_mode is None:
        # full mode crashes tensor-parallel workers inside MCPTI, so default to
        # minimal when more than one worker runs. See docs/MACA_EXTENDED_CAPTURE.md.
        args.api_mode = 'minimal' if args.tensor_parallel_size > 1 else 'full'
    args.output.mkdir(parents=True, exist_ok=False)

    def save(name, value):
        (args.output / name).write_text(json.dumps(value, indent=2) + '\n')

    os.environ['MACA_CAPTURE_API_MODE'] = args.api_mode
    os.environ['MACA_CAPTURE_REQUEST_TRACKS'] = '1' if args.request_tracks else '0'
    from vllm import LLM, SamplingParams

    compilation = {
        'mode': 0,
        'cudagraph_mode': 'NONE' if args.execution == 'eager' else 'FULL_DECODE_ONLY',
    }
    if args.execution == 'graphs':
        compilation['cudagraph_capture_sizes'] = [1, 2]
    config = dict(
        model=args.model,
        tensor_parallel_size=args.tensor_parallel_size,
        max_model_len=512,
        max_num_seqs=2,
        max_num_batched_tokens=512,
        gpu_memory_utilization=0.55,
        enforce_eager=args.execution == 'eager',
        compilation_config=compilation,
        enable_prefix_caching=False,
        limit_mm_per_prompt={'image': 0, 'video': 0},
        seed=0,
    )
    if not args.no_capture:
        config['worker_extension_cls'] = 'tracesmith_maca_worker.MacaCaptureWorkerExtension'
    save(
        'config.json',
        dict(
            config,
            api_mode=args.api_mode,
            request_tracks=args.request_tracks,
            capture_enabled=not args.no_capture,
        ),
    )
    llm = LLM(**config)
    prompts = ['Explain briefly why the sky is blue.', 'What is matrix multiplication?']
    llm.generate(
        prompts, SamplingParams(temperature=0, max_tokens=4, ignore_eos=True), use_tqdm=False
    )
    started, stopped = [], []
    primary = cleanup = None
    start_attempted = False
    try:
        if not args.no_capture:
            start_attempted = True
            started = llm.collective_rpc(
                'maca_start_capture', args=(args.library, str(args.output.resolve() / 'capture'))
            )
            save('started.json', started)
        begin = time.perf_counter()
        outputs = llm.generate(
            prompts, SamplingParams(temperature=0, max_tokens=8, ignore_eos=True), use_tqdm=False
        )
        elapsed = time.perf_counter() - begin
        counts = [len(output.outputs[0].token_ids) for output in outputs]
        if counts != [8, 8]:
            raise RuntimeError('Workload output count mismatch')
    except BaseException as error:
        primary = error
        raise
    finally:
        if start_attempted:
            try:
                stopped = llm.collective_rpc('maca_stop_capture')
                save('stopped.json', stopped)
            except BaseException as error:
                cleanup = error
        if primary is not None or cleanup is not None:

            def describe(error):
                return (
                    None if error is None else {'type': type(error).__name__, 'message': str(error)}
                )

            try:
                save('failure.json', {'primary': describe(primary), 'cleanup': describe(cleanup)})
            except OSError as diagnostic_error:
                print(
                    'Could not save failure diagnostics: ' + str(diagnostic_error), file=sys.stderr
                )
        if primary is None and cleanup is not None:
            raise cleanup

    if not args.no_capture:
        start_pids = [worker['pid'] for worker in started]
        stop_pids = [worker['pid'] for worker in stopped]
        if (
            len(start_pids) != args.tensor_parallel_size
            or len(set(start_pids)) != len(start_pids)
            or sorted(start_pids) != sorted(stop_pids)
            or any(worker.get('status') != 'stopped' for worker in stopped)
        ):
            raise RuntimeError('Capture worker identity/completion mismatch')
    save(
        'workload.json',
        dict(
            started=started,
            stopped=stopped,
            generated_tokens=counts,
            execution=args.execution,
            compilation_config=compilation,
            tensor_parallel_size=args.tensor_parallel_size,
            api_mode=args.api_mode,
            request_tracks=args.request_tracks,
            capture_enabled=not args.no_capture,
            elapsed_s=elapsed,
        ),
    )
    print('vLLM worker window completed' if not args.no_capture else 'vLLM baseline completed')


if __name__ == '__main__':
    main()
