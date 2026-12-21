// MACA capture collector: subscribes to MCPTI in the current process and
// writes CPU API calls, GPU activity and user operation markers as JSON lines.
#include "maca_capture/capture.h"
#include "maca_capture/telemetry_fields.hpp"

#include <mcpti.h>

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <mutex>
#include <sstream>
#include <string>
#include <vector>

#include <dlfcn.h>
#include <fcntl.h>
#include <sys/syscall.h>
#include <unistd.h>

// memoryKindName() indexes a table by enum value.
static_assert(MCPTI_ACTIVITY_MEMORY_KIND_UNKNOWN == 0 &&
              MCPTI_ACTIVITY_MEMORY_KIND_PAGEABLE == 1 &&
              MCPTI_ACTIVITY_MEMORY_KIND_PINNED == 2 &&
              MCPTI_ACTIVITY_MEMORY_KIND_DEVICE == 3 &&
              MCPTI_ACTIVITY_MEMORY_KIND_ARRAY == 4 &&
              MCPTI_ACTIVITY_MEMORY_KIND_MANAGED == 5 &&
              MCPTI_ACTIVITY_MEMORY_KIND_DEVICE_STATIC == 6 &&
              MCPTI_ACTIVITY_MEMORY_KIND_MANAGED_STATIC == 7,
              "Update memoryKindName() for this SDK");

namespace {

const size_t kActivityBufferSize = 8 * 1024 * 1024;

enum class ApiMode { Full, Minimal, None };

struct State {
    ApiMode api_mode = ApiMode::Full;
    std::mutex mutex;            // output file and sink
    std::mutex lifecycle_mutex;  // start and stop
    std::mutex callback_mutex;   // accepting_callbacks and callbacks_in_flight
    std::condition_variable callbacks_drained;
    FILE* file = nullptr;
    maca_capture_sink sink = nullptr;
    void* sink_user = nullptr;
    std::atomic<pid_t> owner{0};
    std::atomic<bool> active{false};
    bool accepting_callbacks = false;
    size_t callbacks_in_flight = 0;
    MCpti_SubscriberHandle subscriber{};
    bool subscribed = false;
    std::vector<MCpti_ActivityKind> kinds;
    std::vector<std::string> keep_extra;  // extra minimal-mode name parts
    std::atomic<uint64_t> rows{0};
    std::atomic<uint64_t> omitted{0};
    std::atomic<uint64_t> errors{0};
    std::atomic<uint64_t> dropped{0};
    std::atomic<uint64_t> open_operations{0};
    std::atomic<uint64_t> open_apis{0};
    std::atomic<uint64_t> next_operation{1};
    uint64_t limit = 1000000;
};

// Never destroyed: MCPTI callbacks may still arrive during process exit.
State& state() {
    static auto* instance = new State;
    return *instance;
}

// Counts a callback as in flight for its lifetime. stopCapture() waits for all
// admitted callbacks before it closes the output, so a slow sink never sees a
// released user pointer. This uses its own mutex because the SDK may invoke
// callbacks from inside flush and unsubscribe.
class CallbackGuard {
public:
    CallbackGuard() {
        auto& s = state();
        // In a fork child the inherited mutexes may be held by threads that no
        // longer exist, so the child must not lock them.
        if (s.owner.load() != getpid()) {
            return;
        }
        std::lock_guard<std::mutex> lock(s.callback_mutex);
        if (s.accepting_callbacks) {
            ++s.callbacks_in_flight;
            admitted_ = true;
        }
    }

    ~CallbackGuard() {
        if (!admitted_) {
            return;
        }
        auto& s = state();
        std::lock_guard<std::mutex> lock(s.callback_mutex);
        if (--s.callbacks_in_flight == 0) {
            s.callbacks_drained.notify_all();
        }
    }

    explicit operator bool() const { return admitted_; }

private:
    bool admitted_ = false;
};

std::string quote(const char* text) {
    std::string out = "\"";
    if (text) {
        for (auto* c = reinterpret_cast<const unsigned char*>(text); *c; ++c) {
            switch (*c) {
                case '"':  out += "\\\""; break;
                case '\\': out += "\\\\"; break;
                case '\n': out += "\\n"; break;
                case '\r': out += "\\r"; break;
                case '\t': out += "\\t"; break;
                default:
                    if (*c < 32) {
                        char buffer[8];
                        std::snprintf(buffer, sizeof buffer, "\\u%04x", *c);
                        out += buffer;
                    } else {
                        out += static_cast<char>(*c);
                    }
            }
        }
    }
    return out + '"';
}

uint64_t now() {
    uint64_t timestamp = 0;
    if (mcptiGetTimestamp(&timestamp) != MCPTI_SUCCESS) {
        ++state().errors;
    }
    return timestamp;
}

long threadId() {
    return syscall(SYS_gettid);
}

bool active() {
    return state().owner == getpid() && state().active;
}

// Write one record. Records beyond the limit are counted as omitted; the
// metadata and quality records are forced through.
void emit(const std::string& row, bool force = false) {
    auto& s = state();
    if (s.owner != getpid()) {
        return;
    }
    std::lock_guard<std::mutex> lock(s.mutex);
    if (!s.file && !s.sink) {
        return;
    }
    if (!force && s.rows.fetch_add(1) >= s.limit) {
        ++s.omitted;
        return;
    }
    if (s.file && std::fprintf(s.file, "%s\n", row.c_str()) < 0) {
        ++s.errors;
    }
    if (s.sink) {
        try {
            if (s.sink(row.data(), row.size(), s.sink_user)) {
                ++s.errors;
            }
        } catch (...) {
            ++s.errors;
        }
    }
}

struct Operation {
    uint64_t id;
    uint64_t parent;
    uint64_t start;
    std::string name;
    std::map<std::string, std::string> fields;
};

struct ApiCall {
    unsigned domain;
    unsigned cbid;
    unsigned correlation;
    uint64_t start;
    uint64_t operation;
    std::string name;
};

struct ThreadState {
    bool in_callback = false;
    std::vector<Operation> operations;
    std::vector<ApiCall> apis;
};

// Never destroyed, for the same reason as State.
ThreadState& threadState() {
    thread_local auto* instance = new ThreadState;
    return *instance;
}

// API calls kept in minimal mode. The default set is the calls that submit or
// wait for GPU work; in vLLM workers these are issued by a single thread, which
// keeps the MCPTI concurrency defect (see enableSelectedCallbacks) out of
// reach. MACA_CAPTURE_API_KEEP adds more name parts, comma-separated, to
// recover other API spans for a workload known not to issue them concurrently.
bool selectedApi(const char* name) {
    if (!name) {
        return false;
    }
    for (const char* part : {"Launch", "Memcpy", "Memset", "Synchronize", "WaitEvent",
                             "EventRecord", "StreamWait", "StreamWrite"}) {
        if (std::strstr(name, part)) {
            return true;
        }
    }
    for (const auto& part : state().keep_extra) {
        if (std::strstr(name, part.c_str())) {
            return true;
        }
    }
    return false;
}

void apiCallback(void*, MCpti_CallbackDomain domain, MCpti_CallbackId cbid, const void* raw) {
    if (domain != MCPTI_CB_DOMAIN_RUNTIME_API && domain != MCPTI_CB_DOMAIN_DRIVER_API) {
        return;
    }
    auto& thread = threadState();
    if (thread.in_callback) {
        return;
    }
    const auto* data = static_cast<const MCpti_CallbackData*>(raw);

    // On exit, find the matching open call; index is one past it, 0 if none.
    auto index = thread.apis.size();
    if (data->callbackSite == MCPTI_API_EXIT) {
        while (index && !(thread.apis[index - 1].domain == unsigned(domain) &&
                          thread.apis[index - 1].cbid == unsigned(cbid) &&
                          thread.apis[index - 1].correlation == data->correlationId)) {
            --index;
        }
    }

    // Minimal mode only enables the selected calls, but filter by name as
    // well, before taking a lock or a timestamp. The name may be missing on
    // entry; such calls are kept and filtered on exit.
    if (state().api_mode == ApiMode::Minimal) {
        if (data->callbackSite == MCPTI_API_ENTER && data->functionName &&
            !selectedApi(data->functionName)) {
            return;
        }
        if (data->callbackSite == MCPTI_API_EXIT && !index && !selectedApi(data->functionName)) {
            return;
        }
    }

    CallbackGuard callback;
    if (!callback) {
        return;
    }
    thread.in_callback = true;
    try {
        if (data->callbackSite == MCPTI_API_ENTER) {
            thread.apis.push_back({unsigned(domain), unsigned(cbid), data->correlationId, now(),
                                   thread.operations.empty() ? 0 : thread.operations.back().id,
                                   data->functionName ? data->functionName : "unknown"});
            ++state().open_apis;
        } else if (data->callbackSite == MCPTI_API_EXIT) {
            if (!index) {
                ++state().errors;
            } else {
                auto call = thread.apis[index - 1];
                thread.apis.erase(thread.apis.begin() + index - 1);
                --state().open_apis;
                if (call.name == "unknown" && data->functionName) {
                    call.name = data->functionName;
                }
                if (state().api_mode != ApiMode::Minimal || selectedApi(call.name.c_str())) {
                    auto end = now();
                    std::ostringstream row;
                    row << "{\"type\":\"api\",\"tid\":" << threadId()
                        << ",\"domain\":" << unsigned(domain)
                        << ",\"cbid\":" << unsigned(cbid)
                        << ",\"context\":" << data->contextUid
                        << ",\"correlation\":" << data->correlationId
                        << ",\"operation\":\"" << call.operation << "\""
                        << ",\"name\":" << quote(call.name.c_str())
                        << ",\"start_ns\":\"" << call.start << "\""
                        << ",\"end_ns\":\"" << end << "\"}";
                    emit(row.str());
                }
            }
        }
    } catch (...) {
        ++state().errors;
    }
    thread.in_callback = false;
}

void bufferRequested(uint8_t** buffer, size_t* size, size_t* max_records) {
    CallbackGuard callback;
    *size = kActivityBufferSize;
    *buffer = static_cast<uint8_t*>(std::calloc(1, *size));
    *max_records = 0;
    if (!*buffer) {
        *size = 0;
        if (callback) {
            ++state().errors;
        }
    }
}

// Fields shared by kernel, memcpy and memset records. Leaves the object open.
template <class Activity>
void beginGpuRow(std::ostream& row, const char* role, const char* name, const Activity& activity,
                 uint64_t bytes, int copy_kind) {
    row << "{\"type\":\"gpu\",\"role\":" << quote(role)
        << ",\"name\":" << quote(name)
        << ",\"start_ns\":\"" << uint64_t(activity.start) << "\""
        << ",\"end_ns\":\"" << uint64_t(activity.end) << "\""
        << ",\"bytes_exact\":\"" << bytes << "\""
        << ",\"device\":" << unsigned(activity.deviceId)
        << ",\"context\":" << unsigned(activity.contextId)
        << ",\"stream\":" << unsigned(activity.streamId)
        << ",\"correlation\":" << unsigned(activity.correlationId)
        << ",\"copy_kind\":" << copy_kind;
}

void emitKernel(const MCpti_ActivityKernel8& kernel) {
    std::ostringstream row;
    beginGpuRow(row, "kernel", kernel.name, kernel, 0, -1);
    row << ",\"resources\":{\"source\":\"MCpti_ActivityKernel8\""
        << ",\"grid\":[" << kernel.gridX << ',' << kernel.gridY << ',' << kernel.gridZ << "]"
        << ",\"block\":[" << kernel.blockX << ',' << kernel.blockY << ',' << kernel.blockZ << "]"
        << ",\"registers_per_thread\":" << kernel.registersPerThread
        << ",\"static_shared_bytes\":" << kernel.staticSharedMemory
        << ",\"dynamic_shared_bytes\":" << kernel.dynamicSharedMemory
        << ",\"local_bytes_per_thread\":" << kernel.localMemoryPerThread << "}}";
    emit(row.str());
}

void emitMemcpy(const MCpti_ActivityMemcpy5& copy) {
    const char* direction = "unknown";
    switch (copy.copyKind) {
        case MCPTI_ACTIVITY_MEMCPY_KIND_HTOD: direction = "h2d"; break;
        case MCPTI_ACTIVITY_MEMCPY_KIND_DTOH: direction = "d2h"; break;
        case MCPTI_ACTIVITY_MEMCPY_KIND_DTOD: direction = "d2d"; break;
        default: break;
    }
    std::ostringstream row;
    beginGpuRow(row, "memcpy", "GPU memcpy", copy, copy.bytes, copy.copyKind);
    row << ",\"copy_direction\":" << quote(direction);
    maca_capture::appendMemcpyFields(row, copy);
    row << "}";
    emit(row.str());
}

void emitMemset(const MCpti_ActivityMemset4& fill) {
    std::ostringstream row;
    beginGpuRow(row, "memset", "GPU memset", fill, fill.bytes, -1);
    row << "}";
    emit(row.str());
}

void bufferCompleted(MCcontext context, uint32_t stream, uint8_t* buffer, size_t,
                     size_t valid_size) {
    CallbackGuard callback;
    if (!callback) {
        std::free(buffer);
        return;
    }
    try {
        MCpti_Activity* record = nullptr;
        while (valid_size) {
            auto status = mcptiActivityGetNextRecord(buffer, valid_size, &record);
            if (status == MCPTI_ERROR_MAX_LIMIT_REACHED) {
                break;
            }
            if (status != MCPTI_SUCCESS) {
                ++state().errors;
                break;
            }
            if (record->kind == MCPTI_ACTIVITY_KIND_CONCURRENT_KERNEL) {
                emitKernel(*reinterpret_cast<MCpti_ActivityKernel8*>(record));
            } else if (record->kind == MCPTI_ACTIVITY_KIND_MEMCPY) {
                emitMemcpy(*reinterpret_cast<MCpti_ActivityMemcpy5*>(record));
            } else if (record->kind == MCPTI_ACTIVITY_KIND_MEMSET) {
                emitMemset(*reinterpret_cast<MCpti_ActivityMemset4*>(record));
            }
        }
        // The SDK resets this counter on every query, so an empty buffer is
        // queried too.
        size_t lost = 0;
        if (mcptiActivityGetNumDroppedRecords(context, stream, &lost) != MCPTI_SUCCESS) {
            ++state().errors;
        }
        state().dropped += lost;
    } catch (...) {
        ++state().errors;
    }
    std::free(buffer);
}

// Synchronize every device the runtime reports, then restore the current
// device. Contexts created directly through the driver API are not covered.
bool synchronizeRuntimeDevices() {
    using Get = int (*)(int*);
    using Set = int (*)(int);
    using Sync = int (*)();
    auto count = reinterpret_cast<Get>(dlsym(RTLD_DEFAULT, "mcGetDeviceCount"));
    auto current = reinterpret_cast<Get>(dlsym(RTLD_DEFAULT, "mcGetDevice"));
    auto set = reinterpret_cast<Set>(dlsym(RTLD_DEFAULT, "mcSetDevice"));
    auto sync = reinterpret_cast<Sync>(dlsym(RTLD_DEFAULT, "mcDeviceSynchronize"));
    int devices = 0;
    int previous = 0;
    if (!count || !current || !set || !sync || count(&devices) || devices < 1 ||
        current(&previous)) {
        return false;
    }
    bool ok = true;
    for (int device = 0; device < devices; ++device) {
        if (set(device) || sync()) {
            ok = false;
        }
    }
    if (set(previous)) {
        ok = false;
    }
    return ok;
}

bool check(MCptiResult status) {
    if (status == MCPTI_SUCCESS) {
        return true;
    }
    ++state().errors;
    return false;
}

// Enable callbacks for the calls accepted by selectedApi(), one cbid at a time,
// and add their number to `enabled`.
//
// Workaround for an MCPTI defect seen with MACA SDK 3.8.2.6 and 3.9.1.6:
// delivering API callbacks from two or more threads at the same time crashes
// in mcpti::callback::handling, even when the callback is empty. A call that
// is not enabled is not delivered. Enabling the whole domain delivers frequent
// queries such as mcGetDevice from every thread of the process.
//
// Selected calls made by several threads at the same time can still crash.
bool enableSelectedCallbacks(MCpti_CallbackDomain domain, unsigned& enabled) {
    uint32_t count = 0;
    if (!check(mcptiGetCbidCntOfDomain(domain, &count))) {
        return false;
    }
    for (uint32_t cbid = 0; cbid <= count; ++cbid) {
        // Not every cbid in the range has a name.
        const char* name = nullptr;
        bool named = mcptiGetCallbackName(domain, cbid, &name) == MCPTI_SUCCESS;
        if (named && selectedApi(name)) {
            if (!check(mcptiEnableCallback(1, state().subscriber, domain,
                                           static_cast<MCpti_CallbackId>(cbid)))) {
                return false;
            }
            ++enabled;
        }
    }
    return true;
}

bool enableApiCallbacks() {
    auto& s = state();
    if (s.api_mode == ApiMode::Full) {
        return check(mcptiEnableDomain(1, s.subscriber, MCPTI_CB_DOMAIN_RUNTIME_API)) &&
               check(mcptiEnableDomain(1, s.subscriber, MCPTI_CB_DOMAIN_DRIVER_API));
    }
    unsigned enabled = 0;
    if (!enableSelectedCallbacks(MCPTI_CB_DOMAIN_RUNTIME_API, enabled) ||
        !enableSelectedCallbacks(MCPTI_CB_DOMAIN_DRIVER_API, enabled)) {
        return false;
    }
    if (!enabled) {
        ++s.errors;
        return false;
    }
    return true;
}

// Caller holds lifecycle_mutex.
int stopCapture() {
    auto& s = state();
    if (!active()) {
        if (!s.subscribed) {
            return -1;
        }
        // An earlier stop failed to unsubscribe. Retry that step only; the
        // capture stays reported as incomplete.
        if (mcptiUnsubscribe(s.subscriber) == MCPTI_SUCCESS) {
            s.subscribed = false;
        }
        return 1;
    }

    const char* shutdown = "flush_only_caller_must_synchronize";
    const char* sync = std::getenv("MACA_CAPTURE_SYNC_AT_STOP");
    if (sync && std::strcmp(sync, "1") == 0) {
        if (synchronizeRuntimeDevices()) {
            shutdown = "runtime_all_visible_devices_synchronized";
        } else {
            shutdown = "runtime_synchronization_failed";
            ++s.errors;
        }
    }

    check(mcptiActivityFlushAll(0));
    for (auto kind : s.kinds) {
        check(mcptiActivityDisable(kind));
    }
    s.kinds.clear();
    if (s.subscribed && check(mcptiUnsubscribe(s.subscriber))) {
        s.subscribed = false;
    }
    {
        std::unique_lock<std::mutex> lock(s.callback_mutex);
        s.accepting_callbacks = false;
        s.callbacks_drained.wait(lock, [&] { return s.callbacks_in_flight == 0; });
    }
    s.active = false;

    std::ostringstream row;
    row << "{\"type\":\"quality\",\"errors\":" << s.errors
        << ",\"dropped\":" << s.dropped
        << ",\"omitted\":" << s.omitted
        << ",\"open_operations\":" << s.open_operations
        << ",\"open_apis\":" << s.open_apis
        << ",\"shutdown\":" << quote(shutdown) << "}";
    emit(row.str(), true);

    std::lock_guard<std::mutex> lock(s.mutex);
    int close_status = s.file ? std::fclose(s.file) : 0;
    s.file = nullptr;
    s.sink = nullptr;
    s.sink_user = nullptr;
    bool complete = !close_status && !s.errors && !s.dropped && !s.omitted &&
                    !s.open_operations && !s.open_apis;
    return complete ? 0 : 1;
}

// Caller holds lifecycle_mutex and has claimed State::owner.
int startCapture(const char* prefix) {
    auto& s = state();
    if (s.file || (!prefix && !s.sink)) {
        return -1;
    }

    const char* api_mode = std::getenv("MACA_CAPTURE_API_MODE");
    if (!api_mode) {
        api_mode = "full";
    }
    if (std::strcmp(api_mode, "full") == 0) {
        s.api_mode = ApiMode::Full;
    } else if (std::strcmp(api_mode, "minimal") == 0) {
        s.api_mode = ApiMode::Minimal;
    } else if (std::strcmp(api_mode, "none") == 0) {
        s.api_mode = ApiMode::None;
    } else {
        return -1;
    }

    s.keep_extra.clear();
    if (const char* keep = std::getenv("MACA_CAPTURE_API_KEEP")) {
        const char* begin = keep;
        for (const char* p = keep;; ++p) {
            if (*p == ',' || *p == '\0') {
                if (p != begin) {
                    s.keep_extra.emplace_back(begin, p);
                }
                begin = p + 1;
                if (*p == '\0') {
                    break;
                }
            }
        }
    }

    if (const char* limit = std::getenv("MACA_CAPTURE_MAX_RECORDS")) {
        char* end = nullptr;
        auto value = std::strtoull(limit, &end, 10);
        if (!value || !end || *end) {
            return -1;
        }
        s.limit = value;
    }

    if (prefix) {
        std::string path =
            std::string(prefix) + '.' + std::to_string(s.owner.load()) + ".jsonl";
        int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0600);
        if (fd < 0) {
            return -1;
        }
        s.file = fdopen(fd, "w");
        if (!s.file) {
            close(fd);
            return -1;
        }
    }

    std::ostringstream row;
    row << "{\"type\":\"metadata\",\"schema\":\"maca.capture.v1\",\"pid\":" << s.owner.load()
        << ",\"api_mode\":" << quote(api_mode)
        << ",\"clock\":\"mcpti_timestamp_ns\",\"start_ns\":\"" << now() << "\""
        << ",\"boundary\":\"MACA runtime/driver after bridge\""
        << ",\"record_limit\":" << s.limit << "}";
    emit(row.str(), true);

    std::atexit([] { maca_capture_stop(); });
    s.active = true;
    {
        std::lock_guard<std::mutex> lock(s.callback_mutex);
        s.accepting_callbacks = true;
    }

    if (!dlopen("libmcruntime.so", RTLD_NOW | RTLD_GLOBAL)) {
        ++s.errors;
        stopCapture();
        return -1;
    }

    bool ok = true;
    if (s.api_mode != ApiMode::None) {
        ok = check(mcptiSubscribe(&s.subscriber, apiCallback, nullptr));
        s.subscribed = ok;
        if (ok) {
            ok = enableApiCallbacks();
        }
    }
    if (ok) {
        ok = check(mcptiActivityRegisterCallbacks(bufferRequested, bufferCompleted));
    }
    // CONCURRENT_KERNEL rather than KERNEL, which may serialize kernel launches.
    for (auto kind : {MCPTI_ACTIVITY_KIND_CONCURRENT_KERNEL, MCPTI_ACTIVITY_KIND_MEMCPY,
                      MCPTI_ACTIVITY_KIND_MEMSET}) {
        if (ok) {
            ok = check(mcptiActivityEnable(kind));
            if (ok) {
                s.kinds.push_back(kind);
            }
        }
    }
    if (!ok) {
        stopCapture();
        return -1;
    }
    return 0;
}

// The owner is claimed before any mutex is taken. A fork child then sees a
// foreign owner and returns without touching a lifecycle lock that the parent
// may have held at fork time.
bool claimOwner() {
    pid_t unclaimed = 0;
    return state().owner.compare_exchange_strong(unclaimed, getpid());
}

} // namespace

extern "C" int maca_capture_stop() {
    auto& s = state();
    if (s.owner != getpid()) {
        return -1;
    }
    std::lock_guard<std::mutex> lock(s.lifecycle_mutex);
    return stopCapture();
}

extern "C" int maca_capture_start(const char* prefix) {
    if (!prefix || !claimOwner()) {
        return -1;
    }
    auto& s = state();
    std::lock_guard<std::mutex> lock(s.lifecycle_mutex);
    return startCapture(prefix);
}

extern "C" int maca_capture_start_sink(maca_capture_sink sink, void* user) {
    if (!sink || !claimOwner()) {
        return -1;
    }
    auto& s = state();
    std::lock_guard<std::mutex> lock(s.lifecycle_mutex);
    s.sink = sink;
    s.sink_user = user;
    int status = startCapture(nullptr);
    if (status) {
        s.sink = nullptr;
        s.sink_user = nullptr;
    }
    return status;
}

extern "C" uint64_t maca_capture_push(const char* name) {
    CallbackGuard callback;
    if (!callback) {
        return 0;
    }
    try {
        auto& thread = threadState();
        auto id = state().next_operation++;
        thread.operations.push_back(
            {id, thread.operations.empty() ? 0 : thread.operations.back().id, now(),
             name ? name : "unnamed", {}});
        ++state().open_operations;
        return id;
    } catch (...) {
        ++state().errors;
        return 0;
    }
}

extern "C" int maca_capture_annotate(uint64_t id, const char* key, const char* value) {
    CallbackGuard callback;
    if (!callback) {
        return -1;
    }
    try {
        auto& thread = threadState();
        bool valid = !thread.operations.empty() && thread.operations.back().id == id && key &&
                     value && *key &&
                     (std::strncmp(key, "vllm.", 5) == 0 || std::strncmp(key, "user.", 5) == 0) &&
                     std::strlen(key) <= 128 && std::strlen(value) <= 512;
        if (!valid) {
            ++state().errors;
            return 1;
        }
        auto& fields = thread.operations.back().fields;
        if (fields.size() >= 32 && !fields.count(key)) {
            ++state().errors;
            return 1;
        }
        fields[key] = value;
        return 0;
    } catch (...) {
        ++state().errors;
        return 1;
    }
}

extern "C" int maca_capture_pop(uint64_t id) {
    CallbackGuard callback;
    if (!callback) {
        return -1;
    }
    try {
        auto& thread = threadState();
        if (thread.operations.empty() || thread.operations.back().id != id) {
            ++state().errors;
            return -1;
        }
        auto operation = thread.operations.back();
        thread.operations.pop_back();
        --state().open_operations;
        std::ostringstream row;
        row << "{\"type\":\"operation\",\"id\":\"" << operation.id << "\""
            << ",\"parent\":\"" << operation.parent << "\""
            << ",\"tid\":" << threadId()
            << ",\"name\":" << quote(operation.name.c_str())
            << ",\"start_ns\":\"" << operation.start << "\""
            << ",\"end_ns\":\"" << now() << "\"";
        for (const auto& field : operation.fields) {
            row << "," << quote(field.first.c_str()) << ":" << quote(field.second.c_str());
        }
        row << "}";
        emit(row.str());
        return 0;
    } catch (...) {
        ++state().errors;
        return -1;
    }
}

// With LD_PRELOAD, start capture at load time when MACA_CAPTURE_PREFIX is set.
// MACA_CAPTURE_EXECUTABLE limits this to one executable, so helper processes
// spawned by the workload do not start their own capture.
__attribute__((constructor)) static void autostart() {
    if (const char* expected = std::getenv("MACA_CAPTURE_EXECUTABLE")) {
        char executable[4096];
        auto length = readlink("/proc/self/exe", executable, sizeof(executable) - 1);
        if (length < 0) {
            return;
        }
        executable[length] = 0;
        if (std::strcmp(executable, expected)) {
            return;
        }
    }
    const char* prefix = std::getenv("MACA_CAPTURE_PREFIX");
    if (prefix && maca_capture_start(prefix)) {
        std::fprintf(stderr, "MACA capture initialization failed\n");
    }
}
