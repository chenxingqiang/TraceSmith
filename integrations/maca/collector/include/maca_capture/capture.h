#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/*
 * MACA capture collector.
 *
 * One capture window is supported per process. Functions return 0 on success
 * unless noted otherwise.
 */

/*
 * Receives one JSON record per call. The buffer is only valid during the call.
 * Return nonzero to report a failure. A sink must not call GPU APIs or the
 * start/stop functions below.
 */
typedef int (*maca_capture_sink)(const char *json, size_t length, void *user);

/* Start capture and deliver records to a sink. */
int maca_capture_start_sink(maca_capture_sink sink, void *user);

/* Start capture and write records to <output_prefix>.<pid>.jsonl. */
int maca_capture_start(const char *output_prefix);

/*
 * Stop capture. Stop submitting GPU work first. Returns 0 for a complete
 * capture, 1 when records were lost or an error was recorded, and -1 when no
 * capture is active.
 */
int maca_capture_stop(void);

/*
 * Open a named operation on the calling thread. Operations nest. Returns an
 * operation ID, or 0 when capture is not active.
 */
uint64_t maca_capture_push(const char *name);

/*
 * Attach a key/value pair to the innermost open operation of the calling
 * thread. Keys must start with "vllm." or "user."; at most 32 keys of up to
 * 128 bytes with values of up to 512 bytes are accepted per operation.
 */
int maca_capture_annotate(uint64_t operation_id, const char *key, const char *value);

/* Close the innermost open operation of the calling thread. */
int maca_capture_pop(uint64_t operation_id);

#ifdef __cplusplus
}
#endif
