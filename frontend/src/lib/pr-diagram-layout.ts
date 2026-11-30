import type { Schema } from "../api";

type Diagram = Schema["SummaryDiagram"];
type NodeBox = { x: number; y: number; width: number; height: number };
const diagramPadding = 18;

let renderer: Promise<typeof import("mermaid")["default"]> | undefined;
let renderId = 0;

function loadRenderer() {
  return renderer ??= import("mermaid").then(({ default: mermaid }) => {
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      htmlLabels: false,
      layout: "dagre",
      suppressErrorRendering: true,
      fontFamily: "Inter Variable, sans-serif",
      fontSize: 14,
      flowchart: { curve: "rounded", padding: 12, nodeSpacing: 24, rankSpacing: 34, wrappingWidth: 144, minNodeWidth: 104 },
    });
    return mermaid;
  }).catch((error) => {
    renderer = undefined;
    throw error;
  });
}

function shapeBounds(root: Element): [number, number, number, number] | null {
  let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
  const add = (px: number, py: number) => {
    if (!Number.isFinite(px) || !Number.isFinite(py)) return;
    left = Math.min(left, px); top = Math.min(top, py); right = Math.max(right, px); bottom = Math.max(bottom, py);
  };
  const walk = (node: Element, dx: number, dy: number) => {
    if (node.localName === "defs" || node.localName === "marker" || node.localName === "style") return;
    const move = node.getAttribute("transform")?.match(/translate\(\s*(-?[\d.]+)[\s,]+(-?[\d.]+)/);
    const ox = dx + (move ? Number(move[1]) : 0), oy = dy + (move ? Number(move[2]) : 0);
    const n = (name: string) => Number(node.getAttribute(name) ?? 0);
    if (node.localName === "rect") { add(ox + n("x"), oy + n("y")); add(ox + n("x") + n("width"), oy + n("y") + n("height")); }
    if (node.localName === "circle" || node.localName === "ellipse") {
      const rx = n("r") || n("rx"), ry = n("r") || n("ry");
      add(ox + n("cx") - rx, oy + n("cy") - ry); add(ox + n("cx") + rx, oy + n("cy") + ry);
    }
    const points = node.localName === "path" ? node.getAttribute("d") : node.localName === "polygon" ? node.getAttribute("points") : null;
    const numbers = points?.match(/-?\d*\.?\d+(?:e-?\d+)?/gi)?.map(Number) ?? [];
    for (let index = 0; index + 1 < numbers.length; index += 2) add(ox + numbers[index], oy + numbers[index + 1]);
    for (const child of node.children) walk(child, ox, oy);
  };
  walk(root, 0, 0);
  return right > left && bottom > top ? [left, top, right - left, bottom - top] : null;
}

/** Quote plain node labels, A[text] -> A["text"]; other shapes such as [(db)] or [/io/] stay as written. */
export function quoteLabels(source: string) {
  return source.replace(/(\b[\w-]+)\[(?![[(/\\"])([^\]\n"]*?)\](?!\])/g, (_, id: string, label: string) => `${id}["${label}"]`);
}

/** Render untrusted Mermaid source to SVG text. Show it only as an image, never as page markup. */
export async function renderMermaid(source: string) {
  const mermaid = await loadRenderer();
  await document.fonts.ready;
  const host = document.createElement("div");
  host.setAttribute("aria-hidden", "true");
  host.style.cssText = "position:fixed;inset:0;visibility:hidden;overflow:hidden;pointer-events:none";
  document.body.append(host);
  let svg: string;
  try {
    // An SVG image cannot load web fonts, so measure and draw with a system font.
    const font = '%%{init: {"fontFamily": "Arial, Helvetica, sans-serif"}}%%\n';
    try {
      ({ svg } = await mermaid.render(`markdown-diagram-${++renderId}`, font + source, host));
    } catch (error) {
      // Models often leave punctuation such as {} or () unquoted in [label]; retry once with those labels quoted.
      const quoted = quoteLabels(source);
      if (quoted === source) throw error;
      ({ svg } = await mermaid.render(`markdown-diagram-${++renderId}`, font + quoted, host));
    }
  } finally {
    host.remove();
  }
  // An image needs a fixed size; Mermaid writes width="100%" and keeps the real size in the viewBox.
  const element = new DOMParser().parseFromString(svg, "image/svg+xml").documentElement;
  if (element.localName !== "svg") throw new Error("Invalid diagram markup");
  // Mermaid measures inside a hidden host, which can misplace the viewBox; use the drawn shapes instead.
  const [x, y, width, height] = shapeBounds(element) ?? (element.getAttribute("viewBox") ?? "").split(/\s+/).map(Number);
  if (!(width > 0 && height > 0)) throw new Error("Invalid diagram markup");
  const margin = 8;
  element.setAttribute("viewBox", [x - margin, y - margin, width + 2 * margin, height + 2 * margin].join(" "));
  element.setAttribute("width", String(Math.ceil(width + 2 * margin)));
  element.setAttribute("height", String(Math.ceil(height + 2 * margin)));
  element.removeAttribute("style");
  return { svg: new XMLSerializer().serializeToString(element), width: Math.ceil(width + 2 * margin) };
}

export async function layoutPullDiagram(diagram: Diagram) {
  const ids = new Map(diagram.nodes.map((node, index) => [node.id, `n${index}`]));
  const definitions = diagram.nodes.map(({ id, label }) => {
    // The renderer only measures these labels. React renders the original text below.
    const measurement = label.replace(/\s+/g, " ").replace(/[^a-zA-Z0-9 .-]/gu, "M").trim() || "M";
    // Give Mermaid wrap points for long tokens, matching the button's overflow wrapping.
    const wrapping = measurement.replace(/\S{13,}/g, (word) => word.match(/.{1,8}/g)!.join(" "));
    return `${ids.get(id)}["\`${wrapping}\`"]`;
  });
  const connections = new Set(diagram.edges.map(({ source, target }) => {
    const from = ids.get(source), to = ids.get(target);
    if (!from || !to) throw new Error("Invalid diagram edge");
    return `${from} --> ${to}`;
  }));
  const mermaid = await loadRenderer();
  await document.fonts.ready;
  const id = `pr-diagram-layout-${++renderId}`;
  const host = document.createElement("div");
  host.setAttribute("aria-hidden", "true");
  host.style.cssText = "position:fixed;inset:0;visibility:hidden;overflow:hidden;pointer-events:none";
  document.body.append(host);
  let svg: string;
  try {
    ({ svg } = await mermaid.render(id, ["flowchart TD", ...definitions, ...connections].join("\n"), host));
  } finally {
    host.remove();
  }

  // Read geometry from a detached document. The live diagram is built by React.
  const element = new DOMParser().parseFromString(svg, "image/svg+xml").documentElement;
  if (element.localName !== "svg") throw new Error("Invalid diagram markup");

  const positions = new Map<string, NodeBox>();
  const xs: number[] = [], ys: number[] = [];
  for (const [nodeId, layoutId] of ids) {
    const group = element.querySelector(`g.node[id^="${id}-flowchart-${layoutId}-"]`);
    const rect = group?.querySelector("rect.label-container");
    const translate = group?.getAttribute("transform")?.match(/^translate\(([^\s,]+)[\s,]+([^\s,]+)\)$/);
    const [x, y, nodeWidth, nodeHeight] = ["x", "y", "width", "height"].map((name) => Number(rect?.getAttribute(name) ?? NaN));
    const centerX = Number(translate?.[1]), centerY = Number(translate?.[2]);
    if (![x, y, centerX, centerY, nodeWidth, nodeHeight].every(Number.isFinite) || nodeWidth <= 0 || nodeHeight <= 0) {
      throw new Error("Invalid diagram node bounds");
    }
    const box = { x: centerX + x, y: centerY + y, width: nodeWidth, height: nodeHeight };
    positions.set(nodeId, box);
    xs.push(box.x, box.x + box.width);
    ys.push(box.y, box.y + box.height);
  }

  const edges = Array.from(element.querySelectorAll('path[data-edge="true"][d]'), (path) => path.getAttribute("d")!);
  if (!positions.size || edges.length !== connections.size) throw new Error("Incomplete diagram geometry");
  // Rounded routes use absolute coordinate pairs. Include their control points so loops fit too.
  // The SVG's own viewBox can include Mermaid decorations and inherit page styles.
  for (const path of edges) {
    const coordinates = path.match(/[-+]?(?:\d*\.)?\d+(?:[eE][-+]?\d+)?/g)?.map(Number) ?? [];
    if (!/^M[MLCQ\d\s.,+eE-]+$/.test(path) || !coordinates.length || coordinates.length % 2 || !coordinates.every(Number.isFinite)) {
      throw new Error("Invalid diagram path");
    }
    for (let i = 0; i < coordinates.length; i += 2) {
      xs.push(coordinates[i]);
      ys.push(coordinates[i + 1]);
    }
  }
  const left = Math.min(...xs) - diagramPadding;
  const top = Math.min(...ys) - diagramPadding;
  const width = Math.ceil(Math.max(...xs) - left + diagramPadding);
  const height = Math.ceil(Math.max(...ys) - top + diagramPadding);
  for (const box of positions.values()) {
    box.x -= left;
    box.y -= top;
  }
  return { viewBox: `${left} ${top} ${width} ${height}`, width, height, positions, edges };
}
