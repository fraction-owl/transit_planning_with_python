// Optional Excel renderer for otp_runtime_from_tides.py --schedule-views.
// Run with Node.js and @oai/artifact-tool in an environment that provides it.
import fs from "node:fs/promises";
import path from "node:path";
import { Workbook, SpreadsheetFile } from "@oai/artifact-tool";

function column(number) {
  let letters = "";
  for (; number > 0; number = Math.floor((number - 1) / 26)) {
    letters = String.fromCharCode(65 + (number - 1) % 26) + letters;
  }
  return letters;
}

function addPage(book, page, index) {
  // Numbering avoids collisions, forbidden characters and Excel's tab length limit.
  const sheet = book.worksheets.add(String(index + 1) + " " + page.mode);
  sheet.showGridLines = false;
  const range = addr => sheet.getRange(addr);
  const widths = page.tables.map(t => t.groups.reduce((n, g) => n + g.columns.length, 0));
  const end = column(1 + Math.max(...widths));
  range("A1:" + end + "1").format.columnWidthPx = 103;
  const text = (row, value, size, bold, height) => {
    const area = range("A" + row + ":" + end + row);
    area.merge();
    area.format.font = { name: "Arial", size, bold, color: "#242424" };
    area.format.wrapText = true;
    area.format.rowHeightPx = height;
    area.format.verticalAlignment = "center";
    range("A" + row).values = [[value]];
  };
  text(1, page.title, 14, true, 44);
  text(2, page.note, 10, false, 43);
  sheet.freezePanes.freezeRows(5);
  let row = 3;
  for (const [t, table] of page.tables.entries()) {
    text(row++, table.title, 11, true, 30);
    const last = column(1 + widths[t]);
    const firstRow = row + 2;
    const lastRow = firstRow + page.starts.length - 1;
    const area = range("A" + row + ":" + last + lastRow);
    area.format.font = { name: "Arial", size: 10, color: "#242424" };
    area.format.horizontalAlignment = "center";
    area.format.verticalAlignment = "center";
    area.format.rowHeightPx = 23;
    const header = range("A" + row + ":" + last + (row + 1));
    header.format.fill = "#EDEDEB";
    header.format.font.bold = true;
    header.format.wrapText = true;
    header.format.rowHeightPx = 33;
    range("A" + row + ":A" + (row + 1)).merge();
    range("A" + row).values = [["Trip start"]];
    const times = range("A" + firstRow + ":A" + lastRow);
    // Preserve service-day times beyond 24:00.
    times.setNumberFormat("@");
    times.values = page.starts.map(start => [start]);
    times.format.font.bold = true;
    let x = 2;
    for (const group of table.groups) {
      const a = column(x), b = column(x + group.columns.length - 1);
      if (a !== b) range(a + row + ":" + b + row).merge();
      range(a + row).values = [[group.label]];
      range(a + row + ":" + a + lastRow).format.borders = {
        left: { style: "thin", color: "#BCBCB9" },
      };
      for (const col of group.columns) {
        const c = column(x++);
        range(c + (row + 1)).values = [[col.name]];
        const cells = range(c + firstRow + ":" + c + lastRow);
        const pct = col.field.endsWith("_pct");
        const fmt = col.field === "scheduled_time" ? "@" :
          pct ? "0.0%" : col.field.endsWith("_min") ? "0.0" : "#,##0";
        cells.setNumberFormat(fmt);
        cells.values = col.values.map(v => [v == null ? null : pct ? v / 100 : v]);
        if (col.field === "coverage_pct") {
          cells.conditionalFormats.add("cellIs", {
            operator: "lessThan", formula: 0.5, format: { fill: "#F8EAD2" },
          });
        }
      }
    }
    row = lastRow + 2;
  }
  text(row, "Shading marks coverage below 50%. Blank cells mean no measurement.", 10, false, 32);
}

async function main(folder) {
  if (!folder) throw new Error("Usage: node schedule_workbook.mjs path/to/schedules");
  const pages = JSON.parse(await fs.readFile(path.join(folder, "schedules.json"), "utf8"));
  const book = Workbook.create();
  pages.forEach((page, i) => addPage(book, page, i));
  const out = path.join(folder, "schedules.xlsx");
  await (await SpreadsheetFile.exportXlsx(book)).save(out);
  console.log("Wrote " + pages.length + " sheets to " + out);
}

main(process.argv[2]).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
