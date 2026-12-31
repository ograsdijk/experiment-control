import { describe, expect, it } from "vitest";

import { isResettableHistogramAggregateOp, normalizeDagNode } from "./dag";

describe("normalizeDagNode", () => {
  it("accepts UI draft camelCase node ids", () => {
    const node = normalizeDagNode({
      nodeId: "fluor_bg",
      op: "trace.subtract_background",
      inputs: { trace: "fluor_src" },
      params: { bg_start_idx: 200, bg_stop_idx: 1200 },
    });

    expect(node).toEqual({
      nodeId: "fluor_bg",
      op: "trace.subtract_background",
      inputs: { trace: "fluor_src" },
      params: { bg_start_idx: 200, bg_stop_idx: 1200 },
    });
  });
});

describe("windows in seconds", () => {
  it.each([
    ["trace.crop", { start_s: 0.001 }],
    ["trace.window_mean", { start_s: 0.03, stop_s: 0.04 }],
    ["trace.subtract_background", { bg_start_s: 0.002, bg_stop_s: 0.008 }],
    ["trace.integrate", { sample_period_s: 0.00001 }],
  ])("%s keeps them and adds no sample numbers", (op, params) => {
    const node = normalizeDagNode({ node_id: "n", op, inputs: { trace: "t" }, params });
    expect(node?.params).toEqual(params);
  });

  it("still defaults a window in samples", () => {
    const node = normalizeDagNode({ node_id: "n", op: "trace.crop", inputs: { trace: "t" } });
    expect(node?.params).toEqual({ start_idx: 0 });
  });
});

describe("isResettableHistogramAggregateOp", () => {
  it("includes regular and ratio histogram aggregators", () => {
    expect(isResettableHistogramAggregateOp("aggregate.bin_stats")).toBe(true);
    expect(isResettableHistogramAggregateOp("aggregate.bin_ratio_stats")).toBe(true);
  });

  it("excludes other DAG operators", () => {
    expect(isResettableHistogramAggregateOp("aggregate.bin2d_stats")).toBe(false);
    expect(isResettableHistogramAggregateOp("trace.integrate")).toBe(false);
  });
});
