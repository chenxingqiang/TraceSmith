#include "maca_capture/telemetry_fields.hpp"
#include <nlohmann/json.hpp>
#include <sstream>
#undef NDEBUG
#include <cassert>
#include <cstdint>

struct Copy {
    unsigned srcKind, dstKind, flags, runtimeCorrelationId;
    uint64_t graphNodeId;
    unsigned graphId, channelID, channelType;
};

int main() {
    Copy k{1, 3, 1, 99, 9007199254740993ULL, 4, 5, 6};
    std::ostringstream out;
    out << "{\"name\":\"copy\"";
    maca_capture::appendMemcpyFields(out, k);
    out << "}";

    auto x = nlohmann::json::parse(out.str());
    assert(x["src_memory_kind"] == 1);
    assert(x["src_memory_kind_name"] == "pageable");
    assert(x["dst_memory_kind_name"] == "device");
    assert(x["graph_node_id_exact"] == "9007199254740993");
    assert(x["runtime_correlation"] == 99);
    assert(x["channel_type"] == 6);

    for (unsigned i = 0; i <= 7; ++i)
        assert(std::string(maca_capture::memoryKindName(i)) != "unrecognized");
    assert(std::string(maca_capture::memoryKindName(255)) == "unrecognized");
}
