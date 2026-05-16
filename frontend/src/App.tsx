import { useState, useEffect, useCallback, useRef } from "react";
import {
  Activity, Zap, Brain, AlertCircle, CheckCircle2, Clock,
  DollarSign, TrendingUp, Shield, Code2, ChevronRight,
  RefreshCw, GitBranch, Database, Cpu, BarChart3,
} from "lucide-react";

const API_BASE = import.meta.env.VITE_API_URL || "http://localhost:80";

// ── Types ─────────────────────────────────────────────────────────────────────
interface RepairSession {
  id: string;
  status: string;
  error_type: string;
  source_layer: string | null;
  confidence: number | null;
  llm_cost_usd: number;
  total_elapsed_ms: number | null;
  created_at: string;
}

interface MemoryStats {
  total_entries: number;
  high_confidence_entries: number;
  wiki_pages: number;
}

interface RepairEvent {
  event: string;
  session_id?: string;
  [key: string]: unknown;
}

// ── API helpers ───────────────────────────────────────────────────────────────
const getToken = () => localStorage.getItem("autofix_token") || "";

async function apiFetch(path: string, opts: RequestInit = {}) {
  const res = await fetch(`${API_BASE}${path}`, {
    ...opts,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${getToken()}`,
      ...(opts.headers || {}),
    },
  });
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

// ── Hooks ─────────────────────────────────────────────────────────────────────
function useRepairs() {
  const [repairs, setRepairs] = useState<RepairSession[]>([]);
  const [loading, setLoading] = useState(false);
  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await apiFetch("/api/v1/repairs?limit=20");
      setRepairs(data.items || []);
    } catch { /* unauthenticated */ }
    finally { setLoading(false); }
  }, []);
  useEffect(() => { load(); }, [load]);
  return { repairs, loading, refresh: load };
}

function useMemoryStats() {
  const [stats, setStats] = useState<MemoryStats | null>(null);
  useEffect(() => {
    apiFetch("/api/v1/memory/stats").then(setStats).catch(() => {});
  }, []);
  return stats;
}

// ── SSE Repair stream ─────────────────────────────────────────────────────────
function useRepairStream() {
  const [events, setEvents] = useState<RepairEvent[]>([]);
  const [running, setRunning] = useState(false);
  const abortRef = useRef<AbortController | null>(null);

  const start = useCallback(async (traceback: string) => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setEvents([]);
    setRunning(true);

    try {
      const res = await fetch(`${API_BASE}/api/v1/repairs`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${getToken()}`,
        },
        body: JSON.stringify({ traceback, validation_level: "basic" }),
        signal: ctrl.signal,
      });

      const reader = res.body!.getReader();
      const decoder = new TextDecoder();
      let buf = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const chunks = buf.split("\n\n");
        buf = chunks.pop() || "";
        for (const chunk of chunks) {
          const dataLine = chunk.split("\n").find((l) => l.startsWith("data:"));
          if (dataLine) {
            try {
              const evt = JSON.parse(dataLine.slice(5));
              setEvents((prev) => [...prev, evt]);
              if (evt.event === "REPAIR_COMPLETE" || evt.done) {
                setRunning(false);
              }
            } catch { /* ignore parse errors */ }
          }
        }
      }
    } catch (e: unknown) {
      if ((e as Error).name !== "AbortError") {
        setEvents((prev) => [...prev, { event: "ERROR", message: String(e) }]);
      }
    } finally {
      setRunning(false);
    }
  }, []);

  const stop = useCallback(() => {
    abortRef.current?.abort();
    setRunning(false);
  }, []);

  return { events, running, start, stop };
}

// ── Components ────────────────────────────────────────────────────────────────
function StatCard({
  label, value, icon: Icon, color, sub,
}: {
  label: string; value: string | number; icon: React.ElementType;
  color: string; sub?: string;
}) {
  return (
    <div className="bg-gray-900 border border-gray-800 rounded-xl p-5 flex items-start gap-4">
      <div className={`p-2 rounded-lg ${color}`}>
        <Icon size={20} className="text-white" />
      </div>
      <div>
        <div className="text-2xl font-bold text-white">{value}</div>
        <div className="text-sm text-gray-400">{label}</div>
        {sub && <div className="text-xs text-gray-600 mt-0.5">{sub}</div>}
      </div>
    </div>
  );
}

const LAYER_COLORS: Record<string, string> = {
  rule: "bg-emerald-500",
  l1_cache: "bg-cyan-500",
  vector_cache: "bg-violet-500",
  local_llm: "bg-amber-500",
  anthropic_llm: "bg-rose-500",
  autoformat: "bg-teal-500",
};

function LayerBadge({ layer }: { layer: string | null }) {
  if (!layer) return <span className="text-gray-600 text-xs">—</span>;
  const color = LAYER_COLORS[layer] || "bg-gray-600";
  return (
    <span className={`${color} text-white text-xs px-2 py-0.5 rounded-full font-mono`}>
      {layer.replace("_", " ")}
    </span>
  );
}

function StatusIcon({ status }: { status: string }) {
  if (status === "fixed") return <CheckCircle2 size={16} className="text-emerald-400" />;
  if (status === "pending" || status === "running") return <Clock size={16} className="text-amber-400 animate-spin" />;
  return <AlertCircle size={16} className="text-red-400" />;
}

function EventLog({ events }: { events: RepairEvent[] }) {
  const endRef = useRef<HTMLDivElement>(null);
  useEffect(() => { endRef.current?.scrollIntoView({ behavior: "smooth" }); }, [events]);

  const COLOR: Record<string, string> = {
    REPAIR_STARTED: "text-blue-400",
    FINGERPRINT_COMPUTED: "text-purple-400",
    RULE_HIT: "text-emerald-400",
    CACHE_HIT: "text-cyan-400",
    VECTOR_HIT: "text-violet-400",
    LLM_STARTED: "text-amber-400",
    PATCH_GENERATED: "text-orange-400",
    VALIDATION_RESULT: "text-yellow-400",
    REPAIR_COMPLETE: "text-emerald-300",
    LOOP_DETECTED: "text-red-400",
    ERROR: "text-red-500",
    HEARTBEAT: "text-gray-600",
  };

  return (
    <div className="font-mono text-xs bg-black rounded-lg p-4 h-80 overflow-y-auto space-y-1 border border-gray-800">
      {events.length === 0 ? (
        <div className="text-gray-600">Waiting for events…</div>
      ) : (
        events.filter((e) => e.event !== "HEARTBEAT").map((evt, i) => (
          <div key={i} className={`${COLOR[evt.event] || "text-gray-400"}`}>
            <span className="text-gray-600">›</span>{" "}
            <span className="font-semibold">{evt.event}</span>{" "}
            {evt.event === "RULE_HIT" && (
              <span className="text-gray-400">
                rule={evt.rule_id as string} conf={Number(evt.confidence).toFixed(2)}
              </span>
            )}
            {evt.event === "REPAIR_COMPLETE" && (
              <span className="text-gray-400">
                status={evt.status as string} layer={evt.source_layer as string} elapsed={evt.total_elapsed_ms}ms
              </span>
            )}
            {evt.event === "PATCH_GENERATED" && (
              <span className="text-gray-400">
                iter={evt.iteration as number} model={evt.model_used as string} cost=${Number(evt.cost_usd || 0).toFixed(4)}
              </span>
            )}
            {evt.event === "FINGERPRINT_COMPUTED" && (
              <span className="text-gray-400">
                type={evt.error_type as string} cat={evt.error_category as string}
              </span>
            )}
            {evt.event === "ERROR" && <span>{evt.message as string}</span>}
          </div>
        ))
      )}
      <div ref={endRef} />
    </div>
  );
}

// ── Demo tracebacks ───────────────────────────────────────────────────────────
const DEMO_TRACES: { label: string; traceback: string }[] = [
  {
    label: "ModuleNotFoundError",
    traceback: `Traceback (most recent call last):
  File "/app/main.py", line 1, in <module>
    import sqlalchemy
ModuleNotFoundError: No module named 'sqlalchemy'`,
  },
  {
    label: "NoneType AttributeError",
    traceback: `Traceback (most recent call last):
  File "/app/service.py", line 42, in process
    result = user.profile.name
AttributeError: 'NoneType' object has no attribute 'name'`,
  },
  {
    label: "Asyncio coroutine",
    traceback: `Traceback (most recent call last):
  File "/app/handler.py", line 15, in main
    data = fetch_data()
RuntimeError: coroutine 'fetch_data' was never awaited`,
  },
  {
    label: "ZeroDivisionError",
    traceback: `Traceback (most recent call last):
  File "/app/calc.py", line 8, in compute_ratio
    return total / count
ZeroDivisionError: division by zero`,
  },
];

// ── Main App ──────────────────────────────────────────────────────────────────
export default function App() {
  const [activeTab, setActiveTab] = useState<"demo" | "history" | "memory" | "docs">("demo");
  const [traceback, setTraceback] = useState(DEMO_TRACES[0].traceback);
  const { repairs, loading: repairsLoading, refresh } = useRepairs();
  const memStats = useMemoryStats();
  const { events, running, start, stop } = useRepairStream();

  const totalRepairs = repairs.length;
  const fixedCount = repairs.filter((r) => r.status === "fixed").length;
  const totalCost = repairs.reduce((sum, r) => sum + (r.llm_cost_usd || 0), 0);
  const ruleHits = repairs.filter((r) => r.source_layer === "rule").length;

  const TABS = [
    { id: "demo", label: "Live Demo", icon: Zap },
    { id: "history", label: "Repair History", icon: Activity },
    { id: "memory", label: "Second Brain", icon: Brain },
    { id: "docs", label: "Architecture", icon: Code2 },
  ] as const;

  return (
    <div className="min-h-screen bg-gray-950 text-gray-100">
      {/* Header */}
      <header className="border-b border-gray-800 bg-gray-900/50 backdrop-blur sticky top-0 z-10">
        <div className="max-w-7xl mx-auto px-6 h-14 flex items-center justify-between">
          <div className="flex items-center gap-3">
            <div className="w-7 h-7 bg-gradient-to-br from-cyan-400 to-violet-500 rounded-lg flex items-center justify-center">
              <Zap size={14} className="text-white" />
            </div>
            <span className="font-bold text-white">AutoFix AI</span>
            <span className="text-xs text-gray-500 bg-gray-800 px-2 py-0.5 rounded-full">v5.0</span>
          </div>
          <div className="flex items-center gap-2 text-xs text-gray-500">
            <Shield size={12} className="text-emerald-400" />
            <span>gVisor sandbox</span>
            <span className="mx-1">·</span>
            <Database size={12} className="text-violet-400" />
            <span>pgvector</span>
            <span className="mx-1">·</span>
            <Cpu size={12} className="text-amber-400" />
            <span>Rust core</span>
          </div>
        </div>
      </header>

      <div className="max-w-7xl mx-auto px-6 py-8 space-y-8">
        {/* Stats */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
          <StatCard label="Total Repairs" value={totalRepairs} icon={Activity} color="bg-blue-600" />
          <StatCard label="Success Rate" value={totalRepairs > 0 ? `${Math.round((fixedCount / totalRepairs) * 100)}%` : "—"} icon={TrendingUp} color="bg-emerald-600" sub={`${fixedCount}/${totalRepairs} fixed`} />
          <StatCard label="Rule Engine Hits" value={ruleHits} icon={Zap} color="bg-cyan-600" sub="$0 · <5ms" />
          <StatCard label="LLM Spend" value={`$${totalCost.toFixed(4)}`} icon={DollarSign} color="bg-violet-600" sub={`${memStats?.total_entries || 0} memory entries`} />
        </div>

        {/* Tabs */}
        <div className="border-b border-gray-800 flex gap-1">
          {TABS.map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              onClick={() => setActiveTab(id)}
              className={`flex items-center gap-2 px-4 py-2.5 text-sm font-medium rounded-t-lg transition-colors ${
                activeTab === id
                  ? "text-cyan-400 bg-gray-900 border border-gray-800 border-b-gray-900 -mb-px"
                  : "text-gray-400 hover:text-gray-200"
              }`}
            >
              <Icon size={14} /> {label}
            </button>
          ))}
        </div>

        {/* Demo Tab */}
        {activeTab === "demo" && (
          <div className="grid lg:grid-cols-2 gap-6">
            {/* Input */}
            <div className="space-y-4">
              <div className="flex gap-2 flex-wrap">
                {DEMO_TRACES.map((d) => (
                  <button
                    key={d.label}
                    onClick={() => setTraceback(d.traceback)}
                    className="text-xs bg-gray-800 hover:bg-gray-700 text-gray-300 px-3 py-1.5 rounded-full transition-colors"
                  >
                    {d.label}
                  </button>
                ))}
              </div>
              <textarea
                value={traceback}
                onChange={(e) => setTraceback(e.target.value)}
                rows={12}
                className="w-full bg-gray-900 border border-gray-700 rounded-xl p-4 font-mono text-xs text-gray-300 focus:outline-none focus:border-cyan-500 resize-none"
                placeholder="Paste Python traceback here…"
              />
              <div className="flex gap-3">
                <button
                  onClick={() => start(traceback)}
                  disabled={running || !traceback.trim()}
                  className="flex-1 bg-gradient-to-r from-cyan-500 to-violet-500 hover:from-cyan-400 hover:to-violet-400 disabled:opacity-50 text-white font-semibold py-2.5 rounded-xl transition-all flex items-center justify-center gap-2"
                >
                  {running ? <RefreshCw size={14} className="animate-spin" /> : <Zap size={14} />}
                  {running ? "Repairing…" : "Run Repair"}
                </button>
                {running && (
                  <button
                    onClick={stop}
                    className="px-4 py-2.5 rounded-xl border border-red-700 text-red-400 hover:bg-red-900/20 transition-colors text-sm"
                  >
                    Stop
                  </button>
                )}
              </div>
            </div>

            {/* Event log + result */}
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold text-gray-300">Pipeline Events</h3>
                {events.length > 0 && (
                  <span className="text-xs text-gray-500">{events.length} events</span>
                )}
              </div>
              <EventLog events={events} />

              {/* Final result */}
              {events.find((e) => e.event === "REPAIR_COMPLETE") && (() => {
                const final = events.find((e) => e.event === "REPAIR_COMPLETE")!;
                const status = final.status as string;
                const isFixed = status === "fixed";
                return (
                  <div className={`rounded-xl p-4 border ${isFixed ? "bg-emerald-950 border-emerald-800" : "bg-red-950 border-red-800"}`}>
                    <div className="flex items-center gap-2 mb-2">
                      {isFixed ? <CheckCircle2 size={16} className="text-emerald-400" /> : <AlertCircle size={16} className="text-red-400" />}
                      <span className={`font-semibold ${isFixed ? "text-emerald-300" : "text-red-300"}`}>
                        {isFixed ? "Repair Successful" : "Repair Failed"}
                      </span>
                      <LayerBadge layer={final.source_layer as string} />
                      <span className="text-xs text-gray-500 ml-auto">
                        {final.total_elapsed_ms as number}ms · ${Number(final.llm_cost_usd || 0).toFixed(4)}
                      </span>
                    </div>
                    {isFixed && final.patch && (
                      <pre className="text-xs font-mono text-gray-300 bg-black/50 rounded p-3 overflow-x-auto max-h-40">
                        {String(final.patch).slice(0, 500)}
                      </pre>
                    )}
                    {final.explanation && (
                      <p className="text-xs text-gray-400 mt-2">{final.explanation as string}</p>
                    )}
                  </div>
                );
              })()}
            </div>
          </div>
        )}

        {/* History Tab */}
        {activeTab === "history" && (
          <div className="space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-semibold">Repair Sessions</h2>
              <button
                onClick={refresh}
                disabled={repairsLoading}
                className="flex items-center gap-1.5 text-sm text-gray-400 hover:text-white transition-colors"
              >
                <RefreshCw size={13} className={repairsLoading ? "animate-spin" : ""} />
                Refresh
              </button>
            </div>
            {repairs.length === 0 ? (
              <div className="text-center py-16 text-gray-600">
                <Activity size={40} className="mx-auto mb-3 opacity-30" />
                <p>No repairs yet. Run your first one above.</p>
              </div>
            ) : (
              <div className="space-y-2">
                {repairs.map((r) => (
                  <div key={r.id} className="bg-gray-900 border border-gray-800 rounded-xl p-4 flex items-center gap-4">
                    <StatusIcon status={r.status} />
                    <div className="flex-1 min-w-0">
                      <div className="font-mono text-sm text-gray-200 truncate">{r.error_type}</div>
                      <div className="text-xs text-gray-500">{new Date(r.created_at).toLocaleString()}</div>
                    </div>
                    <LayerBadge layer={r.source_layer} />
                    {r.confidence != null && (
                      <span className="text-xs text-gray-400 font-mono">{(r.confidence * 100).toFixed(0)}%</span>
                    )}
                    <span className="text-xs text-gray-500 font-mono">
                      {r.total_elapsed_ms != null ? `${r.total_elapsed_ms}ms` : "—"}
                    </span>
                    <span className="text-xs text-gray-500 font-mono">${r.llm_cost_usd.toFixed(4)}</span>
                    <ChevronRight size={14} className="text-gray-600" />
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Memory Tab */}
        {activeTab === "memory" && (
          <div className="space-y-6">
            <h2 className="text-lg font-semibold">Second Brain</h2>
            {memStats ? (
              <div className="grid grid-cols-3 gap-4">
                <StatCard label="Memory Entries" value={memStats.total_entries} icon={Brain} color="bg-violet-600" />
                <StatCard label="High-Confidence (≥85%)" value={memStats.high_confidence_entries} icon={TrendingUp} color="bg-emerald-600" />
                <StatCard label="Wiki Pages" value={memStats.wiki_pages} icon={Code2} color="bg-amber-600" />
              </div>
            ) : (
              <div className="text-gray-500 text-sm">Loading stats…</div>
            )}
            <div className="bg-gray-900 border border-gray-800 rounded-xl p-5 space-y-3">
              <h3 className="font-semibold text-gray-200">How It Learns</h3>
              {[
                { tier: "Rule Hit", desc: "Deterministic fix cached in Redis + memory entry created", time: "<5ms", cost: "$0.0000" },
                { tier: "Vector Match", desc: "Similar past fix retrieved via pgvector cosine ANN", time: "<50ms", cost: "$0.0000" },
                { tier: "LLM Success", desc: "New patch cached + memory entry + wiki page auto-generated", time: "~5-30s", cost: "$0.000–$0.006" },
                { tier: "Feedback", desc: "Human accept/reject updates confidence scores globally", time: "instant", cost: "$0.0000" },
              ].map(({ tier, desc, time, cost }) => (
                <div key={tier} className="flex items-start gap-3 text-sm">
                  <LayerBadge layer={tier.toLowerCase().replace(" ", "_")} />
                  <div className="flex-1">
                    <span className="text-gray-300">{desc}</span>
                  </div>
                  <span className="text-xs text-gray-500 font-mono whitespace-nowrap">{time}</span>
                  <span className="text-xs text-emerald-400 font-mono whitespace-nowrap">{cost}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Architecture Tab */}
        {activeTab === "docs" && (
          <div className="space-y-6">
            <h2 className="text-lg font-semibold">System Architecture</h2>
            <div className="grid lg:grid-cols-2 gap-4">
              {/* Pipeline */}
              <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
                <h3 className="font-semibold text-gray-200 mb-4 flex items-center gap-2">
                  <Zap size={14} className="text-cyan-400" /> 5-Tier Repair Pipeline
                </h3>
                {[
                  { n: "①", name: "Rule Engine (Rust)", tag: "rule", time: "<5ms", cost: "$0", note: "Deterministic, zero-LLM" },
                  { n: "②", name: "L1 Redis Cache", tag: "l1_cache", time: "<1ms", cost: "$0", note: "In-process LRU + Redis HASH" },
                  { n: "③", name: "pgvector Second Brain", tag: "vector_cache", time: "<50ms", cost: "$0", note: "Cosine ANN, HNSW m=24" },
                  { n: "④", name: "Local LLM (Qwen2.5-7B)", tag: "local_llm", time: "~5-30s", cost: "$0", note: "llama.cpp, Q4_K_M GGUF" },
                  { n: "⑤", name: "Anthropic Claude (fallback)", tag: "anthropic_llm", time: "~15s", cost: "~$0.006", note: "Only if API key set" },
                ].map(({ n, name, tag, time, cost, note }) => (
                  <div key={tag} className="flex items-center gap-3 py-2 border-b border-gray-800 last:border-0">
                    <span className="text-gray-600 w-5">{n}</span>
                    <div className="flex-1">
                      <div className="text-sm text-gray-200">{name}</div>
                      <div className="text-xs text-gray-500">{note}</div>
                    </div>
                    <span className="text-xs font-mono text-gray-400">{time}</span>
                    <span className={`text-xs font-mono ${cost === "$0" ? "text-emerald-400" : "text-amber-400"}`}>{cost}</span>
                  </div>
                ))}
              </div>

              {/* Stack */}
              <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
                <h3 className="font-semibold text-gray-200 mb-4 flex items-center gap-2">
                  <Database size={14} className="text-violet-400" /> Infrastructure Stack
                </h3>
                {[
                  ["Python 3.12", "FastAPI · SQLAlchemy 2.0 · Celery 5", "bg-blue-700"],
                  ["Rust (PyO3 v0.28)", "Blake3 hashing · DashMap · seccompiler", "bg-orange-700"],
                  ["Go", "API gateway · JWT RS256 · SSE fan-out", "bg-cyan-700"],
                  ["PostgreSQL 16 + pgvector", "OLTP + HNSW ANN (m=24)", "bg-indigo-700"],
                  ["Redis 8", "L1 cache · rate limit · pub/sub", "bg-red-700"],
                  ["gVisor (runsc)", "Sandbox isolation · seccomp allowlist", "bg-gray-700"],
                  ["Prometheus + Grafana", "Cost tracking · latency histograms", "bg-yellow-700"],
                ].map(([name, desc, color]) => (
                  <div key={name} className="flex items-center gap-3 py-1.5">
                    <span className={`${color} text-white text-xs px-2 py-0.5 rounded font-mono whitespace-nowrap`}>{name}</span>
                    <span className="text-xs text-gray-400">{desc}</span>
                  </div>
                ))}
              </div>
            </div>

            {/* Revenue model */}
            <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
              <h3 className="font-semibold text-gray-200 mb-4 flex items-center gap-2">
                <DollarSign size={14} className="text-emerald-400" /> Revenue Channels
              </h3>
              <div className="grid grid-cols-3 gap-4">
                {[
                  { channel: "GitHub App", driver: "CI/CD auto-repair", price: "$29-$59/seat/mo", note: "5% GitHub Marketplace fee" },
                  { channel: "VS Code Extension", driver: "Developer IDE", price: "$0 free / $19 indie", note: "External Stripe checkout" },
                  { channel: "API (direct)", driver: "B2B integration", price: "Per-seat + usage", note: "$50K enterprise floor" },
                ].map(({ channel, driver, price, note }) => (
                  <div key={channel} className="border border-gray-700 rounded-lg p-3">
                    <div className="font-semibold text-gray-200 text-sm">{channel}</div>
                    <div className="text-xs text-gray-400 mt-1">{driver}</div>
                    <div className="text-sm text-emerald-400 font-mono mt-2">{price}</div>
                    <div className="text-xs text-gray-600 mt-1">{note}</div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
