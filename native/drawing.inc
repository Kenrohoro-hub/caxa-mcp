// Append only to a private database. Read back the actual new entities after saving and reopening.
const wchar_t* const center_layer = L"\u4e2d\u5fc3\u7ebf\u5c42";
const wchar_t* const thin_layer = L"\u7ec6\u5b9e\u7ebf\u5c42";

CRxDbObjectId drafting_layer(CRxDbDatabase& db, wchar_t type) {
    CRxDbLayerTable* table = nullptr;
    check(db.getLayerTable(table, CRxDb::kForRead), "open_drafting_layers");
    const std::unique_ptr<CRxDbLayerTable, Close> hold(table);
    if (!table) throw QueryError{"no_drafting_layers"};
    CRxDbObjectId id;
    check(table->getAt(type == L'X' ? center_layer : thin_layer, id), "find_drafting_layer");
    const auto record = object<CRxDbLayerTableRecord>(id, "read_drafting_layer");
    if (record->isLocked() || record->isFrozen() || record->isOff()) throw QueryError{"protected_drafting_layer"};
    return id;
}

void require_xy_circle(CRxDbCircle& circle) {
    const auto center=circle.center();
    const auto radius=circle.radius();
    CRxDbExtents extents;
    check(circle.getGeomExtents(extents), "circle_world_extents");
    const auto lo=extents.minPoint(), hi=extents.maxPoint();
    const double tol=(std::max)(1e-9,radius*1e-10);
    if (!(std::isfinite(radius) && radius>0 && center.z==0 && std::abs(lo.z)<1e-9 && std::abs(hi.z)<1e-9 &&
          std::abs(center.x-lo.x-radius)<tol && std::abs(hi.x-center.x-radius)<tol &&
          std::abs(center.y-lo.y-radius)<tol && std::abs(hi.y-center.y-radius)<tol))
        throw QueryError{"non_xy_profile"};
}

int drawing_rows(CRxDbDatabase& db, int skip, std::ostringstream* out, bool requireXY=false) {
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
            if (requireXY && (line->startPoint().z!=0 || line->endPoint().z!=0)) throw QueryError{"non_xy_profile"};
            CxCHAR* text = nullptr;
            check(layer->getName(text), "line_layer_name");
            std::unique_ptr<CxCHAR, decltype(&SysFreeString)> name(text, &SysFreeString);
            if (!text) throw QueryError{"missing_line_layer"};
            const char code = !wcscmp(text, center_layer) ? 'X' : !wcscmp(text, thin_layer) ? 'S' : 'L';
            *out << "[\"" << code << "\","; point_json(*out, line->startPoint()); *out << ','; point_json(*out, line->endPoint());
        } else if (auto dim = CRxDbAlignedDimension::cast(entity)) {
            *out << "[\"D\","; point_json(*out, dim->xLine1Point()); *out << ','; point_json(*out, dim->xLine2Point());
            *out << ','; point_json(*out, dim->dimLinePoint());
        } else if (auto diam = CRxDbDiametricDimension::cast(entity)) {
            *out << "[\"O\","; point_json(*out, diam->chordPoint()); *out << ','; point_json(*out, diam->farChordPoint());
            *out << ',' << diam->leaderLength();
        } else if (auto arc = CRxDbArc::cast(entity)) {
            *out << "[\"A\","; point_json(*out, arc->center());
            if (!requireXY) *out << ',' << arc->radius() << ',' << arc->startAngle() << ',' << arc->endAngle();
            else {
                const auto normal=arc->normal();
                const auto center=arc->center();
                if (!(std::abs(normal.x)<1e-9 && std::abs(normal.y)<1e-9 &&
                      std::abs(std::abs(normal.z)-1)<1e-9 && center.z==0)) throw QueryError{"non_xy_profile"};
                CRxGePoint3d start,end;
                check(arc->getStartPoint(start),"arc_world_start");
                check(arc->getEndPoint(end),"arc_world_end");
                if (normal.z<0) std::swap(start,end);
                constexpr double tau = 6.2831853071795864769;
                const double a=std::atan2(start.y-center.y,start.x-center.x);
                const double b=std::atan2(end.y-center.y,end.x-center.x);
                const double sweep=std::fmod(b-a+tau,tau);
                if (!(sweep>1e-12 && tau-sweep>1e-12)) throw QueryError{"ambiguous_arc_sweep"};
                *out << ',' << arc->radius() << ',' << a << ',' << a+sweep;
            }
        } else if (auto circle = CRxDbCircle::cast(entity)) {
            if (requireXY) require_xy_circle(*circle);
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
        if (type == L'L' || type == L'X' || type == L'S') {
            const double x2 = number(), y2 = number();
            if (std::hypot(x2 - x, y2 - y) < 1e-6) throw QueryError{"zero_line"};
            entity.reset(new CRxDbLine(p, CRxGePoint3d(x2, y2, 0)));
        } else if (type == L'D' || type == L'O') {
            const double x2 = number(), y2 = number();
            if (std::hypot(x2-x, y2-y) < 1e-6) throw QueryError{"zero_dimension"};
            const CRxGePoint3d q(x2, y2, 0);
            if (type == L'D') {
                const double x3 = number(), y3 = number();
                if (std::abs((x2-x)*(y3-y) - (y2-y)*(x3-x)) < 1e-6 * std::hypot(x2-x, y2-y))
                    throw QueryError{"dimension_line_on_object"};
                entity.reset(new CRxDbAlignedDimension(p, q, CRxGePoint3d(x3,y3,0)));
            } else {
                const double length = number();
                if (length < 0) throw QueryError{"negative_leader"};
                entity.reset(new CRxDbDiametricDimension(p, q, length));
            }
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
        const auto layer = type == L'X' || type == L'S' ? drafting_layer(db, type) : CRxDbObjectId::kNull;
        check(space->appendAcDbEntity(entity.get()), "append_drawing_entity");
        std::unique_ptr<CRxDbEntity, Close> appended(entity.release());
        if (!layer.isNull()) check(appended->setLayer(layer), "set_drafting_layer");
        check(appended.release()->close(), "close_drawing_entity");
    }
    if (!added) throw QueryError{"empty_drawing"};
    return added;
}
