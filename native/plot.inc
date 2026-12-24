// Runs on the document thread, inside CAXA's own modal print loop. Never send
// global input, choose a Windows printer, or accept a caller-supplied output path.
namespace plot {
std::wstring text(HWND h) {
    wchar_t s[512] = {};
    if (!h || GetWindowTextW(h, s, _countof(s)) >= _countof(s)-1) return {};
    return s;
}
bool kind(HWND h, const wchar_t* cls) {
    wchar_t s[64] = {};
    return h && GetClassNameW(h, s, _countof(s)) && !_wcsicmp(s, cls);
}
HWND control(HWND dialog, int id, const wchar_t* cls, const wchar_t* label = nullptr) {
    auto h = GetDlgItem(dialog, id);
    return kind(h, cls) && (!label || text(h) == label) ? h : nullptr;
}
bool select(HWND dialog, int id, const wchar_t* name) {
    auto box = control(dialog, id, L"ComboBox");
    if (!box || !IsWindowVisible(box) || !IsWindowEnabled(box)) return false;
    auto i = SendMessageW(box, CB_FINDSTRINGEXACT, -1, (LPARAM)name);
    if (i == CB_ERR) return false;
    if (SendMessageW(box, CB_GETCURSEL, 0, 0) != i) {
        if (SendMessageW(box, CB_SETCURSEL, i, 0) != i) return false;
        SendMessageW(dialog, WM_COMMAND, MAKEWPARAM(id, CBN_SELCHANGE), (LPARAM)box);
    }
    return text(box) == name && SendMessageW(box, CB_GETCURSEL, 0, 0) == i;
}
bool checked(HWND dialog, int id, const wchar_t* label, bool want, bool change) {
    auto button = control(dialog, id, L"Button", label);
    if (!button) return false;
    const auto desired = want ? BST_CHECKED : BST_UNCHECKED;
    if (change && SendMessageW(button, BM_GETCHECK, 0, 0) != desired && IsWindowEnabled(button) && IsWindowVisible(button))
        SendMessageW(button, BM_CLICK, 0, 0);
    return SendMessageW(button, BM_GETCHECK, 0, 0) == desired;
}
bool driver(HWND dialog) {
    return text(control(dialog, 1136, L"ComboBox")) == L"EXB To PDF.drv" &&
           text(control(dialog, 1098, L"Static")) == L"CAXA PDF Converter Driver" &&
           text(control(dialog, 1101, L"Static")) == L"EXB_PDF:";
}
bool settings(HWND dialog, const std::wstring& paper, bool landscape, bool change) {
    if (change && (!select(dialog, 1136, L"EXB To PDF.drv") || !driver(dialog) ||
                   !select(dialog, 1137, paper.c_str()))) return false;
    return checked(dialog, 2166, L"拼图", false, change) &&
           checked(dialog, 3056, L"自动裁剪", false, change) &&
           checked(dialog, 33241, L"打印到剪切板", false, change) &&
           checked(dialog, 2234, L"打印到文件", false, change) &&
           checked(dialog, landscape ? 1057 : 1056, landscape ? L"横向" : L"纵向", true, change) &&
           checked(dialog, 3061, L"自适应", true, change) &&
           checked(dialog, 2123, L"极限图形", true, change) &&
           checked(dialog, 2147, L"自动填满", true, change) &&
           text(control(dialog, 2993, L"Static")) == paper && text(control(dialog, 2995, L"Static")) == L"0" &&
           text(control(dialog, 2296, L"Edit")) == L"1" && text(control(dialog, 1137, L"ComboBox")) == paper && driver(dialog);
}
}

namespace plot {
// Use the host's registered command and check its Chinese prompt. Do not send
// Ctrl+P: focus can change, and a customized shortcut may do something else.
WORD print_command(HWND frame) {
    auto w = CWnd::FromHandlePermanent(frame);
    if (!w || !w->IsKindOf(RUNTIME_CLASS(CFrameWnd))) return 0;
    auto f = static_cast<CFrameWnd*>(w);
    auto acc = f->GetDefaultAccelerator();
    const int n = CopyAcceleratorTableW(acc, nullptr, 0);
    if (n <= 0 || n > 4096) return 0;
    std::vector<ACCEL> keys(n);
    if (CopyAcceleratorTableW(acc, keys.data(), n) != n) return 0;
    for (const auto& key : keys) if (key.key == 'P' && key.fVirt == (FCONTROL|FVIRTKEY)) {
        CString prompt;
        f->GetMessageString(key.cmd, prompt);
        if (prompt == L"按指定参数由输出设备打印输出图形") return key.cmd;
    }
    return 0;
}

bool file_ready(const std::wstring& path) {
    HANDLE h = CreateFileW(path.c_str(), GENERIC_READ, 0, nullptr, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
    if (h == INVALID_HANDLE_VALUE) return false;
    BY_HANDLE_FILE_INFORMATION info = {};
    bool ok = GetFileInformationByHandle(h, &info) && info.nNumberOfLinks == 1 &&
        !(info.dwFileAttributes & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY)) &&
        !info.nFileSizeHigh && info.nFileSizeLow > 64;
    CloseHandle(h);
    return ok;
}

std::atomic<HWND> owner{nullptr}, pickerChild{nullptr};
struct Job {
    std::wstring path, pdf, paper;
    bool landscape = false;
    HWND frame = nullptr, mdi = nullptr, original = nullptr, child = nullptr;
    std::wstring previousPath, previousCaption;
    CRxApDocument *previous = nullptr, *doc = nullptr;
    enum Step { opening, setup, properties, configured, picker, finished, closing } step = opening;
    HWND printDialog = nullptr;
    bool viewer = false, restoring = false, changed = false;
    bool sending = false, changing = false, submitted = false;
    ULONGLONG deadline = 0, readySince = 0;
    std::string error, snapshot;

    bool matches() const {
        return doc && crxDocManager->mdiActiveDocument() == doc && doc->fileName() &&
            !_wcsicmp(doc->fileName(), path.c_str()) && IsWindow(child) &&
            (HWND)SendMessageW(mdi, WM_MDIGETACTIVE, 0, 0) == child;
    }
    const char* opening_reason(WORD command) const {
        if (!doc) return "missing_document";
        if (crxDocManager->mdiActiveDocument() != doc) return "active_document_mismatch";
        if (!doc->fileName()) return "document_path_missing";
        if (_wcsicmp(doc->fileName(), path.c_str())) return "document_path_mismatch";
        if (!IsWindow(child)) return "mdi_child_missing";
        if (GetParent(child) != mdi) return "mdi_parent_mismatch";
        if ((HWND)SendMessageW(mdi, WM_MDIGETACTIVE, 0, 0) != child) return "mdi_child_not_active";
        if (!command) return "print_command_missing";
        DWORD childProcess = 0;
        if (!GetWindowThreadProcessId(child, &childProcess) || childProcess != GetCurrentProcessId())
            return "mdi_child_process_mismatch";
        if (!IsWindowEnabled(frame)) return "main_window_disabled";
        if (GetLastActivePopup(frame) != frame) return "main_popup_active";
        if (!IsWindow(original)) return "original_window_missing";
        if (text(original).find(L'*') != std::wstring::npos) return "original_drawing_modified";
        return "unknown";
    }
    void configure(HWND d) {
        if (!kind(d, L"#32770") || !IsWindowVisible(d) || !IsWindowEnabled(d) ||
            GetWindowThreadProcessId(d, nullptr) != GetCurrentThreadId()) return;
        if (step == properties) {
            if (GetWindow(d, GW_OWNER) != printDialog || text(d) != L"EXB To PDF.drv 属性") return;
            auto tab = control(d, 2000, L"SysTabControl32");
            auto layout = tab ? FindWindowExW(tab, nullptr, L"#32770", nullptr) : nullptr;
            auto ok = control(d, 2001, L"Button", L"确定");
            auto cancel = control(d, 2002, L"Button", L"取消");
            const auto label = L"PDF打印结果在查看器中显示";
            auto checkbox = control(layout, 2009, L"Button", label);
            if (!ok || !cancel || !checkbox || !IsWindowVisible(checkbox) || !IsWindowEnabled(ok)) return;
            changing = true;
            const auto prior = SendMessageW(checkbox, BM_GETCHECK, 0, 0);
            if (!restoring) viewer = prior == BST_CHECKED;
            const bool valid = (prior == BST_CHECKED || prior == BST_UNCHECKED) && matches() &&
                driver(printDialog) && checked(layout, 2009, label, restoring && viewer, true);
            if (!valid) error = "pdf_viewer_setting_not_confirmed";
            else changed = !restoring && viewer;
            step = configured;
            SendMessageW(valid ? ok : cancel, BM_CLICK, 0, 0);
            changing = false;
            return;
        }
        if (text(d) != L"打印对话框" || GetWindow(d, GW_OWNER) != frame || (printDialog && d != printDialog)) return;
        auto ok = control(d, IDOK, L"Button", L"打印");
        auto cancel = control(d, IDCANCEL, L"Button", L"取消");
        auto prop = control(d, 1025, L"Button", L"属性");
        if (!ok || !cancel || !IsWindowEnabled(ok)) return;
        changing = true;
        if (step == setup && matches() && prop && IsWindowEnabled(prop) &&
            select(d, 1136, L"EXB To PDF.drv") && driver(d)) {
            printDialog = d;
            step = properties;
            if (PostMessageW(prop, BM_CLICK, 0, 0)) { changing = false; return; }
        }
        if (step == configured && !restoring && error.empty() && matches() &&
            settings(d, paper, landscape, true) && settings(d, paper, landscape, false) &&
            matches() && GetLastActivePopup(frame) == d && IsWindowEnabled(ok) && driver(d)) {
            submitted = true;
            step = picker;
            pickerChild = child;
            owner = frame;
            SendMessageW(ok, BM_CLICK, 0, 0);
        } else {
            if ((!restoring || step != configured) && error.empty()) error = "print_settings_not_confirmed";
            step = finished;
            SendMessageW(cancel, BM_CLICK, 0, 0);
        }
        changing = false;
    }
    std::string finish(bool restored) const {
        if (changed) return "\"state\":\"cleanup_pending\",\"reason\":\"pdf_viewer_restore_unconfirmed\"";
        if (!restored) return "\"state\":\"cleanup_pending\",\"reason\":\"" +
            (error.empty() ? "plot_document_not_restored" : error) + "\"";
        if (!error.empty()) return std::string(submitted ? "\"state\":\"outcome_unknown\"" :
            "\"state\":\"failed\",\"submitted\":false") + ",\"reason\":\"" + error + "\"";
        return snapshot + ",\"viewer_was_enabled\":" + (viewer ? "true" : "false") + ",\"pdf_path\":" + quote(pdf.c_str()) +
            ",\"driver\":\"EXB To PDF.drv\",\"output_mode\":\"extents\",\"mapping\":\"fit\",\"restored\":true";
    }
    std::string tick() {
        if (changing) return {};
        const auto now = GetTickCount64();
        if (step == opening) {
            // Let CAXA finish the open callback and update its MDI captions. A matching
            // document pointer alone is not sufficient to authorize the save picker.
            const auto command = print_command(frame);
            // CAXA may elide the long path in the main frame caption. Authorize
            // only the exact MDI child and CRX document path instead.
            DWORD childProcess = 0;
            if (!matches() || !command || GetParent(child)!=mdi ||
                !GetWindowThreadProcessId(child, &childProcess) || childProcess != GetCurrentProcessId() ||
                !IsWindowEnabled(frame) || GetLastActivePopup(frame)!=frame ||
                !IsWindow(original) || text(original).find(L'*')!=std::wstring::npos) {
                if (now < deadline) return {};
                error = std::string("print_copy_not_ready:") + opening_reason(command);
                return finish(false);
            }
            deadline=now+40000;
            step=setup;
            sending=true;
            SendMessageW(frame, WM_COMMAND, MAKEWPARAM(command, 1), 0);
            sending=false;
            return {};
        }
        if (step == closing) {
            if (!IsWindow(child) && crxDocManager->mdiActiveDocument() == previous &&
                (HWND)SendMessageW(mdi, WM_MDIGETACTIVE, 0, 0) == original) {
                if (!IsWindowEnabled(frame) || GetLastActivePopup(frame) != frame) return finish(false);
                if (!previous->fileName() || previousPath != previous->fileName() ||
                    text(original).find(L'*') != std::wstring::npos) {
                    error = "original_drawing_state_changed";
                    return finish(false);
                }
                return finish(true);
            }
            return now >= deadline ? finish(false) : std::string();
        }
        auto d = GetLastActivePopup(frame);
        if ((step == setup || step == properties || step == configured) && d != frame) configure(d);
        if (sending || changing) return {};
        if (now >= deadline && error.empty()) error = step == setup ? "print_dialog_timeout" : "pdf_save_timeout";
        if (error.empty() && step != finished) {
            // EXB To PDF can release its file before the view unwinds the print
            // command. Do not close inside the driver's nested message loop.
            if (step != picker || !IsWindowEnabled(frame) || !file_ready(pdf)) { readySince = 0; return {}; }
            if (!readySince) readySince = now;
            if (now - readySince < 1200) return {};
        }
        DWORD childProcess = 0;
        if (!IsWindowEnabled(frame) || !matches() || GetParent(child) != mdi ||
            !GetWindowThreadProcessId(child, &childProcess) || childProcess != GetCurrentProcessId()) return finish(false);
        owner = nullptr;
        pickerChild = nullptr;
        if (changed && !restoring) {
            // Reopen the same copy's settings, never submit a second print.
            const auto command = print_command(frame);
            if (!command) return finish(false);
            restoring = true;
            printDialog = nullptr;
            step = setup;
            deadline = now + 8000;
            sending = true;
            SendMessageW(frame, WM_COMMAND, MAKEWPARAM(command, 1), 0);
            sending = false;
            return {};
        }
        // CAXA can retain stale documentCount() entries after a close. Check the
        // exact MDI child and the previous active document, not the count.
        changing = true;
        step = closing;
        deadline = now + 4000;
        // Use a normal, non-forced close of this exact MDI child. Never close
        // whichever document happens to be active when the message is handled.
        const bool posted = PostMessageW(child, WM_CLOSE, 0, 0) != FALSE;
        changing = false;
        if (!posted) return finish(false);
        return {};
    }
};
std::unique_ptr<Job> current;

std::string begin(HWND dispatcher, const std::wstring& path, const std::wstring& pdf,
                  const std::wstring& paper, bool landscape, const std::string& snapshot) {
    auto manager = crxDocManager;
    auto frame = crxMainWnd();
    auto command = print_command(frame);
    auto mdi = FindWindowExW(frame, nullptr, L"MDIClient", nullptr);
    auto previous = manager->mdiActiveDocument();
    auto original = (HWND)SendMessageW(mdi, WM_MDIGETACTIVE, 0, 0);
    if (!command || !mdi || !original || !previous || !previous->fileName() || text(original).empty() || text(original).find(L'*') != std::wstring::npos ||
        !IsWindowVisible(frame) || !IsWindowEnabled(frame) || GetLastActivePopup(frame) != frame || current)
        return "\"state\":\"failed\",\"reason\":\"print_host_not_ready\",\"submitted\":false";
    if (GetFileAttributesW(pdf.c_str()) != INVALID_FILE_ATTRIBUTES || GetLastError() != ERROR_FILE_NOT_FOUND)
        return "\"state\":\"failed\",\"reason\":\"pdf_destination_unavailable\",\"submitted\":false";
    std::unique_ptr<Job> job(new Job);
    job->previousPath = previous->fileName(); job->previousCaption = text(original);
    job->frame = frame; job->mdi = mdi; job->previous = previous; job->original = original;
    job->path = path; job->pdf = pdf; job->paper = paper; job->landscape = landscape; job->snapshot = snapshot;
    check(manager->appContextOpenDocument(path.c_str()), "open_print_copy");
    job->doc = manager->mdiActiveDocument();
    job->child = (HWND)SendMessageW(mdi, WM_MDIGETACTIVE, 0, 0);
    if (!job->matches() || job->doc == previous || job->child == original || !IsWindowEnabled(frame)) {
        job->error = "wrong_print_document";
        return job->finish(false);
    }
    // Large EXB copies can take several seconds before CAXA publishes the
    // matching CRX document and MDI child. Keep waiting without weakening the
    // exact path/object/ownership checks in tick().
    job->deadline = GetTickCount64() + 20000;
    if (!SetTimer(dispatcher, 1, 100, nullptr)) return job->finish(false);
    current = std::move(job);
    // The native save picker can outlive the print command. Keep this request
    // running and reject any competing CRX operation until the copy is closed.
    return {};
}
}
