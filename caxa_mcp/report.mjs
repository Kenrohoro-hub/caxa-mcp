// Invoked by reports.py with JSON on stdin. Resolve only from the selected local runtime.
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import { readFileSync } from 'node:fs';

const modulePath = createRequire(process.execPath).resolve('@oai/artifact-tool');
const { Workbook, SpreadsheetFile, FileBlob } = await import(pathToFileURL(modulePath));
const book = Workbook.create({ defaultFont: 'Helvetica Neue' });
const checks = [];
const quantities = '#,##0.########';
const text = s => typeof s === 'string' && s.startsWith('=') ? "'" + s : s;
const width = s => Array.from(String(s ?? ''), c => c.charCodeAt(0) > 255 ? 2 : 1).reduce((a,b) => a+b,0);
function column(n) {
  return n > 26 ? column(Math.floor((n-1)/26)) + column((n-1)%26+1) : String.fromCharCode(64+n);
}
function header(range) {
  range.format = { fill:'#DCEBF1', font:{ bold:true, size:10, color:'#133E50' },
    horizontalAlignment:'center', verticalAlignment:'center', rowHeight:25 };
}
function records(name, headers, rows, index) {
  const sheet = book.worksheets.add(name);
  const data = [headers, ...rows];
  const grid = sheet.getRangeByIndexes(0, 0, data.length, headers.length);
  if (data.some(row => row.some(v => typeof v==='string' && v.length > 32767))) {
    throw Error(`Text exceeds Excel cell limit in ${name}.`);
  }
  grid.values = data.map(row => row.map(text));
  grid.format = { font:{ size:10, color:'#183747' }, wrapText:true, verticalAlignment:'center', rowHeight:21 };
  // Avoid Excel table renaming duplicated or blank source headings.
  if (rows.length && headers.every(h => h && h.length <= 240 && !h.startsWith('=')) &&
      new Set(headers.map(h => h.trim().toLowerCase())).size === headers.length) {
    const table = sheet.tables.add(`A1:${column(headers.length)}${data.length}`, true, `Records${index}`);
    table.style = 'TableStyleLight9';
    table.showFilterButton = true;
  }
  header(grid.getRow(0));
  const widths = headers.map((h,i) => {
    const w = Math.min(54, Math.max(12, width(h)+7, ...rows.map(r => width(r[i])+4)));
    grid.getColumn(i).format.columnWidth = w;
    if (['原行','序号','编号','表序号','材料组','采购组','明细表数','采购判定','数量'].includes(h)) {
      grid.getColumn(i).format.horizontalAlignment='center';
    }
    return w;
  });
  for (let i=0; i<data.length; i++) {
    const lines = Math.max(...data[i].map((v,j) => String(v??'').split('\n').reduce((s,l) => s+Math.max(1,Math.ceil(width(l)/(widths[j]-3))),0)));
    if (lines>1) grid.getRow(i).format.rowHeight = Math.min(400,lines*17+6);
  }
  sheet.freezePanes.freezeRows(1);
  checks.push({ name, row:0, col:0, data });
  return sheet;
}
function bom(report) {
  const {headers, rows, groups, title, scope, total} = report;
  const name='分类汇总';
  const sheet=book.worksheets.add(name);
  sheet.showGridLines=false;
  const detail=records('原始明细', headers, rows, 1);
  const numberFormat=rows.every(row=>row.at(-4)===null || Number.isInteger(row.at(-4)))?'#,##0':quantities;
  const last=rows.length+1;
  const ref = n => `'原始明细'!$${column(n)}$2:$${column(n)}$${last}`;
  const qty = ref(headers.length-3);
  detail.getRangeByIndexes(1, headers.length-4, rows.length,1).setNumberFormat(numberFormat);
  const area = sheet.getRange(`A1:G${8+groups.length}`);
  area.format={font:{size:10,color:'#183747'},rowHeight:21,verticalAlignment:'center'};
  [2,16,16,46,16,16,22].forEach((w,i)=>{ area.getColumn(i).format.columnWidth=w; });
  function line(range, value) {
    const r=sheet.getRange(range);
    r.merge(); r.values=[[text(value)]]; r.format.wrapText=true;
    if (width(value)>104) r.format.rowHeight=Math.min(400,22*Math.ceil(width(value)/104));
  }
  line('B2:G2',title);
  sheet.getRange('B2:G2').format.font={size:14,bold:true,color:'#103B50'};
  sheet.getRange('B2:G2').format.borders={bottom:{style:'thin',color:'#78B1BE'}};
  sheet.getRange('B3').values=[[name]];
  line('B5:G5',scope+'。材料和采购是同一批明细的两种分组，不可相加。');
  sheet.getRange('B6').values=[['数量合计']];
  const totalCell=sheet.getRange('C6');
  if (total !== null) totalCell.formulas=[[`=IF(COUNT(${qty})=ROWS(${qty}),ROUND(SUM(${qty}),8),"待核对")`]];
  else totalCell.values=[['不合计']];
  totalCell.setNumberFormat(numberFormat);
  totalCell.format.horizontalAlignment='right';
  line('D6:G6','  采购仅按明确标注分类。分组对应导出时的明细，修改图纸后请重新导出。');
  sheet.getRange('B6:C6').format.fill='#DAF1ED';
  sheet.getRange('B6:C6').format.font={bold:true,size:10,color:'#12594F'};
  const labels=['组号','分类依据','分组名称','单位','明细行数','数量合计'];
  sheet.getRange('B8:G8').values=[labels]; header(sheet.getRange('B8:G8'));
  const data=groups.map(g=>[g.id,g.kind,g.label,g.unit,g.rows,g.total??'待核对']);
  const body=sheet.getRangeByIndexes(8,1,groups.length,6);
  body.values=data.map(r=>r.map(text));
  body.getColumn(5).setNumberFormat(numberFormat);
  body.getColumn(5).format.horizontalAlignment='right';
  const groupKeys = g => ref(headers.length - (g.kind==='材料'?2:1));
  body.getColumn(4).formulas=groups.map((g,i)=>[`=COUNTIF(${groupKeys(g)},B${9+i})`]);
  for (const [i,g] of groups.entries()) {
    const key=groupKeys(g), r=9+i;
    if (g.total!==null) {
      sheet.getRange(`G${r}`).formulas=[[`=IF(OR(F${r}=0,COUNTIFS(${key},B${r},${qty},"")>0),"待核对",ROUND(SUMIF(${key},B${r},${qty}),8))`]];
    } else sheet.getRange(`G${r}`).format.fill='#FFF0CA';
    if (i===0 || groups[i-1].kind!==g.kind) body.getRow(i).format.borders={top:{style:'thin',color:'#78B1BE'}};
    if (width(g.label)>42) {
      body.getRow(i).format.wrapText=true;
      body.getRow(i).format.rowHeight=Math.min(400,19*Math.ceil(width(g.label)/42));
    }
  }
  if (groups.length>18) sheet.freezePanes.freezeRows(8);
  checks.push({name,row:1,col:1,data:[[title]]}, {name,row:7,col:1,data:[labels,...data]}, {name,row:5,col:2,data:[[total??'不合计']]});
}
const weightFormula = n => `=IF(OR(H${n}="",I${n}=""),"",IFERROR(H${n}*I${n},"待核对"))`;
async function main() {
  const bomEdit=process.argv[2]==='--read-bom';
  const drawingSeries=process.argv[2]==='--read-series';
  if (bomEdit || drawingSeries || process.argv[2]==='--read-title') {
    const input=await SpreadsheetFile.importXlsx(readFileSync(0));
    const tabs=input.worksheets.items;
    if (drawingSeries ? tabs.length<1 || tabs.length>3 : tabs.length!==2) throw Error('Unexpected workbook sheet count.');
    const result=tabs.map(sheet=>{
      const grid=sheet.getUsedRange(true);
      if (!grid || grid.rowIndex!==0 || grid.columnIndex!==0 || grid.rowCount>(bomEdit ? 4097 : 129) || grid.columnCount>19) {
        throw Error(`Invalid workbook grid in ${sheet.name}`);
      }
      const values=grid.values, formulas=grid.formulas;
      for (const [i,row] of values.entries()) for (const [j,v] of row.entries()) {
        if (bomEdit && sheet.name==='明细填写' && i>0 && j===15) {
          if (formulas[i][j]!==weightFormula(i+1)) throw Error(`Keep the weight formula in P${i+1}.`);
          row[j]=''; // Display only. The native write uses exact decimals from the two literal inputs.
          continue;
        }
        if (drawingSeries) {
          if (formulas[i][j] || (v!=null && typeof v!=='string' && !Number.isFinite(v))) {
            throw Error(`Use literal drawing inputs, no formulas: ${sheet.name}!${column(j+1)}${i+1}.`);
          }
          continue;
        }
        if (formulas[i][j] || (v!=null && typeof v!=='string')) {
          throw Error(`Use literal text in ${sheet.name}!${column(j+1)}${i+1}. No formulas, numbers or dates.`);
        }
      }
      return {name:sheet.name, data:values.map(row=>row.map(v=>v??''))};
    });
    process.stdout.write(JSON.stringify(result));
    return;
  }
  const report=JSON.parse(readFileSync(0,'utf8'));
  if (report.tabs) {
    for (const [index, tab] of report.tabs.entries()) {
      const sheet=records(tab.name, tab.headers, tab.rows, index+1);
      if (report.drawingSeries) {
        const body=sheet.getRangeByIndexes(1,0,tab.rows.length,tab.headers.length);
        body.format.fill='#EFF6FD';
        body.format.font={size:10,color:'#145291'};
        body.getColumn(0).setNumberFormat('@');
        body.getColumn(0).format.columnWidth=28;
        if (tab.name==='阶梯轴') {
          body.getColumn(3).format.columnWidth=38;
          body.getColumn(3).setNumberFormat('@');
        }
      }
      if (report.bomWorkbook) {
        const body=sheet.getRangeByIndexes(1,0,tab.rows.length,tab.headers.length);
        body.setNumberFormat('@');
        if (index===0) {
          const totals=body.getColumn(15);
          totals.setNumberFormat(quantities);
          totals.formulas=tab.rows.map((_,i)=>[weightFormula(i+2)]);
          totals.format.fill='#DAF1ED';
          for (const [i,cols] of tab.editable.entries()) for (const j of cols) {
            const cell=sheet.getCell(i+1,j);
            cell.format.fill='#FFF2CC';
            cell.format.font={size:10,color:'#194B91'};
          }
          for (const j of [5,6,9,11,12,13]) body.getColumn(j).format.columnWidth=Math.max(21,body.getColumn(j).format.columnWidth);
        }
      }
      if (report.titleWorkbook) {
        const body=sheet.getRangeByIndexes(1,0,tab.rows.length,tab.headers.length);
        body.setNumberFormat('@');
        if (index===0) {
          const edits=sheet.getRangeByIndexes(1,2,tab.rows.length,tab.headers.length-2);
          edits.format.fill='#FFF2CC';
          edits.format.font={size:10,color:'#194B91'};
          for (let c=2;c<tab.headers.length;c++) {
            const field=body.getColumn(c);
            field.format.columnWidth=Math.max(24,field.format.columnWidth);
          }
        }
      }
      if (tab.name==='模板分组' || tab.name==='字段对比') {
        const overview=tab.name==='模板分组';
        for (const [i,row] of tab.rows.entries()) {
          if (overview) {
            for (let j=2;j<=4;j++) if (row[j]>0) sheet.getCell(i+1,j).format.fill='#FFF0CA';
          } else {
            if (row[4].includes('同名重复')) sheet.getCell(i+1,4).format.fill='#FDE1DB';
            if (['缺少','新增','数量或状态不同'].includes(row[5])) sheet.getCell(i+1,5).format.fill='#FFF0CA';
          }
        }
      }
      if (tab.name==='待核对') sheet.getRange(`B2:B${tab.rows.length+1}`).format.fill='#FFF0CA';
    }
  } else bom(report);
  book.recalculate();
  const file=await SpreadsheetFile.exportXlsx(book);
  await file.save(process.argv[2]);
  const saved=await SpreadsheetFile.importXlsx(await FileBlob.load(process.argv[2]));
  for (const {name,row,col,data} of checks) {
    const range=saved.worksheets.getItem(name).getRangeByIndexes(row,col,data.length,data[0].length);
    const values=range.values, formulas=range.formulas;
    for (const [i,line] of data.entries()) for (const [j,v] of line.entries()) {
      if (report.bomWorkbook && name==='明细填写' && i>0 && j===15) {
        if (formulas[i][j]!==weightFormula(i+1)) throw Error(`Missing weight formula in P${i+1}`);
        continue;
      }
      const value=values[i][j]??'';
      if ((typeof v==='string' && formulas[i][j]) || (v??'')!==value) {
        throw Error(`Unexpected saved value in ${name} ${column(col+j+1)}${row+i+1}`);
      }
    }
  }
}
main().catch(error=>{ console.error(String(error.message).split('\n')[0]); process.exitCode=1; });
