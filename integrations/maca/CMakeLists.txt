include(GNUInstallDirs)
find_package(Threads REQUIRED)

# The collector is a standalone LD_PRELOAD library that writes a JSONL capture.
# The Python tools in tools/metax validate that capture and export it to
# Perfetto (see maca_export.py); there is no C++ exporter.
if(TRACESMITH_BUILD_MACA_COLLECTOR)
    add_subdirectory(collector)
endif()

if(TRACESMITH_BUILD_MACA_TESTS)
    # No-SDK check of the collector's shared telemetry-field formatting.
    set(JSON_INCLUDE_DIR "" CACHE PATH "Directory containing nlohmann/json.hpp")
    find_path(MACA_JSON_INCLUDE nlohmann/json.hpp HINTS ${JSON_INCLUDE_DIR})
    if(NOT MACA_JSON_INCLUDE)
        message(FATAL_ERROR "Set JSON_INCLUDE_DIR to the nlohmann JSON include directory")
    endif()
    add_executable(maca-memcpy-fields-test collector/tests/memcpy_fields_test.cpp)
    target_compile_features(maca-memcpy-fields-test PRIVATE cxx_std_17)
    target_include_directories(maca-memcpy-fields-test PRIVATE collector/include)
    target_include_directories(maca-memcpy-fields-test SYSTEM PRIVATE ${MACA_JSON_INCLUDE})
    add_test(NAME maca_memcpy_fields COMMAND maca-memcpy-fields-test)
endif()
