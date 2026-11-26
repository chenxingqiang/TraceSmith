// Collector lifecycle scenarios, one per command-line mode. Built against the
// MCPTI stand-in in mcpti.h; calloc, free and pthread_mutex_lock are wrapped at
// link time so a test can pause the collector at a chosen point.
#include "mcpti.h"
#include "maca_capture/capture.h"

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdlib>
#include <future>
#include <iostream>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <sys/wait.h>
#include <unistd.h>

using namespace std::chrono_literals;

namespace {

HostCallback host;
RequestCallback request;
CompleteCallback complete;
std::mutex mutex;
std::condition_variable changed;
std::vector<std::string> rows;

// Switches that make a stub fail or block, and flags the stubs set when reached.
bool fail_enable = false;
bool fail_unsubscribe = false;
bool block_record = false;
bool entered = false;
bool release_record = false;
bool block_allocation = false;
bool allocation_entered = false;
bool release_allocation = false;
bool pause_unsubscribe = false;
bool release_unsubscribe = false;
bool start_lock_entered = false;
bool release_start = false;
thread_local bool pause_start_lock = false;
thread_local bool track_stop_lock = false;
std::atomic<bool> second_stop_lock_entered{false};

std::atomic<unsigned> subscriptions{0};
std::atomic<unsigned> domains{0};
std::vector<std::string> enabled_callbacks;
std::atomic<unsigned> unsubscribes{0};
std::atomic<unsigned> record_reads{0};
std::atomic<unsigned> freed_buffers{0};
std::atomic<void*> allocated_buffer{nullptr};

MCpti_ActivityKernel8 kernel{MCPTI_ACTIVITY_KIND_CONCURRENT_KERNEL, "test_kernel", 100, 200,
                             0, 1, 2, 3, 1, 1, 1, 32, 1, 1, 8, 0, 0, 0};

void require(bool result, const char* message) {
    if (!result) throw std::runtime_error(message);
}

int sink(const char* data, size_t size, void*) {
    std::lock_guard<std::mutex> lock(mutex);
    rows.emplace_back(data, size);
    return 0;
}

void deliver() {
    uint8_t* b = nullptr;
    size_t size = 0, max = 0;
    request(&b, &size, &max);
    complete(nullptr, 0, b, size, 1);
}

} // namespace

extern "C" void* __real_calloc(size_t, size_t);
extern "C" void __real_free(void*);
extern "C" int __real_pthread_mutex_lock(pthread_mutex_t*);

extern "C" void* __wrap_calloc(size_t count, size_t size) {
    if (count * size == 8 * 1024 * 1024) {
        std::unique_lock<std::mutex> lock(mutex);
        if (block_allocation) {
            allocation_entered = true;
            changed.notify_all();
            changed.wait(lock, [] { return release_allocation; });
            return nullptr;
        }
        void* buffer = __real_calloc(count, size);
        allocated_buffer = buffer;
        return buffer;
    }
    return __real_calloc(count, size);
}

extern "C" void __wrap_free(void* buffer) {
    if (buffer && buffer == allocated_buffer.load()) ++freed_buffers;
    __real_free(buffer);
}

extern "C" int __wrap_pthread_mutex_lock(pthread_mutex_t* target) {
    if (track_stop_lock) {
        track_stop_lock = false;
        second_stop_lock_entered = true;
        changed.notify_all();
    }
    bool pause = pause_start_lock;
    pause_start_lock = false;
    int rc = __real_pthread_mutex_lock(target);
    if (pause) {
        std::unique_lock<std::mutex> lock(mutex);
        start_lock_entered = true;
        changed.notify_all();
        changed.wait(lock, [] { return release_start; });
    }
    return rc;
}

MCptiResult mcptiGetTimestamp(uint64_t* t) {
    static std::atomic<uint64_t> n{1};
    *t = n++;
    return 0;
}

MCptiResult mcptiSubscribe(MCpti_SubscriberHandle* s, HostCallback cb, void*) {
    ++subscriptions;
    *s = reinterpret_cast<void*>(1);
    host = cb;
    return 0;
}

MCptiResult mcptiUnsubscribe(MCpti_SubscriberHandle) {
    ++unsubscribes;
    changed.notify_all();
    std::unique_lock<std::mutex> lock(mutex);
    if (pause_unsubscribe) changed.wait(lock, [] { return release_unsubscribe; });
    return fail_unsubscribe ? 1 : 0;
}

MCptiResult mcptiEnableDomain(int, MCpti_SubscriberHandle, MCpti_CallbackDomain) {
    ++domains;
    return 0;
}

// Each domain has three callbacks; cbid 0 has no name.
const char* const callback_names[] = {nullptr, "mcGetDevice", "mcGraphLaunch", "mcMemcpyAsync"};

MCptiResult mcptiGetCbidCntOfDomain(MCpti_CallbackDomain, uint32_t* count) {
    *count = 3;
    return 0;
}

MCptiResult mcptiGetCallbackName(MCpti_CallbackDomain, uint32_t cbid, const char** name) {
    if (cbid == 0 || cbid > 3) {
        return 1;
    }
    *name = callback_names[cbid];
    return 0;
}

MCptiResult mcptiEnableCallback(uint32_t, MCpti_SubscriberHandle, MCpti_CallbackDomain,
                                MCpti_CallbackId cbid) {
    enabled_callbacks.push_back(callback_names[cbid]);
    return 0;
}

MCptiResult mcptiActivityRegisterCallbacks(RequestCallback r, CompleteCallback c) {
    request = r;
    complete = c;
    return 0;
}

MCptiResult mcptiActivityEnable(MCpti_ActivityKind) {
    return fail_enable ? 1 : 0;
}

MCptiResult mcptiActivityDisable(MCpti_ActivityKind) {
    return 0;
}

MCptiResult mcptiActivityFlushAll(unsigned) {
    return 0;
}

MCptiResult mcptiActivityGetNumDroppedRecords(MCcontext, uint32_t, size_t* n) {
    *n = 0;
    return 0;
}

MCptiResult mcptiActivityGetNextRecord(uint8_t* b, size_t, MCpti_Activity** record) {
    ++record_reads;
    if (*b) return MCPTI_ERROR_MAX_LIMIT_REACHED;
    *b = 1;
    std::unique_lock<std::mutex> lock(mutex);
    if (block_record) {
        entered = true;
        changed.notify_all();
        changed.wait(lock, [] { return release_record; });
    }
    *record = reinterpret_cast<MCpti_Activity*>(&kernel);
    return 0;
}

int main(int argc, char** argv) {
    try {
        require(argc == 2, "mode required");
        std::string mode = argv[1];
        unsetenv("MACA_CAPTURE_SYNC_AT_STOP");
        unsetenv("MACA_CAPTURE_API_MODE");

        if (mode.rfind("api_", 0) == 0) {
            std::string api_mode = mode.substr(4);
            setenv("MACA_CAPTURE_API_MODE", api_mode.c_str(), 1);
            int rc = maca_capture_start_sink(sink, nullptr);
            if (api_mode == "invalid") {
                require(rc == -1 && rows.empty() && subscriptions == 0,
                        "invalid mode had side effects");
                return 0;
            }
            require(rc == 0, "start failed");
            require(subscriptions == (api_mode == "none" ? 0u : 1u), "wrong subscription count");
            // Full mode enables both domains. Minimal mode enables the two
            // selected calls of each domain one by one and skips mcGetDevice.
            require(domains == (api_mode == "full" ? 2u : 0u), "wrong domain count");
            require(enabled_callbacks.size() == (api_mode == "minimal" ? 4u : 0u),
                    "wrong callback count");
            for (const auto& name : enabled_callbacks) {
                require(name != "mcGetDevice", "unselected callback enabled");
            }
            require(rows[0].find("\"api_mode\":\"" + api_mode + "\"") != std::string::npos,
                    "missing mode metadata");
            auto op = maca_capture_push("test marker");
            require(op != 0, "marker lost");
            if (host) {
                for (const char* name :
                     {"mcGetDevice", "mcGraphLaunch", "mcMemcpyAsync", "mcEventSynchronize"}) {
                    MCpti_CallbackData d{MCPTI_API_ENTER, 3, 1, name};
                    host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 1, &d);
                    d.callbackSite = MCPTI_API_EXIT;
                    d.functionName = nullptr;
                    host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 1, &d);
                }
            }
            if (host && api_mode == "minimal") {
                MCpti_CallbackData d{MCPTI_API_ENTER, 4, 1, nullptr};
                host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 2, &d);
                d.callbackSite = MCPTI_API_EXIT;
                d.functionName = "mcGraphLaunch";
                host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 2, &d);
                d = {MCPTI_API_ENTER, 5, 1, nullptr};
                host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 2, &d);
                d.callbackSite = MCPTI_API_EXIT;
                d.functionName = "mcGetDevice";
                host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 2, &d);
                d = {MCPTI_API_ENTER, 6, 1, nullptr};
                host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 2, &d);
                d.callbackSite = MCPTI_API_EXIT;
                host(nullptr, MCPTI_CB_DOMAIN_RUNTIME_API, 2, &d);
            }
            require(maca_capture_pop(op) == 0, "marker stop failed");
            deliver();
            require(maca_capture_stop() == 0, "stop failed");
            unsigned apis = 0, gpus = 0, ops = 0;
            for (const auto& row : rows) {
                apis += row.find("\"type\":\"api\"") != std::string::npos;
                gpus += row.find("test_kernel") != std::string::npos;
                ops += row.find("test marker") != std::string::npos;
            }
            require(apis == (api_mode == "none" ? 0u : 4u), "wrong API count");
            require(gpus == 1 && ops == 1, "GPU/marker loss");
            return 0;
        }

        if (mode == "fork_start") {
            auto starting = std::async(std::launch::async, [] {
                pause_start_lock = true;
                return maca_capture_start_sink(sink, nullptr);
            });
            {
                std::unique_lock<std::mutex> lock(mutex);
                require(changed.wait_for(lock, 2s, [] { return start_lock_entered; }),
                        "start lock not reached");
            }
            pid_t child = fork();
            require(child >= 0, "fork failed");
            if (child == 0) {
                alarm(2);
                _exit(maca_capture_start_sink(sink, nullptr) == -1 ? 0 : 1);
            }
            int status = 0;
            waitpid(child, &status, 0);
            {
                std::lock_guard<std::mutex> lock(mutex);
                release_start = true;
            }
            changed.notify_all();
            require(starting.get() == 0, "parent start failed");
            require(maca_capture_stop() == 0, "parent stop failed");
            require(WIFEXITED(status) && WEXITSTATUS(status) == 0,
                    "fork child blocked on inherited lifecycle lock");
            return 0;
        }

        if (mode == "annotations") {
            require(maca_capture_start_sink(sink, nullptr) == 0, "start failed");
            auto op = maca_capture_push("metadata budget");
            require(op != 0, "push failed");
            std::string field;
            while (std::getline(std::cin, field)) {
                auto split = field.find('\t');
                require(split != std::string::npos, "invalid field");
                require(maca_capture_annotate(op, field.substr(0, split).c_str(),
                                              field.substr(split + 1).c_str()) == 0,
                        "annotation budget exceeded");
            }
            require(maca_capture_pop(op) == 0, "pop failed");
            require(maca_capture_stop() == 0, "stop failed");
            return 0;
        }

        fail_enable = mode == "init_failure" || mode == "unsubscribe_failure";
        fail_unsubscribe = mode == "unsubscribe_failure";
        int start = maca_capture_start_sink(sink, nullptr);
        if (fail_enable) {
            require(start != 0, "failed initialization accepted");
            require(unsubscribes == 1, "failed initialization not unsubscribed");
            auto count = rows.size();
            deliver();
            require(rows.size() == count, "late callback reached failed sink");
            if (fail_unsubscribe) {
                fail_unsubscribe = false;
                require(maca_capture_stop() == 1, "failed capture cleanup must remain degraded");
                require(unsubscribes == 2, "unsubscribe was not retried");
                require(rows.size() == count, "cleanup retry wrote a second terminal quality");
            }
            return 0;
        }
        require(start == 0, "start failed");

        if (mode == "request_drain") {
            block_allocation = true;
            std::thread producer([] {
                uint8_t* b = nullptr;
                size_t size = 0, max = 0;
                request(&b, &size, &max);
            });
            {
                std::unique_lock<std::mutex> lock(mutex);
                require(changed.wait_for(lock, 2s, [] { return allocation_entered; }),
                        "allocation not entered");
            }
            auto stopping = std::async(std::launch::async, [] { return maca_capture_stop(); });
            {
                std::unique_lock<std::mutex> lock(mutex);
                require(changed.wait_for(lock, 2s, [] { return unsubscribes.load() != 0; }),
                        "stop did not enter teardown");
            }
            bool blocked = stopping.wait_for(200ms) == std::future_status::timeout;
            {
                std::lock_guard<std::mutex> lock(mutex);
                release_allocation = true;
            }
            changed.notify_all();
            producer.join();
            require(stopping.get() == 1, "allocation failure must reject capture");
            require(blocked, "stop did not drain the admitted buffer request");
            require(rows.back().find("\"errors\":1") != std::string::npos,
                    "terminal quality missed allocation failure");
            return 0;
        }

        if (mode == "drain") {
            block_record = true;
            std::thread producer(deliver);
            {
                std::unique_lock<std::mutex> lock(mutex);
                require(changed.wait_for(lock, 2s, [] { return entered; }),
                        "record callback not entered");
            }
            auto stopping = std::async(std::launch::async, [] { return maca_capture_stop(); });
            {
                std::unique_lock<std::mutex> lock(mutex);
                require(changed.wait_for(lock, 2s, [] { return unsubscribes.load() != 0; }),
                        "stop did not enter teardown");
            }
            bool blocked = stopping.wait_for(200ms) == std::future_status::timeout;
            {
                std::lock_guard<std::mutex> lock(mutex);
                release_record = true;
            }
            changed.notify_all();
            producer.join();
            require(stopping.get() == 0, "stop failed");
            require(blocked, "stop returned while an admitted callback was still running");
            require(rows.size() == 3, "admitted GPU record was lost");
            require(rows[1].find("test_kernel") != std::string::npos,
                    "GPU record did not precede quality");
        } else if (mode == "concurrent_stop") {
            pause_unsubscribe = true;
            auto first = std::async(std::launch::async, [] { return maca_capture_stop(); });
            {
                std::unique_lock<std::mutex> lock(mutex);
                require(changed.wait_for(lock, 2s, [] { return unsubscribes.load() != 0; }),
                        "unsubscribe not reached");
            }
            auto second = std::async(std::launch::async, [] {
                track_stop_lock = true;
                return maca_capture_stop();
            });
            {
                std::unique_lock<std::mutex> lock(mutex);
                require(changed.wait_for(lock, 2s, [] { return second_stop_lock_entered.load(); }),
                        "second stop did not enter lifecycle");
                release_unsubscribe = true;
            }
            changed.notify_all();
            int a = first.get(), b = second.get();
            require(a == 0 && b == -1, "stop must succeed once and reject the second caller");
            require(unsubscribes == 1, "double unsubscribe");
        } else if (mode == "late_callback") {
            require(maca_capture_stop() == 0, "stop failed");
            auto count = rows.size();
            auto reads = record_reads.load();
            deliver();
            require(rows.size() == count, "late callback reached stopped sink");
            require(record_reads == reads, "late buffer was decoded after stop");
            require(freed_buffers == 1, "late activity buffer leaked");
        } else {
            throw std::runtime_error("unknown mode");
        }

        require(rows.back().find("\"type\":\"quality\"") != std::string::npos,
                "quality is not terminal");
        require(rows.back().find("\"errors\":0") != std::string::npos, "unexpected errors");
        require(maca_capture_start_sink(sink, nullptr) == -1, "second window accepted");
        std::cout << mode << " passed\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
