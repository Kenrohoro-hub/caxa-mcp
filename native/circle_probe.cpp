#include "StdAfx.h"
#include "crxdocman.h"
#include "dbapserv.h"
#include "dbents.h"
#include "dbsymtb.h"
#include <cmath>
#include <iomanip>
#include <locale>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>

namespace {
void ok(CDraft::ErrorStatus code, const char* stage) {
    if (code == CDraft::eOk) return;
    std::ostringstream message; message.imbue(std::locale::classic()); message << stage << '_' << static_cast<int>(code);
    throw std::runtime_error(message.str());
}
struct Close { template<class T> void operator()(T* obj) const { if (obj) obj->close(); } };
typedef std::unique_ptr<CRxDbBlockTableRecord, Close> OpenRecord;
OpenRecord model(CRxDbDatabase& db, CRxDb::OpenMode mode) {
    CRxDbBlockTable* rawTable = nullptr;
    ok(db.getSymbolTable(rawTable, CRxDb::kForRead), "block_table");
    std::unique_ptr<CRxDbBlockTable, Close> table(rawTable);
    CRxDbBlockTableRecord* record = nullptr;
    ok(table->getAt(ACDB_MODEL_SPACE, record, mode), "model_space");
    return OpenRecord(record);
}
void add_circle(CRxDbDatabase& db) {
    auto block = model(db, CRxDb::kForWrite);
    std::unique_ptr<CRxDbCircle> circle(new CRxDbCircle(CRxGePoint3d(20,30,0), CRxGeVector3d(0,0,1), 10));
    ok(block->appendAcDbEntity(circle.get()), "append_circle");
    ok(circle.release()->close(), "close_circle");
}
std::string read_circle(CRxDbDatabase& db) {
    auto block = model(db, CRxDb::kForRead);
    CRxDbBlockTableRecordIterator* raw = nullptr;
    ok(block->newIterator(raw), "iterator");
    std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    unsigned count = 0;
    std::ostringstream result; result.imbue(std::locale::classic());
    for (; !it->done(); it->step()) {
        CRxDbEntity* entity = nullptr;
        ok(it->getEntity(entity, CRxDb::kForRead), "read_entity");
        std::unique_ptr<CRxDbEntity, Close> hold(entity);
        auto c = CRxDbCircle::cast(entity);
        if (!c) continue;
        ++count;
        const auto p = c->center(); const double radius = c->radius();
        if (!(std::abs(p.x-20) <= 1e-8 && std::abs(p.y-30) <= 1e-8 && std::abs(p.z) <= 1e-8 && std::abs(radius-10) <= 1e-8))
            throw std::runtime_error("circle_geometry_mismatch");
        result << std::setprecision(16) << "{\"center\":[" << p.x << ',' << p.y << ',' << p.z << "],\"radius\":" << radius << '}';
    }
    if (count != 1) throw std::runtime_error("circle_count_mismatch");
    return result.str();
}
std::string json_quote(const std::wstring& s) {
    std::ostringstream out; out << '"' << std::hex << std::setfill('0');
    for (std::wstring::const_iterator i = s.begin(); i != s.end(); ++i) {
        wchar_t c = *i;
        if (c < 32 || c > 126) out << "\\u" << std::setw(4) << static_cast<unsigned>(c);
        else {if (c == '"' || c == '\\') out << '\\'; out << static_cast<char>(c);}
    }
    out << '"'; return out.str();
}
struct Unlock { CRxApDocument* doc; ~Unlock() { crxDocManager->unlockDocument(doc); } };
}

// Called only by the host window thread. Never write to, save or close the user's current drawing.
std::string run_circle_probe(const std::string& key) {
    std::wstring folder, file; bool ownFolder = false, saved = false;
    std::string before = "null", after = "null", state, reason;
    try {
        auto dm = crxDocManager;
        CWnd* frame = AfxGetMainWnd();
        if (!dm || !dm->isApplicationContext() || !frame || !::IsWindowEnabled(frame->GetSafeHwnd()) ||
            (dm->mdiActiveDocument() && !dm->mdiActiveDocument()->isQuiescent()))
            return "\"state\":\"not_started\",\"reason\":\"host_not_idle_in_application_context\"";
        wchar_t temp[MAX_PATH + 1] = {};
        DWORD n = GetTempPathW(MAX_PATH, temp);
        if (!n || n >= MAX_PATH) throw std::runtime_error("temp_path_unavailable");
        folder = std::wstring(temp) + L"caxa-mcp-probe-" + std::wstring(key.begin(), key.end());
        if (!CreateDirectoryW(folder.c_str(), nullptr)) throw std::runtime_error("test_directory_not_new");
        ownFolder = true; file = folder + L"\\circle.exb";
        {
            CRxDbDatabase scratch(true, false);
            add_circle(scratch); before = read_circle(scratch);
            ok(scratch.saveAs(file.c_str()), "save_exb"); saved = true;
        }
        ok(dm->appContextOpenDocument(file.c_str()), "reopen_exb");
        auto doc = dm->mdiActiveDocument();
        if (!doc || !doc->fileName() || _wcsicmp(doc->fileName(),file.c_str()) != 0 || !doc->database())
            throw std::runtime_error("reopened_document_not_confirmed");
        ok(dm->lockDocument(doc, CRxAp::kRead), "lock_for_read");
        Unlock unlock = {doc}; after = read_circle(*doc->database()); state = "verified";
    } catch (const std::runtime_error& e) {state = "failed"; reason = e.what();}
      catch (...) {state = "failed"; reason = "host_exception";}
    if (ownFolder && !saved) RemoveDirectoryW(folder.c_str()); // only succeeds if empty
    return "\"state\":\"" + state + "\",\"reason\":\"" + reason + "\",\"saved\":" + (saved ? "true" : "false") +
        ",\"saved_path\":" + (saved ? json_quote(file) : "null") + ",\"before_save\":" + before + ",\"after_reopen\":" + after +
        ",\"units\":\"drawing_units\",\"visually_verified\":false";
}
