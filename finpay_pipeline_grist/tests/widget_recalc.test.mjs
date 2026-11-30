import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../widget_creator.html", import.meta.url), "utf8");
const source = html.match(/<script id="formula-engine">([\s\S]*?)<\/script>/)?.[1];
assert.ok(source, "formula engine script is present");
const sandbox = { window: null };
sandbox.window = sandbox;
vm.runInNewContext(source, sandbox);

function fixture() {
  const rowKeys = [
    "MANDIRI:net:Total", "CASH:cash:RUNNING TOTAL", "CASH:cash:MANDIRI", "CASH:cash:SELISIH",
    "DETAIL:CASHOUT APOLLO", "MANDIRI:net:Total", "CASH:cash:RUNNING TOTAL", "CASH:cash:MANDIRI",
    "CASH:cash:SELISIH", "DETAIL:CASHOUT APOLLO",
  ];
  const previewRows = Array.from({ length: rowKeys.length }, () => ["", "", "", 0, 0, "", ""]);
  previewRows[0][3] = 100;
  previewRows[9][4] = 150;
  previewRows[5][3] = 200;
  return {
    layout: {
      role: "summary",
      layout_version: 5,
      blocks: [{ cell_code: "412111", start_column: 4, end_column: 6 }],
      date_ranges: [
        { report_date: "2026-10-01", start_row: 1, end_row: 5 },
        { report_date: "2026-10-02", start_row: 6, end_row: 10 },
      ],
    },
    rowKeys,
    previewRows,
  };
}

test("summary cash formulas follow the next-day KREDIT default", () => {
  const actual = sandbox.recalculateSummaryPreview(fixture(), {});
  assert.equal(actual[1][3], 100);
  assert.equal(actual[2][3], 150);
  assert.equal(actual[3][3], 50);
  assert.equal(actual[3][4], "LEBIH BAYAR");
  assert.equal(actual[6][3], 200);
  assert.equal(actual[7][3], "PENDING NEXT DAY");
  assert.equal(actual[8][4], "PENDING TRANSFER");
});

test("all inline widget scripts are syntactically valid", () => {
  const scripts = [...html.matchAll(/<script(?:\s+[^>]*)?>([\s\S]*?)<\/script>/g)]
    .map((match) => match[1]).filter((source) => source.trim());
  assert.equal(scripts.length, 2);
  for (const script of scripts) new vm.Script(script);
});

test("a delayed pre-reset input cannot shadow a post-reset re-entry", () => {
  const chosen = sandbox.selectLatestManualInput([
    { id: 1, ReportDate: "2026-10-01", CellCode: "412111", UpdatedEpoch: 0, Value: 100 },
    { id: 3, ReportDate: "2026-10-01", CellCode: "412111", UpdatedEpoch: 0, Value: 200 },
    { id: 2, ReportDate: "2026-10-01", CellCode: "412111", UpdatedEpoch: 1, Value: 250 },
  ], new Map([["2026-10-01|412111", 1]]));
  assert.equal(chosen.get("2026-10-01|412111").Value, 250);
});

test("zero bank entry carries the prior running total and clears the difference", () => {
  const actual = sandbox.recalculateSummaryPreview(fixture(), { "2026-10-01": { "412111": 0 } });
  assert.equal(actual[2][3], 0);
  assert.equal(actual[3][3], "");
  assert.equal(actual[3][4], "PENDING TRANSFER");
  assert.equal(actual[6][3], 300);
});

test("later manual inputs change the difference without changing transaction totals", () => {
  const data = fixture();
  const actual = sandbox.recalculateSummaryPreview(data, {
    "2026-10-01": { "412111": 0 },
    "2026-10-02": { "412111": 400 },
  });
  assert.equal(actual[6][3], 300);
  assert.equal(actual[7][3], 400);
  assert.equal(actual[8][3], 100);
  assert.equal(actual[8][4], "LEBIH BAYAR");
  assert.equal(actual[5][3], 200);
});
