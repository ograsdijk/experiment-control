import { Button, Popover } from "@mantine/core";
import { IconAdjustmentsHorizontal, IconChevronDown } from "@tabler/icons-react";
import { useEffect, useRef, useState } from "react";
import type { ExtraUiInfo } from "../api";

/** The instance page, as tall as its content. It is served by the same gateway. */
function ExtraUiFrame({ item, onClose }: { item: ExtraUiInfo; onClose: () => void }) {
  const [height, setHeight] = useState(120);
  const observer = useRef<ResizeObserver | null>(null);
  useEffect(() => () => observer.current?.disconnect(), []);
  return (
    <iframe
      title={item.label}
      src={`${item.href}?menu=1`}
      style={{ display: "block", width: "100%", height, maxHeight: "80vh", border: 0 }}
      onLoad={(event) => {
        const page = event.currentTarget.contentDocument;
        if (!page) {
          return;
        }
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
