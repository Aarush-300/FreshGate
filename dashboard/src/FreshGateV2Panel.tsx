import React, { useEffect, useState } from "react";

type AnyRecord = Record<string, any>;

async function fetchJson<T = AnyRecord>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
    ...init,
  });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(text || `HTTP ${resp.status}`);
  }
  return resp.json();
}

export function FreshGateV2VerifyInsights({ result }: { result: AnyRecord | null }) {
  const [certVerify, setCertVerify] = useState<AnyRecord | null>(null);
  const [selectedTraceClaimId, setSelectedTraceClaimId] = useState<string | null>(null);

  if (!result) return null;

  const claims: AnyRecord[] = Array.isArray(result.claims) ? result.claims : [];
  const cert: AnyRecord | null = result.certificate || null;
  const repairedAnswer: string | null = result.corrected_answer || null;
  const depEdges: AnyRecord[] = result.dependency_graph?.edges || [];

  const handleVerifyCert = async () => {
    if (!cert) return;
    try {
      const res = await fetchJson("/api/v2/certificates/verify", {
        method: "POST",
        body: JSON.stringify({ certificate: cert }),
      });
      setCertVerify(res);
    } catch (err) {
      setCertVerify({ valid: false, error: String(err) });
    }
  };

  return (
    <div style={{ marginTop: "1rem", borderTop: "1px solid var(--border, #2a2f3a)", paddingTop: "1rem" }}>
      <h3 style={{ marginBottom: "0.5rem" }}>FreshGate 2.0 Verification Details</h3>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "0.75rem", marginBottom: "0.75rem", fontSize: "0.875rem" }}>
        <span>Mode: <strong>{result.verification_mode || "standard"}</strong></span>
        <span>Verification ID: <code>{result.verification_id || "n/a"}</code></span>
        {result.answer_generated_at && <span>Generated At: <code>{result.answer_generated_at}</code></span>}
        {result.score_summary?.avg_evidence_quality !== undefined && result.score_summary?.avg_evidence_quality !== null && (
          <span>Avg Evidence Quality: <strong>{Number(result.score_summary.avg_evidence_quality).toFixed(2)}</strong></span>
        )}
        <span>Confidence Label: <code>uncalibrated_heuristic</code></span>
      </div>

      {repairedAnswer && (
        <div style={{ padding: "0.75rem", borderRadius: "6px", border: "1px solid var(--border, #2e7d32)", marginBottom: "0.75rem" }}>
          <strong>Evidence-Backed Repaired Answer ({result.repair_mode || "auto_repair"})</strong>
          <pre style={{ whiteSpace: "pre-wrap", marginTop: "0.4rem", fontSize: "0.85rem" }}>{repairedAnswer}</pre>
        </div>
      )}

      {depEdges.length > 0 && (
        <div style={{ marginBottom: "0.75rem", fontSize: "0.85rem" }}>
          <strong>Claim Dependencies ({depEdges.length}):</strong>
          <ul style={{ margin: "0.25rem 0 0 1.25rem" }}>
            {depEdges.map((e, i) => (
              <li key={e.edge_id || i}>
                <code>{e.source_claim_id}</code> -&gt; <code>{e.target_claim_id}</code> ({e.dependency_type}): {e.rationale}
              </li>
            ))}
          </ul>
        </div>
      )}

      {claims.map((claim) => {
        const trace = claim.decision_trace;
        const isOpen = selectedTraceClaimId === claim.id;
        return (
          <div key={claim.id} style={{ padding: "0.65rem", border: "1px solid var(--border, #2a2f3a)", borderRadius: "6px", marginBottom: "0.5rem", fontSize: "0.85rem" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
              <div>
                <strong>[{claim.canonical_verdict || claim.verdict}]</strong> {claim.text}{" "}
                <span style={{ opacity: 0.8 }}>({claim.volatility_class || "moderate"}, rule={claim.rule_id || "n/a"})</span>
                {claim.requires_review && <span style={{ marginLeft: "0.5rem", color: "#f59e0b" }}>[Dependency Review Flagged]</span>}
              </div>
              {trace && (
                <button type="button" onClick={() => setSelectedTraceClaimId(isOpen ? null : claim.id)}>
                  {isOpen ? "Hide Trace" : "Inspect Trace"}
                </button>
              )}
            </div>
            {claim.temporal_state?.effective_change_date && (
              <div style={{ marginTop: "0.3rem", opacity: 0.85 }}>
                Effective change date: <code>{claim.temporal_state.effective_change_date}</code> | Origin correctness: <code>{claim.temporal_state.original_correctness}</code>
              </div>
            )}
            {isOpen && trace && (
              <pre style={{ marginTop: "0.5rem", maxHeight: "260px", overflow: "auto", fontSize: "0.78rem" }}>
                {JSON.stringify(trace, null, 2)}
              </pre>
            )}
          </div>
        );
      })}

      {cert && (
        <div style={{ padding: "0.75rem", borderRadius: "6px", border: "1px solid var(--border, #2a2f3a)", marginTop: "0.75rem", fontSize: "0.85rem" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
            <span>
              Answer Certificate <code>{cert.certificate_id}</code> ({cert.signature_algorithm}) SHA-256: <code>{String(cert.certificate_content_hash || "").slice(0, 16)}...</code>
            </span>
            <button type="button" onClick={handleVerifyCert}>Verify Integrity</button>
          </div>
          {certVerify && (
            <div style={{ marginTop: "0.4rem" }}>
              Integrity Check: <strong>{certVerify.valid ? "VALID" : "INVALID"}</strong> ({certVerify.note})
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function FreshGateV2IntelligenceTab() {
  const [metrics, setMetrics] = useState<AnyRecord | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [entityQuery, setEntityQuery] = useState("");
  const [attributeQuery, setAttributeQuery] = useState("");
  const [graphData, setGraphData] = useState<AnyRecord | null>(null);
  const [replayId, setReplayId] = useState("");
  const [replayResult, setReplayResult] = useState<AnyRecord | null>(null);

  const loadMetrics = async () => {
    try {
      setError(null);
      const data = await fetchJson("/api/v2/intelligence");
      setMetrics(data);
    } catch (err) {
      setError(String(err));
    }
  };

  useEffect(() => {
    void loadMetrics();
  }, []);

  const handleGraphLookup = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!entityQuery.trim()) return;
    const qs = attributeQuery.trim() ? `?attribute=${encodeURIComponent(attributeQuery.trim())}` : "";
    const data = await fetchJson(`/api/v2/temporal-graph/${encodeURIComponent(entityQuery.trim())}${qs}`);
    setGraphData(data);
  };

  const handleReplay = async (live: boolean) => {
    if (!replayId.trim()) return;
    const path = live
      ? `/api/v2/replay/${encodeURIComponent(replayId.trim())}/live`
      : `/api/v2/replay/${encodeURIComponent(replayId.trim())}/historical`;
    const data = await fetchJson(path, { method: live ? "POST" : "GET" });
    setReplayResult(data);
  };

  return (
    <section style={{ padding: "1rem 0" }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "1rem" }}>
        <div>
          <h2>Freshness Intelligence &amp; Temporal Graph</h2>
          <p style={{ opacity: 0.8, fontSize: "0.9rem" }}>Live telemetry from persistent verification sessions, immutable source revisions, and temporal transitions.</p>
        </div>
        <button type="button" onClick={() => void loadMetrics()}>Refresh Telemetry</button>
      </div>

      {error && <div style={{ color: "#ef4444", marginBottom: "0.75rem" }}>{error}</div>}

      {metrics && (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))", gap: "0.75rem", marginBottom: "1.25rem" }}>
          {[
            ["Answers Verified", metrics.answers_verified],
            ["Claims Verified", metrics.claims_verified],
            ["Stale Claims", metrics.stale_claims_detected],
            ["Originally Incorrect", metrics.originally_incorrect_claims_detected],
            ["Current Contradictions", metrics.current_contradictions],
            ["Unverifiable Claims", metrics.unverifiable_claims],
            ["Auto-Repaired", metrics.claims_automatically_repaired],
            ["Change Events", metrics.watchtower_change_events],
            ["Source Revisions", metrics.source_revisions],
            ["Cache Hit Rate", `${metrics.tavily_cache_hit_rate}%`],
            ["Tavily Requests", metrics.tavily_requests],
            ["Est. Credits", metrics.tavily_estimated_credits],
          ].map(([label, val]) => (
            <div key={String(label)} style={{ padding: "0.75rem", border: "1px solid var(--border, #2a2f3a)", borderRadius: "6px" }}>
              <div style={{ fontSize: "0.78rem", opacity: 0.75 }}>{label}</div>
              <div style={{ fontSize: "1.25rem", fontWeight: 600 }}>{val ?? 0}</div>
            </div>
          ))}
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(320px, 1fr))", gap: "1rem" }}>
        <div style={{ padding: "1rem", border: "1px solid var(--border, #2a2f3a)", borderRadius: "8px" }}>
          <h3>Temporal Truth Graph Explorer</h3>
          <form onSubmit={handleGraphLookup} style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", marginTop: "0.5rem" }}>
            <input value={entityQuery} onChange={(e) => setEntityQuery(e.target.value)} placeholder="Entity (e.g. Product X, Python)" />
            <input value={attributeQuery} onChange={(e) => setAttributeQuery(e.target.value)} placeholder="Attribute (optional)" />
            <button type="submit">Inspect Graph</button>
          </form>
          {graphData && (
            <pre style={{ marginTop: "0.75rem", maxHeight: "260px", overflow: "auto", fontSize: "0.78rem" }}>
              {JSON.stringify(graphData, null, 2)}
            </pre>
          )}
        </div>

        <div style={{ padding: "1rem", border: "1px solid var(--border, #2a2f3a)", borderRadius: "8px" }}>
          <h3>Evidence Replay 2.0 (Offline vs Live)</h3>
          <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", marginTop: "0.5rem" }}>
            <input value={replayId} onChange={(e) => setReplayId(e.target.value)} placeholder="Verification ID (ver-...) or Fingerprint" />
            <button type="button" onClick={() => void handleReplay(false)}>Historical Replay (0 API)</button>
            <button type="button" onClick={() => void handleReplay(true)}>Live Re-Verify</button>
          </div>
          {replayResult && (
            <pre style={{ marginTop: "0.75rem", maxHeight: "260px", overflow: "auto", fontSize: "0.78rem" }}>
              {JSON.stringify(replayResult, null, 2)}
            </pre>
          )}
        </div>
      </div>

      {(metrics?.recent_temporal_events?.length ?? 0) > 0 && (
        <div style={{ marginTop: "1rem", padding: "1rem", border: "1px solid var(--border, #2a2f3a)", borderRadius: "8px" }}>
          <h3>Temporal Transition Timeline</h3>
          <ul>
            {(metrics?.recent_temporal_events ?? []).map((ev: AnyRecord) => (
              <li key={ev.event_id} style={{ marginBottom: "0.35rem", fontSize: "0.875rem" }}>
                <strong>{ev.entity}.{ev.attribute}</strong>: {ev.old_value_json} -&gt; {ev.new_value_json}{" "}
                | Effective: <code>{ev.effective_date || "uncertain"}</code> | Detected: <code>{ev.detected_at}</code>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
