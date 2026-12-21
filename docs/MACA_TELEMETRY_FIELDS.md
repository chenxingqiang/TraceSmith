# MACA Telemetry Fields

Select a memory copy, kernel, or vLLM step in Perfetto and open **Arguments**
to inspect its metadata. Available fields depend on the SDK record and capture
mode.

## Event Fields

| Group | Fields and source |
| --- | --- |
| Memory copies | `src_memory_kind`, `dst_memory_kind`, their corresponding `*_name` fields, `memcpy_flags`, `runtime_correlation`, `graph_node_id_exact`, `graph_id`, `channel_id`, and `channel_type` from `MCpti_ActivityMemcpy5` |
| Kernel resources | Grid and block dimensions, registers per thread, static and dynamic shared memory, and local bytes per thread from `MCpti_ActivityKernel8` |
| vLLM step | `vllm.step`, `vllm.phase`, `vllm.num_requests`, `vllm.scheduled_tokens`, request and token counts by phase (prefill, decode, or unknown), metadata source, and status |
| Capture quality | `errors`, `dropped`, `omitted`, `open_operations`, `open_apis`, and `shutdown` |

## Memory Copies

Memory kinds are `unknown`, `pageable`, `pinned`, `device`, `array`, `managed`,
`device_static`, and `managed_static`. An unrecognized enum value retains its
number and receives the name `unrecognized`. The exporter writes
`graph_node_id_exact` as a decimal string to preserve integers above 2⁵³.
Flags and channel types retain their SDK values. The Memcpy5 record has one
device ID, so a D2D copy cannot be identified as a transfer between two GPUs.

## vLLM Steps

vLLM phases are `prefill`, `decode`, `mixed`, `idle`, and `unknown`. Counts
describe the tokens **scheduled** for the step, taken from the scheduler output
on the host; they are not output token or HTTP request counts. An idle step has
zero scheduled tokens. Prompt text, token IDs and request IDs are not recorded.

An operation accepts up to 32 `vllm.*` or `user.*` annotations, with keys up to
128 bytes and values up to 512 bytes.

### Query Scheduled Tokens

In Perfetto, select a `vLLM.execute_model … [phase]` slice or use Trace Processor
SQL to read the scheduled token count for each annotated step:

```sql
SELECT name, CAST(EXTRACT_ARG(arg_set_id, 'args.vllm.scheduled_tokens') AS INT) AS scheduled_tokens
FROM slice
WHERE EXTRACT_ARG(arg_set_id, 'args.vllm.scheduled_tokens') IS NOT NULL;
```

A step's CPU duration measures the host call. For GPU busy time, take the
union of attributed GPU activity intervals.

## See Also

- [Extended MACA Capture Guide](MACA_EXTENDED_CAPTURE.md)
- [Field serialization](../integrations/maca/collector/include/maca_capture/telemetry_fields.hpp)
- [vLLM metadata extraction](../integrations/maca/python/vllm_step_metadata.py)
