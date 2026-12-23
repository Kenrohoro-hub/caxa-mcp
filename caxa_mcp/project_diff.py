"""Compare two saved engineering projects by title number, never by filename."""
from collections import Counter, defaultdict
import json
from pathlib import Path
from typing import Literal

from . import drawing_set, exb_workflow as exb, reports, review, sheets


def _index(scan, side, issues):
    known, blocked, uncertain_names = {}, set(), set()
    for d in scan['drawings']:
        key = d.get('number', '').casefold()
        if not key or {'duplicate_number', 'ambiguous_title'} & set(d['flags']):
            blocked.add(key)
            uncertain_names.update((Path(d['file']).stem.casefold(), d['file'].casefold()))
        else:
            known[key] = d
        if d.get('note'):
            issues.append(dict(side=side, file=d['file'], issue='incomplete_reader'))
    issues.extend(dict(i, side=side) for i in scan['issues'] if i['issue'] not in
                  ('filename_differs', 'name_differs', 'material_differs'))
    return known, blocked, uncertain_names


def _impacts(scan, side, changed, known, issues):
    # Each path is an actual series of uniquely resolved, visible BOM references.
    valid = {d['file'] for d in known.values()}
    parents = defaultdict(list)
    for p in scan['parts']:
        if p['match'] != 'matched' or p['file'] not in valid or 'duplicate_serial' in p['flags']:
            continue
        target = p['candidates'][0]
        if target in valid:
            parents[target].append((p['file'], p['table_index'], p['row']))
    count = 0
    for key in sorted(changed & known.keys()):
        d = known[key]
        stack = [([d['file']], [])]
        while stack:
            path, rows = stack.pop()
            for parent, table, row in parents[path[0]]:
                count += 1
                if count > 8192:
                    raise ValueError('More than 8192 affected references per project. Select a smaller scope.')
                if parent in path or len(path) >= 32:
                    issues.append(dict(side=side, issue='cycle' if parent in path else 'depth_limit',
                                       file=parent, path=[parent, *path], number=d['number']))
                    continue
                chain = [parent, *path]
                links = [dict(table_index=table, row=row), *rows]
                yield dict(side=side, number=d['number'], assembly=parent, path=chain, links=links)
                stack.append((chain, links))


def _history(path):
    if not path:
        return {}, None
    file = Path(path)
    if not file.is_absolute() or file.suffix.lower() != '.json' or file.is_symlink() or not file.is_file():
        raise ValueError('请选择改号产生的 changes.json 绝对路径。')
    with file.open('rb') as f:
        data = f.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('改号清单超过 8 MiB。')
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError('改号清单存在重复键。')
        return dict(pairs)
    m = json.loads(data, object_pairs_hook=unique)
    if not isinstance(m, dict) or m.get('operation') != 'renumber_drawing_set':
        raise ValueError('文件不是整套改号清单。')
    mapping, rows = m.get('number_map'), m.get('drawings')
    if not isinstance(mapping, dict) or not mapping or not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError('改号清单缺少对应关系。')
    result, targets = {}, set()
    for r in rows:
        if not isinstance(r, dict) or not all(isinstance(r.get(k), str) and r[k].strip() for k in
                ('old_number', 'number', 'file', 'output_name', 'source_revision', 'output_revision')):
            raise ValueError('改号清单缺少图号、文件名或摘要。')
        old, new = r['old_number'], r['number']
        if (old.casefold() in result or new.casefold() in targets or mapping.get(old, old) != new
                or any(len(r[k]) != 64 or set(r[k]) - set('0123456789abcdef') for k in ('source_revision','output_revision'))):
            raise ValueError('改号清单不唯一或摘要格式不符。')
        result[old.casefold()] = r
        targets.add(new.casefold())
    if mapping != {r['old_number']: r['number'] for r in rows if r['old_number'] != r['number']}:
        raise ValueError('改号明细与映射不匹配。')
    return result, exb._revision(data)


def _diff(old, new, history=None):
    issues, changes, changed = [], [], set()
    a, blocked_a, names_a = _index(old, 'before', issues)
    b, blocked_b, names_b = _index(new, 'after', issues)
    history = history or {}
    mapping = {r['old_number']: r['number'] for r in history.values() if r['old_number'] != r['number']}
    remap = {}
    for key, r in history.items():
        target = r['number'].casefold()
        left, right = a.get(key), b.get(target)
        if (not left or r['file'] != left['file'] or left['number'] != r['old_number'] or
                r['source_revision'] != left['revision'] or target in blocked_b or
                target != key and (target in a or target in blocked_a or key in b or key in blocked_b)):
            raise ValueError(f"改号清单与原图或唯一图号冲突：{r['old_number']}")
        if right and (right['number'] != r['number'] or (right['file'] != r['output_name'] and
                                                       right['revision'] != r['output_revision'])):
            raise ValueError(f"改号后的文件名、摘要和图号无法共同确认：{r['number']}")
        remap[key] = target
    # Match a pair once. Trace each side's impacts using its own title index.
    inverse = {v:k for k,v in remap.items()}
    for key in sorted(a.keys() | {inverse.get(k,k) for k in b}):
        target = remap.get(key, key)
        left, right = a.get(key), b.get(target)
        info = dict(number=(right or left)['number'], before_file=left and left['file'], after_file=right and right['file'])
        if key in blocked_a or target in blocked_b or (not left and (key in names_a or right['file'].casefold() in names_a)) or (not right and (target in names_b or left['file'].casefold() in names_b)):
            issues.append(dict(info, issue='unresolved_counterpart', side='both'))
            continue
        if not left or not right:
            changes.append(dict(info, section='file', operation='added' if right else 'removed'))
            changed.add(key)
            continue
        record = history.get(key)
        if key != target:
            changes.append(dict(info, section='file', operation='renumbered', before=left['number'], after=right['number']))
            changed.add(key)
        if left['file'] != right['file'] and (not record or key == target or record['output_name'] != right['file']):
            changes.append(dict(info, section='file', operation='renamed'))
            changed.add(key)
        if record and record['output_revision'] != right['revision']:
            issues.append(dict(info, side='after', issue='changed_since_renumber'))
            changed.add(key)
        before, after = old['snapshots'][left['file']], new['snapshots'][right['file']]
        differences, unknown = review._compare(before, after, fields_only=True)
        for section in unknown:
            issues.append(dict(info, side='both', issue='unresolved_' + section))
        if differences or left['revision'] != right['revision']:
            changed.add(key)
            if not differences:
                changes.append(dict(info, section='file', operation='other_bytes_changed'))
            for item in differences:
                section = item['section']
                if (record and key != target and section in ('title','frame') and
                        item['key'].strip() in drawing_set.TITLE_ALIASES['number'] and
                        item['before'] == left['number'] and item['after'] == right['number']):
                    continue
                if section == 'bom_row' and 'operation' not in item:
                    x, y = item['before'], item['after']
                    cols = sorted(k for k in x.keys() | y.keys() if x.get(k) != y.get(k))
                    if record and before['tables'] and after['tables']:
                        def code_header(sheet):
                            t = sheet['tables'][0]
                            fields, ambiguous = sheets._columns(t['headers'], t['rows'])
                            if not ambiguous and 'code' in fields:
                                return t['headers'][fields['code']]
                        code = code_header(before)
                        if code in cols and code == code_header(after) and x[code] in mapping and mapping[x[code]] == y[code]:
                            changes.append(dict(info, section='bom_row', key=item['key'], operation='reference_updated',
                                                before=x[code], after=y[code], changed_columns=[code]))
                            cols.remove(code)
                    if not cols:
                        continue
                    item = dict(item, changed_columns=cols, before={c:x.get(c) for c in cols}, after={c:y.get(c) for c in cols})
                changes.append(dict(info, **item))
    impacts = list(_impacts(old, 'before', changed, a, issues))
    impacts.extend(_impacts(new, 'after', {remap.get(k,k) for k in changed}, b, issues))
    return changes, impacts, issues, len(changed)


def _workbook(changes, impacts, issues, source, revision):
    labels = {**drawing_set._LABELS, 'before': '旧版', 'after': '新版', 'both': '两版', 'added': '新增',
              'removed': '移除', 'renumbered': '图号变更', 'reference_updated': '联动改号', 'changed_since_renumber': '改号后内容变化，请复核',
              'renamed': '改名或移动', 'other_bytes_changed': '文件内容有其他变化',
              'file': '文件', 'title': '标题栏', 'frame': '图框', 'bom': '明细表', 'bom_row': '明细行',
              'sheet': '图页', 'add': '新增', 'remove': '移除', 'incomplete_reader': '未完整解析',
              'cycle': '循环引用', 'depth_limit': '超出深度上限', 'unresolved_bom': '无法按序号对比明细',
              'unresolved_title': '标题栏有歧义', 'unresolved_frame': '图框有歧义',
              'unresolved_counterpart': '另一版图号不唯一或仅文件名匹配'}
    def value(v):
        if isinstance(v, dict):
            return '；'.join(f'{k}：{x or ""}' for k, x in v.items())
        return '；'.join(map(str, v)) if isinstance(v, list) else v
    return {'tabs': [
        {'name': '对比范围', 'headers': ['来源', '变更项', '影响路径', '待核对', '版本', '说明'],
         'rows': [['离线显示缓存' if source == 'offline' else '原生已保存图页', len(changes), len(impacts),
                   len(issues), revision, '按标题栏图号匹配；不核验全图几何。影响路径仅含可确认的引用。']]},
        {'name': '工程变更', 'headers': ['图号', '旧文件', '新文件', '区域', '字段或序号', '操作', '旧值', '新值', '变更列'],
         'rows': [[i['number'], i['before_file'], i['after_file'], labels[i['section']], i.get('key'),
                   labels[i['operation']] if 'operation' in i else '修改', value(i.get('before')), value(i.get('after')),
                   value(i.get('changed_columns'))] for i in changes]},
        {'name': '受影响装配', 'headers': ['版本', '变更图号', '受影响装配', '引用路径', '明细表及行号'],
         'rows': [[labels[i['side']], i['number'], i['assembly'], ' → '.join(i['path']),
                   ' → '.join(f"{r['table_index']+1}:{r['row']}" for r in i['links'])] for i in impacts]},
        {'name': '待核对', 'headers': ['版本', '问题', '相关文件', '图号或代号', '原行', '说明或路径'],
         'rows': [[labels[i['side']], labels.get(i['issue'], i['issue']), i.get('file') or i.get('after_file') or i.get('before_file'),
                   i.get('number') or i.get('code'), i.get('row'), i.get('detail') or ' → '.join(i.get('path', []))]
                  for i in issues]}]}


def caxa_compare_drawing_sets(before_folder: str, after_folder: str, recursive: bool = False,
                              source: Literal['offline', 'native_file'] = 'offline', offset: int = 0,
                              limit: int = 50, revision: str | None = None, output_path: str | None = None,
                              renumber_manifest: str | None = None) -> dict:
    """Compare two saved EXB folders by unique title number. No drawing edits or filename fallback.

    renumber_manifest 可指定 caxa_renumber_drawing_set 产生的 changes.json 绝对路径，分离改号和其他变更。
    Reports added/removed/renamed files, title, frame, BOM by exact serial and affected ancestor paths
    on each side. Not a geometric comparison. Offline or CRX 0.7 native_file. Each side: 128 EXBs,
    4096 BOM rows. Optional new .xlsx on first page only. Page each list with offset and revision.
    """
    if source not in ('offline', 'native_file') or offset < 0 or not 1 <= limit <= 200 or (offset and (not revision or output_path is not None)):
        raise ValueError('Use a saved source, limit 1–200, and revision without output_path when paging.')
    roots = [drawing_set._root(p) for p in (before_folder, after_folder)]
    if roots[0] == roots[1] or (recursive and (roots[0] in roots[1].parents or roots[1] in roots[0].parents)):
        raise ValueError('Select two distinct, non-overlapping drawing sets.')
    output = reports._output(output_path) if output_path is not None else None
    scans = []
    for side, root in zip(('before', 'after'), roots):
        scan = drawing_set._scan(root, recursive, source, keep_sheets=True)
        if not scan['scan_complete']:
            return dict(scan, side=side)
        scans.append(scan)
    history, digest = _history(renumber_manifest)
    stamp = exb._revision(json.dumps([digest, *[s['revision'] for s in scans]]).encode())
    if revision is not None and revision != stamp:
        raise ValueError('Project comparison changed. Restart with the current drawings.')
    changes, impacts, issues, changed = _diff(*scans, history)

    def unchanged():
        if digest and _history(renumber_manifest)[1] != digest:
            raise ValueError('改号清单已变化。')
        for root, scan in zip(roots, scans):
            drawing_set._unchanged(root, recursive, scan, verify_content=bool(output or history))

    if output:
        receipt = reports._save_excel(output, _workbook(changes, impacts, issues, source, stamp), unchanged)
    else:
        unchanged()
        receipt = {'published': False}
    return dict(state='comparison_partial' if issues else 'projects_compared', source=source, revision=stamp,
                before_folder=str(roots[0]), after_folder=str(roots[1]), recursive=recursive,
                file_counts=[len(s['drawings']) for s in scans], offline_cache=[s['offline_cache'] for s in scans],
                changed_numbers=changed, counts=dict(Counter(c.get('operation') if c['section']=='file' or c.get('operation')=='reference_updated' else c['section'] for c in changes)),
                changes=sheets._page(changes, offset, limit), impacts=sheets._page(impacts, offset, limit),
                issues=sheets._page(issues, offset, limit), full_drawing_verified=False, **receipt)
