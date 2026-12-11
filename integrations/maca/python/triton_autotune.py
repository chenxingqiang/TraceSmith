"""Record the configurations chosen by the mcTriton 3.6 Autotuner."""

from functools import wraps
import json
import math
import os
import sys
from pathlib import Path
from weakref import WeakKeyDictionary


def config_fields(config):
    return dict(
        config.kwargs,
        num_warps=config.num_warps,
        num_stages=config.num_stages,
        num_ctas=config.num_ctas,
    )


def timing_values(value):
    values = value if isinstance(value, (list, tuple)) else [value]
    return [v if math.isfinite(v) else None for v in values]


class AutotuneObserver:
    def __init__(self, kernel_names):
        from triton.runtime.autotuner import Autotuner

        kernels = {name.strip() for name in kernel_names.split(",") if name.strip()}
        observe_all = '*' in kernels
        self.rank = None
        self.library = None
        self.decisions = WeakKeyDictionary()
        self.next_id = 0
        self.emitted = set()
        run = Autotuner.run
        disk = Autotuner.check_disk_cache

        @wraps(disk)
        def check_disk(tuner, *args, **kwargs):
            hit = disk(tuner, *args, **kwargs)
            if observe_all or tuner.base_fn.__name__ in kernels:
                tuner._tracesmith_disk_hit = hit
            return hit

        @wraps(run)
        def observed(tuner, *args, **kwargs):
            kernel = tuner.base_fn.__name__
            if not observe_all and kernel not in kernels:
                return run(tuner, *args, **kwargs)
            fixed = len(tuner.configs) == 1
            if fixed and self.library is None:
                return run(tuner, *args, **kwargs)
            values = dict(zip(tuner.arg_names, args))
            values.update(kwargs)
            # Match Autotuner.run in 3.6, including its dtype order.
            key = None
            if not fixed:
                key = tuple(values[k] for k in tuner.keys if k in values)
                key += tuple(
                    str(v.dtype)
                    for k, v in values.items()
                    if k in tuner.arg_names and hasattr(v, 'dtype')
                )
            hit = not fixed and key in tuner.cache
            records = self.decisions.setdefault(tuner, {})
            if hit and key in records and self.library is None:
                return run(tuner, *args, **kwargs)
            shapes = {k: list(v.shape) for k, v in values.items() if hasattr(v, 'shape')}
            lib = self.library
            token = lib.maca_capture_push(f'Triton.autotune {kernel}'.encode()) if lib else 0
            if lib and not token:
                raise RuntimeError('Triton operation marker start failed')
            try:
                result = run(tuner, *args, **kwargs)
                # Skip the call if the cache key was built differently than expected.
                if not fixed and tuner.cache.get(key) is not tuner.best_config:
                    return result
                if key not in records or (not fixed and not hit):
                    self.next_id += 1
                    if fixed:
                        source = 'fixed'
                    elif hit:
                        source = 'unobserved'
                    elif tuner.cache_results and getattr(tuner, '_tracesmith_disk_hit', False):
                        source = 'disk'
                    else:
                        source = 'benchmark'
                    records[key] = dict(
                        id=self.next_id,
                        pid=os.getpid(),
                        kernel=kernel,
                        key=key,
                        config=config_fields(tuner.best_config),
                        source=source,
                        tuning_shapes=shapes if source == 'benchmark' else None,
                        timings=[]
                        if fixed or hit
                        else [
                            [config_fields(c), timing_values(t)]
                            for c, t in tuner.configs_timings.items()
                        ],
                    )
                if token:
                    self.annotate(lib, token, records[key], hit, shapes)
                return result
            finally:
                if token:
                    rc = lib.maca_capture_pop(token)
                    if rc and sys.exc_info()[0] is None:
                        raise RuntimeError('Triton operation marker stop failed')

        Autotuner.check_disk_cache = check_disk
        Autotuner.run = observed

    def annotate(self, lib, token, record, hit, shapes):
        if record['id'] not in self.emitted:
            with self.path.open('a') as output:
                print(
                    json.dumps(dict(record, rank=self.rank), allow_nan=False, default=str),
                    file=output,
                )
            self.emitted.add(record['id'])
        fields = dict(
            decision=record['id'],
            source=record['source'],
            cache_hit=hit,
            config=record['config'],
            key=record['key'],
        )
        if self.rank is not None:
            fields['rank'] = self.rank
        for prefix, sizes in [('current', shapes), ('tuning', record['tuning_shapes'] or {})]:
            for arg in ('q', 'k', 'v', 'chunk_indices'):
                if arg in sizes:
                    fields[prefix + '.' + arg] = sizes[arg]
        for name, value in fields.items():
            data = (
                value
                if isinstance(value, str)
                else json.dumps(value, separators=(',', ':'), default=str)
            ).encode()
            if len(data) <= 512 and lib.maca_capture_annotate(
                token, ('user.triton.' + name).encode(), data
            ):
                raise RuntimeError('Triton operation metadata rejected')

    def start(self, library, prefix, rank=None):
        self.rank = rank
        self.path = Path(prefix).with_name(f'autotune-{Path(prefix).name}.{os.getpid()}.jsonl')
        self.path.touch(exist_ok=False)
        self.library = library
