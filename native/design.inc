// Helpers share the detached database, snapshot limits and RAII wrappers in circle_probe.cpp.
template<class T> std::unique_ptr<T, Close> object(CRxDbObjectId id, const char* reason,
                                                  CRxDb::OpenMode mode = CRxDb::kForRead) {
    T* raw = nullptr;
    check(crxdbOpenObject(raw, id, mode), reason);
    if (!raw) throw QueryError{reason};
    return std::unique_ptr<T, Close>(raw);
}

void point_json(std::ostringstream& out, const CRxGePoint3d& p) {
    if (!std::isfinite(p.x) || !std::isfinite(p.y) || !std::isfinite(p.z)) throw QueryError{"non_finite_point"};
    out << '[' << p.x << ',' << p.y << ',' << p.z << ']';
}

void scan_block(std::ostringstream& out, CRxDbBlockTableRecord& block, bool frame) {
    CRxDbBlockTableRecordIterator* raw = nullptr;
    check(block.newIterator(raw, true, true), "design_iterator");
    if (!raw) throw QueryError{"design_iterator_unavailable"};
    std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    int seen = 0, count = 0;
    out << '[';
    for (; !it->done(); it->step()) {
        if (++seen > 8192) throw QueryError{"design_scan_limit"};
        CRxDbEntity* entity = nullptr;
        check(it->getEntity(entity, CRxDb::kForRead), "read_design_entity");
        if (!entity) throw QueryError{"missing_design_entity"};
        const std::unique_ptr<CRxDbEntity, Close> hold(entity);
        if (frame) {
            auto line = CRxDbLine::cast(entity);
            if (!line) continue;
            if (count++) out << ',';
            out << '['; point_json(out, line->startPoint()); out << ','; point_json(out, line->endPoint()); out << ']';
        } else {
            auto circle = CRxDbCircle::cast(entity);
            if (!circle) continue;
            const auto r = circle->radius();
            if (!std::isfinite(r) || r <= 0) throw QueryError{"invalid_radius"};
            const auto layer = object<CRxDbLayerTableRecord>(circle->layerId(), "open_circle_layer");
            CxCHAR* text = nullptr;
            check(layer->getName(text), "circle_layer_name");
            std::unique_ptr<CxCHAR, decltype(&SysFreeString)> name(text, &SysFreeString);
            if (!text) throw QueryError{"missing_circle_layer"};
            if (count++) out << ',';
            out << "{\"center\":"; point_json(out, circle->center());
            out << ",\"radius\":" << r << ",\"layer\":" << quote(text) << ",\"locked\":"
                << (layer->isLocked() || layer->isFrozen() || layer->isOff() ? "true" : "false") << '}';
        }
        check_size(out);
    }
    out << ']';
}

void displayed_numbers(std::ostringstream& out, CRxDbBlockTableRecord& space) {
    CRxDbBlockTableRecordIterator* raw = nullptr;
    check(space.newIterator(raw, true, true), "part_display_iterator");
    if (!raw) throw QueryError{"missing_display_iterator"};
    const std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    int groups = 0;
    out << ",\"displayed_numbers\":[";
    for (; !it->done(); it->step()) {
        CRxDbEntity* entity = nullptr;
        check(it->getEntity(entity, CRxDb::kForRead), "read_display_entity");
        if (!entity) throw QueryError{"missing_display_entity"};
        const std::unique_ptr<CRxDbEntity, Close> hold(entity);
        auto number = CRxDbPartNo::cast(entity);
        if (!number) continue;
        if (groups++) out << ',';
        CRxDbVoidPtrArray objects;
        const auto result = number->explode(objects);
        out << "{\"status\":" << static_cast<int>(result) << ",\"count\":" << objects.length() << ",\"texts\":[";
        int texts = 0;
        for (int i = 0; i < objects.length(); ++i) {
            const std::unique_ptr<CRxDbEntity, Close> part(static_cast<CRxDbEntity*>(objects[i]));
            if (!part) continue;
            if (auto text = CRxDbText::cast(part.get())) {
                if (texts++) out << ',';
                out << quote(text->textString());
            } else if (auto mtext = CRxDbMText::cast(part.get())) {
                if (texts++) out << ',';
                out << quote(mtext->contents());
            }
        }
        out << "]}";
        check_size(out);
    }
    out << ']';
}

void design_snapshot(std::ostringstream& out, CRxDbDatabase& db, CRxDbBlockTableRecord& space) {
    out << ",\"circles\":"; scan_block(out, space, false);
    displayed_numbers(out, space);
    out << ",\"frame_lines\":";
    const auto frame = GetCrxDbFrameBlk(&db);
    if (frame.isNull()) out << "null";
    else {
        const auto item = object<CRxDbObject>(frame, "open_frame_object");
        if (auto ref = CRxDbBlockReference::cast(item.get())) {
            const auto definition = object<CRxDbBlockTableRecord>(ref->blockTableRecord(), "open_frame_definition");
            scan_block(out, *definition, true);
        } else if (auto block = CRxDbBlockTableRecord::cast(item.get())) scan_block(out, *block, true);
        else out << "null";
    }
    out << ",\"data_rows\":[";
    const auto id = GetCrxDbDataTable(&db);
    if (!id.isNull()) {
        const auto table = object<CRxDbDataTable>(id, "open_data_table");
        const auto count = table->GetItemCount();
        if (count > 4096 || count != table->GetFillinItemCount() || count != table->GetVisualItemCount())
            throw QueryError{"hidden_or_merged_bom_rows"};
        for (SIZE_T i = 0; i < count; ++i) {
            CRxDbDataItem* raw = nullptr;
            check(table->GetItemAt(i, raw), "read_data_row");
            if (!raw) throw QueryError{"missing_data_row"};
            const std::unique_ptr<CRxDbDataItem, Close> row(raw);
            if (row->GetSize() > 128 || row->GetHideItemFlag() || row->GetMergeItemFlag())
                throw QueryError{"unsupported_data_row"};
            if (i) out << ',';
            out << "{\"id\":" << row->GetIndex() << ",\"values\":[";
            for (SIZE_T j = 0; j < row->GetSize(); ++j) {
                if (j) out << ',';
                out << quote(row->GetAt(j));
            }
            out << "]}";
            check_size(out);
        }
    }
    out << ']';
}

void resize_circles(CRxDbDatabase& db, std::wistringstream& input) {
    const auto space = object<CRxDbBlockTableRecord>(db.currentSpaceId(), "open_resize_space");
    std::set<int> changed;
    std::wstring line;
    while (std::getline(input, line)) {
        int index = 0;
        double x, y, z, oldRadius, radius;
        std::wistringstream fields(line);
        fields.imbue(std::locale::classic());
        if (!(fields >> index >> x >> y >> z >> oldRadius >> radius) || !fields.eof() || index < 1 ||
            !std::isfinite(radius) || radius <= 0 || oldRadius == radius || changed.size() >= 16 ||
            !changed.insert(index).second) throw QueryError{"invalid_resize_target"};
        CRxDbBlockTableRecordIterator* raw = nullptr;
        check(space->newIterator(raw, true, true), "resize_iterator");
        if (!raw) throw QueryError{"resize_iterator_unavailable"};
        const std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
        int scanned = 0, n = 0;
        for (; !it->done(); it->step()) {
            if (++scanned > 8192) throw QueryError{"resize_scan_limit"};
            CRxDbObjectId id;
            check(it->getEntityId(id), "resize_entity_id");
            auto entity = object<CRxDbEntity>(id, "read_resize_entity");
            auto circle = CRxDbCircle::cast(entity.get());
            if (!circle || ++n != index) continue;
            const auto p = circle->center();
            if (x != p.x || y != p.y || z != p.z || oldRadius != circle->radius()) throw QueryError{"circle_mismatch"};
            const auto layer = object<CRxDbLayerTableRecord>(circle->layerId(), "open_resize_layer");
            if (layer->isLocked() || layer->isFrozen() || layer->isOff()) throw QueryError{"protected_layer"};
            entity.reset();
            auto target = object<CRxDbCircle>(id, "open_resize_circle", CRxDb::kForWrite);
            check(target->setRadius(radius), "set_radius");
            break;
        }
        if (it->done()) throw QueryError{"circle_not_found"};
    }
    if (changed.empty()) throw QueryError{"empty_resize"};
}

void set_inserted_index(CRxDbDataTable& table, SIZE_T pos, SIZE_T id) {
    // InsertItem allocates its own key even when SetIndex was called on the unattached row.
    CRxDbDataItem* raw = nullptr;
    check(table.GetItemAt(pos, raw), "lookup_inserted_row");
    if (!raw) throw QueryError{"missing_inserted_row"};
    const std::unique_ptr<CRxDbDataItem, Close> inserted(raw);
    if (inserted->GetIndex() != id) check(inserted->SetIndex(id), "restore_row_key");
}

void edit_rows(CRxDbDatabase& db, CRxDbPaperTableRecord& page, std::wistringstream& input) {
    const auto bom = open_bom(page);
    if (!bom || bom->getColCount() < 1) throw QueryError{"missing_bom"};
    const auto table = object<CRxDbDataTable>(GetCrxDbDataTable(&db), "open_rows_for_write", CRxDb::kForWrite);
    const SIZE_T count = table->GetItemCount(), cols = bom->getColCount();
    if (!count || count > 4096 || cols > 128 || count != bom->getRowCount() ||
        table->GetVisualItemCount() != count || table->GetFillinItemCount() != count)
        throw QueryError{"incomplete_row_set"};
    std::wstring action;
    if (!std::getline(input, action)) throw QueryError{"missing_row_operation"};
    std::vector<SIZE_T> ids;
    std::vector<std::vector<std::wstring>> values;
    std::set<SIZE_T> seen;
    for (SIZE_T i = 0; i < count; ++i) {
        CRxDbDataItem* raw = nullptr;
        check(table->GetItemAt(i, raw), "read_original_row");
        if (!raw) throw QueryError{"missing_original_row"};
        const std::unique_ptr<CRxDbDataItem, Close> row(raw);
        if (row->GetSize() != cols || row->GetHideItemFlag() || row->GetMergeItemFlag() ||
            !row->GetIndex() || row->GetIndex() > 1000000000 || !seen.insert(row->GetIndex()).second) throw QueryError{"ambiguous_data_row"};
        ids.push_back(row->GetIndex());
        values.emplace_back();
        for (SIZE_T j = 0; j < cols; ++j) {
            const auto text = row->GetAt(j);
            if (!text) throw QueryError{"missing_row_value"};
            values.back().emplace_back(text);
            CxCHAR* cell = nullptr;
            bom->getBomItemAt(static_cast<int>(i), static_cast<int>(j), cell);
            if (!cell || values.back().back() != cell) throw QueryError{"row_order_mismatch"};
        }
    }
    if (action == L"insert") {
        SIZE_T pos, id;
        if (!(input >> pos >> id) || input.get() != L'\n' || pos > count || count >= 4096 ||
            !id || id > 1000000000 || seen.count(id))
            throw QueryError{"bad_insert_position"};
        std::wstring text;
        const std::unique_ptr<CRxDbDataItem, Close> row(new CRxDbDataItem());
        check(row->ResetSize(cols), "size_new_row");
        for (SIZE_T j = 0; j < cols; ++j) {
            if (!std::getline(input, text) || text.empty() || text[0] != L':') throw QueryError{"invalid_insert_cell"};
            check(row->SetAt(j, text.c_str()+1), "set_new_row_cell");
        }
        if (!input.eof()) throw QueryError{"extra_insert_cell"};
        check(table->InsertItem(pos, row.get()), "insert_bom_row");
        set_inserted_index(*table, pos, id);
    } else if (action == L"rebuild_without") {
        SIZE_T id;
        if (!(input >> id) || !input.eof() || !seen.count(id) || count < 2) throw QueryError{"invalid_delete_id"};
        // Only for confirmed plain 2D tables: the SDK clears merge/import bookkeeping as well.
        check(table->RemoveAllItems(), "clear_plain_bom");
        for (SIZE_T i = 0; i < count; ++i) {
            if (ids[i] == id) continue;
            const std::unique_ptr<CRxDbDataItem, Close> row(new CRxDbDataItem());
            check(row->ResetSize(cols), "size_kept_row");
            for (SIZE_T j = 0; j < cols; ++j) check(row->SetAt(j, values[i][j].c_str()), "restore_kept_cell");
            const auto pos = table->GetItemCount();
            check(table->InsertItem(pos, row.get()), "restore_kept_row");
            set_inserted_index(*table, pos, ids[i]);
        }
    } else if (action == L"sort") {
        std::vector<SIZE_T> order;
        for (SIZE_T i = 0; i < count; ++i) {
            SIZE_T index;
            if (!(input >> index) || index >= count || !seen.erase(ids[index])) throw QueryError{"bad_sort_order"};
            order.push_back(index);
        }
        if (!input.eof()) throw QueryError{"extra_sort_positions"};
        // Keep the native key together with the entire record. No callout renumbering.
        const auto largest = *std::max_element(ids.begin(), ids.end());
        for (int pass = 0; pass < 2; ++pass) {
            for (SIZE_T i = 0; i < count; ++i) {
                if (order[i] == i) continue;
                CRxDbDataItem* raw = nullptr;
                check(table->GetItemAt(i, raw), "open_sort_row");
                if (!raw) throw QueryError{"missing_sort_row"};
                const std::unique_ptr<CRxDbDataItem, Close> row(raw);
                check(row->SetIndex(pass ? ids[order[i]] : largest + 1 + i), "set_sort_id");
                if (pass) for (SIZE_T j = 0; j < cols; ++j)
                    check(row->SetAt(j, values[order[i]][j].c_str()), "set_sort_cell");
            }
        }
    } else throw QueryError{"invalid_row_operation"};
}

void refresh_bom(CRxDbPaperTableRecord& page) {
    const auto bom = open_bom(page);
    if (!bom) throw QueryError{"missing_bom_after_edit"};
    for (int r = 0; r < bom->getRowCount(); ++r) {
        for (int c = 0; c < bom->getColCount(); ++c) {
            CxCHAR* value = nullptr;
            bom->getBomItemAt(r, c, value);
            if (!value) throw QueryError{"missing_refreshed_value"};
            const std::wstring copy(value);
            bom->setBomItemAt(r, c, copy.c_str());
        }
    }
    check(page.setBomInfo(bom.get()), "refresh_bom");
}
