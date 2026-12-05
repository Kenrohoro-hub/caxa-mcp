#include "StdAfx.h"
#include "crxdocman.h"
#include "dbents.h"
#include "dbsymtb.h"
#include <cmath>
#include <cstdlib>
#include <iomanip>
#include <locale>
#include <memory>
#include <sstream>
#include <string>

namespace {
struct QueryError { std::string reason; };
void check(CDraft::ErrorStatus code, const char* stage) {
    if (code != CDraft::eOk)
        throw QueryError{std::string(stage) + '_' + std::to_string(static_cast<int>(code))};
}
struct Close { template<class T> void operator()(T* obj) const { if (obj) obj->close(); } };
struct Unlock {
    CRxApDocManager* manager;
    CRxApDocument* document;
    ~Unlock() { manager->unlockDocument(document); }
};
std::string quote(const wchar_t* text) {
    if (!text) return "null";
    std::ostringstream out;
    out << '"' << std::hex << std::setfill('0');
    while (*text) {
        const wchar_t c = *text++;
        if (c < 32 || c > 126) out << "\\u" << std::setw(4) << static_cast<unsigned>(c);
        else { if (c == '"' || c == '\\') out << '\\'; out << static_cast<char>(c); }
    }
    out << '"';
    return out.str();
}
}

// The dispatcher runs this on CAXA's main thread. All opens, including the document lock, are read-only.
std::string query_current_circles() {
    try {
        auto manager = crxDocManager;
        if (!manager || !manager->isApplicationContext())
            return "\"state\":\"not_started\",\"reason\":\"application_context_unavailable\"";
        auto document = manager->mdiActiveDocument();
        if (!document) return "\"state\":\"no_active_document\"";
        check(manager->lockDocument(document, CRxAp::kRead, nullptr, nullptr, false), "lock_for_read");
        const Unlock unlock = {manager, document};
        if (document != manager->mdiActiveDocument())
            return "\"state\":\"not_started\",\"reason\":\"active_document_changed\"";
        auto database = document->database();
        if (!database) return "\"state\":\"not_started\",\"reason\":\"drawing_database_unavailable\"";
        CRxDbBlockTableRecord* record = nullptr;
        check(crxdbOpenObject(record, database->currentSpaceId(), CRxDb::kForRead), "open_current_space");
        if (!record) throw QueryError{"current_space_unavailable"};
        const std::unique_ptr<CRxDbBlockTableRecord, Close> space(record);
        CxCHAR* name = nullptr;
        const auto name_status = space->getName(name);
        const std::unique_ptr<CxCHAR, decltype(&std::free)> space_name(name, &std::free);
        CRxDbBlockTableRecordIterator* raw = nullptr;
        check(space->newIterator(raw, true, true), "current_space_iterator");
        if (!raw) throw QueryError{"iterator_unavailable"};
        const std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
        unsigned scanned = 0, count = 0;
        std::ostringstream result;
        result.imbue(std::locale::classic());
        result << "\"state\":\"queried\",\"document_title\":" << quote(document->docTitle())
               << ",\"document_path\":" << quote(document->fileName())
               << ",\"space_name\":" << quote(name_status == CDraft::eOk ? space_name.get() : nullptr)
               << ",\"scope\":\"current_space_direct_entities\",\"units\":\"drawing_units\",\"circles\":["
               << std::setprecision(17);
        for (; !it->done() && scanned < 4096 && count < 64; it->step()) {
            ++scanned;
            CRxDbEntity* entity = nullptr;
            check(it->getEntity(entity, CRxDb::kForRead), "read_entity");
            if (!entity) throw QueryError{"entity_unavailable"};
            const std::unique_ptr<CRxDbEntity, Close> hold(entity);
            auto circle = CRxDbCircle::cast(entity);
            if (!circle) continue;
            const auto p = circle->center();
            const double radius = circle->radius();
            if (!std::isfinite(p.x) || !std::isfinite(p.y) || !std::isfinite(p.z) || !std::isfinite(radius))
                throw QueryError{"non_finite_circle_geometry"};
            if (count++) result << ',';
            result << "{\"center\":[" << p.x << ',' << p.y << ',' << p.z << "],\"radius\":" << radius << '}';
        }
        result << "],\"scanned_entities\":" << scanned << ",\"truncated\":" << (it->done() ? "false" : "true");
        return result.str();
    } catch (const QueryError& error) {
        return std::string("\"state\":\"failed\",\"reason\":\"") + error.reason + '"';
    } catch (...) {
        return "\"state\":\"failed\",\"reason\":\"host_exception\"";
    }
}
