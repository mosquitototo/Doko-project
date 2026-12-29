import { Component, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import Markdown, { type Options } from "react-markdown";
import remarkGfm from "remark-gfm";
import type {} from "remark-parse";
import type { Code, Link } from "mdast";
import { toMarkdown } from "mdast-util-to-markdown";
import { autoLinkEmailMatcher, autoLinkUrlMatcher, formatUrl } from "@lexical/link";
import { MDXEditor, linkPlugin, linkDialogPlugin } from "@mdxeditor/editor";
import "@mdxeditor/editor/style.css";
import "./markdownCodeBlocks.css";
import "./markdownTypography.css";
import { markdownCodePlugins } from "./markdownCodeBlocks";
import { prepareMarkdown, markdownSyntaxPolicy, shouldOpenMarkdownEditorLink } from "./markdownForEditor";
import { markdownLinkActionsPlugin, type MarkdownLinkAction, type MarkdownLinkController } from "./markdownLinks";
import "./markdownLinks.css";

type Props = {
  markdown: string;
  className?: string;
  requireLinkModifier?: boolean;
  onEditLink?: (request: MarkdownLinkAction) => void;
  linksAsText?: boolean;
};

class MarkdownFallback extends Component<{ source: string; children: ReactNode }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <div className="whitespace-pre-wrap">{this.props.source}</div> : this.props.children;
  }
}

const readOptions: Options = {
  remarkPlugins: [remarkGfm, function () {
    this.data().micromarkExtensions?.push(markdownSyntaxPolicy);
  }],
  urlTransform: url => /^(?:https?:|mailto:|tel:|sms:|[/.#])/i.test(url) ? url : "about:blank",
  remarkRehypeOptions: {
    handlers: {
      break: () => ({ type: "element", tagName: "br", properties: {}, children: [] }),
      code: (_, node: Code) => ({
        type: "element", tagName: "pre", properties: {},
        children: [{ type: "text", value: toMarkdown(node) }],
      }),
      link: (state, node: Link, parent) => {
        const label = node.children[0];
        const children = state.all(node);
        let href = formatUrl(node.url);
        if (label?.type === "text" && node.position?.start.offset === label.position?.start.offset) {
          const index = parent?.children.findIndex(child => child === node) ?? -1;
          const before = parent?.children[index - 1];
          const after = parent?.children[index + 1];
          if ((before?.type === "text" && !/[.,;\s]$/.test(before.value)) ||
              (after?.type === "text" && !/^[.,;\s]/.test(after.value))) return children;
          const match = autoLinkUrlMatcher(label.value) ?? autoLinkEmailMatcher(label.value);
          if (!match || match.text !== label.value) return children;
          href = match.url;
        }
        return {
          type: "element", tagName: "a",
          properties: { href, title: node.title },
          children,
        };
      },
    },
  },
  components: {
    input: ({ checked }) => <input type="checkbox" disabled checked={checked} />,
    pre: ({ children }) => <MDXEditor
      markdown={String(children)}
      readOnly
      suppressHtmlProcessing
      plugins={markdownCodePlugins()}
      contentEditableClassName="!p-0"
    />,
  },
};

export function MarkdownBody({ source, content, linksAsText, options }: {
  source: string;
  content: string;
  linksAsText?: boolean;
  options?: Pick<Options, "components" | "remarkRehypeOptions" | "rehypePlugins">;
}) {
  return (
    <MarkdownFallback key={source} source={source}>
      <Markdown {...readOptions} {...options} components={options ? { ...readOptions.components, ...options.components } : readOptions.components}
        disallowedElements={linksAsText ? ["img", "a"] : ["img"]} unwrapDisallowed>
        {content}
      </Markdown>
    </MarkdownFallback>
  );
}

export default function MarkdownRenderedContent(props: Props) {
  return <MarkdownReadOnly key={props.markdown} {...props} />;
}

function MarkdownReadOnly(props: Props) {
  const rootRef = useRef<HTMLDivElement>(null);
  const linkController = useRef<MarkdownLinkController | null>(null);
  const selectedLink = useRef<Omit<MarkdownLinkAction, "action"> | null>(null);
  const [previewAnchor, setPreviewAnchor] = useState<HTMLAnchorElement | null>(null);
  const content = useMemo(() => prepareMarkdown(props.markdown), [props.markdown]);
  const plugins = useMemo(() => previewAnchor ? [
    linkPlugin(),
    linkDialogPlugin(),
    markdownLinkActionsPlugin({ onReady: controller => {
      linkController.current = controller;
      controller.preview(previewAnchor);
    } }),
  ] : [], [previewAnchor]);

  useEffect(() => {
    if (!previewAnchor) return;
    const close = () => {
      linkController.current?.close();
      setPreviewAnchor(null);
    };
    const outside = (event: PointerEvent) => {
      const target = event.target as Element;
      if (linkController.current?.containsPopup(target)) return;
      if (rootRef.current?.contains(target) && target.closest("a[href]")) return;
      close();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") close();
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      linkController.current?.close();
      linkController.current = null;
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [previewAnchor]);

  return (
    <div
      ref={rootRef}
      onClickCapture={(event) => {
        if (!props.requireLinkModifier) return;
        const button = (event.target as Element | null)?.closest("button[aria-label]");
        const label = button?.getAttribute("aria-label");
        if (button?.closest('[class*="_linkDialogPopoverContent"]') && (label === "Edit link URL" || label === "Remove link")) {
          event.preventDefault();
          event.stopPropagation();
          if (selectedLink.current) props.onEditLink?.({ ...selectedLink.current, action: label === "Remove link" ? "remove" : "edit" });
          return;
        }
        const link = (event.target as Element | null)?.closest<HTMLAnchorElement>("a[href]");
        if (!link || shouldOpenMarkdownEditorLink(event, link.matches('[data-testid="link-dialog-preview"]'))) return;
        event.preventDefault();
        const root = rootRef.current;
        if (!root) return;
        const index = Array.from(root.querySelectorAll("[contenteditable] a[href]")).indexOf(link);
        if (index < 0) return;
        selectedLink.current = { index, url: link.getAttribute("href") || "" };
        if (linkController.current) linkController.current.preview(link);
        else setPreviewAnchor(link);
      }}
      className={[
        "markdown-rendered-content rounded-2xl border border-border bg-card text-sm text-foreground shadow-sm",
        props.className || "",
      ].join(" ")}
    >


    <style>
      {`
        .markdown-editor .mdxeditor,
        .markdown-rendered-content .mdxeditor {
          background: transparent;
          color: hsl(var(--foreground));
        }

        .markdown-editor .mdxeditor [contenteditable],
        .markdown-rendered-content .mdxeditor [contenteditable] {
          color: inherit;
        }

        .markdown-editor .mdxeditor-toolbar {
          opacity: 0;
          transition: opacity 120ms ease;
          background: hsl(var(--card));
          border-bottom: 1px solid hsl(var(--border));
          color: hsl(var(--foreground));
        }

        .markdown-editor[data-toolbar-visible="true"] .mdxeditor-toolbar,
        .markdown-editor:hover .mdxeditor-toolbar,
        .markdown-editor:focus-within .mdxeditor-toolbar {
          opacity: 1;
        }

        .markdown-editor .mdxeditor-toolbar button,
        .markdown-editor .mdxeditor-toolbar [role="button"],
        .markdown-editor .mdxeditor-toolbar select,
        .markdown-editor .mdxeditor-toolbar [data-radix-trigger] {
          color: hsl(var(--foreground));
          background: transparent;
        }

        .markdown-editor .mdxeditor-toolbar button:hover,
        .markdown-editor .mdxeditor-toolbar [role="button"]:hover,
        .markdown-editor .mdxeditor-toolbar [data-radix-trigger]:hover {
          background: hsl(var(--accent));
          color: hsl(var(--accent-foreground));
        }

        .markdown-editor .mdxeditor-popup-container,
        .markdown-editor [role="dialog"],
        .markdown-editor [role="listbox"],
        .markdown-editor [role="menu"] {
          background: hsl(var(--popover));
          color: hsl(var(--popover-foreground));
          border-color: hsl(var(--border));
        }

        .markdown-editor .cm-editor,
        .markdown-rendered-content .cm-editor {
          background: hsl(var(--card));
          color: hsl(var(--foreground));
        }

        .markdown-editor .cm-scroller,
        .markdown-rendered-content .cm-scroller {
          background: hsl(var(--card));
          color: hsl(var(--foreground));
          font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
        }

        .markdown-editor .cm-gutters,
        .markdown-rendered-content .cm-gutters {
          background: hsl(var(--muted));
          color: hsl(var(--muted-foreground));
          border-right: 1px solid hsl(var(--border));
        }

        .markdown-editor .cm-activeLine,
        .markdown-rendered-content .cm-activeLine {
          background: hsl(var(--muted) / 0.45);
        }

        .markdown-editor .cm-activeLineGutter,
        .markdown-rendered-content .cm-activeLineGutter {
          background: hsl(var(--muted));
          color: hsl(var(--foreground));
        }

        .markdown-editor .cm-selectionBackground,
        .markdown-rendered-content .cm-selectionBackground {
          background: hsl(var(--primary) / 0.25) !important;
        }

        .markdown-editor .cm-cursor {
          border-left-color: hsl(var(--foreground));
        }

        .markdown-editor .cm-line,
        .markdown-rendered-content .cm-line {
          color: hsl(var(--foreground));
        }

        .markdown-editor .cm-content,
        .markdown-rendered-content .cm-content {
          caret-color: hsl(var(--foreground));
        }

        .markdown-editor .cm-line .tok-keyword,
        .markdown-rendered-content .cm-line .tok-keyword {
          color: var(--code-keyword);
        }

        .markdown-editor .cm-line .tok-string,
        .markdown-rendered-content .cm-line .tok-string {
          color: var(--code-string);
        }

        .markdown-editor .cm-line .tok-number,
        .markdown-rendered-content .cm-line .tok-number {
          color: var(--code-number);
        }

        .markdown-editor .cm-line .tok-comment,
        .markdown-rendered-content .cm-line .tok-comment {
          color: var(--code-comment);
          font-style: italic;
        }

        .markdown-editor .cm-line .tok-variableName,
        .markdown-rendered-content .cm-line .tok-variableName {
          color: var(--code-variable);
        }

        .markdown-editor .cm-line .tok-function,
        .markdown-rendered-content .cm-line .tok-function {
          color: var(--code-function);
        }

        .markdown-editor .cm-line .tok-operator,
        .markdown-rendered-content .cm-line .tok-operator {
          color: var(--code-operator);
        }

        .markdown-editor .cm-line .tok-punctuation,
        .markdown-rendered-content .cm-line .tok-punctuation {
          color: hsl(var(--muted-foreground));
        }

        .markdown-editor [class*="_codeMirrorWrapper"],
        .markdown-rendered-content [class*="_codeMirrorWrapper"] {
          border: 1px solid hsl(var(--border));
          border-radius: 1rem;
          overflow: hidden;
          background: hsl(var(--card));
        }

        .markdown-editor [class*="_selectTrigger"],
        .markdown-rendered-content [class*="_selectTrigger"] {
          background: hsl(var(--muted));
          color: hsl(var(--foreground));
          border-color: hsl(var(--border));
        }

        .markdown-editor [class*="_selectContent"],
        .markdown-rendered-content [class*="_selectContent"] {
          background: hsl(var(--popover));
          color: hsl(var(--popover-foreground));
          border-color: hsl(var(--border));
        }

        [data-radix-popper-content-wrapper] {
          background: transparent !important;
          box-shadow: none !important;
        }

        [data-radix-popper-content-wrapper] > div {
          background: hsl(var(--popover)) !important;
          color: hsl(var(--popover-foreground)) !important;
          border: 1px solid hsl(var(--border)) !important;
          border-radius: 0.75rem !important;
          box-shadow: 0 18px 45px hsl(var(--foreground) / 0.12) !important;
          overflow: hidden !important;
        }

        [role="listbox"],
        [role="menu"] {
          background: hsl(var(--popover)) !important;
          color: hsl(var(--popover-foreground)) !important;
          border-color: hsl(var(--border)) !important;
        }

        [role="option"],
        [role="menuitem"] {
          background: transparent !important;
          color: hsl(var(--popover-foreground)) !important;
        }

        [role="option"]:hover,
        [role="option"][data-highlighted],
        [role="menuitem"]:hover,
        [role="menuitem"][data-highlighted] {
          background: hsl(var(--accent)) !important;
          color: hsl(var(--accent-foreground)) !important;
        }
      `}
    </style>

      {content === null ? (
        <div className="whitespace-pre-wrap break-words px-4 py-3 text-sm text-foreground">
          {props.markdown}
        </div>
      ) : <>
        <div contentEditable={false} className="p-3 [font-family:system-ui] [&_p]:whitespace-pre-wrap
          [&_table]:w-full [&_table]:table-fixed [&_table]:text-base [&_th]:text-left
          [&_:is(td,th)]:border [&_:is(td,th)]:border-border [&_:is(td,th)]:px-2 [&_:is(td,th)]:py-1">
          <MarkdownBody source={props.markdown} content={content} linksAsText={props.linksAsText} />
        </div>
        {previewAnchor && createPortal(<MDXEditor
          markdown="" readOnly suppressHtmlProcessing plugins={plugins}
          className={props.onEditLink ? undefined : "doko-link-readonly-locked"}
          contentEditableClassName="hidden"
        />, document.body)}
      </>}
    </div>
  );
}
