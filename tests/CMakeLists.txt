# Unit tests
add_executable(tracesmith_tests
    test_ring_buffer.cpp
    test_sbt_format.cpp
    test_types.cpp
)

target_link_libraries(tracesmith_tests PRIVATE
    tracesmith-common
    tracesmith-format
    tracesmith-capture
    tracesmith-state
    tracesmith-replay
    GTest::gtest_main
)

# Add Perfetto SDK include path if enabled
if(TRACESMITH_USE_PERFETTO_SDK)
    target_link_libraries(tracesmith_tests PRIVATE perfetto_sdk)
endif()

include(GoogleTest)
gtest_discover_tests(tracesmith_tests)

# GDB RSP backend tests (Unix only)
if(TRACESMITH_BUILD_GDB AND UNIX)
    add_executable(tracesmith_gdb_tests
        test_gdb_rsp.cpp
        test_gpu_debug_engine.cpp
    )
    
    target_include_directories(tracesmith_gdb_tests PRIVATE
        ${googletest_SOURCE_DIR}/googletest/include
    )
    
    target_link_libraries(tracesmith_gdb_tests PRIVATE
        tracesmith-gdb
        gtest_main
        gtest
    )
    
    gtest_discover_tests(tracesmith_gdb_tests)
endif()

# Tracy integration tests
if(TRACESMITH_ENABLE_TRACY)
    add_executable(tracesmith_tracy_tests
        test_tracy_integration.cpp
    )
    
    target_link_libraries(tracesmith_tracy_tests PRIVATE
        tracesmith-common
        tracesmith-tracy
        GTest::gtest_main
    )
    
    gtest_discover_tests(tracesmith_tracy_tests)
endif()

# MCPTIProfiler tests with stubbed MCPTI entry points (needs SDK headers, no GPU)
if(TRACESMITH_ENABLE_MACA)
    add_executable(tracesmith_mcpti_tests
        test_mcpti_profiler.cpp
        ${PROJECT_SOURCE_DIR}/src/capture/mcpti_profiler.cpp
    )
    target_include_directories(tracesmith_mcpti_tests SYSTEM PRIVATE
        ${MACA_ROOT}/include ${MACA_ROOT}/include/mcr ${MACA_ROOT}/include/mcpti
    )
    target_compile_definitions(tracesmith_mcpti_tests PRIVATE TRACESMITH_ENABLE_MACA)
    target_link_libraries(tracesmith_mcpti_tests PRIVATE GTest::gtest_main)
    gtest_discover_tests(tracesmith_mcpti_tests)
endif()
