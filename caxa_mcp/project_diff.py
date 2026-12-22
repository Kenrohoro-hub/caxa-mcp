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
            uncertain_names.add(Path(d['file']).stem.casefold())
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


def _diff(old, new):
    issues, changes, changed = [], [], set()
    a, blocked_a, names_a = _index(old, 'before', issues)
    b, blocked_b, names_b = _index(new, 'after', issues)
    for key in sorted(a.keys() | b.keys()):
        left, right = a.get(key), b.get(key)
        info = dict(number=(right or left)['number'], before_file=left and left['file'], after_file=right and right['file'])
        if key in blocked_a or key in blocked_b or (not left and key in names_a) or (not right and key in names_b):
            issues.append(dict(info, issue='unresolved_counterpart', side='both'))
            continue
        if not left or not right:
            changes.append(dict(info, section='file', operation='added' if right else 'removed'))
            changed.add(key)
            continue
        if left['file'] != right['file']:
            changes.append(dict(info, section='file', operation='renamed'))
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
                if item['section'] == 'bom_row' and 'operation' not in item:
                    x, y = item['before'], item['after']
                    item['changed_columns'] = sorted(k for k in x.keys() | y.keys() if x.get(k) != y.get(k))
                changes.append(dict(info, **item))
    impacts = list(_impacts(old, 'before', changed, a, issues))
    impacts.extend(_impacts(new, 'after', changed, b, issues))
    return changes, impacts, issues, len(changed)


def _workbook(changes, impacts, issues, source, revision):
    labels = {**drawing_set._LABELS, 'before': '旧版', 'after': '新版', 'both': '两版', 'added': '新增',
              'removed': '移除', 'renamed': '改名或移动', 'other_bytes_changed': '文件内容有其他变化',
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
                              limit: int = 50, revision: str | None = None, output_path: str | None = None) -> dict:
    """Compare two saved EXB folders by unique title number. No drawing edits or filename fallback.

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
    stamp = exb._revision(json.dumps([s['revision'] for s in scans]).encode())
    if revision is not None and revision != stamp:
        raise ValueError('Project comparison changed. Restart with the current drawings.')
    changes, impacts, issues, changed = _diff(*scans)

    def unchanged():
        for root, scan in zip(roots, scans):
            drawing_set._unchanged(root, recursive, scan, verify_content=bool(output))

    if output:
        receipt = reports._save_excel(output, _workbook(changes, impacts, issues, source, stamp), unchanged)
    else:
        unchanged()
        receipt = {'published': False}
    return dict(state='comparison_partial' if issues else 'projects_compared', source=source, revision=stamp,
                before_folder=str(roots[0]), after_folder=str(roots[1]), recursive=recursive,
                file_counts=[len(s['drawings']) for s in scans], offline_cache=[s['offline_cache'] for s in scans],
                changed_numbers=changed, counts=dict(Counter(c.get('operation') if c['section']=='file' else c['section'] for c in changes)),
                changes=sheets._page(changes, offset, limit), impacts=sheets._page(impacts, offset, limit),
                issues=sheets._page(issues, offset, limit), full_drawing_verified=False, **receipt)
