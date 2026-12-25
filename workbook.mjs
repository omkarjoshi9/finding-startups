import fs from "node:fs/promises";
import assert from "node:assert/strict";
import { FileBlob, SpreadsheetFile, Workbook } from "@oai/artifact-tool";

const root = process.argv[2];
const output = root + "/pune_startups.xlsx";
const tabs = JSON.parse(await fs.readFile(root + "/tables.json", "utf8"));
const workbook = Workbook.create({defaultFont: "Helvetica Neue"});
const sheets = [];
for (const [name, [headers, ...rows]] of tabs) {
  for (let offset = 0; offset < Math.max(rows.length, 1); offset += 1048575) {
    const title = offset ? name + "_" + (offset / 1048575 + 1) : name;
    const sheet = workbook.worksheets.add(title);
    console.log("Building",title);
    const data = [headers, ...rows.slice(offset, offset + 1048575)];
    if (data.length === 1) data.push(headers.map(() => null));
    const cols = headers.length;
    const range = sheet.getRangeByIndexes(0, 0, data.length, cols);
    const urls = [];
    const widths = headers.map((header, j) => {
      if (name === "Run_Info") return [260, 365, 480, 255][j];
      if (/^(Company|Display name|Title|Fresher salary|Sector|Stage|Salary role|Locality|Role|Degree|Experience|Headquarters)/.test(header)) return 215;
      if (/presence|Why ranked|Reason|Value|Page or field|Locator|Raw|Conversion/.test(header)) return 390;
      if (/URL|Website|Careers|Origin group|evidence|[Ii][Dd]|Eligibility|eligibility|[Ss]tatus|[Ee]ntity/.test(header)) return 195;
      return Math.min(255, Math.max(112, header.length*6+30));
    });
    const matrix = data.map((row, i) => row.map((value, j) => {
      if (typeof value !== "string") return value;
      if (!value) return null;
      if (/^https?:\/\/[^\s"]+$/i.test(value) && value.length <= 255) {
        const label = new URL(value).hostname.replace(/^www\./,"");
        urls.push([i,j,value,label]);
        return label;
      }
      if (/^\d{4}-\d\d-\d\d$/.test(value) && /date|posted|deadline|checked/i.test(headers[j])) {
        sheet.getCell(i,j).setNumberFormat("yyyy-mm-dd");
        return Date.parse(value+"T00:00:00Z")/86400000+25569;
      }
      return /^\s*[=+@-]/.test(value) ? "'" + value : value;
    }));
    range.values = matrix;
    const table = sheet.tables.add(range.address.split("!").pop(), true, "Data_" + title);
    table.style = "TableStyleLight1";
    table.showFilterButton = true;
    sheet.freezePanes.freezeRows(1);
    sheet.freezePanes.freezeColumns(name === "01_Random" || name === "02_Ranked" ? 2 : 1);
    range.format.font = {name:"Helvetica Neue",size:10,color:"#183449"};
    range.format.wrapText = true;
    range.format.verticalAlignment = "center";
    for (const [j, width] of widths.entries()) {
      const col = sheet.getRangeByIndexes(0,j,data.length,1);
      col.format.columnWidth = width / 7;
      if (headers[j] === "Coverage") col.setNumberFormat("0%");
      if (/LPA|^Score|^High$|^Low$/.test(headers[j])) col.setNumberFormat("0.00");
    }
    for (const [i,row] of matrix.entries()) {
      const lines = Math.max(1,...row.map((v,j) => Math.ceil(String(v??"").length*7.7/(widths[j]-18))));
      sheet.getRangeByIndexes(i,0,1,cols).format.rowHeight = i ? Math.min(400,lines*14+12) : 39;
      if (i) sheet.getRangeByIndexes(i,0,1,cols).format.fill = i%2===0 ? "#F0F7F8" : "#FFFFFF";
    }
    const head = sheet.getRangeByIndexes(0,0,1,cols);
    head.format.fill = "#D4EBEE";
    head.format.font = {name:"Helvetica Neue",size:10,bold:true,color:"#103F4E"};
    head.format.horizontalAlignment = "center";
    if (name === "01_Random" || name === "02_Ranked") {
      sheet.getRangeByIndexes(1,0,data.length-1,1).format.horizontalAlignment = "center";
      sheet.getRangeByIndexes(1,1,data.length-1,1).format.font.bold = true;
    }
    for (const [i,j,url,label] of urls) {
      const cell = sheet.getCell(i,j);
      cell.formulas = [['=HYPERLINK("' + url + '","' + label + '")']];
      cell.format.font = {name:"Helvetica Neue",size:10,color:"#075EAD",underline:"single"};
    }
    sheets.push({title, matrix, urls});
  }
}
workbook.recalculate();
await (await SpreadsheetFile.exportXlsx(workbook)).save(output);
const saved = await SpreadsheetFile.importXlsx(await FileBlob.load(output));
await fs.mkdir(root + "/previews", {recursive:true});
for (const [index, {title,matrix,urls}] of sheets.entries()) {
  const sheet = saved.worksheets.getItemAt(index);
  assert.equal(sheet.name,title);
  const actual = sheet.getRangeByIndexes(0,0,matrix.length,matrix[0].length).values;
  for (const [i,row] of matrix.entries()) {
    for (const [j,value] of row.entries()) {
      assert.equal(actual[i][j] ?? null, value, title+" ("+i+","+j+"): "+actual[i][j]+" != "+value);
    }
  }
  for (const [i,j,url] of urls) assert(sheet.getCell(i,j).formulas[0][0].includes('"'+url+'"'));
  const preview = await saved.render({sheetName:title,range:"A1:"+String.fromCharCode(64+Math.min(7,matrix[0].length))+Math.min(5,matrix.length),scale:1,format:"png"});
  await fs.writeFile(root + "/previews/"+title+".png",new Uint8Array(await preview.arrayBuffer()));
}
console.log("Reopened and checked",sheets.length,"sheets");
