"""vLLM worker extension that starts and stops MACA capture in each GPU worker."""

import ctypes
from functools import wraps
import os
import logging
from vllm_step_metadata import RequestAliases, step_metadata
from pathlib import Path

observer = None
if os.environ.get('MACA_CAPTURE_TRITON_KERNEL'):
    from triton_autotune import AutotuneObserver

    observer = AutotuneObserver(os.environ['MACA_CAPTURE_TRITON_KERNEL'])


def start_worker_capture(worker, library, prefix):
    if getattr(worker, '_maca_capture_used', False):
        raise RuntimeError('The collector supports one capture window per worker process')
    request_tracks = os.environ.get('MACA_CAPTURE_REQUEST_TRACKS', '0')
    if request_tracks not in ('0', '1'):
        raise ValueError('MACA_CAPTURE_REQUEST_TRACKS must be 0 or 1')
    import torch

    dist = getattr(torch, 'distributed', None)
    rank = (
        dist.get_rank()
        if dist is not None and dist.is_available() and dist.is_initialized()
        else None
    )
    torch.cuda.synchronize()
    lib = ctypes.CDLL(library, mode=ctypes.RTLD_GLOBAL)
    lib.maca_capture_start.argtypes = [ctypes.c_char_p]
    lib.maca_capture_start.restype = ctypes.c_int
    lib.maca_capture_stop.argtypes = []
    lib.maca_capture_stop.restype = ctypes.c_int
    lib.maca_capture_push.argtypes = [ctypes.c_char_p]
    lib.maca_capture_push.restype = ctypes.c_uint64
    lib.maca_capture_pop.argtypes = [ctypes.c_uint64]
    lib.maca_capture_pop.restype = ctypes.c_int
    try:
        annotate = lib.maca_capture_annotate
    except AttributeError as error:
        raise RuntimeError(
            'Collector lacks maca_capture_annotate; rebuild libmaca-capture.so'
        ) from error
    annotate.argtypes = [ctypes.c_uint64, ctypes.c_char_p, ctypes.c_char_p]
    annotate.restype = ctypes.c_int
    original = worker.model_runner.execute_model
    Path(prefix).parent.mkdir(parents=True, exist_ok=True)
    os.environ['MACA_CAPTURE_SYNC_AT_STOP'] = '1'
    worker._maca_capture_used = True
    if lib.maca_capture_start(os.fsencode(prefix)):
        raise RuntimeError('MCPTI capture start failed; use only one MCPTI subscriber')
    if observer is not None:
        try:
            observer.start(lib, prefix, rank)
        except Exception:
            lib.maca_capture_stop()
            raise
    state = {
        'library': lib,
        'original': original,
        'steps': 0,
        'request_aliases': RequestAliases() if request_tracks == '1' else None,
    }

    @wraps(original)
    def traced(*args, **kwargs):
        state['steps'] += 1
        scheduler = kwargs.get('scheduler_output', args[0] if args else None)
        try:
            metadata = step_metadata(
                scheduler, worker.model_runner, request_aliases=state['request_aliases']
            )
        except Exception:
            metadata = {'vllm.phase': 'unknown', 'vllm.metadata_status': 'extraction_error'}
        metadata['vllm.step'] = state['steps']
        if rank is not None:
            metadata['vllm.rank'] = rank
        token = lib.maca_capture_push(
            f'vLLM.execute_model #{state["steps"]} [{metadata["vllm.phase"]}]'.encode()
        )
        if not token:
            raise RuntimeError('Operation marker start failed')
        primary = None
        try:
            for key, value in metadata.items():
                if annotate(token, key.encode(), str(value).encode()):
                    raise RuntimeError('Operation metadata rejected')
            return original(*args, **kwargs)
        except BaseException as error:
            primary = error
            raise
        finally:
            if lib.maca_capture_pop(token):
                if primary is None:
                    raise RuntimeError('Operation marker stop failed')
                logging.error('Operation marker stop failed after workload/metadata failure')

    worker._maca_capture_state = state
    worker.model_runner.execute_model = traced
    return {'pid': os.getpid(), 'capture': str(prefix) + '.' + str(os.getpid()) + '.jsonl'}


def stop_worker_capture(worker):
    import torch

    state = worker._maca_capture_state
    if observer is not None:
        observer.library = None
    worker.model_runner.execute_model = state['original']
    try:
        try:
            torch.cuda.synchronize()
        finally:
            rc = state['library'].maca_capture_stop()
        if rc:
            raise RuntimeError('Capture quality failure ' + str(rc))
        return {'pid': os.getpid(), 'steps': state['steps'], 'status': 'stopped'}
    finally:
        del worker._maca_capture_state


class MacaCaptureWorkerExtension:
    """Pass as worker_extension_cls and call the methods through collective_rpc."""

    def maca_start_capture(self, library, prefix):
        return start_worker_capture(self, library, prefix)

    def maca_stop_capture(self):
        return stop_worker_capture(self)
