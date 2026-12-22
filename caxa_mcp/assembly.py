"""Read-only BOM expansion. Follow only uniquely matched drawing numbers, never filenames."""
from collections import Counter, defaultdict
from decimal import Decimal, localcontext
import json
from typing import Any, Literal

from pydantic import StrictInt

from . import drawing_set, exb_workflow as exb, sheets


def _expand(drawings, parts, root_number, machines, where_used):
    roots = [d for d in drawings if d.get('number','').casefold()==root_number.casefold()]
    if len(roots)!=1 or 'ambiguous_title' in roots[0]['flags']:
        raise ValueError('Require one unambiguous root title number. A filename is not a drawing number.')
    root = roots[0]['file']
    by_file = {d['file']:d for d in drawings}
    children = defaultdict(list)
    for part in parts:
        children[part['file']].append(part)
    if not children[root] and not roots[0].get('table_flags'):
        raise ValueError('No readable assembly BOM on the selected root.')
    totals, warnings, references = defaultdict(Decimal), [], []
    visited, stack = set(), [(root,Decimal(machines),[root])]
    edges = 0
    while stack:
        file, factor, chain = stack.pop()
        visited.add(file)
        d = by_file[file]
        if d.get('table_flags') or 'ambiguous_title' in d['flags'] or not children[file]:
            warnings.append(dict(issue='unresolved_assembly',path=chain,excluded=True))
            continue
        for part in children[file]:
            edges += 1
            if edges>8192:
                raise ValueError('Expansion exceeds 8192 row occurrences. No partial totals returned.')
            code, category, unit = part.get('code',''), part['category'], part.get('unit','')
            state = part['match']
            row = dict(path=chain,table_index=part['table_index'],row=part['row'],code=code,
                       serial=part.get('serial'),match=state,quantity=part.get('quantity'),unit=unit)
            if where_used and code.casefold()==where_used.casefold():
                references.append(row)
            issue = None
            if state not in ('matched','external','standard') or not code:
                issue = state if code else 'missing_code'
            elif 'duplicate_serial' in part['flags']:
                issue = 'duplicate_serial'
            elif 'invalid_quantity' in part['flags'] or not part.get('quantity') or Decimal(part['quantity'])<=0:
                issue = 'invalid_quantity'
            if issue:
                warnings.append(dict(row,issue=issue,excluded=True))
                continue
            child = part['candidates'][0] if state=='matched' else None
            subtotal = factor*Decimal(part['quantity'])
            if child and child in chain:
                warnings.append(dict(row,issue='cycle',target=child,excluded=True))
                continue
            if child and 'ambiguous_title' in by_file[child]['flags']:
                warnings.append(dict(row,issue='ambiguous_title',target=child,excluded=True))
                continue
            if part['flags']:
                warnings.append(dict(row,issue='metadata_differs',details=part['flags'],excluded=False))
            if child and by_file[child].get('table_count'):
                if len(chain)>=32:
                    warnings.append(dict(row,issue='depth_limit',target=child,excluded=True))
                elif unit not in ('','件','套','台','个','组','pcs','pc') or Decimal(part['quantity'])%1:
                    warnings.append(dict(row,issue='assembly_unit_or_fraction',target=child,excluded=True))
                else:
                    stack.append((child,subtotal,[*chain,child]))
                continue
            if state=='standard':
                category='标准代号待核对'
            # Preserve unmatched unit strings and conflicting metadata as separate totals.
            key = code,unit,category,part.get('name',''),part.get('material',''),child
            totals[key] += subtotal
            if child:
                visited.add(child)
    items=[dict(code=k[0],unit=k[1],category=k[2],name=k[3],material=k[4],file=k[5],
                known_quantity=format(q,'f')) for k,q in sorted(totals.items(),key=lambda kv:kv[0][:5])]
    return root,items,warnings,references,visited,edges


def caxa_analyze_assembly(folder_path: str, root_number: str, machines: StrictInt = 1,
                          where_used: str | None = None, recursive: bool = False,
                          source: Literal['offline','native_file'] = 'offline', offset: int = 0,
                          limit: int = 50, revision: str | None = None) -> dict[str, Any]:
    """Expand one saved EXB assembly by title number; report known leaf quantities, issues and reference paths.

    machines is 1–100000. Specify where_used for occurrences of an exact code within this root. No
    filename inference or unit conversion. Unresolved quantities and cycles are excluded and reported.
    Not a procurement list. Cached displays are not proof of complete quantities. Page each result list
    with the same request, offset and revision. No drawing changes, window switching or Excel dependency.
    """
    if source not in ('offline','native_file') or not root_number.strip() or (where_used is not None and not where_used.strip()):
        raise ValueError('Choose a saved source and nonblank drawing codes.')
    if type(machines) is not int or not 1<=machines<=100000 or offset<0 or not 1<=limit<=200 or (offset and not revision):
        raise ValueError('Use machines 1–100000, offset >=0, limit 1–200 and revision when paging.')
    root = drawing_set._root(folder_path)
    scan = drawing_set._scan(root,recursive,source)
    if not scan.get('scan_complete'):
        return scan
    stamp = exb._revision(json.dumps([scan['revision'],root_number,machines,where_used]).encode())
    if revision is not None and revision!=stamp:
        raise ValueError('Assembly inputs changed. Restart the analysis.')
    with localcontext() as ctx:
        # Up to 32 levels of the reader's 15 integer and 8 fractional digits plus aggregation.
        ctx.prec=768
        file,items,issues,refs,visited,edges = _expand(scan['drawings'],scan['parts'],root_number.strip(),
                                                       machines,where_used.strip() if where_used else None)
    if drawing_set._inventory(root,recursive)!=scan['inventory'] or root.resolve(strict=True)!=root:
        raise ValueError('Drawing set changed. Restart the analysis.')
    unreadable=[d['file'] for d in scan['drawings'] if 'unreadable' in d['flags']]
    incomplete=[d['file'] for d in scan['drawings'] if d['file'] in visited and d.get('note')]
    return dict(state='assembly_partial' if issues or unreadable or incomplete else 'assembly_analyzed',
                source=source,root_file=file,machines=machines,revision=stamp,offline_cache=scan['offline_cache'],file_count=len(scan['drawings']),
                row_occurrences=edges,issue_counts=dict(Counter(i['issue'] for i in issues)),
                excluded_branches=sum(i['excluded'] for i in issues),unreadable_files=unreadable,
                incomplete_reader_files=incomplete,known_leaf_totals=sheets._page(items,offset,limit),
                issues=sheets._page(issues,offset,limit),where_used=where_used,references=sheets._page(refs,offset,limit),
                scope='known_leaf_subtotals_only_no_unit_conversion_not_for_purchase',published=False)
