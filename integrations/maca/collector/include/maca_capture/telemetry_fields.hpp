#pragma once

#include <ostream>

namespace maca_capture {

// Names for MCpti_ActivityMemoryKind. capture.cpp checks the enum values
// against the installed SDK at compile time.
inline const char* memoryKindName(unsigned kind) {
    static const char* const names[] = {
        "unknown", "pageable", "pinned", "device",
        "array", "managed", "device_static", "managed_static"};
    return kind < 8 ? names[kind] : "unrecognized";
}

// Append the MCpti_ActivityMemcpy5 fields to a JSON object under construction.
// graphNodeId is written as a string because it may exceed 2^53.
template <class Copy>
void appendMemcpyFields(std::ostream& out, const Copy& copy) {
    out << ",\"src_memory_kind\":" << unsigned(copy.srcKind)
        << ",\"src_memory_kind_name\":\"" << memoryKindName(copy.srcKind) << "\""
        << ",\"dst_memory_kind\":" << unsigned(copy.dstKind)
        << ",\"dst_memory_kind_name\":\"" << memoryKindName(copy.dstKind) << "\""
        << ",\"memcpy_flags\":" << unsigned(copy.flags)
        << ",\"runtime_correlation\":" << copy.runtimeCorrelationId
        << ",\"graph_node_id_exact\":\"" << copy.graphNodeId << "\""
        << ",\"graph_id\":" << copy.graphId
        << ",\"channel_id\":" << copy.channelID
        << ",\"channel_type\":" << unsigned(copy.channelType);
}

} // namespace maca_capture
