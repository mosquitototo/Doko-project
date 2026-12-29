import { memo, useRef, type ReactNode } from "react";
import type { ChatMessage, ChatRun } from "../../api/chat";
import type { Options } from "react-markdown";
import rehypeHighlight from "rehype-highlight";
import { common } from "lowlight";
import powershell from "highlight.js/lib/languages/powershell";
import { MarkdownBody } from "../ui/MarkdownRenderedContent";
import { prepareMarkdown } from "../ui/markdownForEditor";
import { CopyButton } from "../ui/IconButton";
import { useToast } from "../ui/toast";
import "./chatMessage.css";

export function RunThinkingBlock({ run }: { run: ChatRun | null }) {
  if (!run || !["queued", "running"].includes(run.status)) return null;

  const progress = run.provider_execution?.ui_progress || run.progress || {};
  const label = run.cancel_requested
    ? "Cancel in progress…"
    : progress.label || "Thinking…";
  const preview = String(progress.preview || "").trim();

  return (
    <div className="flex justify-start">
      <div className="max-w-[82%] min-w-0">
        <details className="px-2 py-1 text-sm">
          <summary className="cursor-pointer list-none">
            <span className="inline-flex items-center gap-2 text-xs font-medium text-muted-foreground">
              <span className="h-2 w-2 animate-pulse rounded-full bg-primary" />
              {label}
            </span>
          </summary>
          <div className="mt-2 whitespace-pre-wrap break-words text-xs leading-5 text-muted-foreground [overflow-wrap:anywhere]">
            {preview || "No preview available. This is not streaming."}
          </div>
        </details>
      </div>
    </div>
  );
}

export function ChatBubble({ message, last, children, contextual }: {
  message: ChatMessage;
  last: boolean;
  contextual?: boolean;
  children: ReactNode;
}) {
  const user = message.role === "user";
  const userColors = contextual ? "bg-primary text-primary-foreground" : "bg-foreground text-background";
  return (
    <div data-last-message={last || undefined} className={`flex ${user ? "justify-end" : "justify-start"}`}>
      <div className={`min-w-0 rounded-[24px] px-4 py-3 shadow-sm ${user
        ? `max-w-[82%] ${userColors}`
        : "max-w-full border border-border bg-card text-card-foreground xl:max-w-[96%]"}`}>
        {user ? (
          <div className="whitespace-pre-wrap break-words text-sm leading-6 [overflow-wrap:anywhere]">{message.content}</div>
        ) : <ChatMessageContent html={message.content} />}
        {children}
      </div>
    </div>
  );
}

function CodeBlock({ language, children }: { language: string; children: ReactNode }) {
  const block = useRef<HTMLPreElement>(null);
  const toast = useToast();

  async function copy() {
    try {
      await navigator.clipboard.writeText((block.current?.textContent ?? "").replace(/\n$/, ""));
      toast.push({ kind: "success", title: "Copied to clipboard" });
    } catch {
      toast.push({ kind: "error", title: "Unable to copy code" });
    }
  }

  return (
    <div className="overflow-hidden rounded-xl border border-border bg-background">
      <div className="flex items-center justify-between gap-2 bg-muted px-3 py-1 text-xs font-medium text-muted-foreground">
        <span className="truncate">{language || "Plain text"}</span>
        <CopyButton type="button" title="Copy code" onClick={copy} className="h-7 w-7 rounded-lg" />
      </div>
      <pre ref={block} className="overflow-x-auto p-3 text-[13px] leading-5">{children}</pre>
    </div>
  );
}

const options: Options = {
  remarkRehypeOptions: {},
  rehypePlugins: [[rehypeHighlight, { languages: { ...common, powershell } }]],
  components: {
    table: ({ children }) => (
      <div className="overflow-x-auto rounded-xl border border-border">
        <table className="w-full text-left text-sm">{children}</table>
      </div>
    ),
    pre: ({ node, children }) => {
      const code = node?.children[0];
      const classes = code?.type === "element" ? code.properties.className : null;
      const language = Array.isArray(classes) ? classes.find(c => String(c).startsWith("language-")) : "";
      return <CodeBlock language={String(language || "").slice(9)}>{children}</CodeBlock>;
    },
  },
};

const ChatMessageContent = memo(function ChatMessageContent({ html }: { html: string }) {
  const content = prepareMarkdown(html);
  return (
    <div className="chat-message-content markdown-rendered-content min-w-0 max-w-full text-sm leading-6 text-card-foreground [overflow-wrap:anywhere]">
      {content === null ? <div className="whitespace-pre-wrap">{html}</div> :
        <MarkdownBody source={html} content={content} linksAsText options={options} />}
    </div>
  );
});

export default ChatMessageContent;
