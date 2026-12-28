"""Project-level checks, assembly selection and engineering change quantities."""
from collections import Counter, defaultdict
from decimal import Decimal, localcontext
from fnmatch import fnmatchcase
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from . import assembly, batch, drawing_set as ds, exb_workflow as exb, project_diff, reports, requirements, sheets, templates


class Rule(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str = Field(min_length=1,max_length=100)
    kind: Literal['all','assembly','main','subassembly','part']='all'
    template_id: str | None=None
    files: str='*'
    severity: Literal['error','warning','info']='error'
    required: list[Literal['number','name','material']]=Field(default_factory=list)
    title: dict[str,str]=Field(default_factory=dict)
    frame: dict[str,str]=Field(default_factory=dict)
    number_mask: str | None=None
    filename: Literal['number','number_name'] | None=None
    notes: list[str]=Field(default_factory=list,max_length=12)


class NonDrawingRow(BaseModel):
    """Explicit owner and row facts for a shop-made item with no drawing number."""
    model_config = ConfigDict(extra='forbid', strict=True)
    owner: str = Field(min_length=1)
    serial: str = Field(min_length=1)
    name: str = Field(min_length=1)
    remark: str = Field(min_length=1)


class Rulebook(BaseModel):
    model_config = ConfigDict(extra='forbid',strict=True)
    rules: list[Rule]=Field(min_length=1,max_length=48)
    non_drawing_rows: list[NonDrawingRow]=Field(default_factory=list,max_length=512)
    external_codes: list[str]=Field(default_factory=list,max_length=512)
    warnings: list[str]=Field(default_factory=lambda:['filename_differs','name_differs','material_differs'])


def _policy(path):
    if path is None:
        return None
    file=Path(path)
    if (not file.is_absolute() or file.suffix.lower()!='.json' or file.resolve(strict=True)!=file or
            not file.is_file() or file.stat().st_size>256*1024):
        raise ValueError('请选择独立的规则 JSON 文件（绝对路径，最多 256 KiB）。')
    def unique(pairs):
        if len(dict(pairs))!=len(pairs):
            raise ValueError('规则中存在重复键。')
        return dict(pairs)
    policy=Rulebook.model_validate(json.loads(file.read_text('utf-8-sig'),object_pairs_hook=unique))
    if set(policy.warnings)-ds._LABELS.keys() or len({r.name for r in policy.rules})!=len(policy.rules):
        raise ValueError('规则名称重复或包含未知警告类型。')
    for rule in policy.rules:
        ds._field_rules(rule.title or None,rule.frame or None)
        if not rule.files or rule.number_mask=='' or any(not x.strip() for x in rule.notes):
            raise ValueError('筛选条件和技术要求不得为空。')
    return policy


def _exceptions(scan, policy):
    if not policy:
        return set()
    owners = {d['file']: d.get('number') for d in scan['drawings']
              if not {'duplicate_number','ambiguous_title'}.intersection(d['flags'])}
    allowed={(r.owner,r.serial,r.name,r.remark) for r in policy.non_drawing_rows}
    keys=set()
    for p in scan['parts']:
        facts=(owners.get(p['file']),p.get('serial'),p.get('name'),p.get('remark'))
        if (p['match']=='unmatched' and p.get('code') in policy.external_codes or
                p['match']=='no_code' and facts in allowed and not p.get('code') and 'duplicate_serial' not in p['flags']):
            keys.add((p['file'],p['table_index'],p['row'],p['match']))
    return keys


def assembly_order(scan, root_number, policy=None):
    """Walk only proven edges. One copy per drawing even when there are several parent paths."""
    drawings={d['file']:d for d in scan['drawings']}
    roots=[d for d in drawings.values() if d.get('number','').casefold()==root_number.strip().casefold()]
    if not root_number.strip() or len(roots)!=1 or 'ambiguous_title' in roots[0]['flags'] or not roots[0].get('is_assembly',roots[0].get('table_count')):
        raise ValueError('根图号须对应唯一、有明细表的装配图，不能按文件名推断。')
    exceptions=_exceptions(scan,policy)
    children=defaultdict(list)
    for p in scan['parts']:
        children[p['file']].append(p)
    ordered,issues,seen=[],[],set()
    def visit(name,parents):
        path=parents+[name]
        if name in parents or len(path)>32:
            issues.append(dict(path=path,issue='cycle' if name in parents else 'depth_limit'))
            return
        if name in seen:
            return
        seen.add(name)
        ordered.append(name)
        d=drawings[name]
        if (d.get('table_flags') or 'ambiguous_title' in d['flags'] or
                d.get('is_assembly',d.get('table_count')) and not children[name]):
            issues.append(dict(path=path,issue='unresolved_assembly'))
            return
        for p in children[name]:
            if 'duplicate_serial' not in p['flags'] and (p['match'] in ('standard','external') or
                    (name,p['table_index'],p['row'],p['match']) in exceptions):
                continue
            if p['match']!='matched' or 'duplicate_serial' in p['flags']:
                issues.append(dict(path=path,issue='duplicate_serial' if 'duplicate_serial' in p['flags'] else p['match'],
                                   code=p.get('code'),row=p['row'],table_index=p['table_index']))
            else:
                visit(p['candidates'][0],path)
    visit(roots[0]['file'],[])
    return ordered,issues


def audit(scan,policy,source,scope=None):
    affected={p['candidates'][0] for p in scan['parts'] if p['match']=='matched'}
    findings, repairs, hits=[],{},Counter()
    included=set(scope) if scope is not None else {d['file'] for d in scan['drawings']}
    exceptions=_exceptions(scan,policy)
    for i in scan['issues']:
        if i['file'] not in included:
            continue
        if (i['file'],i.get('table_index'),i.get('row'),i['issue']) in exceptions:
            findings.append(dict(i,severity='info',rule='明确免附图行'))
            continue
        findings.append(dict(i,severity='warning' if i['issue'] in policy.warnings else 'error',rule='图集一致性'))
    for path,d in zip(scan['inventory'],scan['drawings']):
        name=d['file']
        if name not in included or name not in scan['snapshots']:
            continue
        sheet=scan['snapshots'][name]
        kind=('subassembly' if name in affected else 'main') if d['is_assembly'] else 'part'
        template=templates.template_id(templates.describe(sheet)[0])
        if d.get('note'):
            findings.append(dict(file=name,severity='warning',rule='解析范围',issue='reader_incomplete',detail=d['note']))
        notes=None
        expected={}
        for rule in policy.rules:
            if (rule.kind not in ('all',kind) and not (rule.kind=='assembly' and d['is_assembly']) or
                    rule.template_id is not None and template!=rule.template_id or
                    not fnmatchcase(Path(name).as_posix(),rule.files)):
                continue
            hits[rule.name]+=1
            def add(issue,**fields):
                findings.append(dict(file=name,number=d.get('number'),rule=rule.name,severity=rule.severity,issue=issue,**fields))
            for field in rule.required:
                if not d.get(field) or 'ambiguous_title' in d['flags']:
                    add('required_field',field=field)
            if rule.number_mask and not fnmatchcase(d.get('number',''),rule.number_mask):
                add('number_format',actual=d.get('number'),expected=rule.number_mask)
            if rule.filename:
                try:
                    target=batch._filename(Path(name).name,d,'ambiguous_title' in d['flags'],rule.filename)
                except ValueError:
                    add('filename_unresolved')
                else:
                    if Path(name).name!=target:
                        add('filename',actual=Path(name).name,expected=target)
            fields=ds._field_rules(rule.title or None,rule.frame or None)
            for section,values in fields.items():
                for key,value in values.items():
                    if expected.setdefault((section,key),value)!=value:
                        raise ValueError(f'{name}：规则对 {section}/{key} 要求互相冲突。')
            for item in ds._field_issues(sheet,d,fields):
                findings.append(dict(item,rule=rule.name,severity=rule.severity))
                key,section,value=item['field'],item['section'],item['expected']
                if (item['issue']!='field_differs' or not sheets._writable_field(key) or
                        key.strip() in ds.TITLE_ALIASES['number'] or 'ambiguous_title' in d['flags']):
                    continue
                patch=repairs.setdefault(Path(name).as_posix(),{})
                if value:
                    patch.setdefault(section+'_fields',{})[key]=value
                else:
                    clear=patch.setdefault('clear_'+section+'_fields',[])
                    if key not in clear:
                        clear.append(key)
            if rule.notes:
                if notes is None:
                    try:
                        records,summary=requirements._extract(batch._read_unchanged(path,d['revision']),sheet['space_name'])
                        notes=[r['text'] for r in records if r['kind'] not in ('ordinary','heading')]
                        notes_complete = summary['reader_complete'] and summary['transforms_complete']
                    except (ValueError,OSError,exb._reader().ExbError):
                        notes=False
                if notes is False:
                    add('notes_unreadable')
                else:
                    if not notes_complete:
                        add('notes_partial',detail='离线技术要求未完整解析')
                    for text in rule.notes:
                        if not any(text in n for n in notes):
                            add('note_not_found',expected=text,detail='仅查询离线可见的技术要求候选文字')
    for rule in policy.rules:
        if not hits[rule.name]:
            findings.append(dict(rule=rule.name,issue='rule_not_applied',severity='warning',file=''))
    if not hits:
        findings.append(dict(rule='规则匹配',issue='no_matching_rules',severity='error',file=''))
    return dict(findings=findings,counts=dict(Counter(i['severity'] for i in findings)),hits=dict(hits),repairs=repairs,
                source=source,**ds._file_sources(source, scan),notes_source='offline' if any(r.notes for r in policy.rules) else None)


def _audit_report(result):
    return dict(tabs=[dict(name='工程审图',headers=['等级','文件','规则','问题','字段或编号','明细行','实际','要求','说明'],
        rows=[[{'error':'错误','warning':'警告','info':'提示'}[i['severity']],i['file'],i['rule'],ds._LABELS.get(i['issue'],i['issue']),
               i.get('field') or i.get('code'),i.get('row'),i.get('actual'),i.get('expected'),i.get('detail')] for i in result['findings']]),
        dict(name='规则命中',headers=['规则','匹配图纸数'],rows=[list(pair) for pair in result['hits'].items()])])


def caxa_audit_project(folder_path:str, rules_path:str, source:sheets.SavedSource='offline',
                       recursive:bool=False, output_path:str|None=None, offset:int=0, limit:int=50,
                       revision:str|None=None) -> dict:
    """按企业 JSON 规则分模板、总装/部装/零件核对必填、图号、文件名、阶段格及技术要求。只读。

    可另存全量 .xlsx。repairs 仅建议，核对每格后可交给 caxa_batch_update_titleblocks 的 files 预览；
    禁止据此改号、签审或猜填缺失字段。技术要求用离线可见候选文字。分页须带相同 revision。
    """
    if not 1<=limit<=200 or offset<0 or offset and (output_path or not revision):
        raise ValueError('分页请给出 revision，导出只能在首页。')
    root=ds._root(folder_path)
    policy=_policy(rules_path)
    scan=ds._scan(root,recursive,source,keep_sheets=True)
    if not scan['scan_complete']:
        return scan
    result=audit(scan,policy,source)
    stamp=exb._revision(json.dumps([scan['revision'],policy.model_dump(),result],sort_keys=True).encode())
    if revision and revision!=stamp:
        raise ValueError('图纸或规则已变化。')
    def check():
        if policy!=_policy(rules_path):
            raise ValueError('规则已变化。')
        ds._unchanged(root,recursive,scan,verify_content=True)
    check()
    receipt=reports._save_excel(reports._output(output_path),_audit_report(result),check) if output_path else {'published':False}
    result['findings']=sheets._page(result['findings'],offset,limit)
    return dict(result,state='audit_blocked' if result['counts'].get('error') else 'audit_reviewed',
                revision=stamp,repair_applied=False,**receipt)


def caxa_compare_usage(before_folder:str,after_folder:str,root_number:str,machines:StrictInt=1,
                       after_root_number:str|None=None,source:sheets.SavedSource='offline',
                       recursive:bool=False,renumber_manifest:str|None=None,output_path:str|None=None,
                       offset:int=0,limit:int=50,revision:str|None=None) -> dict:
    """按整机台数比较两版多级末级用量。分类、材料、单位、规格和型号分别列出，不换算，不是采购指令。

    可给改号清单或新版根图号，未解析分支不计入已知小计并单列。可另存新 .xlsx，分页带 revision。
    """
    if type(machines)!=int or not 1<=machines<=100000 or not 1<=limit<=200 or offset<0 or offset and (output_path or not revision):
        raise ValueError('台数须为 1–100000，分页须附版本，不可重复导出。')
    roots=[ds._root(p) for p in (before_folder,after_folder)]
    if roots[0]==roots[1] or recursive and any(a in b.parents for a,b in (roots,roots[::-1])):
        raise ValueError('请提供两套独立工程。')
    scans=[]
    for root in roots:
        scan=ds._scan(root,recursive,source,keep_sheets=bool(renumber_manifest))
        if not scan['scan_complete']:
            return scan
        scans.append(scan)
    history,digest=project_diff._history(renumber_manifest)
    if history:
        project_diff._diff(*scans,history)
    new_root=after_root_number or history.get(root_number.casefold(),{}).get('number',root_number)
    stamp=exb._revision(json.dumps([[s['revision'] for s in scans],root_number,new_root,digest,machines]).encode())
    if revision and revision!=stamp:
        raise ValueError('工程或用量参数已变。')
    issues,changes=[],[]
    with localcontext() as ctx:
        ctx.prec=768
        totals=defaultdict(lambda:[Decimal(0),Decimal(0)])
        for n,(scan,number) in enumerate(zip(scans,(root_number,new_root))):
            _,rows,warnings,_,visited,_=assembly._expand(scan['drawings'],scan['parts'],number,machines,None)
            for d in scan['drawings']:
                if 'unreadable' in d['flags'] or (d['file'] in visited and d.get('note')):
                    warnings.append(dict(issue='reader_incomplete',path=[d['file']],excluded=False))
            issues.extend(dict(i,side=('before','after')[n]) for i in warnings)
            for row in rows:
                code=row['code']
                if not n and row['file']:
                    code=history.get(code.casefold(),{}).get('number',code)
                key=(code,row['name'],row['material'],row['unit'],row['category'],tuple(row['specifications']))
                totals[key][n]+=Decimal(row['known_quantity'])
        for key,(a,b) in sorted(totals.items()):
            if a!=b:
                changes.append(dict(zip(('code','name','material','unit','category','specifications','before','after','delta'),
                                        (*key,format(a,'f'),format(b,'f'),format(b-a,'f')))))
    def check():
        if project_diff._history(renumber_manifest)[1]!=digest:
            raise ValueError('改号记录已变化。')
        for root,scan in zip(roots,scans):
            ds._unchanged(root,recursive,scan,verify_content=True)
    check()
    receipt={'published':False}
    if output_path:
        report=dict(tabs=[dict(name='已知用量差量',headers=['编号','名称','材料','单位','来源','原用量','新用量','增减','规格与型号'],
                               rows=[[i['code'],i['name'],i['material'],i['unit'],i['category'],i['before'],
                                      i['after'],i['delta'],assembly._spec_text(i)] for i in changes]),
                          dict(name='核算范围',headers=['原根图号','新根图号','台数','说明'],rows=[[root_number,new_root,machines,'仅已知用量，未核分支未计入；不可直接用于采购。']]),
                          dict(name='待核对',headers=['版本','原因','路径','明细行','是否排除'],rows=[[i['side'],i['issue'],' → '.join(i['path']),i.get('row'),'是' if i['excluded'] else '否'] for i in issues])])
        receipt=reports._save_excel(reports._output(output_path),report,check)
    return dict(state='usage_partial' if issues else 'usage_compared',revision=stamp,machines=machines,
                changes=sheets._page(changes,offset,limit),issues=sheets._page(issues,offset,limit),
                excluded_branches=sum(i['excluded'] for i in issues),procurement_approved=False,**ds._file_sources(source, *scans),**receipt)
