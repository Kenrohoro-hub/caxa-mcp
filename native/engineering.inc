// Work only on a detached database. Paper enumeration never changes the active paper.
std::string page_inventory(CRxDbDatabase& db, const wchar_t* filename) {
    CRxDbPaperTable* raw = nullptr;
    check(db.getPaperTable(raw, CRxDb::kForRead), "open_page_inventory");
    const std::unique_ptr<CRxDbPaperTable, Close> table(raw);
    if (!table || table->getPaperCount() < 1 || table->getPaperCount() > 128) throw QueryError{"paper_count_limit"};
    std::ostringstream out;
    out.imbue(std::locale::classic());
    out << std::setprecision(17) << "\"state\":\"sheet_read\",\"document_path\":" << quote(filename)
        << ",\"paper_count\":" << table->getPaperCount() << ",\"pages\":[";
    for (int i=0; i<table->getPaperCount(); ++i) {
        CxCHAR* key = nullptr;
        check(table->getPaperNameByIndex(i,key),"read_page_name");
        std::unique_ptr<CxCHAR, decltype(&SysFreeString)> name(key,&SysFreeString);
        if (!key || !*key) throw QueryError{"missing_page_name"};
        CRxDbObjectId id;
        check(table->getAt(key,id),"lookup_page");
        const auto page = object<CRxDbPaperTableRecord>(id,"read_paper_record");
        CDraft::PaperSizeDescription code = CDraft::ePaperSizeCustom;
        CDraft::Paper_Direction dir = {};
        double w=0,h=0,scale=0;
        LONG longer=-1;
        page->getPaperSizeDescription(code); page->getPaperDirection(dir);
        page->getPaperLongerQuot(longer); page->getPaperScale(scale);
        // In 2027 the size getter can refer to the last database loaded. Never assign that to other pages.
        if (table->getPaperCount()==1) page->getPaperSize(w,h);
        if (!(std::isfinite(w) && std::isfinite(h) && std::isfinite(scale))) throw QueryError{"invalid_page_values"};
        if (i) out << ',';
        out << "{\"space_name\":" << quote(key) << ",\"current\":" << (id==table->CurrentPaperId()?"true":"false")
            << ",\"paper_code\":" << code << ",\"direction\":" << dir << ",\"longer\":" << longer
            << ",\"paper_scale\":" << scale << ",\"paper_mm\":";
        if (w>0 && h>0) out << '[' << w << ',' << h << ']'; else out << "null";
        out << ",\"title\":"; field_list(out,*page,true);
        out << ",\"frame\":"; field_list(out,*page,false);
        out << ",\"bom\":"; bom_table(out,*page);
        out << '}'; check_size(out);
    }
    out << ']';
    return out.str();
}

void ensure_edit_layer(CRxDbEntity& entity) {
    const auto layer = object<CRxDbLayerTableRecord>(entity.layerId(),"open_target_layer");
    if (layer->isLocked() || layer->isFrozen() || layer->isOff()) throw QueryError{"protected_layer"};
}

void direct_texts(CRxDbDatabase& db, std::ostringstream* out, std::wistringstream* edits) {
    const auto space = object<CRxDbBlockTableRecord>(db.currentSpaceId(), "open_text_space");
    CRxDbBlockTableRecordIterator* raw = nullptr;
    check(space->newIterator(raw,true,true),"text_iterator");
    if (!raw) throw QueryError{"missing_text_iterator"};
    std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    std::map<int,std::pair<std::wstring,std::wstring>> changes;
    if (edits) {
        std::wstring line;
        while (std::getline(*edits,line)) {
            std::wistringstream in(line);
            int index=0;
            std::wstring old,value;
            if (!(in>>index) || in.get()!=L'\t' || !std::getline(in,old,L'\t') || !std::getline(in,value) ||
                old.empty() || value.empty() || old==value || value.size()>1024 || value.find_first_of(L"\t\r\n")!=std::wstring::npos ||
                changes.size()>=16 || !changes.emplace(index,std::make_pair(old,value)).second) throw QueryError{"invalid_text_edit"};
        }
        if (changes.empty()) throw QueryError{"empty_text_edit"};
    }
    int index=0,count=0;
    if (out) *out << ",\"texts\":[";
    for (; !it->done(); it->step()) {
        if (++index>8192) throw QueryError{"text_scan_limit"};
        CRxDbObjectId id;
        check(it->getEntityId(id),"read_text_id");
        auto entity=object<CRxDbEntity>(id,"open_text_entity");
        // Attribute definitions and values also derive from Text. Never edit these as plain notes.
        if (entity->isA()!=CRxDbText::desc()) continue;
        auto text=CRxDbText::cast(entity.get());
        if (!text || !text->textString()) continue;
        if (out) {
            if (count++) *out << ',';
            const auto layer=object<CRxDbLayerTableRecord>(entity->layerId(),"open_text_layer");
            *out << "{\"index\":" << index << ",\"position\":"; point_json(*out,text->position());
            *out << ",\"text\":" << quote(text->textString()) << ",\"height\":" << text->height()
                 << ",\"angle\":" << text->rotation() << ",\"width_factor\":" << text->widthFactor()
                 << ",\"protected\":" << ((layer->isLocked()||layer->isOff()||layer->isFrozen())?"true":"false") << '}';
            check_size(*out);
        } else if (changes.count(index)) {
            ensure_edit_layer(*entity);
            const auto& change=changes.at(index);
            if (change.first!=text->textString()) throw QueryError{"old_text_mismatch"};
            entity.reset();
            auto target=object<CRxDbText>(id,"open_edit_text",CRxDb::kForWrite);
            if (target->isA()!=CRxDbText::desc()) throw QueryError{"not_plain_text"};
            check(target->setTextString(change.second.c_str()),"set_text");
            changes.erase(index);
        }
    }
    if (!changes.empty()) throw QueryError{"text_target_missing"};
    if (out) *out << ']';
}

void transform_profile(CRxDbDatabase& db, std::wistringstream& input) {
    std::wstring mode;
    double x,y,a;
    input.imbue(std::locale::classic());
    if (!(input >> mode >> x >> y >> a) || !std::isfinite(x) || !std::isfinite(y) || !std::isfinite(a) ||
        std::abs(x)>1e6 || std::abs(y)>1e6 || std::abs(a)>1e6) throw QueryError{"invalid_transform"};
    CRxGeMatrix3d matrix;
    const CRxGePoint3d base(x,y,0);
    if (mode==L"move") matrix.setToTranslation(CRxGeVector3d(x,y,0));
    else if (mode==L"rotate") matrix.setToRotation(a,CRxGeVector3d(0,0,1),base);
    else if (mode==L"scale" && a>0) matrix.setToScaling(a,base);
    else if (mode==L"mirror") matrix.setToMirroring(CRxGeLine3d(base,CRxGeVector3d(std::cos(a),std::sin(a),0)));
    else throw QueryError{"unsupported_transform"};
    std::set<int> ids;
    int id;
    while (input>>id) if (id<1 || id>64 || !ids.insert(id).second) throw QueryError{"invalid_profile_index"};
    if (!input.eof() || ids.empty()) throw QueryError{"missing_transform_selection"};
    const auto space=object<CRxDbBlockTableRecord>(db.currentSpaceId(),"open_transform_space");
    CRxDbBlockTableRecordIterator* raw=nullptr;
    check(space->newIterator(raw,true,true),"transform_iterator");
    if (!raw) throw QueryError{"missing_transform_iterator"};
    std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    int index=0;
    for (; !it->done(); it->step()) {
        if (++index>64) throw QueryError{"profile_too_large"};
        if (!ids.erase(index)) continue;
        CRxDbObjectId key;
        check(it->getEntityId(key),"read_transform_id");
        auto e=object<CRxDbEntity>(key,"write_transform_target",CRxDb::kForWrite);
        if (!CRxDbLine::cast(e.get()) && !CRxDbCircle::cast(e.get()) && !CRxDbArc::cast(e.get()))
            throw QueryError{"unsupported_transform_target"};
        ensure_edit_layer(*e);
        check(e->transformBy(matrix),"apply_transformation");
    }
    if (!ids.empty()) throw QueryError{"profile_index_missing"};
}

// Read the title definition, not a file hash or the current attribute values.
void title_layout(std::ostringstream& out, CRxDbDatabase& db) {
    out << ",\"title_layout\":";
    const auto id = GetCrxDbTitleBlk(&db);
    if (id.isNull()) { out << "null"; return; }
    const auto item = object<CRxDbObject>(id, "open_title_object");
    const auto ref = CRxDbBlockReference::cast(item.get());
    const auto definition = ref ? object<CRxDbBlockTableRecord>(ref->blockTableRecord(), "open_title_definition") : nullptr;
    const auto block = ref ? definition.get() : CRxDbBlockTableRecord::cast(item.get());
    if (!block) { out << "null"; return; }
    out << '{';
    if (ref) {
        out << "\"position\":"; point_json(out, ref->position());
        out << ",\"rotation\":" << ref->rotation() << ',';
    }
    out << "\"geometry\":[";
    CRxDbBlockTableRecordIterator* raw = nullptr;
    check(block->newIterator(raw, true, true), "title_iterator");
    if (!raw) throw QueryError{"missing_title_iterator"};
    std::unique_ptr<CRxDbBlockTableRecordIterator> it(raw);
    int n=0, supported=0;
    for (; !it->done(); it->step()) {
        if (++n > 2048) throw QueryError{"title_geometry_limit"};
        CRxDbEntity* entity = nullptr;
        check(it->getEntity(entity,CRxDb::kForRead),"read_title_geometry");
        const std::unique_ptr<CRxDbEntity, Close> hold(entity);
        if (!entity) throw QueryError{"missing_title_entity"};
        const auto line=CRxDbLine::cast(entity);
        const auto text=CRxDbText::cast(entity);
        if (!line && !text) continue;
        if (supported++) out << ',';
        if (line) {
            out << "[\"line\","; point_json(out,line->startPoint()); out << ','; point_json(out,line->endPoint());
        } else {
            const auto att = CRxDbAttributeDefinition::cast(entity);
            out << (att ? "[\"attribute\"," : "[\"text\",");
            point_json(out,text->position()); out << ','; point_json(out,text->alignmentPoint());
            out << ',' << text->height() << ',' << text->widthFactor() << ',' << text->rotation()
                << ',' << (att ? "null" : quote(text->textString()));
        }
        out << ',' << entity->colorIndex() << ',' << entity->lineWeight() << ']';
        check_size(out);
    }
    out << "]}";
}

std::string extra_snapshot(CRxDbDatabase& db,const std::string& op,const std::string& data) {
    std::ostringstream out;
    out.imbue(std::locale::classic()); out<<std::setprecision(17)<<data;
    if (op=="inspect_text_copy" || op=="edit_text_copy") direct_texts(db,&out,nullptr);
    else if (op=="inspect_title_copy" || op=="replace_title_copy") title_layout(out,db);
    else if (op=="transform_copy") {
        out << ",\"drawn\":["; drawing_rows(db,0,&out,true); out << ']';
    }
    check_size(out); return out.str();
}
