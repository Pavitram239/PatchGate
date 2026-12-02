import { useEffect, useState } from "react";
import { DiffViewer } from "./components/DiffViewer";
import { DEMO_REQUEST, DEMO_RESPONSE } from "./demoData";
import type { HealthResponse, SolveRequest, SolveResponse } from "./types";

type ActiveTab = "localization" | "rubric" | "sandbox";

export function App() {
  const [form, setForm] = useState<SolveRequest>(DEMO_REQUEST);
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [healthError, setHealthError] = useState<string>("");
  const [result, setResult] = useState<SolveResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string>("");
  const [activeTab, setActiveTab] = useState<ActiveTab>("localization");

  const fetchHealth = async () => {
    try {
      setHealthError("");
      const resp = await fetch("/health");
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      const data: HealthResponse = await resp.json();
      setHealth(data);
    } catch (err) {
      setHealth(null);
      setHealthError(err instanceof Error ? err.message : "Backend unreachable");
    }
  };

  useEffect(() => {
    void fetchHealth();
  }, []);

  const handleSolve = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError("");
    try {
      const payload: SolveRequest = {
        ...form,
        base_commit: form.base_commit?.trim() ? form.base_commit.trim() : null,
      };
      const resp = await fetch("/api/v1/solve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        const body = await resp.text();
        throw new Error(`API ${resp.status}: ${body}`);
      }
      const data: SolveResponse = await resp.json();
      setResult(data);
      setActiveTab("rubric");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run pipeline");
    } finally {
      setLoading(false);
    }
  };

  const loadDemo = () => {
    setForm(DEMO_REQUEST);
    setResult(DEMO_RESPONSE);
    setError("");
    setActiveTab("rubric");
  };

  const candidateMap = new Map(
    (result?.candidates ?? []).map((cand) => [cand.candidate_id, cand])
  );

  const budgetPct = result
    ? Math.min(100, Math.round((result.localization.total_lines / result.localization.line_budget) * 100))
    : 0;

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark">PG</span>
          <div>
            <h1>PatchGate</h1>
            <p className="subtitle">SWE-Explore Localization · Multi-Patch · SWE-VERIFIER Gating</p>
          </div>
        </div>
        <div className="status-group">
          <span className="badge badge-accent">100% GPU-Free</span>
          {health ? (
            <span className={`badge ${health.docker_available ? "badge-ok" : "badge-warn"}`} title={health.docker_detail}>
              {health.docker_available ? "Docker CPU Ready" : "Docker Stopped"} · {health.llm_provider}
            </span>
          ) : (
            <span className="badge badge-muted">{healthError ? `API Offline (${healthError})` : "Checking API..."}</span>
          )}
          <button type="button" className="btn-ghost" onClick={fetchHealth}>
            Refresh
          </button>
        </div>
      </header>

      <main className="layout">
        <section className="panel form-panel">
          <div className="panel-header">
            <h2>Issue Target</h2>
            <button type="button" className="btn-secondary" onClick={loadDemo}>
              Load Demo Trace
            </button>
          </div>
          <form onSubmit={handleSolve} className="solve-form">
            <label>
              Repository (Local Path or GitHub URL)
              <input
                type="text"
                required
                value={form.repo_path_or_url}
                onChange={(e) => setForm({ ...form, repo_path_or_url: e.target.value })}
                placeholder="C:/path/to/repo or https://github.com/org/repo"
              />
            </label>
            <label>
              Issue Title
              <input
                type="text"
                required
                value={form.issue_title}
                onChange={(e) => setForm({ ...form, issue_title: e.target.value })}
              />
            </label>
            <label>
              Issue Description
              <textarea
                rows={5}
                required
                value={form.issue_description}
                onChange={(e) => setForm({ ...form, issue_description: e.target.value })}
              />
            </label>
            <div className="field-row">
              <label>
                Base Commit (Optional)
                <input
                  type="text"
                  value={form.base_commit ?? ""}
                  onChange={(e) => setForm({ ...form, base_commit: e.target.value })}
                  placeholder="main"
                />
              </label>
              <label>
                Sandbox Test Command
                <input
                  type="text"
                  required
                  value={form.test_command}
                  onChange={(e) => setForm({ ...form, test_command: e.target.value })}
                />
              </label>
            </div>
            <button type="submit" className="btn-primary" disabled={loading}>
              {loading ? "Running 3-Stage Pipeline..." : "Run PatchGate Pipeline"}
            </button>
          </form>
          {error && <div className="alert-error">{error}</div>}
        </section>

        <section className="panel results-panel">
          {!result ? (
            <div className="empty-state">
              <h2>Pipeline Output Inspector</h2>
              <p>
                Submit a repository and issue on the left, or click <strong>Load Demo Trace</strong> to inspect
                localized line regions, Joint-Rubric scores, and CPU Docker sandbox logs.
              </p>
            </div>
          ) : (
            <>
              <div className="summary-banner">
                <div>
                  <span className={`badge ${result.status === "solved" ? "badge-ok" : "badge-warn"}`}>
                    {result.status.toUpperCase()}
                  </span>
                  {result.selected_patch && (
                    <span className="selected-note">
                      Winning Patch: <strong>{result.selected_patch.candidate_id}</strong> (
                      {result.selected_patch.target_files.join(", ")})
                    </span>
                  )}
                </div>
                <div className="tabs">
                  <button
                    type="button"
                    className={`tab ${activeTab === "localization" ? "tab-active" : ""}`}
                    onClick={() => setActiveTab("localization")}
                  >
                    1. Localization ({result.localization.regions.length})
                  </button>
                  <button
                    type="button"
                    className={`tab ${activeTab === "rubric" ? "tab-active" : ""}`}
                    onClick={() => setActiveTab("rubric")}
                  >
                    2 & 3a. Patches & Rubric ({result.verification_scores.length})
                  </button>
                  <button
                    type="button"
                    className={`tab ${activeTab === "sandbox" ? "tab-active" : ""}`}
                    onClick={() => setActiveTab("sandbox")}
                  >
                    3b. CPU Sandbox ({result.sandbox_results.length})
                  </button>
                </div>
              </div>

              {activeTab === "localization" && (
                <div className="tab-content">
                  <div className="budget-box">
                    <div className="budget-label">
                      <span>Line Budget Utilization (SWE-Explore)</span>
                      <span>
                        {result.localization.total_lines} / {result.localization.line_budget} lines ({budgetPct}%)
                      </span>
                    </div>
                    <div className="progress-track">
                      <div className="progress-fill" style={{ width: `${budgetPct}%` }} />
                    </div>
                    {result.localization.search_queries_used.length > 0 && (
                      <div className="query-pills">
                        {result.localization.search_queries_used.map((q) => (
                          <span key={q} className="pill">
                            {q}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>

                  <div className="card-list">
                    {result.localization.regions.map((reg) => (
                      <div key={`${reg.path}:${reg.start_line}-${reg.end_line}`} className="card">
                        <div className="card-head">
                          <span className="mono">
                            #{reg.rank} · {reg.path}:{reg.start_line}-{reg.end_line}
                          </span>
                          <div className="card-tags">
                            {reg.is_test_file && <span className="badge badge-accent">Test File</span>}
                            <span className="badge badge-muted">{reg.end_line - reg.start_line + 1} lines</span>
                          </div>
                        </div>
                        {reg.symbols.length > 0 && (
                          <p className="symbols-line">
                            AST Symbols: <span className="mono">{reg.symbols.join(", ")}</span>
                          </p>
                        )}
                        <p className="muted-text">{reg.reason}</p>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {activeTab === "rubric" && (
                <div className="tab-content card-list">
                  {result.verification_scores.map((vs) => {
                    const cand = candidateMap.get(vs.candidate_id);
                    return (
                      <div key={vs.candidate_id} className="card">
                        <div className="card-head">
                          <div className="card-tags">
                            <strong className="mono">{vs.candidate_id}</strong>
                            <span className={`badge ${vs.selected_for_sandbox ? "badge-ok" : "badge-muted"}`}>
                              {vs.selected_for_sandbox ? "GATED FOR SANDBOX" : "SKIPPED BY GATE"}
                            </span>
                          </div>
                          <span className="score-pill">Score: {vs.overall_score.toFixed(2)}</span>
                        </div>

                        <div className="metric-strip">
                          <span>Root Cause: {vs.root_cause_alignment.toFixed(2)}</span>
                          <span>Edge Cases: {vs.edge_case_coverage.toFixed(2)}</span>
                          <span>Regression Risk: {vs.regression_risk.toFixed(2)}</span>
                        </div>

                        <p className="muted-text">{vs.reasoning}</p>

                        {vs.checklist_scores.length > 0 && (
                          <div className="checklist">
                            {vs.checklist_scores.map((item) => (
                              <div key={item.item_id} className="checklist-item">
                                <span className={`weight weight-${item.weight}`}>{item.weight}</span>
                                <span className="criterion">{item.criterion}</span>
                                <span className="mono item-score">{item.score.toFixed(2)}</span>
                              </div>
                            ))}
                          </div>
                        )}

                        {cand && <DiffViewer diff={cand.diff} />}
                      </div>
                    );
                  })}
                </div>
              )}

              {activeTab === "sandbox" && (
                <div className="tab-content card-list">
                  {result.sandbox_results.length === 0 ? (
                    <p className="muted-text">No candidate patches cleared the rubric gate for sandbox execution.</p>
                  ) : (
                    result.sandbox_results.map((sr) => (
                      <div key={sr.candidate_id} className="card">
                        <div className="card-head">
                          <div className="card-tags">
                            <strong className="mono">{sr.candidate_id}</strong>
                            <span className={`badge ${sr.applied_cleanly ? "badge-ok" : "badge-warn"}`}>
                              {sr.applied_cleanly ? "git apply OK" : "git apply FAILED"}
                            </span>
                            <span className={`badge ${sr.tests_passed ? "badge-ok" : "badge-warn"}`}>
                              {sr.tests_passed ? "pytest PASSED" : `pytest FAILED (exit ${sr.exit_code})`}
                            </span>
                          </div>
                          <span className="badge badge-muted">{sr.duration_sec.toFixed(2)}s</span>
                        </div>
                        {sr.stdout && (
                          <pre className="console-out">{sr.stdout}</pre>
                        )}
                        {sr.stderr && (
                          <pre className="console-err">{sr.stderr}</pre>
                        )}
                      </div>
                    ))
                  )}
                </div>
              )}
            </>
          )}
        </section>
      </main>
    </div>
  );
}

export default App;
