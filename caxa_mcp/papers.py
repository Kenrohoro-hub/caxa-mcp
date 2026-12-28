"""Native paper inventory, offline cross-project lookup, CHD migration and literal text edits."""
import json
from pathlib import Path
import re

from . import batch, design, drawing_set, exb_workflow as exb, native, plot_pdf, requirements, sheets


def _stamp(obj):
    return exb._revision(json.dumps(obj,sort_keys=True,allow_nan=False).encode())


def _page_label(page,total):
    base=plot_pdf._PAPERS.get(page['paper_code'])
    name=base[0] if base else 'custom'
    kind='nonstandard' if not base else 'extended' if page['longer'] else 'standard'
    orientation={6100:'landscape',6110:'portrait'}.get(page['direction'],'unknown')
    try:
        plot_pdf._paper(dict(page,paper_count=total))
        printable=True
    except ValueError:
        printable=False
    return dict(page,base_paper=name,kind=kind,orientation=orientation,standard_batch_eligible=printable)


def _pages(data):
    result,_=native.sheet_copy(data,design='inspect_pages_copy')
    if result['state']!='sheet_read':
        raise design._ReceiptError(result,'inspect_pages_copy')
    pages=result.get('pages',[])
    if (not 1<=len(pages)<=128 or len(pages)!=result.get('paper_count') or
            len({p['space_name'] for p in pages})!=len(pages) or sum(bool(p['current']) for p in pages)!=1):
        raise ValueError('原生图页清单不完整。')
    return [_page_label(p,len(pages)) for p in pages]


def caxa_inspect_papers(file_path:str,space_name:str|None=None,file_revision:str|None=None) -> dict:
    """CRX 1.4 只读列出已保存 EXB 的图页、横竖、加长系数、图幅、标题栏、图框和明细表。

    指定准确 space_name 可取单页。多页不使用可能串页的图纸宽高。特殊幅面不强行按标准纸打印。
    """
    path,data,rev=design._source(file_path,file_revision)
    try:
        pages=_pages(data)
    except design._ReceiptError as e:
        return e.result
    selected=[p for p in pages if space_name is None or p['space_name']==space_name]
    if not selected:
        raise ValueError('未找到指定图页。')
    batch._read_unchanged(path,rev)
    return dict(state='papers_read',file_revision=rev,paper_count=len(pages),pages=selected,source='native_file')


def caxa_search_projects(folders:list[str],query:str,recursive:bool=False,
                         source:sheets.SavedSource='offline',include_notes:bool=False,
                         offset:int=0,limit:int=50,revision:str|None=None) -> dict:
    """在 1–16 个工程的所有可读图页检索图号、图名、材料、图框和明细格，返回项目、图页、行列位置。

    include_notes=true 另查离线技术要求候选。每目录 128 张/256 MiB，合计 512 张；不会写索引。
    不可读或不完整单列。后续页传相同 revision，原生回执不明不重试。
    """
    if (not 1<=len(folders)<=16 or not query.strip() or not 1<=limit<=200 or offset<0 or offset and not revision
            or source not in sheets.SAVED_SOURCES):
        raise ValueError('请核对目录、非空查询及分页参数。')
    roots=[drawing_set._root(p) for p in folders]
    if len(set(roots))!=len(roots) or recursive and any(r in s.parents for r in roots for s in roots):
        raise ValueError('工程目录不可重复或重叠。')
    inventories=[drawing_set._inventory(root,recursive) for root in roots]
    if sum(map(len,inventories))>512:
        raise ValueError('每次最多检索 512 张图纸。')
    reader=exb._reader()
    hits,issues,digests=[],[],[]
    count=0
    for root,inventory in zip(roots,inventories):
        for path in inventory:
            data=exb._read_bytes(path)
            digest=exb._revision(data)
            digests.append((str(path),digest))
            location=dict(root=str(root),file=str(path.relative_to(root)),file_revision=digest)
            try:
                reason=None
                if source!='native_file':
                    try:
                        doc=exb._decode(data)
                        if not doc.spaces or len(doc.spaces)>128:
                            raise ValueError('无法确认可读图页。')
                        pages=[sheets._offline_sheet(path,data,doc,p.name.value) for p in doc.spaces]
                    except (ValueError,reader.ExbError):
                        if source!='auto':
                            raise
                        reason='unsupported_offline'
                    else:
                        if source=='auto':
                            reason=next(filter(None,map(sheets._fallback_reason,pages)),None)
                        elif not doc.report.complete:
                            issues.append(dict(location,issue='incomplete_reader'))
                if source=='auto':
                    location=sheets._auto_result(location,reason)
                    digests[-1]+=(location['source'],)
                if source=='native_file' or reason:
                    pages=[dict(space_name=p['space_name'],title=[dict(fields=p['title'] or [])],
                                frame=[dict(fields=p['frame'] or [])],tables=[p['bom']] if p['bom'] else []) for p in _pages(data)]
            except design._ReceiptError as e:
                return dict(e.result,**location)
            except (ValueError,OSError,reader.ExbError) as e:
                issues.append(dict(location,issue='unreadable',reason=str(e)[:180]))
                continue
            for page in pages:
                here=dict(location,space_name=page['space_name'])
                def add(section,key,text,**extra):
                    nonlocal count
                    if not isinstance(text,str) or query.casefold() not in text.casefold():
                        return
                    if offset<=count<offset+limit:
                        hits.append(dict(here,section=section,field=key,value=text,**extra))
                        if source=='auto' and section=='offline_notes':
                            hits[-1]['source']='offline'
                    count+=1
                for section in ('title','frame'):
                    for block in page[section]:
                        if not block.get('hidden'):
                            for f in block['fields']:
                                add(section,f['name'],f['value'])
                for i,table in enumerate(page['tables']):
                    if table.get('hidden') or table.get('error'):
                        issues.append(dict(here,issue='unresolved_table',table_index=i))
                        continue
                    for n,row in enumerate(table['rows'],1):
                        if not row or len(row)!=len(table['headers']):
                            issues.append(dict(here,issue='unresolved_row',table_index=i,row=n))
                            continue
                        for header,value in zip(table['headers'],row):
                            add('bom',header,value,row=n,table_index=i)
                if include_notes:
                    try:
                        notes,meta=requirements._extract(data,page['space_name'])
                        if not meta['reader_complete'] or not meta['transforms_complete']:
                            issues.append(dict(here,issue='notes_partial'))
                        for note in notes:
                            if note['kind'] not in ('ordinary','heading'):
                                add('offline_notes',note['kind'],note['text'],entity_id=note['entity_id'])
                    except (reader.ExbError,OSError,ValueError):
                        issues.append(dict(here,issue='notes_unavailable'))
        if drawing_set._inventory(root,recursive)!=inventory:
            raise ValueError('检索期间目录发生变化。')
    stamp=_stamp([query,source,recursive,include_notes,digests])
    if revision and stamp!=revision:
        raise ValueError('工程或检索条件已变化。')
    return dict(state='search_partial' if issues else 'searched',revision=stamp,file_count=len(digests),
                **({'file_sources': {p:mode for p,_,mode in digests}} if source=='auto' else {}),
                count=count,items=hits,next_offset=offset+len(hits) if offset+len(hits)<count else None,
                issues=sheets._page(issues,offset,limit))


def _title_fields(fields):
    values={}
    for f in fields or []:
        if not (f['name'] or '').strip() or not isinstance(f['value'],str) or f['name'].strip().casefold() in values:
            raise ValueError('标题栏含无法读出的字段、空字段名或重复字段。')
        values[f['name'].strip().casefold()]=f
    return {f['name']:f['value'] for f in values.values()}


def caxa_apply_title_template(file_path:str,output_path:str,template_path:str,space_name:str,file_revision:str,
                              field_map:dict[str,str]|None=None,preview_id:str|None=None,
                              expected_defaults:dict[str,str]|None=None) -> dict:
    """使用官方 .chd 模板新增或替换标题栏，自动保留同名非空字段。field_map 为准确旧字段名到新字段名。

    expected_defaults 可明确接受模板自带的准确非空值（如图纸比例 1:1），不允许覆盖已有值或签审。
    CRX 1.5。预览在私有副本试装并核对可读版式；同参数带 preview_id 才发布新 EXB。拒绝丢失旧值、签审、重复字段和冲突。
    """
    path,data,rev=design._source(file_path,file_revision)
    out=exb._output_path(output_path)
    template=Path(template_path)
    if not Path(output_path).is_absolute() or not file_revision or template.suffix.lower()!='.chd':
        raise ValueError('必须给出绝对输出路径、原图版本及 .chd 标题栏。')
    batch._validate_name(out.name)
    raw=design._template(template,extension='.chd')
    return _apply_title(path,data,rev,out,template,raw,space_name,field_map,preview_id,expected_defaults)


def _apply_title(path,data,rev,out,template,raw,space_name,field_map,preview_id,expected_defaults,
                 *, trial=None):
    """The desktop batch receives verified trial bytes, never a published single file."""
    try:
        before,_=design._request(data,'inspect_title_copy')
        sheets._check_page(before,space_name)
        old=_title_fields(before['title'])
        field_map=field_map or {}
        if (set(field_map)-old.keys() or len(set(field_map.values()))!=len(field_map) or
                any(not sheets._writable_field(k) for k,v in old.items() if v) or
                any(not sheets._writable_field(k) for k in (*field_map,*field_map.values()))):
            raise ValueError('不允许迁移签审、签字或不存在的字段。')
        for k,dest in field_map.items():
            for aliases in drawing_set.TITLE_ALIASES.values():
                if (k.strip() in aliases)!=(dest.strip() in aliases):
                    raise ValueError('图号、图名和材料只能在对应同类字段间迁移。')
        after,saved=design._request(data,'replace_title_copy',space_name,raw)
        new=_title_fields(after['title'])
        template_layout=after.get('title_layout')
        if not template_layout or not template_layout.get('geometry'):
            raise ValueError('无法读取新标题栏的线或文字定义，未发布。')
        if not new or set(field_map.values())-new.keys():
            raise ValueError('目标模板无可读标题栏或映射字段不存在。')
        preserved={}
        for k,v in old.items():
            if v:
                dest=field_map.get(k,k)
                if dest not in new or dest in preserved or not sheets._writable_field(dest):
                    raise ValueError(f'无法唯一保留原值：{k}。请核对字段映射。')
                preserved[dest]=v
        defaults={k:v for k,v in new.items() if v and k not in preserved}
        if any(not sheets._writable_field(k) for k in defaults) or any(new[k] and new[k]!=v for k,v in preserved.items()):
            raise ValueError('模板含签审或与原值冲突。')
        for aliases in drawing_set.TITLE_ALIASES.values():
            populated=[k for k,v in {**defaults,**preserved}.items() if k.strip() in aliases and v.strip()]
            if len(populated)>1:
                raise ValueError('同类标题字段存在多个非空值，不能自动迁移：'+'、'.join(populated))
        if trial is None and defaults!=(expected_defaults or {}):
            return dict(state='template_defaults_unconfirmed',published=False,defaults=defaults)

        expected=dict(before,title=[dict(f,value=preserved.get(f['name'],f['value'])) for f in after['title']])
        diff=after['scanned_entities']-before['scanned_entities']
        if diff not in ((0,) if old else (0,1)):
            raise ValueError('重开后图元数异常。')
        expected['scanned_entities']=after['scanned_entities']
        changes={k:v for k,v in preserved.items() if new[k]!=v}
        for start in range(0,len(changes),16):
            patch=dict(list(changes.items())[start:start+16])
            edits,payload=sheets._field_request(after,space_name,patch,None)
            result,saved=sheets._fill_verified(saved,after,edits,payload)
            if not saved:
                return dict(result,published=False)
            after,_=design._request(saved,'inspect_title_copy')
        design._verify(expected,after)
        if after.get('title_layout')!=template_layout:
            raise ValueError('恢复字段后标题栏定义发生非预期变化。')
        if not saved or saved==data or old and not before.get('title_layout') and list(old)==list(new):
            raise ValueError('无法确认原标题栏版式，未发布。')
        if list(old)==list(new) and before.get('title_layout')==template_layout:
            raise ValueError('未产生可验证的标题栏变更。')
        plan=dict(operation='replace_title' if old else 'add_title',file_path=str(path),output_path=str(out),file_revision=rev,
                  template_revision=exb._revision(raw),template_path=str(template),space_name=space_name,field_map=field_map,
                  old_fields=list(old),new_fields=list(new),preserved=preserved,template_defaults=defaults,
                  definition_changed=before.get('title_layout')!=template_layout,
                  definition_revision=_stamp(template_layout))
        if trial is not None:
            trial.update(saved=saved,layout=template_layout)
            return dict(plan,state='preview',published=False)
        def unchanged():
            batch._read_unchanged(path,rev)
            if design._template(template,extension='.chd')!=raw or out.parent.resolve(strict=True)!=out.parent:
                raise ValueError('模板或目标目录已变化。')
        unchanged()
        if preview_id is None:
            return dict(plan,state='preview',preview_id=_stamp(plan),published=False)
        if preview_id!=_stamp(plan):
            raise ValueError('预览已失效。')
        exb._publish(saved,out,unchanged)
        return dict(plan,state='title_verified',published=True,output_revision=exb._revision(saved),layout_verified=False)
    except design._ReceiptError as e:
        return e.result


def _text_changes(sheet,old,new,window):
    return _note_changes(sheet,[(old,new)],window)


def _writable_note(text):
    lines=text.split(r'\P')
    return sheets._writable_field(''.join(lines)) and all(
        sheets._writable_field(line) for line in lines if line.strip())


def _note_changes(sheet,rules,window,find_only=False):
    replacements=dict(rules)
    pattern=re.compile('|'.join(map(re.escape,replacements)))
    changes=[]
    for item in sheet['texts']:
        x,y,_=item['position']
        if window and not (window[0]<=x<=window[2] and window[1]<=y<=window[3]):
            continue
        text=item['text']
        if not window and not re.match(r'^技\s*术\s*要\s*求(?:[:：]|\\P|$)',text.strip()):
            continue
        lines=text.split(r'\P')
        if not any(pattern.search(line) for line in lines):
            continue
        if find_only:
            changes.append(dict(index=item['index'],position=item['position'],old=text))
            continue
        if (item['protected'] or not _writable_note(text) or
                any(c in text.replace(r'\P','') for c in '\\%{}') or
                any(ord(c)<32 for c in text)):
            raise ValueError('目标文字受保护、含签审信息或含无法保真的格式码。')
        changed=r'\P'.join(pattern.sub(lambda m: replacements[m[0]],line) for line in lines)
        if changed==text:
            continue
        if not _writable_note(changed):
            raise ValueError('不允许写入签审文字。')
        if len(changed.encode('utf-16-le'))>2048 or text.count(r'\P')!=changed.count(r'\P'):
            raise ValueError('替换将改变换行或超出长度。')
        changes.append(dict(index=item['index'],position=item['position'],old=text,new=changed,
                            check_fit=len(changed)>len(text)))
    if not find_only and len(changes)>16:
        raise ValueError('每张最多替换 16 个文字对象，请缩小范围。')
    return changes


def _write_text(data,before,changes,payload):
    try:
        after,saved=design._request(data,'edit_text_copy',payload)
        design._verify(before,after)
        edits={c['index']:c['new'] for c in changes}
        expected=[dict(t,text=edits.get(t['index'],t['text'])) for t in before['texts']]
        if after.get('texts')!=expected or saved==data:
            raise ValueError('文字、位置或样式回读不符，未发布。')
        return after,saved
    except design._ReceiptError as e:
        return e.result,None


def caxa_replace_notes(folder_path:str,output_folder:str,old_text:str,new_text:str,files:list[str]|None=None,
                       window:list[float]|None=None,recursive:bool=False,preview_id:str|None=None) -> dict:
    """CRX 1.4 在单页副本上逐字替换技术要求，先预览完整旧文及新文，确认后另存至全新目录。

    默认仅匹配直接 Text 中以“技术要求：”开头的内容。指定 window=[左,下,右,上] 则按插入点选区内直接文字。
    不改块、属性、尺寸、签审或格式控制符。只发布命中副本，核对位置、字高、角度、宽度系数及换行；排版另核。
    """
    return _replace_note_rules(folder_path,output_folder,[(old_text,new_text)],files,window,recursive,preview_id)


def _validate_notes(rules,window,find_only=False):
    if not rules or len(dict(rules))!=len(rules):
        raise ValueError('请填写规则，查找文字不能重复。')
    for old,new in rules:
        value=old if find_only else old+new
        if (not old.strip() or (not find_only and (not new.strip() or old==new)) or
                any(ord(c)<32 or c in '\\%{}' for c in value) or
                any(c in value for c in ('签字','签审','审核','批准'))):
            raise ValueError('请填写普通单行文字，不含签审或格式码。替换时新旧文字须非空且不同。')
    if window is not None and (len(window)!=4 or not all(-1e8<=v<=1e8 for v in window) or not (window[0]<window[2] and window[1]<window[3])):
        raise ValueError('无效选区。')


@batch._desktop_operation()
def _replace_note_rules(folder_path,output_folder,rules,files,window,recursive,preview_id=None,*,find_only=False,
                        diagnostics=None):
    _validate_notes(rules,window,find_only)
    if find_only:
        root=Path(folder_path).resolve(strict=True)
        out=None
    else:
        root,out=batch._folders(folder_path,output_folder)
    if files is not None and (not files or len(set(files))!=len(files)):
        raise ValueError('请选择不重复的相对路径。')
    selection=None if files is None else dict.fromkeys(files,{})
    paths=batch._selection(root,recursive,selection)
    rows,jobs,versions,skipped=[],{},{},[]
    if diagnostics is not None:
        diagnostics.update(skipped=skipped,errors=[])
    for name,(path,_) in paths.items():
        if diagnostics is not None:
            diagnostics['file']=name
        data=exb._read_bytes(path)
        versions[name]=exb._revision(data)
        try:
            sheet,_=design._request(data,'inspect_text_copy')
        except design._ReceiptError as e:
            return dict(e.result,file=name)
        try:
            sheets._check_page(sheet,sheet['space_name'])
            changes=_note_changes(sheet,rules,window,find_only)
            if changes and not find_only:
                if any(r['output_name'].casefold()==path.name.casefold() for r in rows):
                    raise ValueError('输出同名，请分批。')
                payload=sheets._payload(sheet['space_name'],[f"{c['index']}\t{c['old']}\t{c['new']}" for c in changes])
        except ValueError as exc:
            if diagnostics is None or preview_id is not None:
                raise
            diagnostics['errors'].append(dict(file=name,message=str(exc)))
            continue
        if not changes:
            skipped.append(name)
            continue
        if find_only:
            rows.append(dict(file=name,changes=changes))
            continue
        rows.append(dict(file=name,output_name=path.name,source_revision=versions[name],changes=changes))
        jobs[name]=(path,sheet,payload)
    if diagnostics is not None:
        diagnostics.pop('file',None)
    def unchanged():
        if batch._selection(root,recursive,selection)!=paths or (out and out.parent.resolve(strict=True)!=out.parent):
            raise ValueError('文件范围或输出路径改变。')
        for name,(path,_) in paths.items():
            batch._read_unchanged(path,versions[name])
    unchanged()
    if diagnostics is not None and diagnostics['errors']:
        return dict(state='notes_blocked',published=False,drawings=rows,**diagnostics)
    if find_only:
        return dict(state='searched',drawings=rows,skipped=skipped,published=False)
    plan=dict(operation='replace_notes',folder_path=str(root),output_folder=str(out),window=window,drawings=rows,
              skipped=skipped,source_revisions=versions)
    if len(rules)==1:
        plan.update(old_text=rules[0][0],new_text=rules[0][1])
    else:
        plan.update(rules=rules)
    if not rows:
        return dict(plan,state='no_matches',published=False)
    if preview_id is None:
        return dict(plan,state='preview',preview_id=_stamp(plan),published=False)
    if preview_id!=_stamp(plan):
        raise ValueError('原图或选区发生变化，请重新预览。')
    failure=batch._publish_set(out,rows,jobs,unchanged,writer=_write_text,report={'operation':'replace_notes'})
    return failure or dict(plan,state='notes_verified',published=True,layout_verified=False)
