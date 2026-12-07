#include "StdAfx.h"
#include "crxdocman.h"
#include "crxedcds.h"
#include <oleauto.h>
#include "dbents.h"
#include "dbsymtb.h"
#include <cwchar>
#include <cmath>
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
std::string query_space_name(CRxDbDatabase& database, const CRxDbBlockTableRecord& space) {
    // These CAXA 2027 CRX APIs return BSTRs via CxCHAR* out parameters.
    using Name = std::unique_ptr<CxCHAR, decltype(&SysFreeString)>;
    CxCHAR* value = nullptr;
    auto status = space.getName(value);
    const Name storage_name(value, &SysFreeString);
    check(status, "get_current_space_name");
    if (!value) throw QueryError{"current_space_name_unavailable"};
    if (std::wcsncmp(value, L"*SpaceBlock_", 12) != 0) return quote(value);

    CRxDbPaperTable* raw = nullptr;
    check(database.getPaperTable(raw, CRxDb::kForRead), "open_paper_table");
    if (!raw) throw QueryError{"paper_table_unavailable"};
    const std::unique_ptr<CRxDbPaperTable, Close> papers(raw);
    // The active paper and its geometry block have different CRX object IDs.
    const auto current_paper_id = papers->CurrentPaperId();
    if (current_paper_id.isNull()) throw QueryError{"current_paper_unavailable"};
    for (int i = 0, count = papers->getPaperCount(); i < count; ++i) {
        CxCHAR* paper = nullptr;
        status = papers->getPaperNameByIndex(i, paper);
        const Name paper_name(paper, &SysFreeString);
        check(status, "get_paper_name");
        if (!paper) throw QueryError{"paper_name_unavailable"};
        CRxDbObjectId paper_id;
        check(papers->getAt(paper, paper_id), "lookup_paper");
        if (paper_id == current_paper_id) return quote(paper);
    }
    throw QueryError{"current_paper_not_found"};
}
}

// Run synchronously on CAXA's main thread. CRX object opens are read-only;
// the explicit document lock is not implemented by CAXA 2027.
std::string query_current_circles() {
    try {
        auto manager = crxDocManager;
        if (!manager || !manager->isApplicationContext())
            return "\"state\":\"not_started\",\"reason\":\"application_context_unavailable\"";
        auto document = manager->mdiActiveDocument();
        if (!document) return "\"state\":\"no_active_document\"";
        auto database = document->database();
        if (!database) return "\"state\":\"not_started\",\"reason\":\"drawing_database_unavailable\"";
        CRxDbBlockTableRecord* record = nullptr;
        const auto space_id = database->currentSpaceId();
        check(crxdbOpenObject(record, space_id, CRxDb::kForRead), "open_current_space");
        if (!record) throw QueryError{"current_space_unavailable"};
        const std::unique_ptr<CRxDbBlockTableRecord, Close> space(record);
        const auto space_name = query_space_name(*database, *space);
        CRxDbBlockTableRecordIterator* raw = nullptr;
        check(space->newIterator(raw, true, true), "current_space_iterator");
        if (!raw) throw QueryError{"iterator_unavailable"};
        const std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
        unsigned scanned = 0, count = 0;
        std::ostringstream result;
        result.imbue(std::locale::classic());
        result << "\"state\":\"queried\",\"document_title\":" << quote(document->docTitle())
               << ",\"document_path\":" << quote(document->fileName())
               << ",\"space_name\":" << space_name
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

std::string open_exb(const std::wstring& path) {
    try {
        auto manager = crxDocManager;
        if (!manager || !manager->isApplicationContext())
            return "\"state\":\"not_started\",\"reason\":\"application_context_unavailable\"";
        auto expected = [&](CRxApDocument* document) {
            const auto name = document ? document->fileName() : nullptr;
            return name && CompareStringOrdinal(name, -1, path.c_str(), -1, TRUE) == CSTR_EQUAL;
        };
        const auto frame = crxMainWnd();
        if (!frame || !IsWindowEnabled(frame))
            return "\"state\":\"not_started\",\"reason\":\"host_window_unavailable_or_modal\"";
        auto active = manager->mdiActiveDocument();
        auto existing = expected(active) ? active : nullptr;
        if (!existing) {
            const std::unique_ptr<CRxApDocumentIterator> docs(manager->newAcApDocumentIterator());
            if (!docs) return "\"state\":\"not_started\",\"reason\":\"document_list_unavailable\"";
            for (; !docs->done(); docs->step()) {
                auto doc = docs->document();
                if (expected(doc)) { existing = doc; break; }
            }
        }
        if (!existing || active != existing) {
            const auto attrs = GetFileAttributesW(path.c_str());
            if (attrs == INVALID_FILE_ATTRIBUTES || (attrs & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_DEVICE)))
                return "\"state\":\"not_started\",\"reason\":\"exb_file_unavailable\"";
            // CAXA 2027 implements path-based open, but not activateDocument.
            check(manager->appContextOpenDocument(path.c_str()), "open_exb");
        }
        active = manager->mdiActiveDocument();
        const auto active_path = quote(active ? active->fileName() : nullptr);
        if (!expected(active) || (existing && active != existing))
            return "\"state\":\"failed\",\"reason\":\"active_document_not_confirmed\",\"document_path\":" + active_path;
        return std::string("\"state\":\"opened\",\"already_open\":") + (existing ? "true" : "false") +
               ",\"document_path\":" + active_path;
    } catch (const QueryError& error) {
        return std::string("\"state\":\"failed\",\"reason\":\"") + error.reason + '"';
    } catch (...) {
        return "\"state\":\"failed\",\"reason\":\"host_exception\"";
    }
}
