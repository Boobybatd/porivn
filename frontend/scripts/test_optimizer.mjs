import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, "..");
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "pori-quant-test-"));

const tsConfigPath = path.join(tmpDir, "tsconfig.json");
const outDir = path.join(tmpDir, "dist");
fs.writeFileSync(
  tsConfigPath,
  JSON.stringify({
    extends: path.join(frontendDir, "tsconfig.json"),
    compilerOptions: {
      noEmit: false,
      module: "commonjs",
      moduleResolution: "node",
      outDir,
    },
    include: [
      path.join(frontendDir, "src/lib/quant.ts"),
      path.join(frontendDir, "src/types/radar.ts"),
    ],
  })
);

const tscJs = path.join(frontendDir, "node_modules", "typescript", "bin", "tsc");
execFileSync(process.execPath, [tscJs, "-p", tsConfigPath], {
  stdio: "inherit",
});

const require = createRequire(import.meta.url);
const quant = require(path.join(outDir, "lib/quant.js"));
const snapshot = JSON.parse(fs.readFileSync(path.join(frontendDir, "public/data/snapshot.json"), "utf8"));

const assetMap = {};
for (const d of snapshot.discovery) assetMap[d.symbol] = d;
for (const e of snapshot.extended_assets || []) assetMap[e.symbol] = e;

const returnsMap = snapshot.quant_client_data.returns_130d;
const defaultPos = snapshot.default_portfolio.positions;
const plusAcbPos = { ...defaultPos, ACB: 100_000_000 };

for (const [name, pos] of [
  ["Default5", defaultPos],
  ["PlusACB6", plusAcbPos],
]) {
  for (const [obj, targetVar] of [
    ["MIN_VAR", 2.0],
    ["RISK_PARITY", 2.0],
    ["TARGET_VAR", 2.0],
    ["TARGET_VAR", 1.5],
  ]) {
    const res = quant.computeRebalanceSuggestions(
      pos,
      snapshot.default_portfolio.cash_vnd,
      returnsMap,
      assetMap,
      obj,
      targetVar,
      0.4
    );
    assert.ok(res, `${name} ${obj} must return rebalance suggestion`);
    assert.ok(
      res.max_sector_pct_after <= 40.05,
      `${name} ${obj}: sector cap breached (${res.max_sector_pct_after}% > 40%)`
    );

    const hAfter = quant.computeClientPortfolioHealth(
      res.projected_positions,
      res.projected_cash_vnd,
      returnsMap,
      assetMap
    );
    for (const [sec, w] of Object.entries(hAfter.sector_weights)) {
      assert.ok(w <= 0.4005, `${name} ${obj}: ${sec} weight ${(w * 100).toFixed(1)}% > 40%`);
    }
    if (obj === "MIN_VAR") {
      assert.ok(
        res.var_after_pct <= res.var_before_pct + 0.02,
        `${name} MIN_VAR raised VaR (${res.var_before_pct}% -> ${res.var_after_pct}%)`
      );
    }
    if (obj === "TARGET_VAR") {
      assert.ok(
        res.var_after_pct <= targetVar + 0.01,
        `${name} TARGET_VAR(${targetVar}%) yielded ${res.var_after_pct}%`
      );
      assert.ok(
        res.var_after_pct <= res.var_before_pct + 0.01,
        `${name} TARGET_VAR increased VaR above initial (${res.var_before_pct}% -> ${res.var_after_pct}%)`
      );
    }
    for (const tr of res.trades) {
      assert.equal(Math.abs(tr.delta_shares) % 100, 0, `${name} ${obj} ${tr.symbol} must trade in 100-share lots`);
    }
  }
}

// Verify OrderBook estimated_cost_pct matches note text precision cleanly
const sampleBook = snapshot.quant_client_data.stock_series[snapshot.discovery[0].symbol].orderbook;
const obEval = quant.evaluateClientOrderBook(sampleBook, 200_000_000, "buy");
assert.ok(obEval.note.includes(`${obEval.estimated_cost_pct.toFixed(3)}%`));

fs.rmSync(tmpDir, { recursive: true, force: true });
console.log("ALL_FRONTEND_QUANT_TESTS_PASSED");
