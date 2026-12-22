// Append only to a private database. Read back the actual new entities after saving and reopening.
int drawing_rows(CRxDbDatabase& db, int skip, std::ostringstream* out) {
    const auto space = object<CRxDbBlockTableRecord>(db.currentSpaceId(), "open_drawing_space");
    CRxDbBlockTableRecordIterator* raw = nullptr;
    check(space->newIterator(raw, true, true), "drawing_iterator");
    if (!raw) throw QueryError{"drawing_iterator_unavailable"};
    std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    int n = 0;
    for (; !it->done(); it->step()) {
        if (++n > 8192) throw QueryError{"drawing_scan_limit"};
        if (!out || n <= skip) continue;
        CRxDbEntity* entity = nullptr;
        check(it->getEntity(entity, CRxDb::kForRead), "read_new_entity");
        const std::unique_ptr<CRxDbEntity, Close> hold(entity);
        if (!entity || n > skip + 64) throw QueryError{"unexpected_entity_count"};
        const auto layer = object<CRxDbLayerTableRecord>(entity->layerId(), "read_new_layer");
        if (layer->isLocked() || layer->isFrozen() || layer->isOff()) throw QueryError{"protected_layer"};
        if (n > skip + 1) *out << ',';
        if (auto line = CRxDbLine::cast(entity)) {
            *out << "[\"L\","; point_json(*out, line->startPoint()); *out << ','; point_json(*out, line->endPoint());
        } else if (auto arc = CRxDbArc::cast(entity)) {
            *out << "[\"A\","; point_json(*out, arc->center());
            *out << ',' << arc->radius() << ',' << arc->startAngle() << ',' << arc->endAngle();
        } else if (auto circle = CRxDbCircle::cast(entity)) {
            *out << "[\"C\","; point_json(*out, circle->center()); *out << ',' << circle->radius();
        } else if (auto text = CRxDbText::cast(entity)) {
            *out << "[\"T\","; point_json(*out, text->position());
            *out << ',' << text->height() << ',' << quote(text->textString());
        } else throw QueryError{"unexpected_drawn_entity"};
        *out << ']';
        check_size(*out);
    }
    return n;
}

int draw_primitives(CRxDbDatabase& db, const std::wstring& payload, bool blank) {
    std::wistringstream lines(payload);
    std::wstring header, line;
    std::getline(lines, header);
    if (blank ? header != L"NEW" : header != L"COPY") throw QueryError{"invalid_drawing_header"};
    CRxDbPaperTable* raw = nullptr;
    check(db.getPaperTable(raw, CRxDb::kForRead), "drawing_paper_table");
    const std::unique_ptr<CRxDbPaperTable, Close> papers(raw);
    if (!papers || papers->getPaperCount() != 1) throw QueryError{"drawing_requires_one_paper"};
    const auto space = object<CRxDbBlockTableRecord>(db.currentSpaceId(), "open_draw_space", CRxDb::kForWrite);
    int added = 0;
    while (std::getline(lines, line)) {
        if (++added > 64) throw QueryError{"drawing_entity_limit"};
        std::wistringstream fields(line);
        fields.imbue(std::locale::classic());
        wchar_t type;
        if (!(fields >> type)) throw QueryError{"missing_entity_type"};
        auto number = [&fields]() {
            double x;
            if (!(fields >> x) || !std::isfinite(x) || std::abs(x) > 1000000) throw QueryError{"invalid_drawing_value"};
            return x;
        };
        const double x = number(), y = number();
        const CRxGePoint3d p(x, y, 0);
        std::unique_ptr<CRxDbEntity> entity;
        if (type == L'L') {
            const double x2 = number(), y2 = number();
            if (std::hypot(x2 - x, y2 - y) < 1e-6) throw QueryError{"zero_line"};
            entity.reset(new CRxDbLine(p, CRxGePoint3d(x2, y2, 0)));
        } else if (type == L'C' || type == L'A') {
            const double radius = number();
            if (radius < 1e-6) throw QueryError{"invalid_radius"};
            if (type == L'C') entity.reset(new CRxDbCircle(p, CRxGeVector3d(0,0,1), radius));
            else {
                const double start = number(), end = number();
                if (start < 0 || start >= 6.283185307179586 || end <= start || end > 6.283185307179586 ||
                    end - start >= 6.283185307179586) throw QueryError{"invalid_arc_angles"};
                entity.reset(new CRxDbArc(p, CRxGeVector3d(0,0,1), radius, start, end));
            }
        } else if (type == L'T') {
            const double height = number();
            std::wstring text;
            if (height < 0.01 || height > 10000 || fields.get() != L'\t' || !std::getline(fields, text) ||
                text.empty() || text.size() > 128 || text.find_first_of(L"\\%{}") != std::wstring::npos)
                throw QueryError{"invalid_drawing_text"};
            for (auto c : text) if (c < 32) throw QueryError{"invalid_text_control"};
            entity.reset(new CRxDbText(p, text.c_str(), CRxDbObjectId::kNull, height, 0));
        } else throw QueryError{"unsupported_drawing_entity"};
        if (!fields.eof()) throw QueryError{"trailing_drawing_data"};
        check(space->appendAcDbEntity(entity.get()), "append_drawing_entity");
        check(entity.release()->close(), "close_drawing_entity");
    }
    if (!added) throw QueryError{"empty_drawing"};
    return added;
}
