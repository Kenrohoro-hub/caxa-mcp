"""Bounded checks and audited transformations for CRX-readable 2D profiles."""
from copy import deepcopy
import json
import math
from pathlib import Path
from typing import Literal

from . import batch, design, exb_workflow as exb, native_drawing as draw, sheets


def _compare_entity(expected,actual):
    if expected[0]=='A':
        expected=[*expected[:4],expected[3]+(expected[4]-expected[3])%math.tau]
    return draw._same_entity(expected,actual)


def _transformed(items,indices,operation,origin,value):
    x,y,_=draw._point(origin)
    val=draw._number(value)
    if (not indices or any(type(i)!=int or not 1<=i<=len(items) for i in indices) or len(set(indices))!=len(indices)
            or operation not in ('move','rotate','scale','mirror','copy')):
        raise ValueError('请选择不同的有效图元序号和操作。')
    if operation in ('move','copy') and (val or not (x or y)):
        raise ValueError('移动/复制时 origin 为非零位移，value 为 0。')
    if operation=='scale' and (val<=0 or val==1) or operation=='rotate' and val%360==0:
        raise ValueError('非正比例或未发生变化。')
    angle=math.radians(val) if operation in ('rotate','mirror') else 0
    def point(p):
        u,v,z=p
        if z!=0:
            raise ValueError('仅支持 XY 平面。')
        if operation in ('move','copy'):
            q=[u+x,v+y]
        elif operation=='scale':
            q=[x+(u-x)*val,y+(v-y)*val]
        else:
            a=angle*(2 if operation=='mirror' else 1)
            dx,dy=u-x,(v-y)*(-1 if operation=='mirror' else 1)
            q=[x+math.cos(a)*dx-math.sin(a)*dy,y+math.sin(a)*dx+math.cos(a)*dy]
        return draw._point(q)
    result=deepcopy(items)
    for i in indices:
        row=result[i-1]
        if row[0] not in ('L','S','X','C','A'):
            raise ValueError('仅可变换直线、中心线、细线、圆和圆弧。')
        row[1]=point(row[1])
        if row[0] in ('L','S','X'):
            row[2]=point(row[2])
        else:
            if operation=='scale':
                row[2]=draw._number(row[2]*val)
                if row[2]<1e-6:
                    raise ValueError('变换后半径过小。')
            if row[0]=='A':
                if operation=='mirror':
                    row[3],row[4]=2*angle-row[4],2*angle-row[3]
                else:
                    row[3]+=angle;row[4]+=angle
    return result, (val if operation=='scale' else angle)


def _issues(entities,tol):
    if not 0<tol<=1:
        raise ValueError('检查容差应大于 0 且不超过 1 个图纸单位。')
    issues,ends,circles=[],[],[]
    for k,e in enumerate(entities,1):
        if e['type']=='line':
            ends.extend([(k,e['start']),(k,e['end'])])
            if math.dist(e['start'],e['end'])<=tol:
                issues.append(dict(issue='short_edge',index=k))
        elif e['type']=='arc':
            x,y,z=e['center'];r=e['radius']
            for a in (e['start_angle'],e['start_angle']+e['sweep_angle']):
                u=math.radians(a)
                ends.append((k,[x+r*math.cos(u),y+r*math.sin(u),z]))
        elif e['type']=='circle':
            circles.append((k,e))
        for j,other in enumerate(entities[:k-1],1):
            if e['type']!=other['type']:
                continue
            same=False
            if e['type']=='line':
                same=any(math.dist(e['start'],other[a])<=tol and math.dist(e['end'],other[b])<=tol
                         for a,b in [('start','end'),('end','start')])
            elif e['type'] in ('circle','arc'):
                same=math.dist(e['center'],other['center'])<=tol and abs(e['radius']-other['radius'])<=tol
                if e['type']=='arc':
                    same= same and all(abs(math.remainder(e[t]-other[t],360))<1e-7 for t in ('start_angle','sweep_angle'))
            if same:
                issues.append(dict(issue='duplicate_geometry',indices=[j,k]))
    for i,p in ends:
        if not any(i!=j and math.dist(p,q)<=tol for j,q in ends):
            issues.append(dict(issue='open_endpoint',index=i,at=p))
    for i,e in enumerate(entities,1):
        if e['type']!='diameter_dimension':
            continue
        center=[(a+b)/2 for a,b in zip(e['chord'],e['opposite_chord'])]
        candidates=[(j,c['radius']*2) for j,c in circles if math.dist(c['center'],center)<=tol]
        matches=[j for j,d in candidates if abs(d-e['definition_length'])<=tol]
        if len(matches)!=1:
            reason='diameter_ambiguous' if matches else 'diameter_mismatch' if candidates else 'circle_not_found'
            issues.append(dict(issue=reason,index=i,definition=e['definition_length'],candidates=candidates))
    return issues


def caxa_check_profile(file_path:str,file_revision:str|None=None,tolerance:float=.001) -> dict:
    """复核简单 EXB 直接图元：重复线/圆/圆弧、开放端点和直径标注定义值与同心圆直径。

    只能提示疑点，不证明关联、封闭性或显示文字正确。忽略中心线和细线的开放端点。CRX 1.1+，不改图。
    """
    result=draw.caxa_inspect_native_profile(file_path,file_revision)
    if result['state']!='profile_read':
        return result
    issues=_issues(result['entities'],tolerance)
    return dict(state='profile_reviewed',file_revision=result['file_revision'],entity_count=result['entity_count'],
                issues=issues,association_verified=False,display_text_verified=False,tolerance=tolerance)


def caxa_transform_profile(file_path:str,output_path:str,file_revision:str,indices:list[int],
                           operation:Literal['move','rotate','mirror','scale','copy'],origin:list[float],
                           value:float=0,preview_id:str|None=None) -> dict:
    """CRX 1.5 单页 XY 轮廓副本变换。按 inspect_native_profile 返回顺序，索引从 1 开始。

    move/copy: origin=[dx,dy]；rotate/mirror: origin 为基点、value 为逆时针角度/镜轴角度；scale 为正倍数。
    只变换选中的线、圆弧、圆，不自动更新标注或约束；copy 追加同类基本图元，不复制自定义样式。
    先预览，确认后按原参数加 preview_id 另存并重开核对。最多 64 个简单图元。
    """
    if not file_revision or not Path(output_path).is_absolute():
        raise ValueError('请传入原图版本及绝对输出路径。')
    path,data,rev=design._source(file_path,file_revision)
    out=exb._output_path(output_path)
    batch._validate_name(out.name)
    try:
        before,_=design._request(data,'inspect_profile_copy')
        sheets._check_page(before,before['space_name'])
        original=before['drawn']
        if len(original)!=before['scanned_entities'] or len(original)>64:
            raise ValueError('源图元清单不完整。')
        transformed,param=_transformed(original,indices,operation,origin,value)
        if operation=='copy':
            additions=[]
            for i in indices:
                e=draw._profile_entity(transformed[i-1])
                for key in ('start','end','center'):
                    if key in e:
                        e[key]=e[key][:2]
                if e['type']=='arc':
                    e['end_angle']=e['start_angle']+e.pop('sweep_angle')
                    if e['end_angle']>360+1e-8:
                        raise ValueError('暂不追加跨零度的圆弧。')
                    e['end_angle']=min(e['end_angle'],360)
                additions.append(e)
            if len(original)+len(additions)>64:
                raise ValueError('复制后超过 64 个图元。')
            payload,expected=draw._encode(additions,False)
            transformed=original+expected
        else:
            payload=sheets._payload(before['space_name'],[' '.join(map(str,[operation,*origin,param,*indices]))])
        if len(transformed)==len(original) and all(_compare_entity(a,b) for a,b in zip(transformed,original)):
            raise ValueError('操作没有改变轮廓。')
        planned=[draw._profile_entity(e) for e in transformed]
        plan=dict(operation=operation,indices=indices,origin=origin,value=value,file_path=str(path),file_revision=rev,
                  output_path=str(out),expected=planned,review=_issues(planned,.001),updates_dimensions=False)
        stamp=exb._revision(json.dumps(plan,allow_nan=False,sort_keys=True).encode())
        def unchanged():
            batch._read_unchanged(path,rev)
            if out.parent.resolve(strict=True)!=out.parent:
                raise ValueError('输出目录已变化。')
        unchanged()
        if preview_id is None:
            return dict(plan,state='preview',preview_id=stamp,published=False)
        if preview_id!=stamp:
            raise ValueError('变换预览已失效。')
        if operation=='copy':
            _,saved=draw._draw_verified(data,before,expected,payload)
            after,_=design._request(saved,'inspect_profile_copy')
        else:
            after,saved=design._request(data,'transform_copy',payload)
            sheets._check_saved(before,after,[])
            for k in ('data_rows','frame_lines','displayed_numbers'):
                if before[k]!=after[k]:
                    raise ValueError('工程附属对象变化。')
            if [(c['locked'],c['layer']) for c in before['circles']]!=[(c['locked'],c['layer']) for c in after['circles']]:
                raise ValueError('圆图层发生变化。')
        if (not saved or saved==data or len(after['drawn'])!=len(transformed) or
                not all(_compare_entity(a,b) for a,b in zip(transformed,after['drawn']))):
            raise ValueError('目标或非目标图元回读不符。')
        exb._publish(saved,out,unchanged)
        return dict(plan,state='profile_transformed',published=True,reopened_by_crx=True,output_revision=exb._revision(saved))
    except design._ReceiptError as e:
        return e.result
