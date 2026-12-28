"""Offline XLSX transport. Validation and publication remain with the drawing tools."""
import json
import math
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


def _formula(n):
    return f'=IF(OR(H{n}="",I{n}=""),"",IFERROR(H{n}*I{n},"待核对"))'


def _read(data, mode):
    book = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    try:
        series = mode == '--read-series'
        bom = mode == '--read-bom'
        if not (1 <= len(book.sheetnames) <= 3 if series else len(book.sheetnames) == 2):
            raise ValueError('填写表页数不符。')
        tabs = []
        for sheet in book.worksheets:
            sheet.reset_dimensions()
            grid = []
            for i, row in enumerate(sheet.iter_rows(), 1):
                if i > (4097 if bom else 129) or len(row) > 19:
                    raise ValueError('超出填写表范围。')
                values = []
                for j, cell in enumerate(row, 1):
                    v = cell.value
                    if bom and sheet.title == '明细填写' and i > 1 and j == 16:
                        if cell.data_type != 'f' or v != _formula(i):
                            raise ValueError('请保留试算总重公式。')
                        v = ''
                    elif cell.data_type in ('f','e') or (v is not None and not isinstance(v,str)
                            and not (series and type(v) in (float,int) and math.isfinite(v))):
                        raise ValueError(f'{sheet.title} 第 {i} 行第 {j} 列不是允许的原始值。')
                    values.append('' if v is None else v)
                if grid:
                    if bom and sheet.title == '明细填写' and len(values)<16:
                        raise ValueError('缺少试算总重公式。')
                    values.extend([''] * (len(grid[0])-len(values)))
                grid.append(values)
            tabs.append(dict(name=sheet.title,data=grid))
        return json.dumps(tabs,ensure_ascii=False).encode()
    finally:
        book.close()


def workbook(data, operation):
    if operation in ('--read-title','--read-bom','--read-series'):
        return _read(data,operation)
    report = json.loads(data)
    tabs = report.get('tabs')
    if tabs is None:
        tabs = [dict(name='分类汇总',headers=['组号','分类依据','分组名称','单位','明细行数','数量合计'],
                     rows=[[g[k] for k in ('id','kind','label','unit','rows','total')] for g in report['groups']]),
                dict(name='原始明细',headers=report['headers'],rows=report['rows']),
                dict(name='范围',headers=['图纸','范围','数量合计','说明'],
                     rows=[[report['title'],report['scope'],report['total'],'材料和采购为不同分组，不可相加。空白合计需核对。']])]
    book = Workbook()
    book.remove(book.active)
    for tab in tabs:
        sheet = book.create_sheet(tab['name'])
        sheet.freeze_panes = 'A2'
        widths = [12]*len(tab['headers'])
        for i,row in enumerate([tab['headers'],*tab['rows']],1):
            if len(row)!=len(widths):
                raise ValueError('报表列数不一致。')
            for j,value in enumerate(row,1):
                if isinstance(value,str) and len(value)>32767:
                    raise ValueError('单元格内容过长，未发布。')
                cell = sheet.cell(i,j,value)
                if isinstance(value,str):
                    cell.data_type = 's'
                if i>1 and (report.get('titleWorkbook') or report.get('bomWorkbook')):
                    cell.number_format='@'
                if i>1 and sheet.title=='明细填写' and report.get('bomWorkbook') and j==16:
                    cell.value = _formula(i)
                    cell.number_format='0.########'
                if i==1:
                    cell.font=Font(bold=True,color='FFFFFF')
                    cell.fill=PatternFill('solid',fgColor='145968')
                elif ((sheet.title=='图纸填写' and j>=3) or
                      ('editable' in tab and j-1 in tab['editable'][i-2])):
                    cell.fill=PatternFill('solid',fgColor='FFF0BE')
                cell.alignment=Alignment(vertical='center',wrap_text=True)
                widths[j-1]=max(widths[j-1],min(54,len(str(value or '').encode('utf8'))+3))
        sheet.auto_filter.ref=sheet.dimensions
        for j,width in enumerate(widths,1):
            sheet.column_dimensions[get_column_letter(j)].width=width
    target=Path(operation)
    with target.open('xb') as f:
        book.save(f)
    reopened=load_workbook(target,read_only=True,data_only=False,keep_links=False)
    try:
        for original,actual in zip(book.worksheets,reopened.worksheets,strict=True):
            for expected,row in zip(original.rows,actual.rows,strict=True):
                for old,new in zip(expected,row,strict=True):
                    if (old.value if old.value!='' else None)!=new.value or (old.data_type=='f')!=(new.data_type=='f'):
                        raise ValueError(f'工作簿重读不一致：{original.title} {old.coordinate}')
    finally:
        reopened.close()
    return b''
