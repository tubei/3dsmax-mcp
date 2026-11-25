#include "mcp_bridge/native_handlers.h"
#include "mcp_bridge/core_bridge.h"
#include "mcp_bridge/handler_helpers.h"
#include "mcp_bridge/spatial_snapshot.h"

#include <hold.h>
#include <istdplug.h>
#include <units.h>

#include <deque>
#include <set>

using namespace HandlerHelpers;

namespace {

constexpr size_t kMaxOperations = 128;
constexpr size_t kMaxQueryNodes = 500;
constexpr size_t kMaxReceipts = 256;
const Class_ID kBoxClass(BOXOBJ_CLASS_ID, 0);
constexpr ParamID kBoxDimensions[] = {BOXOBJ_WIDTH, BOXOBJ_LENGTH, BOXOBJ_HEIGHT};

struct BoxEdit {
    INode* target = nullptr;
    std::wstring name;
    std::optional<Point3> size;
    std::optional<Point3> position;
};

struct Receipt {
    unsigned long long epoch;
    std::string id;
    json operations;
    json result;
};

// The Max main thread owns this journal. It survives a browser or HTTP
// service reconnect. A Max restart or native core reload can lose receipts.
std::deque<Receipt> receipts;

[[noreturn]] void Fail(const char* code, const char* message) {
    throw std::runtime_error(StructuredErrorPayload(code, message));
}

const std::string& InstanceToken() {
    static const std::string token = [] {
        FILETIME created{}, exited{}, kernel{}, user{};
        if (!GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user)) {
            Fail("INSTANCE_UNAVAILABLE", "Cannot identify this 3ds Max process.");
        }
        const auto ticks = (static_cast<unsigned long long>(created.dwHighDateTime) << 32)
            | created.dwLowDateTime;
        return std::to_string(ticks);
    }();
    return token;
}

void CheckEpoch(unsigned long long epoch) {
    if (epoch != McpHost::SceneJournal::Epoch()) {
        Fail("STALE_SCENE", "The bound scene has been replaced. Select the scene again.");
    }
}

json SceneIdentity(Interface* ip, unsigned long long epoch) {
    const std::string name = WideToUtf8(ip->GetCurFileName().data());
    return {
        {"process_id", GetCurrentProcessId()},
        {"instance_token", InstanceToken()},
        {"scene_epoch", epoch},
        {"scene_name", name.empty() ? "Untitled" : name},
    };
}

IParamBlock2* BoxParams(Object* object) {
    if (!object || object->SuperClassID() != GEOMOBJECT_CLASS_ID || object->ClassID() != kBoxClass) return nullptr;
    return object->GetParamBlockByID(BOXOBJ_PARAMBLOCK_ID);
}

json PointMm(const Point3& value, double mmPerUnit) {
    return {value.x * mmPerUnit, value.y * mmPerUnit, value.z * mmPerUnit};
}

json DescribeNode(INode* node, TimeValue time, double mmPerUnit) {
    const Box3 bounds = SpatialSnapshot::WorldBoundingBox(node, time);
    json result = {
        {"handle", NodeHandle(node)},
        {"name", WideToUtf8(node->GetName())},
        {"size_mm", PointMm(bounds.Max() - bounds.Min(), mmPerUnit)},
        {"position_mm", PointMm(SpatialSnapshot::BottomCenter(bounds), mmPerUnit)},
        {"bbox_mm", {{"min", PointMm(bounds.Min(), mmPerUnit)}, {"max", PointMm(bounds.Max(), mmPerUnit)}}},
    };
    if (auto* pb = BoxParams(node->GetObjectRef())) {
        result["box_size_mm"] = PointMm(
            Point3(pb->GetFloat(kBoxDimensions[0], time), pb->GetFloat(kBoxDimensions[1], time),
                   pb->GetFloat(kBoxDimensions[2], time)), mmPerUnit);
    }
    return result;
}

Point3 ReadVector(const json& values, double mmPerUnit, bool size) {
    if (values.type() != json::value_t::array || values.size() != 3) {
        Fail("BAD_PARAM", "Expected an array of three numbers in millimeters.");
    }
    Point3 value;
    for (int i = 0; i < 3; ++i) {
        if (!values[i].is_number()) Fail("BAD_PARAM", "Expected a numeric vector component.");
        const double units = values[i].get<double>() / mmPerUnit;
        if (!std::isfinite(units) || std::abs(units) > 1e9 || (size && units < 1e-6)) {
            Fail("BAD_PARAM", "A vector component is outside the supported scene unit range.");
        }
        value[i] = static_cast<float>(units);
    }
    return value;
}

bool PositionMatches(const Point3& actual, const Point3& expected) {
    for (int i = 0; i < 3; ++i) {
        const float tolerance = std::max(1e-5f, 2e-6f * std::abs(expected[i]));
        if (!std::isfinite(actual[i]) || std::abs(actual[i] - expected[i]) > tolerance) return false;
    }
    return true;
}

std::vector<BoxEdit> Plan(Interface* ip, const json& operations, double mmPerUnit) {
    if (operations.type() != json::value_t::array || operations.empty() ||
        operations.size() > kMaxOperations) {
        Fail("BAD_PARAM", "Provide between 1 and 128 operations.");
    }
    std::vector<INode*> allNodes;
    CollectNodes(ip->GetRootNode(), allNodes);
    std::unordered_map<Object*, size_t> boxUsers;
    for (auto* node : allNodes) {
        if (auto* ref = node->GetObjectRef()) ++boxUsers[ref->FindBaseObject()];
    }

    std::vector<BoxEdit> plan;
    plan.reserve(operations.size());
    std::set<unsigned long long> updated;
    for (const auto& operation : operations) {
        if (!operation.is_object()) Fail("BAD_PARAM", "Each operation must be an object.");
        BoxEdit edit;
        const auto kind = operation.value("op", "");
        if (operation.contains("size_mm")) edit.size = ReadVector(operation["size_mm"], mmPerUnit, true);
        if (operation.contains("position_mm")) edit.position = ReadVector(operation["position_mm"], mmPerUnit, false);
        if (kind == "create_box") {
            const auto name = operation.value("name", "");
            if (name.empty() || name.size() > 128 || name.find('\0') != std::string::npos ||
                !edit.size || !edit.position) {
                Fail("BAD_PARAM", "create_box requires a name, size_mm, and position_mm.");
            }
            edit.name = Utf8ToWide(name);
        } else if (kind == "update_box") {
            const auto handle = PayloadHandleValue(operation);
            edit.target = FindNodeByHandle(handle);
            if (!edit.target || !BoxParams(edit.target->GetObjectRef())) {
                Fail("INVALID_BOX", "update_box requires the handle of a built-in Box without modifiers.");
            }
            if (!updated.insert(handle).second || (!edit.size && !edit.position)) {
                Fail("BAD_PARAM", "Update each Box once and specify its size or position.");
            }
            if (edit.size && boxUsers.at(edit.target->GetObjectRef()) != 1) {
                Fail("INVALID_BOX", "Make the Box unique before resizing it.");
            }
            if (edit.position && edit.target->NumberOfChildren()) {
                Fail("INVALID_BOX", "Moving a Box with children would move other nodes.");
            }
        } else {
            Fail("BAD_PARAM", "Expected create_box or update_box.");
        }
        plan.push_back(std::move(edit));
    }
    return plan;
}

class EditHold {
public:
    EditHold() {
        if (theHold.Holding() || theHold.IsSuspended() || theHold.RestoreOrRedoing()) {
            Fail("TRANSACTION_BUSY", "3ds Max's undo system is busy with another operation.");
        }
        theHold.Begin();
        if (!theHold.Holding()) Fail("TRANSACTION_BUSY", "3ds Max could not start an undo hold.");
        SuspendAnimate();
    }
    ~EditHold() {
        if (active_) {
            try { theHold.Cancel(); } catch (...) {}
        }
        ResumeAnimate();
    }
    void Accept() {
        MSTR label(L"Web MCP Box Edits");
        theHold.Accept(label);
        active_ = false;
    }
    void Cancel() {
        theHold.Cancel();
        active_ = false;
    }

private:
    bool active_ = true;
};

INode* ApplyBox(Interface* ip, TimeValue time, const BoxEdit& edit) {
    auto* node = edit.target;
    if (!node) {
        auto* object = static_cast<Object*>(ip->CreateInstance(GEOMOBJECT_CLASS_ID, kBoxClass));
        if (!object) Fail("CREATE_FAILED", "Could not create a Box object.");
        node = ip->CreateObjectNode(object);
        if (!node) {
            object->DeleteThis();
            Fail("CREATE_FAILED", "Could not create the Box node.");
        }
        node->SetName(edit.name.c_str());
    }
    auto* object = node->GetObjectRef();
    auto* pb = BoxParams(object);
    if (!pb) Fail("INVALID_BOX", "Box dimensions are unavailable.");
    if (edit.size) {
        Point3 actual;
        for (int i = 0; i < 3; ++i) {
            if (!pb->SetValue(kBoxDimensions[i], time, (*edit.size)[i])) {
                Fail("EDIT_REJECTED", "The Box rejected a dimension.");
            }
            actual[i] = pb->GetFloat(kBoxDimensions[i], time);
        }
        if (!PositionMatches(actual, *edit.size)) {
            Fail("EDIT_REJECTED", "The Box dimensions do not match the requested dimensions.");
        }
        object->NotifyDependents(FOREVER, PART_ALL, REFMSG_CHANGE);
    }
    if (edit.position) {
        SpatialSnapshot::ApplyPosMode(node, time, *edit.position, true, SpatialSnapshot::PosMode::Ground);
        const Point3 actual = SpatialSnapshot::BottomCenter(SpatialSnapshot::WorldBoundingBox(node, time));
        if (!PositionMatches(actual, *edit.position)) {
            Fail("EDIT_REJECTED", "The Box position does not match the requested position.");
        }
    }
    return node;
}

std::string OperationId(const json& request) {
    const auto id = request.value("operation_id", "");
    if (id.empty() || id.size() > 128) Fail("BAD_PARAM", "operation_id must contain 1 to 128 bytes.");
    return id;
}

const Receipt* FindReceipt(unsigned long long epoch, const std::string& id) {
    const auto found = std::find_if(receipts.rbegin(), receipts.rend(), [&](const Receipt& receipt) {
        return receipt.epoch == epoch && receipt.id == id;
    });
    return found == receipts.rend() ? nullptr : &*found;
}

std::string Apply(Interface* ip, unsigned long long epoch, const json& request,
                  double mmPerUnit, bool& definitelyRejected) {
    const auto id = OperationId(request);
    const auto& operations = request.at("operations");
    if (auto* receipt = FindReceipt(epoch, id)) {
        if (receipt->operations != operations) {
            Fail("OPERATION_CONFLICT", "This operation ID was already committed with different edits.");
        }
        definitelyRejected = false;
        return receipt->result.dump();
    }

    const auto plan = Plan(ip, operations, mmPerUnit);
    const TimeValue time = ip->GetTime();
    Receipt receipt{epoch, id, operations, json::object()};
    CheckEpoch(epoch);
    EditHold hold;
    definitelyRejected = false;
    std::string serialized;
    try {
        auto& result = receipt.result;
        result = {{"operation_id", id}, {"scene_epoch", epoch},
                  {"handles", json::array()}, {"nodes", json::array()}};
        std::vector<INode*> nodes;
        for (const auto& edit : plan) nodes.push_back(ApplyBox(ip, time, edit));
        McpHost::DialogWatch::ThrowIfDismissed();
        CheckEpoch(epoch);
        for (auto* node : nodes) {
            result["handles"].push_back(NodeHandle(node));
            result["nodes"].push_back(DescribeNode(node, time, mmPerUnit));
        }
        CheckEpoch(epoch);
        serialized = result.dump();
    } catch (...) {
        hold.Cancel();
        definitelyRejected = true;
        throw;
    }

    hold.Accept();
    receipts.push_back(std::move(receipt));
    if (receipts.size() > kMaxReceipts) receipts.pop_front();
    ip->RedrawViews(time);
    return serialized;
}

std::string Query(Interface* ip, unsigned long long epoch, double mmPerUnit) {
    const TimeValue time = ip->GetTime();
    std::vector<INode*> nodes;
    CollectNodes(ip->GetRootNode(), nodes);
    json result = SceneIdentity(ip, epoch);
    result["node_count"] = nodes.size();
    result["truncated"] = nodes.size() > kMaxQueryNodes;
    result["nodes"] = json::array();
    result["selection"] = json::array();
    const int selectionCount = ip->GetSelNodeCount();
    result["selection_count"] = selectionCount;
    std::unordered_set<INode*> selected;
    for (int i = 0; i < std::min(selectionCount, static_cast<int>(kMaxQueryNodes)); ++i) {
        auto* node = ip->GetSelNode(i);
        if (!node || !selected.insert(node).second) continue;
        result["selection"].push_back(NodeHandle(node));
        result["nodes"].push_back(DescribeNode(node, time, mmPerUnit));
    }
    for (auto* node : nodes) {
        if (result["nodes"].size() == kMaxQueryNodes) break;
        if (!selected.count(node)) result["nodes"].push_back(DescribeNode(node, time, mmPerUnit));
    }
    CheckEpoch(epoch);
    return result.dump();
}

std::string Capture(unsigned long long epoch) {
    const std::string capture = NativeHandlers::CaptureViewportMainThread(
        R"({"max_width":1280,"max_height":960,"source":"active"})", true);
    CheckEpoch(epoch);
    return capture;
}

} // namespace

std::string NativeHandlers::WebScene(const std::string& params, MCPBridgeGUP* gup) {
    return gup->GetExecutor().ExecuteSync([&params]() -> std::string {
        const json request = json::parse(params);
        const auto action = request.value("action", "");
        auto* ip = GetCOREInterface();
        const auto epoch = McpHost::SceneJournal::Epoch();
        if (action == "bind") return SceneIdentity(ip, epoch).dump();

        bool definitelyRejected = true;
        try {
            if (request.value("expected_instance", "") != InstanceToken()) {
                Fail("STALE_INSTANCE", "The bound 3ds Max instance has exited. Select the instance again.");
            }
            const auto expected = request.find("expected_epoch");
            if (expected == request.end() || !expected->is_number_unsigned()) {
                Fail("BAD_PARAM", "expected_epoch must be an unsigned integer.");
            }
            CheckEpoch(expected->get<unsigned long long>());

            if (action == "receipt") {
                const auto* receipt = FindReceipt(epoch, OperationId(request));
                return receipt ? json({{"found", true}, {"result", receipt->result}}).dump()
                               : json({{"found", false}}).dump();
            }
            if (action == "capture") return Capture(epoch);
            const double mmPerUnit = GetSystemUnitScale(UNITS_MILLIMETERS);
            if (!std::isfinite(mmPerUnit) || mmPerUnit <= 0) {
                Fail("INVALID_UNITS", "Cannot convert this scene's system units to millimeters.");
            }
            if (action == "query") return Query(ip, epoch, mmPerUnit);
            if (action == "apply") return Apply(ip, epoch, request, mmPerUnit, definitelyRejected);
            Fail("BAD_PARAM", "Unknown web_scene action.");
        } catch (const std::exception& error) {
            if (action != "apply" || !definitelyRejected) throw;
            const auto cause = json::parse(error.what(), nullptr, false);
            const std::string message = cause.is_object() ? cause.value("message", error.what()) : error.what();
            throw std::runtime_error(StructuredErrorPayload(
                "WEB_REJECTED", message, cause.is_object() ? cause : json::object()));
        }
    });
}
