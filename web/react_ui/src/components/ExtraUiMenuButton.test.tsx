// @vitest-environment jsdom
import { MantineProvider } from "@mantine/core";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { ExtraUiMenuButton } from "./ExtraUiMenuButton";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

describe("ExtraUiMenuButton", () => {
  let root: Root;
  let host: HTMLDivElement;

  beforeEach(() => {
    window.matchMedia ??= (() => ({
      matches: false,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      addListener: () => undefined,
      removeListener: () => undefined,
    })) as unknown as typeof window.matchMedia;
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
    host = document.body.appendChild(document.createElement("div"));
    root = createRoot(host);
    act(() =>
      root.render(
        <MantineProvider env="test">
          <ExtraUiMenuButton
            item={{ slug: "x", label: "Digitizer", href: "/instance-ui/x/", menu: true }}
          />
        </MantineProvider>
      )
    );
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  it("loads the page's menu view only while open", () => {
    const button = host.querySelector("button")!;
    expect(document.querySelector("iframe")).toBeNull();
    act(() => button.click());
    expect(document.querySelector("iframe")?.getAttribute("src")).toBe("/instance-ui/x/?menu=1");
    act(() => button.click());
    expect(document.querySelector("iframe")).toBeNull();
  });
});
