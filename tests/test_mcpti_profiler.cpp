// MCPTIProfiler tests. The MCPTI and runtime entry points are replaced by the
// stubs at the end of this file, so the SDK headers are needed but a GPU is not.
#include "tracesmith/capture/mcpti_profiler.hpp"
#include <gtest/gtest.h>
#include <cstdlib>
#include <set>

namespace {
MCpti_BuffersCallbackCompleteFunc complete = nullptr;
MCpti_Activity* next_record = nullptr;
size_t dropped = 0;
MCptiResult dropped_status = MCPTI_SUCCESS;
MCptiResult iterator_status = MCPTI_ERROR_MAX_LIMIT_REACHED;
MCptiResult flush_status = MCPTI_SUCCESS;
MCptiResult disable_status = MCPTI_SUCCESS;
bool runtime_enabled = false;
std::set<MCpti_ActivityKind> enabled;
MCcontext queried_context = nullptr;
uint32_t queried_stream = 0;

void deliver(MCpti_Activity* record = nullptr) {
    next_record = record;
    complete(reinterpret_cast<MCcontext>(0x1234), 17,
             static_cast<uint8_t*>(std::malloc(8)), 8, record ? 8 : 0);
}

class MCPTIBackendTest : public ::testing::Test {
protected:
    tracesmith::MCPTIProfiler profiler;
    void SetUp() override {
        dropped = 0;
        dropped_status = flush_status = disable_status = MCPTI_SUCCESS;
        runtime_enabled = false;
        iterator_status = MCPTI_ERROR_MAX_LIMIT_REACHED;
        enabled.clear();
        tracesmith::ProfilerConfig config;
        config.buffer_size = 8;
        ASSERT_TRUE(profiler.initialize(config));
        ASSERT_TRUE(profiler.startCapture());
    }
};

TEST_F(MCPTIBackendTest, EnablesConcurrentKernelActivity) {
    EXPECT_EQ(enabled.count(MCPTI_ACTIVITY_KIND_KERNEL), 0u);
    EXPECT_EQ(enabled.count(MCPTI_ACTIVITY_KIND_CONCURRENT_KERNEL), 1u);
}

TEST_F(MCPTIBackendTest, CountsDroppedRecordsAndResetsOnNextCapture) {
    dropped = 5;
    deliver();
    EXPECT_EQ(profiler.eventsDropped(), 5u);
    EXPECT_EQ(queried_context, reinterpret_cast<MCcontext>(0x1234));
    EXPECT_EQ(queried_stream, 17u);
    dropped = 3;
    deliver();
    deliver(); // the SDK counter was reset by the previous query
    EXPECT_EQ(profiler.eventsDropped(), 8u);
    EXPECT_TRUE(profiler.stopCapture());
    EXPECT_TRUE(profiler.startCapture());
    EXPECT_EQ(profiler.eventsDropped(), 0u);
}

TEST_F(MCPTIBackendTest, AddsQueueOverflowToDroppedRecords) {
    MCpti_ActivityMemcpy5 copy{};
    copy.kind = MCPTI_ACTIVITY_KIND_MEMCPY;
    copy.copyKind = MCPTI_ACTIVITY_MEMCPY_KIND_HTOD;
    copy.start = 1000;
    copy.end = 1500;
    copy.bytes = 4096;
    dropped = 7;
    for (int i = 0; i < 9; ++i) deliver(reinterpret_cast<MCpti_Activity*>(&copy));
    EXPECT_EQ(profiler.eventsDropped(), 8u);
    std::vector<tracesmith::TraceEvent> events;
    EXPECT_EQ(profiler.getEvents(events), 8u);
    ASSERT_EQ(events.size(), 8u);
    EXPECT_EQ(events[0].type, tracesmith::EventType::MemcpyH2D);
    EXPECT_EQ(events[0].timestamp, 1000u);
    EXPECT_EQ(events[0].duration, 500u);
    EXPECT_EQ(events[0].metadata.at("bytes"), "4096");
}

TEST_F(MCPTIBackendTest, StopFailsWhenDroppedRecordQueryFails) {
    dropped_status = MCPTI_ERROR_INVALID_PARAMETER;
    deliver();
    EXPECT_EQ(profiler.eventsDropped(), 0u);
    EXPECT_FALSE(profiler.stopCapture());
    EXPECT_TRUE(enabled.empty());
    dropped_status = MCPTI_SUCCESS;
    EXPECT_TRUE(profiler.startCapture());
    EXPECT_TRUE(profiler.stopCapture());
}

TEST_F(MCPTIBackendTest, StopFailsWhenRecordIterationFails) {
    iterator_status = MCPTI_ERROR_INVALID_PARAMETER;
    MCpti_ActivityMemcpy5 copy{};
    copy.kind = MCPTI_ACTIVITY_KIND_MEMCPY;
    deliver(reinterpret_cast<MCpti_Activity*>(&copy));
    EXPECT_FALSE(profiler.stopCapture());
}

TEST_F(MCPTIBackendTest, FlushFailureStillDisablesActivities) {
    flush_status = MCPTI_ERROR_INVALID_PARAMETER;
    EXPECT_FALSE(profiler.stopCapture());
    EXPECT_TRUE(enabled.empty());
    EXPECT_FALSE(runtime_enabled);
}

TEST_F(MCPTIBackendTest, DisableFailureStillDisablesCallbacks) {
    disable_status = MCPTI_ERROR_INVALID_PARAMETER;
    EXPECT_FALSE(profiler.stopCapture());
    EXPECT_TRUE(enabled.empty());
    EXPECT_FALSE(runtime_enabled);
}

TEST_F(MCPTIBackendTest, ReadsCurrentKernelAndMemsetRecords) {
    MCpti_ActivityKernel8 kernel{};
    kernel.kind = MCPTI_ACTIVITY_KIND_CONCURRENT_KERNEL;
    kernel.name = "vector_add";
    kernel.start = 1000;
    kernel.end = 1719;
    kernel.correlationId = 42;
    kernel.deviceId = 2;
    kernel.streamId = 17;
    kernel.gridX = 8;
    kernel.blockX = 256;
    kernel.registersPerThread = 32;
    deliver(reinterpret_cast<MCpti_Activity*>(&kernel));
    std::vector<tracesmith::TraceEvent> events;
    profiler.getEvents(events);
    ASSERT_EQ(events.size(), 2u);
    EXPECT_EQ(events[1].type, tracesmith::EventType::KernelComplete);
    EXPECT_EQ(events[1].timestamp, 1719u);
    EXPECT_EQ(events[1].duration, 719u);
    EXPECT_EQ(events[0].correlation_id, 42u);
    EXPECT_EQ(events[1].correlation_id, 42u);
    EXPECT_EQ(profiler.eventsDropped(), 0u);
    EXPECT_EQ(events[0].name, "vector_add");
    EXPECT_EQ(events[0].timestamp, 1000u);
    EXPECT_EQ(events[0].device_id, 2u);
    EXPECT_EQ(events[0].stream_id, 17u);
    EXPECT_EQ(events[0].metadata.at("registersPerThread"), "32");
    MCpti_ActivityMemset4 fill{};
    fill.kind = MCPTI_ACTIVITY_KIND_MEMSET;
    fill.start = 2000;
    fill.end = 2400;
    fill.bytes = 8192;
    fill.value = 7;
    deliver(reinterpret_cast<MCpti_Activity*>(&fill));
    events.clear();
    profiler.getEvents(events);
    ASSERT_EQ(events.size(), 1u);
    EXPECT_EQ(events[0].type, tracesmith::EventType::MemsetDevice);
    EXPECT_EQ(events[0].duration, 400u);
    EXPECT_EQ(events[0].metadata.at("bytes"), "8192");
    EXPECT_EQ(events[0].metadata.at("value"), "7");
}
} // namespace

extern "C" {
mcError_t mcInit(unsigned int) { return mcSuccess; }
mcError_t mcGetDeviceCount(int* n) { *n = 1; return mcSuccess; }
mcError_t mcDriverGetVersion(int* n) { *n = 0; return mcSuccess; }
mcError_t mcGetDeviceProperties(mcDeviceProp_t*, int) { return mcSuccess; }
const char* mcGetErrorString(mcError_t) { return "test failure"; }
MCptiResult MCPTIAPI mcptiGetResultString(MCptiResult, const char** s) {
    *s = "test failure"; return MCPTI_SUCCESS;
}
MCptiResult MCPTIAPI mcptiGetVersion(uint32_t* v) { *v = 0; return MCPTI_SUCCESS; }
MCptiResult MCPTIAPI mcptiSubscribe(MCpti_SubscriberHandle* s, MCpti_CallbackFunc, void*) {
    *s = reinterpret_cast<MCpti_SubscriberHandle>(1); return MCPTI_SUCCESS;
}
MCptiResult MCPTIAPI mcptiUnsubscribe(MCpti_SubscriberHandle) { return MCPTI_SUCCESS; }
MCptiResult MCPTIAPI mcptiEnableDomain(uint32_t enable, MCpti_SubscriberHandle, MCpti_CallbackDomain domain) {
    if (domain == MCPTI_CB_DOMAIN_RUNTIME_API) runtime_enabled = enable != 0;
    return MCPTI_SUCCESS;
}
MCptiResult MCPTIAPI mcptiActivityRegisterCallbacks(MCpti_BuffersCallbackRequestFunc,
                                                  MCpti_BuffersCallbackCompleteFunc cb) {
    complete = cb; return MCPTI_SUCCESS;
}
MCptiResult MCPTIAPI mcptiActivityEnable(MCpti_ActivityKind k) { enabled.insert(k); return MCPTI_SUCCESS; }
MCptiResult MCPTIAPI mcptiActivityDisable(MCpti_ActivityKind k) { enabled.erase(k); return disable_status; }
MCptiResult MCPTIAPI mcptiActivityFlushAll(uint32_t) { return flush_status; }
MCptiResult MCPTIAPI mcptiActivityGetNextRecord(uint8_t*, size_t valid_size, MCpti_Activity** r) {
    // The profiler must not ask for records from an empty buffer.
    if (!valid_size) return MCPTI_ERROR_INVALID_PARAMETER;
    if (!next_record) return iterator_status;
    *r = next_record; next_record = nullptr; return MCPTI_SUCCESS;
}
MCptiResult MCPTIAPI mcptiActivityGetNumDroppedRecords(MCcontext ctx, uint32_t stream, size_t* n) {
    queried_context = ctx; queried_stream = stream;
    *n = dropped; dropped = 0; return dropped_status;
}
} // extern "C"
