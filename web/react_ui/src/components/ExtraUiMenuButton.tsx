import { Button, Popover } from "@mantine/core";
import { IconAdjustmentsHorizontal, IconChevronDown } from "@tabler/icons-react";
import { useEffect, useRef, useState } from "react";
import type { ExtraUiInfo } from "../api";

const THEME_VARIABLES = [
  "--mantine-font-family",
  "--mantine-radius-md",
  "--mantine-color-dimmed",
  "--mantine-color-anchor",
  "--mantine-color-default",
  "--mantine-color-default-border",
  ...["gray", "teal", "blue", "yellow", "red"].flatMap((color) =>
    ["light", "light-hover", "light-color"].map((name) => `--mantine-color-${color}-${name}`)
  ),
];

/** This UI's bundled fonts, with addresses that also work in another page. */
function fontRules(): string {
  return Array.from(document.styleSheets)
    .filter((sheet) => !sheet.href || new URL(sheet.href).origin === window.location.origin)
    .flatMap((sheet) =>
      Array.from(sheet.cssRules)
        .filter((rule) => rule.cssText.startsWith("@font-face"))
        .map((rule) =>
          rule.cssText.replace(
            /url\("?([^")]+)"?\)/g,
            (_, url) => `url("${new URL(url, sheet.href ?? document.baseURI).href}")`
          )
        )
    )
    .join("\n");
}

/** Hands the page this UI's look, as CSS variables on its root; it may use them. */
export function shareTheme(page: Document, panel: Element) {
  const root = page.documentElement;
  const body = getComputedStyle(document.body);
  for (const name of THEME_VARIABLES) {
    root.style.setProperty(name, body.getPropertyValue(name));
  }
  const { color, backgroundColor } = getComputedStyle(panel);
  root.style.setProperty("--mantine-color-text", color);
  root.style.setProperty("--mantine-color-body", backgroundColor);
  const scheme = document.documentElement.dataset.mantineColorScheme;
  root.style.colorScheme = scheme === "light" ? "light" : "dark";
  const fonts = page.createElement("style");
  fonts.textContent = fontRules();
  page.head.append(fonts);
}

/** The instance page, as tall as its content. It is served by the same gateway. */
function ExtraUiFrame({ item, onClose }: { item: ExtraUiInfo; onClose: () => void }) {
  // Hidden until it has this UI's look.
  const [height, setHeight] = useState<number | null>(null);
  const observer = useRef<ResizeObserver | null>(null);
  useEffect(() => () => observer.current?.disconnect(), []);
  return (
    <iframe
      title={item.label}
      src={`${item.href}?menu=1`}
      style={{
        display: "block",
        width: "100%",
        height: height ?? 120,
        maxHeight: "80vh",
        border: 0,
        visibility: height === null ? "hidden" : "visible",
      }}
      onLoad={(event) => {
        const page = event.currentTarget.contentDocument;
        if (!page) {
          return;
        }
        shareTheme(page, event.currentTarget.parentElement!);
        page.addEventListener("keydown", (key) => {
          if (key.key === "Escape") {
            onClose();
          }
        });
        observer.current?.disconnect();
        observer.current = new ResizeObserver(() => {
          setHeight(Math.ceil(page.body.getBoundingClientRect().height));
        });
        observer.current.observe(page.body);
      }}
    />
  );
}

/** Header button that opens an instance page (`menu: true`) in a panel under it. */
export function ExtraUiMenuButton({ item }: { item: ExtraUiInfo }) {
  const [opened, setOpened] = useState(false);
  return (
    <Popover
      opened={opened}
      onChange={setOpened}
      width={380}
      position="bottom-end"
      withArrow
      shadow="md"
    >
      <Popover.Target>
        <Button
          className="header-nav-btn"
          size="xs"
          variant="light"
          color="gray"
          leftSection={<IconAdjustmentsHorizontal size={14} />}
          rightSection={<IconChevronDown size={12} />}
          onClick={() => setOpened((open) => !open)}
          aria-label={item.label}
          title={item.label}
        >
          <span className="header-nav-label">{item.label}</span>
        </Button>
      </Popover.Target>
      <Popover.Dropdown p={0} style={{ overflow: "hidden" }}>
        <ExtraUiFrame item={item} onClose={() => setOpened(false)} />
      </Popover.Dropdown>
    </Popover>
  );
}
