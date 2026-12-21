# The collector links against MCPTI and must be built with the MACA SDK that
# the profiled application uses.
set(MACA_ROOT /opt/maca CACHE PATH "MACA SDK installation directory")
find_library(MCPTI_LIBRARY mcpti PATHS ${MACA_ROOT}/lib NO_DEFAULT_PATH)
if(NOT MCPTI_LIBRARY)
    message(FATAL_ERROR "MCPTI library not found; set MACA_ROOT to the MACA SDK root")
endif()

add_library(maca-capture SHARED src/capture.cpp)
target_compile_features(maca-capture PRIVATE cxx_std_17)
target_include_directories(maca-capture PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
    $<INSTALL_INTERFACE:${CMAKE_INSTALL_INCLUDEDIR}>
)
target_include_directories(maca-capture SYSTEM PRIVATE
    ${MACA_ROOT}/include
    ${MACA_ROOT}/include/mcr
    ${MACA_ROOT}/include/common
    ${MACA_ROOT}/include/mcpti
)
target_link_libraries(maca-capture PRIVATE ${MCPTI_LIBRARY} Threads::Threads ${CMAKE_DL_LIBS})
set_target_properties(maca-capture PROPERTIES BUILD_RPATH "${MACA_ROOT}/lib")

install(TARGETS maca-capture LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR})
install(DIRECTORY include/ DESTINATION ${CMAKE_INSTALL_INCLUDEDIR})
