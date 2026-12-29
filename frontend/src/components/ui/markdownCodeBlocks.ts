import { codeBlockPlugin, codeMirrorPlugin } from "@mdxeditor/editor";
import { syntaxHighlighting } from "@codemirror/language";
import { classHighlighter } from "@lezer/highlight";

const markdownCodeBlockExtensions = [syntaxHighlighting(classHighlighter)];

export function markdownCodePlugins() {
  return [
    codeBlockPlugin({
      defaultCodeBlockLanguage: "plaintext",
    }),
    codeMirrorPlugin({
      codeMirrorExtensions: markdownCodeBlockExtensions,
      codeBlockLanguages: {
        plaintext: "Plain text",
        bash: "Bash",
        powershell: "PowerShell",
        json: "JSON",
        yaml: "YAML",
        sql: "SQL",
        javascript: "JavaScript",
        typescript: "TypeScript",
        python: "Python",
        html: "HTML",
        xml: "XML",
        ini: "INI",
      },
    }),
  ];
}
