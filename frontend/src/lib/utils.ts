import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

// Inputs and secondary buttons use a borderless tint, visible on the page background and on panels.
// The border stays transparent so focus and invalid states can still color it.
export const controlSurface = "border border-transparent bg-foreground/5 shadow-none dark:bg-foreground/[0.07]";
export const controlHover = "hover:bg-foreground/10 hover:text-foreground dark:hover:bg-foreground/[0.12]";
// Native selects match Input; options keep an opaque popover background behind the tinted control.
export const nativeSelect = `${controlSurface} h-9 rounded-lg px-3 text-base outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 md:text-sm [&>option]:bg-popover`;
