import { useEffect, useRef } from "react";
import * as monaco from "monaco-editor/esm/vs/editor/editor.api";
import "monaco-editor/esm/vs/basic-languages/python/python.contribution";
import "monaco-editor/esm/vs/basic-languages/typescript/typescript.contribution";
import "monaco-editor/esm/vs/basic-languages/css/css.contribution";
import "monaco-editor/esm/vs/basic-languages/markdown/markdown.contribution";
import "monaco-editor/esm/vs/language/json/monaco.contribution";
import EditorWorker from "monaco-editor/esm/vs/editor/editor.worker?worker";
import JsonWorker from "monaco-editor/esm/vs/language/json/json.worker?worker";
import type { Run } from "./api";

Object.assign(globalThis, {
  MonacoEnvironment: { getWorker: (_id: string, label: string) =>
    label === "json" ? new JsonWorker() : new EditorWorker() },
});

monaco.editor.defineTheme("pc-dark", {
  base: "vs-dark", inherit: true, rules: [],
  colors: {
    "editor.background": "#12161d", "editor.foreground": "#dbe2ec",
    "editorLineNumber.foreground": "#738094", "editorLineNumber.activeForeground": "#c6d2e2",
    "editor.lineHighlightBackground": "#1a212c", "editor.selectionBackground": "#254769",
    "diffEditor.insertedLineBackground": "#204c405e", "diffEditor.removedLineBackground": "#73394745",
  },
});
monaco.editor.defineTheme("pc-light", {
  base: "vs", inherit: true, rules: [],
  colors: { "editor.background": "#ffffff", "editor.lineHighlightBackground": "#f4f7fc" },
});

const languages: Record<string, string> = {
  py: "python", ts: "typescript", tsx: "typescript", css: "css", md: "markdown", json: "json",
};
export const language = (path: string) => languages[path.split(".").pop()?.toLowerCase() ?? ""] ?? "plaintext";

type Props = {
  path: string; text: string; proposal: Run["proposal"];
  readOnly: boolean; edit: (value: string) => void;
  theme: "dark" | "light"; save: () => void;
};

export function Editor(props: Props) {
  const { path, proposal, readOnly, theme } = props;
  const host = useRef<HTMLDivElement>(null);
  const source = useRef<monaco.editor.IStandaloneCodeEditor | null>(null);
  const latest = useRef(props);
  latest.current = props;
  useEffect(() => {
    const lang = language(path);
    const options: monaco.editor.IStandaloneEditorConstructionOptions = {
      theme: `pc-${latest.current.theme}`, automaticLayout: true, fontSize: 14, lineHeight: 24,
      fontFamily: 'ui-monospace, "SF Mono", Menlo, Consolas, monospace',
      minimap: { enabled: false }, scrollBeyondLastLine: false, padding: { top: 16, bottom: 16 },
      lineNumbersMinChars: 3, scrollbar: { verticalScrollbarSize: 9, horizontalScrollbarSize: 9 },
      links: false, ariaLabel: path,
    };
    if (proposal) {
      const original = monaco.editor.createModel(proposal.before, lang);
      const modified = monaco.editor.createModel(proposal.after, lang);
      const diff = monaco.editor.createDiffEditor(host.current!, {
        ...options, readOnly: true, originalEditable: false, renderSideBySide: true,
        renderSideBySideInlineBreakpoint: 500, enableSplitViewResizing: true,
        ignoreTrimWhitespace: false, renderOverviewRuler: false, wordWrap: "on", diffWordWrap: "on",
        originalAriaLabel: `原文 ${path}`, modifiedAriaLabel: `候选修改 ${path}`,
      });
      diff.setModel({ original, modified });
      return () => { diff.dispose(); original.dispose(); modified.dispose(); };
    }
    const model = monaco.editor.createModel(latest.current.text, lang);
    const editor = monaco.editor.create(host.current!, { ...options, model, readOnly: latest.current.readOnly });
    source.current = editor;
    const sub = model.onDidChangeContent(() => latest.current.edit(model.getValue()));
    editor.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => latest.current.save());
    return () => { source.current = null; sub.dispose(); editor.dispose(); model.dispose(); };
  }, [path, proposal]);
  useEffect(() => { source.current?.updateOptions({ readOnly }); }, [readOnly]);
  useEffect(() => { monaco.editor.setTheme(`pc-${theme}`); }, [theme]);
  // 放弃编辑时磁盘版本可能与最初一致，也需要恢复编辑器内的草稿。
  useEffect(() => {
    const model = source.current?.getModel();
    if (model && model.getValue() !== props.text) model.setValue(props.text);
  }, [props.text]);
  return <div className="editor" ref={host} />;
}
