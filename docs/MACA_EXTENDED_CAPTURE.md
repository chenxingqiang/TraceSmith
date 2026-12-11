# Extended MACA Capture Guide

Extended capture records a MetaX GPU workload as one JSONL file per process and
exports it to Perfetto. Compared with the built-in MCPTI backend described in
the [MetaX MACA GPU Profiling Guide](MACA_PROFILING.md), it adds:

- CPU spans for MACA runtime and driver API calls, linked to the GPU work they launch
- Named operation markers set from C, C++ or Python
- Memory kinds, graph and channel fields for memory copies
- Capture inside vLLM GPU workers, with per-step and per-request summaries
- Triton autotuning decisions next to the kernels they produce

The collector is a separate shared library (`libmaca-capture.so`) that is
preloaded into the application or loaded by a vLLM worker. Saved captures can
be checked and exported on a machine without a GPU or the MACA SDK.

## Requirements

| Task | Requirements |
|------|--------------|
| Record a capture | Linux, a MetaX GPU, and a MACA SDK with MCPTI and the MACA runtime |
| Check and export a saved capture | Python 3 (no GPU, SDK or compiler) |
| Run a framework example | vLLM or PyTorch installed in the worker environment |

## Quick Start

### Build the Collector

Build the collector in the MACA environment that runs the workload:

```bash
MACA_ROOT=/opt/maca CXX=g++ bash tools/metax/build_collector.sh build/capture
```

The script refuses to overwrite an existing library, so use a new output
directory for each build. Alternatively, add
`-DTRACESMITH_ENABLE_MACA_CAPTURE=ON -DTRACESMITH_BUILD_MACA_COLLECTOR=ON -DMACA_ROOT=/opt/maca`
to a CMake configuration.

The collector is the only component that needs the MACA SDK. Checking and
exporting a saved capture is done entirely by the Python tools in `tools/metax`
and needs nothing but Python 3 -- no compiler, CMake or GPU, and it can run on a
different machine from the one that recorded the capture.

### Record an Application

```bash
PYTHONPATH="$PWD/integrations/maca/python" python3 tools/metax/maca_profile.py record \
  --library "$PWD/build/capture/libmaca-capture.so" \
  --output results/my-run --timeout 300 -- python3 my_app.py
```

The application must stop capture itself, after its last GPU work and **before
runtime teardown**:

- Python: `maca_capture.stop_capture()`
- C or C++: `maca_capture_stop()`, declared in
  [capture.h](../integrations/maca/collector/include/maca_capture/capture.h)

`record` makes the collector synchronize all devices visible to the runtime
when capture stops. The collector then waits for MCPTI callbacks that are still
running and writes a final quality record.

Operation markers group the API calls and GPU work of a logical step:

```python
from maca_capture import operation, stop_capture

with operation('forward'):
    out = model(batch)
torch.cuda.synchronize()
stop_capture()
```

Complete examples: [capture_python.py](../examples/metax/capture_python.py) and
[capture_smoke.cpp](../examples/metax/capture_smoke.cpp).

### Check the Capture and Open Perfetto

Each process writes its own `capture.PID.jsonl`. Check and export each file
separately, with a new export directory for each one.

```bash
python3 tools/metax/maca_profile.py check capture.PID.jsonl --output quality.json
python3 tools/metax/maca_profile.py export capture.PID.jsonl results/export
```

In the Perfetto UI, select **Open trace file** and load
`results/export/trace.perfetto.json`. Keep the JSONL file: it is the source for
any later export.

A capture is accepted when all of the following hold:

- The application exited successfully.
- The quality record reports no errors, dropped or omitted records, and no
  operations or API calls left open.
- Capture stopped with `completion_status=runtime_synchronized`.
- GPU activity was recorded and, in `full` or `minimal` mode, every GPU record
  matches exactly one API call.

A capture that fails these checks is still exported (unless it fails validation
outright -- see below), and `manifest.json` marks it as not accepted. To find
the cause, read `quality.json`, `run.json`, `failure.json` (vLLM example) and
the logs. The `accepted` field in `manifest.json` is authoritative. Validation
(`quality.json`) and export read the capture through the same parser and share
one record set, so the trace can only ever contain records the check validated;
a capture that fails validation (contradictory data, or a malformed or rejected
request attribute on any record) is not exported at all.

### Sharing a capture

The check validates one namespace in the trace: `vllm.request*` request
participation. A capture is rejected outright -- and not exported -- if any
record carries a malformed participation object (`vllm.request.<id>`), a bad
`vllm.request_capture_status` or `vllm.request_omitted`, or any other key in the
`vllm.request*` namespace. So nothing in that namespace reaches the trace
unvalidated. Everything else a record carries is copied into the trace verbatim:
operation names, kernel names, and any application-defined `user.*` and other
`vllm.*` annotations (the collector accepts these by design). So even an
accepted `trace.perfetto.json` can contain an identifier or label the workload
supplied. Review operation names and custom annotations before publishing a trace.

The sidecar files are not vetted at all -- `run.json` records the full command
line, working directory and collector path, and `stdout.log`/`stderr.log` hold
the application's output. Share the trace file itself rather than the whole
directory, and only after reviewing it.

## CPU API Capture Modes

`record` and the vLLM example accept `--api-mode full|minimal|none`. For other
launchers, set `MACA_CAPTURE_API_MODE` before the collector starts. When the
vLLM example is left without `--api-mode`, it selects `minimal` for
`--tensor-parallel-size` above 1 and `full` otherwise, because `full` crashes
tensor-parallel workers (see [Tested Configurations](#tested-configurations)).

| Mode | Records | Use |
| --- | --- | --- |
| `full` (default) | All runtime and driver API calls plus GPU activity | Inspect CPU calls and correlate launches with GPU activity |
| `minimal` | Launches, copies, fills, synchronization, event and stream dependencies, and GPU activity | Fewer records, CPU-to-GPU correlation retained, safe with tensor-parallel workers |
| `none` | GPU activity and operation markers | Lowest overhead, no CPU-to-GPU correlation |

In `minimal` mode the collector enables callbacks only for the selected calls,
one callback id at a time, instead of the whole API domain, and also filters by
function name inside the callback. Enabling the domain delivers every call,
including high-frequency queries such as `mcGetDevice` that run on every thread;
delivering those concurrently crashes MCPTI (see
[Limitations](#limitations)). The selected calls submit or wait for GPU work and
in vLLM workers come from a single thread, which avoids the crash. In `none`
mode the collector does not subscribe to API callbacks at all, and the capture
reports `correlation_status=not_collected`. The selected mode is stored in the
capture metadata. To measure overhead, compare against a run without the
collector (`--no-capture` in the vLLM example).

### Keeping more calls in minimal mode

`MACA_CAPTURE_API_KEEP` adds comma-separated name fragments (substring match) to
the `minimal` set, to recover API spans the default drops. Only add calls that
the workload issues from a single thread; adding a call that several threads
make at the same time can reintroduce the MCPTI crash. `mcGetDevice` and
`mcCtxGetCurrent` are issued by many threads and must not be added.

For Qwen3 vLLM workers the following is verified safe at TP=2 (MACA SDK 3.8.2.6)
and recovers the per-step query calls:

```
MACA_CAPTURE_API_KEEP=PointerGetAttribute,SetDevice,ModuleGetFunction,GetDeviceProperties,StreamGetCaptureInfo
```

## vLLM Worker Capture

In vLLM the GPU work happens in worker processes, so capture is started inside
each worker instead of wrapping the frontend with `record`.

```bash
PYTHONPATH="$PWD/integrations/maca/python" python3 examples/metax/vllm_capture.py \
  --model /path/to/model --library "$PWD/build/capture/libmaca-capture.so" \
  --output results/vllm-run --execution eager --tensor-parallel-size 1
```

Use `--execution graphs` for graph execution and `--no-capture` for a matching
run without the collector. The example warms up the model, starts and stops
capture through worker RPCs, and saves the worker PIDs and any errors.

For your own workload, pass
`worker_extension_cls='tracesmith_maca_worker.MacaCaptureWorkerExtension'` and
call `maca_start_capture` and `maca_stop_capture` through `collective_rpc`, as
[vllm_capture.py](../examples/metax/vllm_capture.py) does. The library and
output paths must be visible to every worker.

### Step Summaries

Each `execute_model` call becomes an operation marker named
`vLLM.execute_model #N [phase]`. The export writes `steps.json` and `steps.md`
and adds these arguments to the marker in Perfetto:

| Field | Meaning |
| --- | --- |
| `step_summary.cpu_span_ms` | Duration of the CPU call. GPU work can finish later. |
| `step_summary.gpu_span_ms` | Time from the first attributed GPU event to the end of the last, including gaps. |
| `step_summary.gpu_busy_ms` | Duration of the union of attributed kernel and copy intervals. |
| `step_summary.gpu_gap_ms` | GPU span minus GPU busy time. |

GPU events are attributed through IDs, not time overlap: the GPU record's
context and correlation ID identify the API call, and the API call names the
operation that was open when it was made. Nested markers resolve to the
enclosing step. This also covers graph launches whose kernels finish after the
CPU call returns. Events that cannot be attributed are counted in
`unattributed_gpu_by_reason`. With several devices, the top-level busy time is
the union across devices, and `devices` holds per-device values.

In `none` mode the GPU fields are `null` and the status is `not_collected`.

The fields of the step marker are described in
[MACA Telemetry Fields](MACA_TELEMETRY_FIELDS.md).

### Per-Request Tracks

Pass `--request-tracks` to the example, or set `MACA_CAPTURE_REQUEST_TRACKS=1`
**before** the vLLM workers are created. The export then adds a
`Request N / scheduled participation` group for each request, with a
`CPU scheduling` track and a `Shared GPU batch` track (CPU scheduling only in
`none` mode).

A slice shows that the request was part of a batch, and carries
`request_alias`, `batch_operation_id`, token counts and `timing_basis`. The GPU
window belongs to the whole batch, so adding up the slices of several requests
counts the same GPU work more than once.

Requests are identified by aliases that are local to one worker and capture.
At most 16 participants per step and 4096 requests per capture are recorded.
Beyond that, `vllm.request_capture_status` is `partial` and
`vllm.request_omitted` gives the number left out.

## Triton Autotuning

To record which configuration the mcTriton `Autotuner` selects, set
`MACA_CAPTURE_TRITON_KERNEL` in the worker environment before starting vLLM
with `MacaCaptureWorkerExtension`:

```bash
# One kernel, several kernels, or every autotuned kernel
export MACA_CAPTURE_TRITON_KERNEL=chunk_fwd_kernel_o
export MACA_CAPTURE_TRITON_KERNEL=chunk_fwd_kernel_o,chunk_gated_delta_rule_fwd_kernel_h_blockdim64
export MACA_CAPTURE_TRITON_KERNEL='*'
```

Names are the Python function names of the kernels. The observer is installed
when the worker module is imported, so decisions made during warmup are known
when capture starts.

In Perfetto, search for the CPU operation `Triton.autotune <kernel>`:

- `user.triton.config` is the selected configuration.
- `user.triton.key` is the cache key (omitted if longer than 512 bytes).
- `user.triton.source` is `fixed`, `benchmark`, `disk` or `unobserved`.
- `user.triton.rank` is the global rank, if the PyTorch process group is initialized.

The selected configuration is always available on the CPU `Triton.autotune
<kernel>` operation above. For a fixed configuration or a cache hit the same
fields are also copied onto the GPU kernel slice, but only when the kernel
symbol MCPTI reports matches the Python function name -- which compiled kernels
often do not. Confirm that copy on your hardware; when the names differ the
fields stay on the CPU operation and nothing is attached to the kernel. When a
vLLM step reports a rank, the process group name and `vllm.rank` carry it for
every event of that worker.

`autotune-<prefix>.<pid>.jsonl`, next to the capture, holds one record per
decision used during the window, with its key, shapes and candidate timings.
The tuning shape is unknown for disk-cache hits and for decisions made before
the observer was installed.

## Limitations

- One capture window per process. Restart the process for another capture.
- One MCPTI subscriber per process. Do not combine the collector with another
  MCPTI-based profiler such as `torch.profiler`.
- A capture window inherited through `fork` is not supported in the child.
- With tensor-parallel vLLM workers, `full` mode crashes inside MCPTI because it
  delivers high-frequency queries such as `mcGetDevice` from every thread at
  once. `minimal` mode enables callbacks selectively and does not crash (see
  [Tested Configurations](#tested-configurations)).
- Synchronization at stop covers devices visible to the runtime. Contexts
  created directly through the driver API must be synchronized by the caller.
- GPU busy time is the union of recorded kernel and copy intervals. It is not
  hardware utilization. Stream IDs and display lanes do not identify hardware
  engines.
- CPU API spans measure call duration only. CPU scheduling is not recorded.
- Per-request tracks describe scheduling. They do not measure HTTP arrival,
  queueing, TTFT or end-to-end latency.
- Graph replay without a Python Triton call produces no `Triton.autotune` marker.
- Timestamps of different worker processes are only comparable if the devices
  share a clock domain.

## Tested Configurations

| Workload | Configuration | Result |
| --- | --- | --- |
| `capture_python.py` and `capture_smoke.cpp`, all API modes | MetaX C550, MACA SDK 3.8.2.6 | Works |
| vLLM example, Qwen3.5-9B, one GPU, eager and graph modes | vLLM 0.28.0, MACA SDK 3.8.2.6 | Works |
| vLLM example, Qwen3.8-27B, TP=2, `--api-mode none`, `--request-tracks`, Triton observer with `*` | MetaX C550, vLLM 0.27.0, MACA SDK 3.8.2.6, Triton `3.6.0+metax3.8.2.2` | Works |
| vLLM example, Qwen3.8-27B, TP=2, `--api-mode minimal`, `--request-tracks` | MetaX C550, vLLM 0.27.0, MACA SDK 3.8.2.6 | Works; every GPU record matched |
| vLLM example, Qwen3.8-27B, TP=2, `--api-mode minimal` plus the `MACA_CAPTURE_API_KEEP` value above | MetaX C550, vLLM 0.27.0, MACA SDK 3.8.2.6 | Works; recovers per-step query calls |
| vLLM example, TP=2, `--api-mode full` | vLLM 0.27.0 with MACA SDK 3.8.2.6; vLLM 0.32.0 with MACA SDK 3.9.1.6 | Worker segfaults in `mcpti::callback::handling` |
| vLLM example, Qwen3.8-27B, TP=2, `--api-mode minimal` | vLLM 0.32.0, MACA SDK 3.9.1.6 | No crash, but no GPU activity recorded; under investigation |
| Triton observer, `--api-mode minimal` | vLLM-metax 0.28 | Failed inside MCPTI, before the selective-callback fix |

The `full` crash happens inside MCPTI while it dispatches a runtime API callback
and also occurs when the collector's callback returns immediately. It needs the
same call delivered from several threads at once. `minimal` mode avoids it by
enabling callbacks only for the single-threaded GPU-submit and wait calls; use
it for tensor-parallel vLLM workers. `none` mode remains available when no
CPU-to-GPU correlation is needed.

On vLLM 0.32.0 with MACA SDK 3.9.1.6, `minimal` mode no longer crashes but the
capture contains no GPU activity records and step phases fall back to `unknown`.
A single-process PyTorch capture on the same SDK records GPU activity, so this
is specific to vLLM 0.32.0 and is still under investigation.

The worker hook supports vLLM only.

## Tests

The tests need neither a GPU nor the MACA SDK. The check, export and summary
tooling is tested entirely in Python:

```bash
python3 -m unittest discover -s tools/metax/tests
```

One C++ check covers the collector's shared telemetry-field formatting and
builds without the SDK:

```bash
cmake -S . -B build/native -DTRACESMITH_ENABLE_MACA_CAPTURE=ON -DTRACESMITH_BUILD_MACA_TESTS=ON
cmake --build build/native -j4
ctest --test-dir build/native -R maca
```

## Implementation

| Component | Location |
|-----------|----------|
| Collector (writes JSONL) | [capture.cpp](../integrations/maca/collector/src/capture.cpp) |
| Python markers, vLLM worker hook, Triton observer | [integrations/maca/python](../integrations/maca/python) |
| Capture checks and step summaries | [tools/metax](../tools/metax) |
| Perfetto export | [maca_export.py](../tools/metax/maca_export.py) |
