#include "StdAfx.h"
#include "crxdocman.h"
#include "crxedcds.h"
#include <oleauto.h>
#include "dbents.h"
#include "dbsymtb.h"
#include "dbPartNo.h"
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
std::wstring query_space_name(CRxDbDatabase& database, const CRxDbBlockTableRecord& space) {
    // These CAXA 2027 CRX APIs return BSTRs via CxCHAR* out parameters.
    using Name = std::unique_ptr<CxCHAR, decltype(&SysFreeString)>;
    CxCHAR* value = nullptr;
    auto status = space.getName(value);
    const Name storage_name(value, &SysFreeString);
    check(status, "get_current_space_name");
    if (!value) throw QueryError{"current_space_name_unavailable"};
    if (std::wcsncmp(value, L"*SpaceBlock_", 12) != 0) return value;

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
        if (paper_id == current_paper_id) return paper;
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
               << ",\"space_name\":" << quote(space_name.c_str())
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

namespace {
void check_size(std::ostringstream& out) {
    if (out.tellp() > std::streampos(260000)) throw QueryError{"sheet_reply_too_large"};
}

void field_list(std::ostringstream& out, CRxDbPaperTableRecord& page, bool title) {
    CRxAttCollInfoObject* raw = nullptr;
    if (title) page.getTitleInfo(&raw); else page.getFrameInfo(&raw);
    if (!raw) { out << "null"; return; }
    auto release = [&](CRxAttCollInfoObject* p) { page.ReleaseAttCollInfoObject(p); };
    std::unique_ptr<CRxAttCollInfoObject, decltype(release)> fields(raw, release);
    int count = fields->getAttributesCount();
    if (count < 0 || count > 512) throw QueryError{"invalid_field_count"};
    out << '[';
    for (int i = 0; i < count; ++i) {
        CxCHAR* name = nullptr; CxCHAR* value = nullptr;
        fields->getAttributeName(name, i);
        if (!name) throw QueryError{"field_name_unavailable"};
        const std::wstring key(name);
        fields->getAttributeValue(value, key.c_str());
        if (i) out << ',';
        out << "{\"index\":" << i << ",\"name\":" << quote(key.c_str()) << ",\"value\":" << quote(value) << '}';
        check_size(out);
    }
    out << ']';
}

void bom_table(std::ostringstream& out, CRxDbPaperTableRecord& page) {
    CRxTableInfoObject* raw = nullptr;
    page.getBomInfo(&raw);
    if (!raw) { out << "null"; return; }
    auto release = [&](CRxTableInfoObject* p) { page.ReleaseTableInfoObject(p); };
    std::unique_ptr<CRxTableInfoObject, decltype(release)> table(raw, release);
    const int rows = table->getRowCount(), cols = table->getColCount();
    if (rows < 0 || cols < 0 || rows > 4096 || cols > 128 || rows * cols > 32768 || (rows && !cols))
        throw QueryError{"unsupported_bom_size"};
    out << "{\"headers\":[";
    for (int c = 0; c < cols; ++c) {
        CxCHAR* value = nullptr;
        table->getBomHeaderAt(c, value);
        if (c) out << ',';
        out << quote(value);
    }
    out << "],\"rows\":[";
    for (int r = 0; r < rows; ++r) {
        if (r) out << ',';
        out << '[';
        for (int c = 0; c < cols; ++c) {
            CxCHAR* value = nullptr;
            table->getBomItemAt(r, c, value);
            if (c) out << ',';
            out << quote(value);
        }
        out << ']';
        check_size(out);
    }
    out << "]}";
}

void callouts(std::ostringstream& out, CRxDbBlockTableRecord& space) {
    CRxDbBlockTableRecordIterator* raw = nullptr;
    check(space.newIterator(raw, true, true), "sheet_iterator");
    if (!raw) throw QueryError{"iterator_unavailable"};
    std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    int scanned = 0, groups = 0;
    out << '[';
    for (; !it->done() && scanned < 8192; it->step(), ++scanned) {
        CRxDbEntity* entity = nullptr;
        check(it->getEntity(entity, CRxDb::kForRead), "read_sheet_entity");
        if (!entity) throw QueryError{"entity_unavailable"};
        const std::unique_ptr<CRxDbEntity, Close> hold(entity);
        auto number = CRxDbPartNo::cast(entity);
        if (!number) continue;
        int n = number->getPartItemCount();
        if (n < 0 || n > 512) throw QueryError{"invalid_part_number_count"};
        if (groups++) out << ',';
        out << '[';
        for (int i = 0; i < n; ++i) {
            if (i) out << ',';
            out << quote(number->getPartItemTxtAt(i));
        }
        out << ']';
        check_size(out);
    }
    out << "],\"scanned_entities\":" << scanned << ",\"callouts_truncated\":" << (it->done() ? "false" : "true");
}
}

std::string read_sheet(const std::wstring& path) {
    try {
        auto manager = crxDocManager;
        if (!manager || !manager->isApplicationContext()) throw QueryError{"application_context_unavailable"};
        auto document = manager->mdiActiveDocument();
        auto matches = [&]() {
            return document && manager->mdiActiveDocument() == document && document->fileName() &&
                CompareStringOrdinal(document->fileName(), -1, path.c_str(), -1, TRUE) == CSTR_EQUAL;
        };
        if (!matches()) throw QueryError{"different_or_unsaved_document"};
        auto db = document->database();
        if (!db) throw QueryError{"drawing_database_unavailable"};
        auto id = db->currentSpaceId();
        CRxDbBlockTableRecord* block = nullptr;
        check(crxdbOpenObject(block, id, CRxDb::kForRead), "open_sheet_space");
        if (!block) throw QueryError{"current_space_unavailable"};
        const std::unique_ptr<CRxDbBlockTableRecord, Close> space(block);
        const auto name = query_space_name(*db, *space);
        CRxDbPaperTable* raw = nullptr;
        check(db->getPaperTable(raw, CRxDb::kForRead), "open_sheet_table");
        if (!raw) throw QueryError{"paper_table_unavailable"};
        const std::unique_ptr<CRxDbPaperTable, Close> papers(raw);
        CRxDbPaperTableRecord* record = nullptr;
        check(papers->getAt(name.c_str(), record, CRxDb::kForRead), "open_sheet_page");
        if (!record) throw QueryError{"paper_record_unavailable"};
        const std::unique_ptr<CRxDbPaperTableRecord, Close> page(record);
        double width = 0, height = 0, scale = 0;
        page->getPaperSize(width, height);
        page->getPaperScale(scale);
        if (!std::isfinite(width) || !std::isfinite(height) || !std::isfinite(scale)) throw QueryError{"invalid_sheet_size"};
        std::ostringstream out;
        out.imbue(std::locale::classic());
        out << std::setprecision(17) << "\"state\":\"sheet_read\",\"document_path\":" << quote(document->fileName())
            << ",\"space_name\":" << quote(name.c_str()) << ",\"paper_size\":[" << width << ',' << height
            << "],\"paper_scale\":" << scale << ",\"title\":";
        field_list(out, *page, true);
        out << ",\"frame\":"; field_list(out, *page, false);
        out << ",\"bom\":"; bom_table(out, *page);
        out << ",\"callouts\":"; callouts(out, *space);
        check_size(out);
        if (!matches() || !(db->currentSpaceId() == id)) throw QueryError{"active_sheet_changed"};
        return out.str();
    } catch (const QueryError& error) {
        return std::string("\"state\":\"failed\",\"reason\":\"") + error.reason + '"';
    } catch (...) {
        return "\"state\":\"failed\",\"reason\":\"sheet_host_exception\"";
    }
}
