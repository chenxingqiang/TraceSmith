#pragma once
// Minimal MCPTI stand-in for collector lifecycle tests. Field layouts do not match the SDK.
#include <cstddef>
#include <cstdint>

using MCcontext = void*;
using MCptiResult = int;
using MCpti_CallbackId = unsigned;
using MCpti_CallbackDomain = unsigned;
using MCpti_SubscriberHandle = void*;
using MCpti_ActivityKind = unsigned;

constexpr int MCPTI_SUCCESS = 0, MCPTI_ERROR_MAX_LIMIT_REACHED = 2;
constexpr unsigned MCPTI_CB_DOMAIN_RUNTIME_API = 1, MCPTI_CB_DOMAIN_DRIVER_API = 2;
constexpr unsigned MCPTI_API_ENTER = 1, MCPTI_API_EXIT = 2;
constexpr unsigned MCPTI_ACTIVITY_KIND_CONCURRENT_KERNEL = 1,
                   MCPTI_ACTIVITY_KIND_MEMCPY = 2,
                   MCPTI_ACTIVITY_KIND_MEMSET = 3;
constexpr unsigned MCPTI_ACTIVITY_MEMCPY_KIND_HTOD = 1,
                   MCPTI_ACTIVITY_MEMCPY_KIND_DTOH = 2,
                   MCPTI_ACTIVITY_MEMCPY_KIND_DTOD = 3;

enum {
    MCPTI_ACTIVITY_MEMORY_KIND_UNKNOWN,
    MCPTI_ACTIVITY_MEMORY_KIND_PAGEABLE,
    MCPTI_ACTIVITY_MEMORY_KIND_PINNED,
    MCPTI_ACTIVITY_MEMORY_KIND_DEVICE,
    MCPTI_ACTIVITY_MEMORY_KIND_ARRAY,
    MCPTI_ACTIVITY_MEMORY_KIND_MANAGED,
    MCPTI_ACTIVITY_MEMORY_KIND_DEVICE_STATIC,
    MCPTI_ACTIVITY_MEMORY_KIND_MANAGED_STATIC
};

struct MCpti_CallbackData {
    unsigned callbackSite, correlationId, contextUid;
    const char* functionName;
};

struct MCpti_Activity {
    unsigned kind;
};

struct MCpti_ActivityKernel8 {
    unsigned kind;
    const char* name;
    uint64_t start, end;
    unsigned deviceId, contextId, streamId, correlationId,
             gridX, gridY, gridZ, blockX, blockY, blockZ,
             registersPerThread, staticSharedMemory, dynamicSharedMemory, localMemoryPerThread;
};

struct MCpti_ActivityMemcpy5 {
    unsigned kind;
    uint64_t start, end, bytes;
    unsigned deviceId, contextId, streamId, correlationId,
             copyKind, srcKind, dstKind, flags, runtimeCorrelationId;
    uint64_t graphNodeId;
    unsigned graphId, channelID, channelType;
};

struct MCpti_ActivityMemset4 {
    unsigned kind;
    uint64_t start, end, bytes;
    unsigned deviceId, contextId, streamId, correlationId;
};

using HostCallback = void (*)(void*, MCpti_CallbackDomain, MCpti_CallbackId, const void*);
using RequestCallback = void (*)(uint8_t**, size_t*, size_t*);
using CompleteCallback = void (*)(MCcontext, uint32_t, uint8_t*, size_t, size_t);

MCptiResult mcptiGetTimestamp(uint64_t*);
MCptiResult mcptiSubscribe(MCpti_SubscriberHandle*, HostCallback, void*);
MCptiResult mcptiUnsubscribe(MCpti_SubscriberHandle);
MCptiResult mcptiEnableDomain(int, MCpti_SubscriberHandle, MCpti_CallbackDomain);
MCptiResult mcptiEnableCallback(uint32_t, MCpti_SubscriberHandle, MCpti_CallbackDomain,
                                MCpti_CallbackId);
MCptiResult mcptiGetCbidCntOfDomain(MCpti_CallbackDomain, uint32_t*);
MCptiResult mcptiGetCallbackName(MCpti_CallbackDomain, uint32_t, const char**);
MCptiResult mcptiActivityRegisterCallbacks(RequestCallback, CompleteCallback);
MCptiResult mcptiActivityEnable(MCpti_ActivityKind);
MCptiResult mcptiActivityDisable(MCpti_ActivityKind);
MCptiResult mcptiActivityFlushAll(unsigned);
MCptiResult mcptiActivityGetNextRecord(uint8_t*, size_t, MCpti_Activity**);
MCptiResult mcptiActivityGetNumDroppedRecords(MCcontext, uint32_t, size_t*);
