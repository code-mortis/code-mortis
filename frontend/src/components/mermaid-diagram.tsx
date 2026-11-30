import { useEffect, useState } from "react";
import { renderMermaid } from "../lib/pr-diagram-layout";
import { Code } from "./code";

const MAX_SOURCE = 20_000;

// Fenced blocks without a language render only when their first line is a whole Mermaid diagram header.
export const mermaidStart = /^\s*(?:(?:flowchart|graph)\s+(?:TB|TD|BT|RL|LR)|sequenceDiagram|classDiagram(?:-v2)?|stateDiagram(?:-v2)?|erDiagram|gantt|pie(?:\s+showData)?(?:\s+title\s.*)?|journey|mindmap|timeline|gitGraph)[ \t]*(?:\n|$)/;

export function MermaidDiagram({ source }: { source: string }) {
  const [image, setImage] = useState<{ src: string; width: number }>();
  const [failed, setFailed] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    setImage(undefined);
    setFailed(null);
    if (source.length > MAX_SOURCE) { setFailed("The diagram is too large to draw."); return; }
    renderMermaid(source).then(({ svg, width }) => {
      // An SVG image cannot run scripts or reach the page, even if the source was crafted.
      if (!cancelled) setImage({ src: "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg), width });
    }, (error: unknown) => {
      // Mermaid reports the line it could not parse; show only that first line.
      if (!cancelled) setFailed(String(error instanceof Error ? error.message : error).split("\n")[0].slice(0, 200));
    });
    return () => { cancelled = true; };
  }, [source]);
  if (failed !== null) return <div className="my-3 space-y-1">
    <p className="text-xs text-muted-foreground">This diagram could not be drawn ({failed}). Its Mermaid source is below.</p>
    <Code language="mermaid">{source}</Code>
  </div>;
  return <figure className="my-3 space-y-1">
    {image ? <div className="overflow-x-auto rounded-md bg-white p-3">
      <img src={image.src} width={image.width} alt="Diagram. Its Mermaid source is available below." className="markdown-diagram mx-auto h-auto max-w-none" />
    </div> : <p className="text-xs text-muted-foreground">Drawing diagram…</p>}
    <details className="text-xs text-muted-foreground">
      <summary className="w-fit cursor-pointer py-1">Mermaid source</summary>
      <Code language="mermaid">{source}</Code>
    </details>
  </figure>;
}
