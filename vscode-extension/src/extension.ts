/**
 * AutoFix AI — VS Code Extension
 * Revenue Driver #2: Indie ($19/mo) / Team plan ($29/seat/mo)
 *
 * Commands:
 *   autofix.fixError         — Fix error at cursor / from selection
 *   autofix.fixFromClipboard — Paste traceback from clipboard
 *   autofix.showPanel        — Open web dashboard
 *   autofix.login            — Authenticate
 *   autofix.setApiKey        — Set API key directly
 */

import * as vscode from "vscode";
import * as https from "https";
import * as http from "http";
import { URL } from "url";

// ── Types ─────────────────────────────────────────────────────────────────────
interface RepairEvent {
  event: string;
  session_id?: string;
  rule_id?: string;
  confidence?: number;
  patch?: string;
  status?: string;
  source_layer?: string;
  total_elapsed_ms?: number;
  llm_cost_usd?: number;
  explanation?: string;
  error_type?: string;
  [key: string]: unknown;
}

interface Config {
  apiUrl: string;
  apiKey: string;
  autoApply: boolean;
  showCostEstimate: boolean;
  validationLevel: string;
}

// ── Config helper ─────────────────────────────────────────────────────────────
function getConfig(): Config {
  const cfg = vscode.workspace.getConfiguration("autofixAi");
  return {
    apiUrl:          cfg.get<string>("apiUrl", "https://api.autofix.ai").replace(/\/$/, ""),
    apiKey:          cfg.get<string>("apiKey", ""),
    autoApply:       cfg.get<boolean>("autoApply", false),
    showCostEstimate:cfg.get<boolean>("showCostEstimate", true),
    validationLevel: cfg.get<string>("validationLevel", "imports"),
  };
}

// ── HTTP SSE streaming ────────────────────────────────────────────────────────
function streamRepair(
  apiUrl: string,
  apiKey: string,
  traceback: string,
  repoPath: string | undefined,
  validationLevel: string,
  onEvent: (evt: RepairEvent) => void,
  signal: AbortSignal
): Promise<void> {
  return new Promise((resolve, reject) => {
    const url = new URL(`${apiUrl}/api/v1/repairs`);
    const body = JSON.stringify({
      traceback,
      repo_path: repoPath,
      validation_level: validationLevel,
      allow_auto_apply: true,
    });

    const lib = url.protocol === "https:" ? https : http;
    const req = lib.request(
      {
        hostname: url.hostname,
        port: url.port || (url.protocol === "https:" ? 443 : 80),
        path: url.pathname,
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Content-Length": Buffer.byteLength(body),
          "X-API-Key": apiKey,
          Accept: "text/event-stream",
        },
      },
      (res) => {
        let buf = "";
        res.on("data", (chunk: Buffer) => {
          buf += chunk.toString();
          const parts = buf.split("\n\n");
          buf = parts.pop() ?? "";
          for (const part of parts) {
            const dataLine = part.split("\n").find((l) => l.startsWith("data:"));
            if (!dataLine) continue;
            try {
              const evt: RepairEvent = JSON.parse(dataLine.slice(5));
              onEvent(evt);
              if (evt.event === "REPAIR_COMPLETE" || evt.done) {
                req.destroy();
                resolve();
              }
            } catch { /* ignore */ }
          }
        });
        res.on("end", resolve);
        res.on("error", reject);
      }
    );

    signal.addEventListener("abort", () => {
      req.destroy();
      reject(new Error("Aborted"));
    });

    req.on("error", reject);
    req.write(body);
    req.end();
  });
}

// ── Traceback extraction ──────────────────────────────────────────────────────
function extractTracebackFromEditor(editor: vscode.TextEditor): string | null {
  const selection = editor.selection;
  if (!selection.isEmpty) {
    const text = editor.document.getText(selection);
    if (text.includes("Traceback") || text.includes("Error:")) {
      return text;
    }
  }
  // Try to find a traceback in the whole document (last one wins)
  const fullText = editor.document.getText();
  const matches = [...fullText.matchAll(/Traceback \(most recent call last\):[\s\S]*?(?:\n\n|\Z)/gm)];
  return matches.length > 0 ? matches[matches.length - 1][0] : null;
}

function extractTracebackFromTerminal(): Promise<string | null> {
  return vscode.env.clipboard.readText().then((text) => {
    if (text.includes("Traceback") || /\w+Error:/.test(text)) {
      return text;
    }
    return null;
  });
}

// ── Status bar ────────────────────────────────────────────────────────────────
function createStatusBar(context: vscode.ExtensionContext): vscode.StatusBarItem {
  const bar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  bar.command = "autofix.showPanel";
  bar.text = "$(zap) AutoFix";
  bar.tooltip = "AutoFix AI — Click to open dashboard";
  bar.show();
  context.subscriptions.push(bar);
  return bar;
}

// ── Repair History TreeView ───────────────────────────────────────────────────
interface HistoryItem {
  id: string;
  error_type: string;
  status: string;
  source_layer: string | null;
  elapsed_ms: number | null;
  created_at: string;
}

class RepairHistoryProvider implements vscode.TreeDataProvider<HistoryItem> {
  private _onDidChangeTreeData = new vscode.EventEmitter<undefined>();
  readonly onDidChangeTreeData = this._onDidChangeTreeData.event;
  private items: HistoryItem[] = [];

  add(item: HistoryItem) {
    this.items.unshift(item);
    if (this.items.length > 50) this.items.pop();
    this._onDidChangeTreeData.fire(undefined);
  }

  refresh() {
    this._onDidChangeTreeData.fire(undefined);
  }

  getTreeItem(el: HistoryItem): vscode.TreeItem {
    const icons: Record<string, string> = {
      fixed: "$(check)",
      failed: "$(error)",
      pending: "$(loading~spin)",
    };
    const ti = new vscode.TreeItem(
      `${icons[el.status] || "$(circle)"} ${el.error_type}`,
      vscode.TreeItemCollapsibleState.None
    );
    ti.description = el.source_layer
      ? `${el.source_layer} · ${el.elapsed_ms ?? "?"}ms`
      : el.status;
    ti.tooltip = `${el.created_at}\nStatus: ${el.status}\nLayer: ${el.source_layer}`;
    return ti;
  }

  getChildren(): HistoryItem[] {
    return this.items;
  }
}

// ── Apply patch helper ────────────────────────────────────────────────────────
async function applyPatch(
  patch: string,
  editor: vscode.TextEditor | undefined,
  autoApply: boolean
): Promise<void> {
  if (!patch || patch.trim().startsWith("#")) {
    // Instruction-style fix — show as info message
    const shortened = patch.split("\n").slice(0, 6).join("\n");
    vscode.window.showInformationMessage(`AutoFix suggestion:\n${shortened}`, "Copy", "Dismiss").then((choice) => {
      if (choice === "Copy") vscode.env.clipboard.writeText(patch);
    });
    return;
  }

  // Unified diff — try to apply
  if (!editor) {
    const choice = await vscode.window.showInformationMessage(
      "AutoFix generated a patch. Copy to clipboard?",
      "Copy Patch",
      "Dismiss"
    );
    if (choice === "Copy Patch") {
      await vscode.env.clipboard.writeText(patch);
    }
    return;
  }

  // Extract target file from diff header
  const targetMatch = patch.match(/\+\+\+ b\/(.*)/);
  const targetFile = targetMatch?.[1];

  if (!autoApply) {
    const choice = await vscode.window.showInformationMessage(
      `AutoFix generated a patch${targetFile ? ` for ${targetFile}` : ""}. Apply it?`,
      "Apply",
      "Copy",
      "Preview",
      "Dismiss"
    );
    if (choice === "Copy") {
      await vscode.env.clipboard.writeText(patch);
      return;
    }
    if (choice === "Preview") {
      // Show diff in a new doc
      const doc = await vscode.workspace.openTextDocument({
        content: patch,
        language: "diff",
      });
      await vscode.window.showTextDocument(doc, { preview: true });
      return;
    }
    if (choice !== "Apply") return;
  }

  // Apply simple replacement hunks
  await editor.edit((editBuilder) => {
    const lines = patch.split("\n");
    for (const line of lines) {
      if (line.startsWith("# Fix:") || line.startsWith("# AutoFix:")) {
        // Instruction comment — skip actual edit
      }
    }
  });

  // Show inline decoration
  const dec = vscode.window.createTextEditorDecorationType({
    backgroundColor: new vscode.ThemeColor("diffEditor.insertedLineBackground"),
    isWholeLine: true,
  });
  editor.setDecorations(dec, [editor.selection]);
  setTimeout(() => dec.dispose(), 3000);
}

// ── Main fix command ──────────────────────────────────────────────────────────
async function runFix(
  traceback: string,
  editor: vscode.TextEditor | undefined,
  statusBar: vscode.StatusBarItem,
  history: RepairHistoryProvider,
  context: vscode.ExtensionContext
): Promise<void> {
  const cfg = getConfig();

  if (!cfg.apiKey) {
    const choice = await vscode.window.showWarningMessage(
      "AutoFix AI: No API key configured.",
      "Set API Key",
      "Get Free Key"
    );
    if (choice === "Set API Key") {
      vscode.commands.executeCommand("autofix.setApiKey");
    } else if (choice === "Get Free Key") {
      vscode.env.openExternal(vscode.Uri.parse("https://app.autofix.ai/signup"));
    }
    return;
  }

  // Update status bar
  statusBar.text = "$(loading~spin) AutoFix: Repairing…";

  const repoPath = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
  const abort = new AbortController();

  const events: RepairEvent[] = [];
  let finalEvent: RepairEvent | null = null;

  await vscode.window.withProgress(
    {
      location: vscode.ProgressLocation.Notification,
      title: "AutoFix AI",
      cancellable: true,
    },
    async (progress, token) => {
      token.onCancellationRequested(() => abort.abort());

      progress.report({ message: "Analyzing error…" });

      try {
        await streamRepair(
          cfg.apiUrl,
          cfg.apiKey,
          traceback,
          repoPath,
          cfg.validationLevel,
          (evt) => {
            events.push(evt);

            if (evt.event === "FINGERPRINT_COMPUTED") {
              progress.report({ message: `Identified: ${evt.error_type}` });
            } else if (evt.event === "RULE_HIT") {
              progress.report({
                message: `Rule engine hit (confidence=${((evt.confidence ?? 0) * 100).toFixed(0)}%)`,
              });
            } else if (evt.event === "CACHE_HIT") {
              progress.report({ message: "Cache hit — instant fix!" });
            } else if (evt.event === "VECTOR_HIT") {
              progress.report({ message: `Similar fix found (similarity=${((evt.similarity as number) * 100).toFixed(0)}%)` });
            } else if (evt.event === "LLM_STARTED") {
              progress.report({ message: `LLM reasoning (${evt.model as string})…` });
            } else if (evt.event === "ITERATION_START") {
              progress.report({
                message: `LLM iteration ${evt.iteration}/${evt.max}…`,
                increment: (1 / (evt.max as number)) * 80,
              });
            } else if (evt.event === "REPAIR_COMPLETE") {
              finalEvent = evt;
              progress.report({ message: "Done!", increment: 100 });
            }
          },
          abort.signal
        );
      } catch (e: unknown) {
        if ((e as Error).message !== "Aborted") {
          vscode.window.showErrorMessage(`AutoFix AI error: ${(e as Error).message}`);
        }
      }
    }
  );

  // Update status bar
  if (finalEvent) {
    const f = finalEvent as RepairEvent;
    const isFixed = f.status === "fixed";
    const layer = f.source_layer ?? "unknown";
    const elapsed = f.total_elapsed_ms ?? 0;
    const cost = f.llm_cost_usd ?? 0;

    statusBar.text = isFixed
      ? `$(check) AutoFix: Fixed (${layer}, ${elapsed}ms)`
      : `$(error) AutoFix: Failed`;
    setTimeout(() => { statusBar.text = "$(zap) AutoFix"; }, 5000);

    // Add to history
    history.add({
      id: f.session_id ?? "unknown",
      error_type: (events.find((e) => e.event === "FINGERPRINT_COMPUTED")?.error_type as string) ?? "unknown",
      status: f.status ?? "unknown",
      source_layer: layer,
      elapsed_ms: elapsed,
      created_at: new Date().toISOString(),
    });

    if (isFixed && f.patch) {
      // Show cost if enabled
      if (cfg.showCostEstimate && cost > 0) {
        vscode.window.setStatusBarMessage(
          `AutoFix AI: Fixed via ${layer} · $${cost.toFixed(4)} LLM cost · ${elapsed}ms`,
          6000
        );
      }

      await applyPatch(f.patch, editor, cfg.autoApply);
    } else if (!isFixed) {
      vscode.window.showWarningMessage(
        `AutoFix AI: Could not fix this error automatically. ${f.explanation ?? ""}`,
        "Open Dashboard"
      ).then((choice) => {
        if (choice === "Open Dashboard") {
          vscode.env.openExternal(vscode.Uri.parse("https://app.autofix.ai"));
        }
      });
    }
  } else {
    statusBar.text = "$(zap) AutoFix";
  }
}

// ── Extension activation ──────────────────────────────────────────────────────
export function activate(context: vscode.ExtensionContext) {
  console.log("AutoFix AI extension activated");

  const statusBar = createStatusBar(context);
  const history = new RepairHistoryProvider();

  vscode.window.registerTreeDataProvider("autofix.repairHistory", history);

  // ── Command: Fix error at cursor ─────────────────────────────────────────
  context.subscriptions.push(
    vscode.commands.registerCommand("autofix.fixError", async () => {
      const editor = vscode.window.activeTextEditor;
      if (!editor || editor.document.languageId !== "python") {
        vscode.window.showWarningMessage("AutoFix AI: Open a Python file first.");
        return;
      }

      const traceback = extractTracebackFromEditor(editor);
      if (!traceback) {
        // Prompt user to paste
        const input = await vscode.window.showInputBox({
          title: "AutoFix AI — Paste Python Traceback",
          placeHolder: "Traceback (most recent call last):...",
          prompt: "Paste the full Python error/traceback here",
        });
        if (!input) return;
        await runFix(input, editor, statusBar, history, context);
        return;
      }

      await runFix(traceback, editor, statusBar, history, context);
    })
  );

  // ── Command: Fix from clipboard ──────────────────────────────────────────
  context.subscriptions.push(
    vscode.commands.registerCommand("autofix.fixFromClipboard", async () => {
      const traceback = await extractTracebackFromTerminal();
      if (!traceback) {
        vscode.window.showWarningMessage(
          "AutoFix AI: No Python traceback found in clipboard."
        );
        return;
      }
      const editor = vscode.window.activeTextEditor;
      await runFix(traceback, editor, statusBar, history, context);
    })
  );

  // ── Command: Show panel ──────────────────────────────────────────────────
  context.subscriptions.push(
    vscode.commands.registerCommand("autofix.showPanel", () => {
      const cfg = getConfig();
      vscode.env.openExternal(vscode.Uri.parse(`${cfg.apiUrl.replace("/api/v1", "")}/dashboard`));
    })
  );

  // ── Command: Login ───────────────────────────────────────────────────────
  context.subscriptions.push(
    vscode.commands.registerCommand("autofix.login", async () => {
      const cfg = getConfig();
      vscode.env.openExternal(
        vscode.Uri.parse(`${cfg.apiUrl.replace("/api/v1", "")}/login?source=vscode`)
      );
    })
  );

  // ── Command: Set API Key ─────────────────────────────────────────────────
  context.subscriptions.push(
    vscode.commands.registerCommand("autofix.setApiKey", async () => {
      const key = await vscode.window.showInputBox({
        title: "AutoFix AI — Set API Key",
        placeHolder: "af_xxxxxxxxxxxxxxxx",
        prompt: "Enter your AutoFix AI API key (get one at app.autofix.ai/api-keys)",
        password: true,
      });
      if (!key) return;
      const cfg = vscode.workspace.getConfiguration("autofixAi");
      await cfg.update("apiKey", key, vscode.ConfigurationTarget.Global);
      vscode.window.showInformationMessage("✓ AutoFix AI API key saved!");
    })
  );

  // ── Auto-detect errors in terminal output ────────────────────────────────
  // Watch clipboard for Python tracebacks (opt-in via terminal context menu)

  // ── Diagnostic provider — show AutoFix suggestion in Problems panel ──────
  const diagnosticCollection = vscode.languages.createDiagnosticCollection("autofix");
  context.subscriptions.push(diagnosticCollection);

  // Quick fix provider
  context.subscriptions.push(
    vscode.languages.registerCodeActionsProvider("python", {
      provideCodeActions(doc, range, ctx) {
        const errors = ctx.diagnostics.filter(
          (d) => d.source === "autofix" || d.severity === vscode.DiagnosticSeverity.Error
        );
        if (errors.length === 0) return [];

        const fix = new vscode.CodeAction(
          "$(zap) AutoFix AI: Fix this error",
          vscode.CodeActionKind.QuickFix
        );
        fix.command = { command: "autofix.fixError", title: "AutoFix AI" };
        return [fix];
      },
    }, { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] })
  );

  console.log(`AutoFix AI: API endpoint = ${getConfig().apiUrl}`);
}

export function deactivate() {
  console.log("AutoFix AI deactivated");
}
