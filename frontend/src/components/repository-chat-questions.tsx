import { ArrowRight, MessageCircleQuestion } from "lucide-react";
import { useId, useState, type FormEvent } from "react";
import type { Schema } from "../api";
import { Button } from "./ui/button";
import { Textarea } from "./ui/textarea";

type Question = NonNullable<Schema["ChatAnswer"]["questions"]>[number];
type Response = { choice?: number; custom?: string };

// The API rejects longer questions even when the repository removes its own limit.
const requestLimit = 100_000;

export function ChatQuestions({ questions, interactive, busy, limit = requestLimit, submit }: {
  questions: Question[];
  interactive: boolean;
  busy: boolean;
  limit?: number;
  submit: (message: string) => void;
}) {
  const id = useId();
  const [responses, setResponses] = useState<Response[]>([]);
  const message = questions.map(({ prompt, options }, index) => {
    const response = responses[index];
    const answer = response?.choice === options.length || !options.length
      ? response?.custom?.trim()
      : options[response?.choice ?? -1]?.label;
    return { prompt, answer };
  });
  const complete = message.every(({ answer }) => Boolean(answer));
  const content = message.map(({ prompt, answer }) => prompt + "\n" + (answer ?? "")).join("\n\n");
  const total = Math.min(limit, requestLimit);
  const tooLong = content.length > total;

  function change(index: number, update: Response) {
    setResponses((previous) => Object.assign([...previous], { [index]: { ...previous[index], ...update } }));
  }

  function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (complete && !tooLong && !busy) submit(content);
  }

  if (!interactive) return <section aria-labelledby={id} className="space-y-2 border-t pt-4">
    <h4 id={id} className="text-sm font-medium">Questions for you</h4>
    <ul className="space-y-1 text-sm text-muted-foreground">
      {questions.map(({ prompt }, index) => <li key={index}>{prompt}</li>)}
    </ul>
  </section>;
  return <form aria-labelledby={id} onSubmit={send} className="rounded-xl border border-border bg-card p-3 sm:p-4">
    <h4 id={id} className="flex items-center gap-2 text-sm font-semibold">
      <MessageCircleQuestion className="size-4 text-primary" aria-hidden="true" />Questions for you
    </h4>
    <div className="mt-4 space-y-4">
      {questions.map(({ prompt, options, recommended_index }, index) => {
        const response = responses[index];
        const customVisible = !options.length || response?.choice === options.length;
        const group = id + "-" + index;
        return <fieldset key={index} disabled={busy} className="min-w-0 space-y-2">
          <legend className="mb-2 text-sm font-medium wrap-anywhere">{prompt}</legend>
          {options.map(({ label, description }, choice) => <label key={choice}
            className="flex cursor-pointer gap-2.5 rounded-md border px-3 py-2 text-sm hover:bg-muted/45 has-[:checked]:border-primary/65 has-[:checked]:bg-primary/5">
            <input type="radio" name={group} value={choice} className="mt-0.5 size-4 shrink-0 accent-primary"
              checked={response?.choice === choice} onChange={() => change(index, { choice })} />
            <span className="min-w-0 wrap-anywhere">
              <span className="font-medium">{label}</span>
              {choice === recommended_index && <span className="ml-2 text-xs font-medium text-primary">Recommended</span>}
              {description && <span className="mt-0.5 block text-xs text-muted-foreground">{description}</span>}
            </span>
          </label>)}
          {options.length > 0 && <label
            className="flex min-h-9 cursor-pointer items-center gap-2.5 rounded-md px-3 text-sm hover:bg-muted/45 pointer-coarse:min-h-11">
            <input type="radio" name={group} value={options.length} className="size-4 shrink-0 accent-primary"
              checked={response?.choice === options.length} onChange={() => change(index, { choice: options.length })} />
            Write my own answer
          </label>}
          {customVisible && <Textarea aria-label={"Your answer to: " + prompt} rows={2} maxLength={Math.min(total, 2000)}
            placeholder="Type your answer" value={response?.custom ?? ""} onChange={(event) => change(index, { custom: event.target.value })} />}
        </fieldset>;
      })}
    </div>
    {tooLong && <p role="alert" className="mt-3 text-sm text-destructive">Shorten your answers to {total.toLocaleString("en-US")} characters in total.</p>}
    <div className="mt-3 flex justify-end">
      <Button type="submit" size="sm" disabled={!complete || tooLong || busy} className="pointer-coarse:min-h-11">
        Send answers<ArrowRight aria-hidden="true" />
      </Button>
    </div>
  </form>;
}
