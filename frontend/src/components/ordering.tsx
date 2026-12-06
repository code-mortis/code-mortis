import { ArrowDown, ArrowUp, ArrowUpDown, Check } from "lucide-react";
import { normalizeOrdering } from "../lib/ordering";
import { cn, controlHover, controlSurface } from "../lib/utils";
import { Button } from "./ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuLabel, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "./ui/dropdown-menu";

export type OrderingProps = {
  value?: string | null;
  options: Record<string, string>;
  defaultValue: string;
  onChange: (value: string) => void;
  hint?: string;
};

export function Ordering({ value, options, defaultValue, onChange, hint }: OrderingProps) {
  const ordering = normalizeOrdering(value, options, defaultValue);
  const field = ordering.replace(/^-/, "");
  const descending = ordering.startsWith("-");
  const date = field.endsWith("_at");
  const numeric = ["severity", "count"].includes(field);
  const direction = date ? descending ? "Newest first" : "Oldest first" : numeric ? descending ? "Highest first" : "Lowest first"
    : field === "position" ? descending ? "Reverse order" : "Original order" : descending ? "Z to A" : "A to Z";
  // One segmented control: the field and its direction act together.
  return <div className={cn(controlSurface, "flex h-9 rounded-lg shrink-0 self-end items-center sm:self-auto")} role="group" aria-label="Ordering">
    <DropdownMenu>
      <DropdownMenuTrigger asChild><Button variant="ghost" className={cn("rounded-r-none", controlHover)} aria-label={`Sort by ${options[field]}`}><ArrowUpDown className="text-muted-foreground" />{options[field]}</Button></DropdownMenuTrigger>
      <DropdownMenuContent align="end" collisionPadding={16} className="w-52 max-w-[calc(100vw-2rem)]">
        <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">Sort by</DropdownMenuLabel>
        <DropdownMenuRadioGroup value={field} onValueChange={(next) => { if (next !== field) onChange(next.endsWith("_at") || ["severity", "count"].includes(next) ? `-${next}` : next); }}>
          {Object.entries(options).map(([key, name]) => <DropdownMenuRadioItem key={key} value={key} className="pl-2 [&>span:first-child]:hidden">{name}{key === field && <Check aria-hidden="true" className="ml-auto size-4 text-primary" />}</DropdownMenuRadioItem>)}
        </DropdownMenuRadioGroup>
        {hint && <p className="mt-1 border-t px-2 pt-2 pb-1.5 text-xs leading-relaxed text-muted-foreground">{hint}</p>}
      </DropdownMenuContent>
    </DropdownMenu>
    <span className="h-4 border-l border-foreground/15" aria-hidden="true" />
    <Button variant="ghost" size="icon" className={cn("rounded-l-none", controlHover)} tooltip={direction} aria-label={descending ? "Sort ascending" : "Sort descending"} onClick={() => onChange(descending ? field : `-${field}`)}>{descending ? <ArrowDown /> : <ArrowUp />}</Button>
  </div>;
}
