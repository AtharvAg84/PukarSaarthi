import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  Activity, Ambulance, ArrowRight, Check, ChevronRight, CircleAlert,
  ClipboardCheck, HeartPulse, Hospital, LayoutDashboard,
  Radio, RefreshCw, ShieldCheck, Siren, Stethoscope, UserRound, Wifi,
  WifiOff, X,
} from "lucide-react";
import "./styles.css";

type Vital = { value: string | number; status: string; updated_at: string };
type ClarificationRequest = {
  id: string; field: string; reason: string; status: "requested" | "response_received" | "resolved";
  requested_at: string; responded_at?: string; response_event_id?: string; response_transcript?: string;
  resolved_at?: string;
};
type ReviewFinding = {
  field: string; title: string; detail: string; required: boolean;
  evidence: { timestamp?: string; transcript?: string; value?: string | number }[];
};
type HandoverReview = {
  findings: ReviewFinding[]; required_issues: ReviewFinding[]; can_acknowledge: boolean;
  reviewed_at: string; reviewed_event_ids: string[];
};
type PatientCase = {
  id: string; ambulance_id: string; ambulance_type: string; destination: string;
  revision?: number;
  paramedic_name?: string; estimated_distance_km?: number; estimated_arrival_minutes?: number;
  patient: { name?: string; age?: number; gender?: string; patient_id?: string; external_identifier?: string };
  incident: { type?: string; mechanism?: string; location?: string; time?: string };
  observations: { timestamp: string; text: string; status: string }[];
  conditions: string[]; procedures: string[];
  interventions?: { name: string; status: string; details?: string }[];
  medications: { name: string; dosage?: string; qualification?: string; status?: string }[];
  reported_symptoms: string[]; reported_injuries: string[]; reported_conditions: string[]; clinical_categories: string[];
  suspected_conditions: string[]; confirmed_diagnoses: string[]; missing_information: string[];
  uncertain_fields: string[];
  vitals: Record<string, Vital>; vital_history: Record<string, string | number>[] & { timestamp: string }[];
  handover_notes: string[];
  hospital_handover_items?: { note: string; status: string }[];
  clinical_context?: string[];
  patient_status?: { value: string; verification_status: string } | null;
  eta_minutes?: number; status: string; handover_status: string; acknowledged_at?: string;
  ambulance_location?: { latitude: number; longitude: number; last_location_update: string; estimate_type: string };
  location_status?: string; closed_at?: string; processing_engine: string;
  clarification_requests?: ClarificationRequest[];
  uncertain_details?: Record<string, string>;
  handover_review?: { reviewed_at: string; reviewed_event_ids: string[]; findings: ReviewFinding[] } | null;
  created_at: string; updated_at: string; pipeline_stage: string;
  events?: EventRow[];
};
type EventRow = {
  id: string; timestamp: string; source_transcript: string; verification_status: string; event_type?: string;
  requires_verification: { field: string; value: string | number | null; status: string }[];
  field_assessments?: {
    field: string; field_name?: string; value: string; unit?: string; source_text?: string;
    source_transcript?: string; information_type?: string; verification_status?: string;
    certainty?: string; action: string;
  }[];
  extracted: Record<string, unknown>; correction?: { action: string; value: string; timestamp: string };
};

const API = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/+$/, "");
async function api(path: string, options?: RequestInit) {
  const res = await fetch(`${API}${path}`, {
    headers: { "Content-Type": "application/json", ...(options?.headers || {}) },
    ...options,
  });
  if (!res.ok) throw new Error((await res.json()).detail || "Request failed");
  return res.json();
}

function mergeCaseSnapshots(current: PatientCase[], incoming: PatientCase[]) {
  const latest = new Map(current.map((item) => [item.id, item]));
  for (const candidate of incoming) {
    const existing = latest.get(candidate.id);
    if (!existing) {
      latest.set(candidate.id, candidate);
      continue;
    }
    const oldRevision = existing.revision ?? 0;
    const newRevision = candidate.revision ?? 0;
    if (
      newRevision > oldRevision
      || (newRevision === oldRevision && candidate.updated_at >= existing.updated_at)
    ) {
      latest.set(candidate.id, candidate);
    }
  }
  return [...latest.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

function Pipeline({ stage }: { stage: string }) {
  const steps = ["Voice", "Transcript", "Extract", "Verify", "Report", "Hospital"];
  const active = stage.includes("synchronized") ? 4 : stage.includes("created") ? 0 : 3;
  return (
    <div className="pipeline">
      {steps.map((step, i) => (
        <React.Fragment key={step}>
          <div className={`pipeline-step ${i <= active ? "active" : ""}`}>
            <span>{i + 1}</span><b>{step}</b>
          </div>
          {i < steps.length - 1 && <div className={`pipeline-line ${i < active ? "active" : ""}`} />}
        </React.Fragment>
      ))}
    </div>
  );
}

function App() {
  const [view, setView] = useState<"overview" | "ambulance" | "hospital">("overview");
  const [cases, setCases] = useState<PatientCase[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [connected, setConnected] = useState(true);
  const [processingEngine, setProcessingEngine] = useState("unknown");
  const [geminiConfigured, setGeminiConfigured] = useState<boolean | null>(null);
  const [recoveryError, setRecoveryError] = useState("");
  const [reopeningCaseId, setReopeningCaseId] = useState("");
  const [resettingDemo, setResettingDemo] = useState(false);

  useEffect(() => {
    api("/api/cases").then((data) => setCases((current) => mergeCaseSnapshots(current, data))).catch(() => setConnected(false));
    api("/api/health").then((health) => {
      setProcessingEngine(health.medical_engine);
      setGeminiConfigured(health.gemini_configured);
    }).catch(() => setProcessingEngine("unknown"));
    const timer = window.setInterval(() => {
      api("/api/cases").then((data) => {
        setCases((current) => mergeCaseSnapshots(current, data));
        setConnected(true);
      }).catch(() => setConnected(false));
    }, 3000);
    const websocketBase = new URL(API || window.location.origin);
    websocketBase.protocol = websocketBase.protocol === "https:" ? "wss:" : "ws:";
    websocketBase.pathname = "/ws";
    websocketBase.search = "";
    websocketBase.hash = "";
    let socket: WebSocket | null = null;
    try {
      socket = new WebSocket(websocketBase);
      socket.onopen = () => setConnected(true);
      socket.onmessage = (message) => {
        const update = JSON.parse(message.data);
        if (update.case) {
          setCases((current) => mergeCaseSnapshots(current, [update.case]));
        }
        if (update.cases) setCases((current) => mergeCaseSnapshots(current, update.cases));
      };
      socket.onclose = () => setConnected(false);
      socket.onerror = () => setConnected(false);
    } catch {
      setConnected(false);
    }
    return () => {
      window.clearInterval(timer);
      socket?.close();
    };
  }, []);

  async function refreshCases() {
    const data = await api("/api/cases");
    setCases((current) => mergeCaseSnapshots(current, data));
  }

  async function resetDemoCases() {
    if (!window.confirm("Restore the three built-in demo cases? Their current demo transcripts and handover history will be replaced. All other cases will be kept.")) return;
    setRecoveryError("");
    setResettingDemo(true);
    try {
      const demoCases: PatientCase[] = await api("/api/demo/init", {
        method: "POST",
        body: JSON.stringify({ reset: true }),
      });
      const demoIds = new Set(demoCases.map((item) => item.id));
      setCases((current) => [...demoCases, ...current.filter((item) => !demoIds.has(item.id))]
        .sort((a, b) => b.updated_at.localeCompare(a.updated_at)));
    } catch (error) {
      setRecoveryError(error instanceof Error ? error.message : "Could not reset the demo cases.");
    } finally {
      setResettingDemo(false);
    }
  }

  async function reopenCase(caseId: string) {
    setRecoveryError("");
    setReopeningCaseId(caseId);
    try {
      const reopened: PatientCase = await api(`/api/cases/${caseId}/reopen`, { method: "POST" });
      setCases((current) => [reopened, ...current.filter((item) => item.id !== caseId)]
        .sort((a, b) => b.updated_at.localeCompare(a.updated_at)));
      setSelectedId(caseId);
      setView("ambulance");
    } catch (error) {
      setRecoveryError(error instanceof Error ? error.message : "Could not reopen the case.");
    } finally {
      setReopeningCaseId("");
    }
  }

  const selected = cases.find((item) => item.id === selectedId && !item.closed_at)
    || cases.find((item) => !item.closed_at);

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand"><div className="brand-mark"><HeartPulse size={21} /></div><span>PukarSaarthi</span></div>
        <nav>
          <button className={view === "overview" ? "active" : ""} onClick={() => setView("overview")}><LayoutDashboard />Overview</button>
          <button className={view === "ambulance" ? "active" : ""} onClick={() => setView("ambulance")}><Ambulance />Ambulance</button>
          <button className={view === "hospital" ? "active" : ""} onClick={() => setView("hospital")}><Hospital />Hospital</button>
        </nav>
        <div className="sidebar-status">
          <div className={connected ? "online" : "offline"}><span />{connected ? "Systems connected" : "Offline mode"}</div>
          <small>Emergency network</small>
        </div>
      </aside>
      <main>
        {view === "overview" && <Overview cases={cases} setView={setView} setSelectedId={setSelectedId} onResetDemo={resetDemoCases} onReopen={reopenCase} recoveryError={recoveryError} reopeningCaseId={reopeningCaseId} resettingDemo={resettingDemo} />}
        {view === "ambulance" && <AmbulanceConsole cases={cases} selected={selected} setSelectedId={setSelectedId} refresh={refreshCases} setProcessingEngine={setProcessingEngine} processingEngine={processingEngine} geminiConfigured={geminiConfigured} />}
        {view === "hospital" && <HospitalDashboard cases={cases} selected={selected} setSelectedId={setSelectedId} refresh={refreshCases} />}
      </main>
    </div>
  );
}

function Topbar({ title, subtitle }: { title: string; subtitle: string }) {
  return (
    <header className="topbar">
      <div><p className="eyebrow">Emergency operations</p><h1>{title}</h1></div>
      <div className="topbar-right"><span className="status-pill"><Wifi size={14} /> Live sync</span><div className="avatar">J&A</div></div>
    </header>
  );
}

function caseSummary(c: PatientCase) {
  return c.clinical_categories?.[0]
    || c.reported_symptoms?.[0]
    || c.reported_injuries?.[0]
    || c.incident.type
    || "Clinical details not recorded";
}

function distanceLabel(c: PatientCase) {
  if (c.estimated_distance_km != null) return `~${c.estimated_distance_km} km straight-line`;
  return c.ambulance_location ? "Estimate unavailable" : "Location unavailable";
}

function Overview({ cases, setView, setSelectedId, onResetDemo, onReopen, recoveryError, reopeningCaseId, resettingDemo }: {
  cases: PatientCase[];
  setView: (v: "overview" | "ambulance" | "hospital") => void;
  setSelectedId: (id: string) => void;
  onResetDemo: () => Promise<void>;
  onReopen: (caseId: string) => Promise<void>;
  recoveryError: string;
  reopeningCaseId: string;
  resettingDemo: boolean;
}) {
  const activeCases = cases.filter((item) => !item.closed_at);
  const closedCases = cases.filter((item) => !!item.closed_at);
  return (
    <>
      <Topbar title="Control Overview" subtitle="Emergency network status" />
      <div className="content">
        <div className="metric-grid">
          <Metric icon={<Ambulance />} label="Active ambulances" value={String(new Set(activeCases.map((item) => item.ambulance_id)).size)} tone="blue" />
          <Metric icon={<Siren />} label="Incoming cases" value={String(activeCases.filter(c => c.handover_status !== "Acknowledged").length)} tone="orange" />
          <Metric icon={<ClipboardCheck />} label="Acknowledged" value={String(activeCases.filter(c => c.handover_status === "Acknowledged").length)} tone="green" />
          <Metric icon={<CircleAlert />} label="Need verification" value={String(activeCases.reduce((n, c) => n + (c.events || []).filter(e => e.verification_status === "pending_verification").length, 0))} tone="red" />
        </div>
        <div className="overview-grid">
          <section className="card ambulance-status-card">
            <div className="card-heading"><div><p className="eyebrow">Live operations</p><h2>Ambulance Status</h2></div><div className="overview-actions"><button className="secondary" disabled={resettingDemo} onClick={() => void onResetDemo()}><RefreshCw size={14} />{resettingDemo ? "Resetting demo…" : "Reset demo cases"}</button><button className="text-button" onClick={() => setView("hospital")}>Open hospital dashboard <ArrowRight /></button></div></div>
            {activeCases.length ? <div className="ambulance-status-list">{activeCases.map((c) => {
              const support = [
                ...(c.reported_symptoms || []),
                ...(c.reported_injuries || []),
                ...(c.vitals.pulse ? [`Pulse ${c.vitals.pulse.value} bpm`] : []),
                ...(c.vitals.spo2 ? [`SpO₂ ${c.vitals.spo2.value}%`] : []),
              ].slice(0, 3);
              return (
                <button className="ambulance-status-row" key={c.id} onClick={() => { setSelectedId(c.id); setView("hospital"); }}>
                  <div className="ambulance-number"><Ambulance /><strong>{c.ambulance_id}</strong><span>{c.ambulance_type}</span></div>
                  <div className="ambulance-patient"><p className="label">Patient · {c.patient.patient_id || "Not provided"}</p><strong>{caseSummary(c)}</strong><small>{c.patient.name ? `${c.patient.name} · ` : ""}{c.patient.age != null ? `${c.patient.age}y ${c.patient.gender || ""}` : "Demographics not provided"}</small><div className="condition-tags">{support.map((tag) => <span key={tag}>{tag}</span>)}</div></div>
                  <div className="ambulance-meta"><p><span>Paramedic</span><b>{c.paramedic_name || "Not recorded"}</b></p><p><span>Status</span><b className="enroute-status">{c.status || "Status not recorded"}</b></p></div>
                  <div className="ambulance-eta"><strong>{c.estimated_distance_km == null ? "—" : `${c.estimated_distance_km} km`}</strong><span>{c.estimated_distance_km == null ? distanceLabel(c) : "Approx. straight-line distance"}</span><strong>{c.eta_minutes ?? c.estimated_arrival_minutes ?? "—"}{c.eta_minutes != null || c.estimated_arrival_minutes != null ? " min" : ""}</strong><span>Estimated arrival</span>{c.ambulance_location && <small>{new Date(c.ambulance_location.last_location_update).toLocaleTimeString()}</small>}</div>
                  <ChevronRight />
                </button>
              );
            })}</div> : <EmptyState onStart={() => setView("ambulance")} />}
          </section>
        </div>
        {recoveryError && <p className="form-error recovery-error">{recoveryError}</p>}
        <section className="card closed-cases-card">
          <div className="card-heading"><div><p className="eyebrow">Case history</p><h2>Closed cases</h2></div><span className="closed-case-count">{closedCases.length}</span></div>
          {closedCases.length ? <div className="closed-case-list">{closedCases.map((c) => (
            <article className="closed-case-row" key={c.id}>
              <div className="closed-case-info">
                <strong>{c.ambulance_id}</strong>
                <span>Patient · {c.patient.patient_id || "Not provided"} · {caseSummary(c)}</span>
                <small>Closed {new Date(c.closed_at!).toLocaleString()} · {c.events?.length || 0} recorded events</small>
                <details>
                  <summary>View saved transcript history</summary>
                  {c.events?.length ? <ol>{c.events.map((event) => <li key={event.id}><time>{new Date(event.timestamp).toLocaleString()}</time><p>{event.source_transcript}</p></li>)}</ol> : <p className="muted-text">No transcript events were recorded.</p>}
                </details>
              </div>
              <button className="secondary" disabled={reopeningCaseId === c.id} onClick={() => void onReopen(c.id)}>{reopeningCaseId === c.id ? "Reopening…" : "Reopen case"}</button>
            </article>
          ))}</div> : <p className="closed-cases-empty">Closed cases will remain available here with their recorded history.</p>}
        </section>
      </div>
    </>
  );
}

function Metric({ icon, label, value, tone }: { icon: React.ReactNode; label: string; value: string; tone: string }) {
  return <div className="metric-card"><div className={`metric-icon ${tone}`}>{icon}</div><div><strong>{value}</strong><p>{label}</p></div></div>;
}

function EmptyState({ onStart }: { onStart: () => void }) {
  return <div className="empty-state"><Ambulance /><h3>No active patient yet</h3><p>Register an ambulance to begin a patient handover.</p><button className="primary" onClick={onStart}>Register ambulance</button></div>;
}

function AmbulanceClarifications({ requests, onReply }: { requests: ClarificationRequest[]; onReply: (request: ClarificationRequest) => void }) {
  return <section className="card clarification-inbox"><div className="card-heading"><div><p className="eyebrow">Hospital message</p><h3>Clarification requests</h3></div><CircleAlert /></div>{requests.map((request) => <div className="clarification-inbox-row" key={request.id}><div><strong>{request.field}</strong><p>{request.reason}</p>{request.response_transcript && <blockquote>{request.response_transcript}</blockquote>}<span className={`clarification-status ${request.status}`}>{request.status.replace("_", " ")}</span></div>{request.status !== "resolved" && <button className="secondary" onClick={() => onReply(request)}>{request.status === "response_received" ? "Add clarification detail" : "Reply through voice input"}</button>}</div>)}</section>;
}

function AmbulanceConsole({ cases, selected, setSelectedId, refresh, setProcessingEngine, processingEngine, geminiConfigured }: { cases: PatientCase[]; selected?: PatientCase; setSelectedId: (id: string) => void; refresh: () => Promise<void>; setProcessingEngine: (engine: string) => void; processingEngine: string; geminiConfigured: boolean | null }) {
  const [creating, setCreating] = useState(false);
  const [transcript, setTranscript] = useState("");
  const [liveLine, setLiveLine] = useState("");
  const [dictationText, setDictationText] = useState("");
  const [processing, setProcessing] = useState(false);
  const [actionError, setActionError] = useState("");
  const [verifyingKeys, setVerifyingKeys] = useState<string[]>([]);
  const verifyingKeysRef = useRef(new Set<string>());
  const [locationMessage, setLocationMessage] = useState("");
  const [locationTracking, setLocationTracking] = useState(false);
  const [newCaseMode, setNewCaseMode] = useState(false);
  const [replyingToId, setReplyingToId] = useState("");
  const [registration, setRegistration] = useState({ ambulance_id: "", ambulance_type: "ALS", patient_name: "", destination: "", paramedic_name: "", patient_id: "" });
  const debounceRef = useRef<number | null>(null);
  const processedDraftRef = useRef("");
  const wisprSubmittedRef = useRef("");
  const submissionQueueRef = useRef<Promise<void>>(Promise.resolve());
  const transcriptInputRef = useRef<HTMLTextAreaElement | null>(null);
  const locationWatchRef = useRef<number | null>(null);
  const lastLocationUpdateRef = useRef(0);

  useEffect(() => {
    if (selected) transcriptInputRef.current?.focus();
    if (selected?.processing_engine) setProcessingEngine(selected.processing_engine);
    return () => {
      if (debounceRef.current != null) window.clearTimeout(debounceRef.current);
    };
  }, [selected?.id]);

  useEffect(() => {
    wisprSubmittedRef.current = "";
    processedDraftRef.current = "";
    setReplyingToId("");
    lastLocationUpdateRef.current = 0;
    setDictationText("");
    if (locationWatchRef.current != null) navigator.geolocation?.clearWatch(locationWatchRef.current);
    locationWatchRef.current = null;
    setLocationTracking(false);
  }, [selected?.id]);

  async function createCase() {
    setActionError("");
    if (!registration.ambulance_id.trim()) {
      setActionError("Enter the ambulance number before starting a patient case.");
      return;
    }
    setCreating(true);
    try {
      const c = await api("/api/cases", {
        method: "POST", body: JSON.stringify({
          ambulance_id: registration.ambulance_id,
          patient_name: registration.patient_name.trim() || null,
          paramedic_name: registration.paramedic_name.trim() || null,
          patient_id: registration.patient_id.trim() || null,
          ambulance_type: registration.ambulance_type,
          destination: registration.destination.trim() || null,
        })
      });
      setSelectedId(c.id);
      setNewCaseMode(false);
      setRegistration({ ambulance_id: "", ambulance_type: "ALS", patient_name: "", destination: "", paramedic_name: "", patient_id: "" });
      await refresh();
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "Could not create the patient case.");
    } finally {
      setCreating(false);
    }
  }

  function submitTranscript(text: string, source: "wispr" | "manual", clarificationRequestId?: string): Promise<void> {
    if (!selected) return Promise.resolve();
    const normalized = text.trim();
    if (!normalized) return Promise.resolve();
    if (processedDraftRef.current === `${selected.id}|${source}|${normalized}`) return Promise.resolve();
    const submissionId = crypto.randomUUID();
    processedDraftRef.current = `${selected.id}|${source}|${normalized}`;
    setTranscript(text);
    setProcessing(true);
    const caseId = selected.id;
    const process = async () => {
      try {
        const result = await api(`/api/cases/${caseId}/transcript`, {
          method: "POST",
          body: JSON.stringify({
            transcript: text,
            source,
            transcript_id: submissionId,
            clarification_request_id: clarificationRequestId || null,
          }),
        });
        if (result.identity_action === "new_case_created" && result.case?.id) {
          setSelectedId(result.case.id);
          setActionError("A separate patient case was created because the reported demographics did not match the previous patient.");
        }
        setProcessingEngine(result.processing_engine || result.case?.processing_engine || "local_fallback");
        if (result.identity_action !== "new_case_created") setActionError("");
        if (clarificationRequestId) setReplyingToId("");
        await refresh();
      } catch (error) {
        processedDraftRef.current = "";
        setActionError(error instanceof Error ? error.message : "Transcript processing failed.");
        throw error;
      } finally {
        setProcessing(false);
      }
    };
    const queued = submissionQueueRef.current.then(process);
    submissionQueueRef.current = queued.catch(() => undefined);
    return queued;
  }

  function onTranscriptChange(value: string) {
    setDictationText(value);
    if (!value.trim() || !selected) return;
    if (debounceRef.current != null) window.clearTimeout(debounceRef.current);
    const submittedPrefix = wisprSubmittedRef.current;
    const pausedDraft = value.startsWith(submittedPrefix)
      ? value.slice(submittedPrefix.length).trim()
      : value.trim();
    if (!pausedDraft) return;
    debounceRef.current = window.setTimeout(() => {
      const currentPrefix = wisprSubmittedRef.current;
      const currentDraft = value.startsWith(currentPrefix)
        ? value.slice(currentPrefix.length).trim()
        : value.trim();
      if (!currentDraft) return;
      const fullSubmittedText = value.trimEnd();
      wisprSubmittedRef.current = fullSubmittedText;
      void submitTranscript(currentDraft, "wispr", replyingToId || undefined).then(() => {
        setDictationText((current) => {
          const removable = current.startsWith(fullSubmittedText)
            ? fullSubmittedText
            : current.startsWith(currentDraft) ? currentDraft : "";
          if (!removable) return current;
          if (wisprSubmittedRef.current.startsWith(removable)) {
            wisprSubmittedRef.current = wisprSubmittedRef.current.slice(removable.length).trimStart();
          }
          processedDraftRef.current = "";
          return current.slice(removable.length).trimStart();
        });
      }).catch(() => undefined);
    }, 1800);
  }

  async function processTranscriptNow() {
    if (debounceRef.current != null) window.clearTimeout(debounceRef.current);
    if (!dictationText.trim()) return;
    const submittedPrefix = wisprSubmittedRef.current;
    const pendingText = dictationText.startsWith(submittedPrefix)
      ? dictationText.slice(submittedPrefix.length).trim()
      : dictationText.trim();
    if (!pendingText) return;
    const submittedText = dictationText.trimEnd();
    wisprSubmittedRef.current = submittedText;
    try {
      await submitTranscript(pendingText, "wispr", replyingToId || undefined);
      setDictationText((current) => {
        const removable = current.startsWith(submittedText)
          ? submittedText
          : current.startsWith(pendingText) ? pendingText : "";
        if (!removable) return current;
        if (wisprSubmittedRef.current.startsWith(removable)) {
          wisprSubmittedRef.current = wisprSubmittedRef.current.slice(removable.length).trimStart();
        }
        processedDraftRef.current = "";
        return current.slice(removable.length).trimStart();
      });
    } catch {
      return;
    }
  }

  async function shareCurrentLocation() {
    if (!selected) return;
    if (locationWatchRef.current != null) {
      navigator.geolocation?.clearWatch(locationWatchRef.current);
      locationWatchRef.current = null;
      setLocationTracking(false);
      setLocationMessage("Location sharing stopped.");
      return;
    }
    if (!navigator.geolocation) {
      setLocationMessage("Location unavailable in this browser.");
      return;
    }
    const caseId = selected.id;
    setLocationMessage("Requesting permission to share ambulance location…");
    locationWatchRef.current = navigator.geolocation.watchPosition(async (position) => {
      if (Date.now() - lastLocationUpdateRef.current < 15000) return;
      lastLocationUpdateRef.current = Date.now();
      try {
        await api(`/api/cases/${caseId}/location`, {
          method: "POST",
          body: JSON.stringify({
            latitude: position.coords.latitude,
            longitude: position.coords.longitude,
          }),
        });
        await refresh();
        setLocationMessage("Location sharing active. Distance is a straight-line approximation.");
      } catch (error) {
        setLocationMessage(error instanceof Error ? error.message : "Location could not be saved.");
      }
    }, (error) => {
      setLocationMessage(error.code === error.PERMISSION_DENIED
        ? "Location unavailable — permission was denied."
        : "Location unavailable. Check device location settings and try again.");
      if (locationWatchRef.current != null) navigator.geolocation?.clearWatch(locationWatchRef.current);
      locationWatchRef.current = null;
      setLocationTracking(false);
    }, { enableHighAccuracy: true, timeout: 10000, maximumAge: 10000 });
    setLocationTracking(true);
  }

  async function closeCurrentCase() {
    if (!selected) return;
    try {
      await api(`/api/cases/${selected.id}/close`, { method: "POST" });
      setSelectedId("");
      await refresh();
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "Could not close the case.");
    }
  }

  function replyToClarification(request: ClarificationRequest) {
    setReplyingToId(request.id);
    setLiveLine(`Replying to hospital clarification: ${request.field}`);
    transcriptInputRef.current?.focus();
  }

  async function verify(eventId: string, field: string, value: string | number, correction = false) {
    if (!selected) return;
    const caseId = selected.id;
    const key = `${caseId}:${eventId}:${field}`;
    if (verifyingKeysRef.current.has(key)) return;
    verifyingKeysRef.current.add(key);
    setVerifyingKeys((current) => [...current, key]);
    try {
      const corrected = correction ? window.prompt(`Correct ${field}`, String(value)) : String(value);
      if (corrected == null) return;
      setActionError("");
      await api(`/api/cases/${caseId}/verify`, {
        method: "POST", body: JSON.stringify({
          event_id: eventId, field, confirmed_value: String(corrected), action: correction ? "correction" : "confirm",
        })
      });
      await refresh();
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "Could not verify this field.");
    } finally {
      verifyingKeysRef.current.delete(key);
      setVerifyingKeys((current) => current.filter((item) => item !== key));
    }
  }

  return (
    <>
      <Topbar title="Ambulance Console" subtitle={selected?.ambulance_id || "Register an ambulance"} />
      <div className="content ambulance-layout">
        <div className="left-column">
          {(!selected || newCaseMode) ? (
            <section className="card start-card">
              <div className="start-icon"><Ambulance /></div><p className="eyebrow">Ambulance registration</p><h2>Start patient handover</h2>
              <label className="registration-field">Ambulance number<input value={registration.ambulance_id} onChange={(event) => setRegistration({ ...registration, ambulance_id: event.target.value })} placeholder="e.g. TN-XX-1234" /></label>
              <label className="registration-field">Ambulance type<select value={registration.ambulance_type} onChange={(event) => setRegistration({ ...registration, ambulance_type: event.target.value })}><option>ALS</option><option>BLS</option><option>Mobile ICU</option><option>Neonatal / Pediatric</option></select></label>
              <label className="registration-field">Patient name <span>Optional</span><input value={registration.patient_name} onChange={(event) => setRegistration({ ...registration, patient_name: event.target.value })} placeholder="Can be captured by voice" /></label>
              <label className="registration-field">Destination hospital <span>Optional</span><input value={registration.destination} onChange={(event) => setRegistration({ ...registration, destination: event.target.value })} placeholder="Receiving hospital" /></label>
              <label className="registration-field">Paramedic name <span>Optional</span><input value={registration.paramedic_name} onChange={(event) => setRegistration({ ...registration, paramedic_name: event.target.value })} placeholder="Not required to start" /></label>
              <label className="registration-field">Patient ID <span>Optional</span><input value={registration.patient_id} onChange={(event) => setRegistration({ ...registration, patient_id: event.target.value })} placeholder="Can be captured later" /></label>
              {actionError && <p className="form-error">{actionError}</p>}
              <button className="primary" disabled={creating} onClick={createCase}>{creating ? "Starting…" : "Start new patient case"}</button>
              {selected && <button className="secondary" onClick={() => setNewCaseMode(false)}>Return to active case</button>}
            </section>
          ) : (
            <>
              {(selected.clarification_requests || []).length > 0 && <AmbulanceClarifications requests={selected.clarification_requests || []} onReply={replyToClarification} />}
              {cases.filter((item) => !item.closed_at).length > 1 && <section className="card case-selector"><label htmlFor="active-case">Active patient case</label><select id="active-case" value={selected.id} onChange={(event) => { if (dictationText.trim() && !window.confirm("Discard the unprocessed transcript before changing ambulances?")) return; setDictationText(""); setSelectedId(event.target.value); }}>{cases.filter((item) => !item.closed_at).map((item) => <option key={item.id} value={item.id}>{item.ambulance_id} · {item.patient.patient_id || "Patient ID not provided"}</option>)}</select></section>}
              <section className="card unified-voice-card">
                <div className="card-heading voice-card-heading">
                  <div><p className="eyebrow">Wispr Flow handover · {selected.ambulance_id}{replyingToId ? " · Clarification response" : ""}</p><h2>{processing ? "Processing completed speech…" : replyingToId ? "Responding to hospital clarification" : "Ready for Wispr Flow dictation"}</h2><span className={`engine-indicator ${processingEngine === "gemini" ? "gemini" : ""}`}>{processingEngine === "gemini" ? "Gemini structured extraction" : processingEngine === "local_fallback" ? "Local extraction fallback" : "Medical extraction engine"}</span></div>
                </div>
                {geminiConfigured === false && <p className="gemini-key-notice" role="status">Please add Gemini API key in the environment. Basic features continue to work locally, but Gemini-powered text parsing requires this key.</p>}
                <label className="transcript-input-label" htmlFor="speech-transcript">{replyingToId ? `Clarification reply · ${selected.clarification_requests?.find((item) => item.id === replyingToId)?.field || "requested field"}` : "Transcript · review or edit before processing"}</label>
                <textarea
                  ref={transcriptInputRef}
                  id="speech-transcript"
                  value={dictationText}
                  onFocus={() => setLiveLine("Transcript field focused. Use your configured Wispr Flow shortcut.")}
                  onChange={(event) => onTranscriptChange(event.target.value)}
                  placeholder="This field is ready for Wispr Flow dictation. Use the shortcut configured in Wispr Flow (Windows default: Ctrl + Win). If you configured Caps Lock, use it here. "
                />
                <div className="dictation-actions">
                  <span>{liveLine || "Wispr Flow text processes automatically after a pause"}</span>
                  <button className="primary" disabled={!dictationText.trim() || processing} onClick={() => void processTranscriptNow()}>{replyingToId ? "Send clarification response" : "Process now"}</button>
                </div>
                <div className="voice-note">Wispr inserts text into the focused field; use the shortcut configured in Wispr settings. Caps Lock works only if configured there. This page does not intercept Caps Lock or control external apps.</div>
                {actionError && <p className="form-error">{actionError}</p>}
              </section>
              <div className="ambulance-actions"><button className="secondary" onClick={() => setNewCaseMode(true)}>Register another ambulance</button><button className="secondary" onClick={shareCurrentLocation}>{locationTracking ? "Stop location sharing" : "Share current location"}</button><button className="secondary" onClick={closeCurrentCase}>Close this case</button></div>
              {locationMessage && <p className="location-message">{locationMessage}</p>}
              {selected.ambulance_location && <p className="location-message">Last location update: {new Date(selected.ambulance_location.last_location_update).toLocaleString()} · Approximate straight-line distance only.</p>}
              {transcript && <section className="card recent-transcript"><p className="label">Last submitted</p><p>{transcript}</p></section>}
            </>
          )}
        </div>
        {selected && (
          <div className="right-column">
            <section className="card patient-card">
              <div className="card-heading"><div><p className="eyebrow">Current patient · {caseSummary(selected)}</p><h2>{selected.patient.name || (selected.patient.age != null ? `${selected.patient.age}-year-old ${selected.patient.gender || "patient"}` : "Patient details pending")}</h2><p>{selected.patient.age != null ? `${selected.patient.age}-year-old ${selected.patient.gender || "patient"}` : ""}{selected.patient.patient_id ? ` · Patient ID ${selected.patient.patient_id}` : ""}{selected.patient.external_identifier ? ` · External ID ${selected.patient.external_identifier}` : ""}</p></div><span className="case-badge">{selected.id}</span></div>
              <div className="patient-meta"><span><Ambulance /> {selected.ambulance_id}</span><span><UserRound /> {selected.ambulance_type}</span><span><Hospital /> {selected.destination || "Hospital not provided"}</span></div>
              <Pipeline stage={selected.pipeline_stage} />
            </section>
            <VitalsCard c={selected} refresh={refresh} />
            <ReportCard c={selected} />
            <VerificationCard c={selected} verify={verify} isVerifying={(eventId, field) => verifyingKeys.includes(`${selected.id}:${eventId}:${field}`)} />
            <TimelineCard c={selected} />
          </div>
        )}
      </div>
    </>
  );
}

function VitalsCard({ c, refresh }: { c: PatientCase; refresh?: () => Promise<void> }) {
  const vitals = [
    { key: "bp", label: "Blood pressure", unit: "mmHg", editable: true },
    { key: "systolic", label: "Systolic", unit: "mmHg", editable: false },
    { key: "diastolic", label: "Diastolic", unit: "mmHg", editable: false },
    { key: "pulse", label: "Pulse", unit: "bpm", editable: true },
    { key: "spo2", label: "SpO₂", unit: "%", editable: true },
    { key: "respiratory_rate", label: "Resp. rate", unit: "/min", editable: true },
    { key: "temperature", label: "Temperature", unit: "°C", editable: false },
    { key: "blood_glucose", label: "Blood glucose", unit: "mg/dL", editable: false },
    { key: "blood_type", label: "Blood type", unit: "", editable: false },
  ] as const;
  async function editVital(key: string, label: string, current: string | number | undefined) {
    const value = window.prompt(`Manual correction — ${label}`, current == null ? "" : String(current));
    if (value == null) return;
    await api(`/api/cases/${c.id}/corrections`, {
      method: "POST", body: JSON.stringify({
        field: label, value: value.trim(), note: `Manual edit of ${label}`, source: "manual",
      })
    });
    await refresh?.();
  }
  return <section className="card vitals-card"><div className="card-heading"><div><p className="eyebrow">Latest vitals</p><h3>Live measurements</h3></div><Activity /></div><div className="vital-grid">{vitals.map(({ key, label, unit, editable }) => {
    const vital = c.vitals[key];
    const rawValue = vital?.value;
    const bloodType = key === "blood_type" && rawValue === "O+"
      ? "O Positive (O+)"
      : key === "blood_type" && rawValue === "O-"
        ? "O Negative (O-)"
        : rawValue;
    const value = bloodType ?? (key === "blood_type" ? "Not recorded" : "--");
    const status = vital?.status?.replace(/_/g, " ") || "Not recorded";
    const content = <><p>{label}</p><strong>{value} {rawValue != null && unit && <small>{unit}</small>}</strong><span className={vital?.status === "confirmed" || vital?.status === "corrected" ? "confirmed" : "pending"}>{status}</span></>;
    return editable
      ? <button type="button" className="vital" key={key} onClick={() => editVital(key, label, vital?.value)} title={`Manually edit ${label}`}>{content}</button>
      : <div className="vital" key={key}>{content}</div>;
  })}</div></section>;
}

function reportVerification(c: PatientCase, field: string) {
  const assessments = (c.events || []).flatMap(event => event.field_assessments || [])
    .filter(item => (item.field_name || item.field) === field);
  const status = assessments[assessments.length - 1]?.verification_status;
  return status?.replace(/_/g, " ").toLowerCase()
    .replace(/\b\w/g, character => character.toUpperCase());
}

function ReportCard({ c }: { c: PatientCase }) {
  const interventions = c.interventions?.length
    ? c.interventions.map(item =>
      `${item.name}${item.details ? ` (${item.details})` : ""} — ${item.status.replace(/_/g, " ")}`,
    ).join("; ")
    : c.procedures.join(", ");
  const medications = c.medications.length
    ? c.medications.map(item => [
      item.name,
      item.dosage,
      item.qualification,
      item.status?.replace(/_/g, " "),
    ].filter(Boolean).join(" — ")).join("; ")
    : "None recorded";
  const handover = c.hospital_handover_items?.length
    ? c.hospital_handover_items.map(item => `${item.note} (${item.status})`).join("; ")
    : c.handover_notes?.join("; ") || "None recorded";
  return <section className="card report-card"><div className="card-heading"><div><p className="eyebrow">Structured report</p><h3>Clinical handover</h3></div><ShieldCheck /></div>
    <div className="report-sections">
      {c.patient_status?.value && <div className="patient-status-banner"><span>Patient status · {c.patient_status.verification_status.replace(/_/g, " ")}</span><strong>{c.patient_status.value}</strong></div>}
      <ReportSection title="Incident" text={[c.incident.type, c.incident.mechanism].filter(Boolean).join(" · ") || "Not recorded"} detail={c.incident.location || "Location pending"} />
      <ReportSection title="Clinical category" text={c.clinical_categories?.join(", ") || "Not categorized"} detail={reportVerification(c, "clinical_categories") || "Derived from reported information; not a diagnosis"} />
      {c.clinical_context?.length ? <ReportSection title="Clinical context" text={c.clinical_context.join(", ")} detail={reportVerification(c, "clinical_context")} /> : null}
      <ReportSection title="Reported symptoms" text={c.reported_symptoms?.join(", ") || "None recorded"} detail={reportVerification(c, "reported_symptoms")} />
      <ReportSection title="Reported injuries" text={c.reported_injuries?.join(", ") || "None recorded"} detail={reportVerification(c, "reported_injuries")} />
      <ReportSection title="Reported conditions" text={c.reported_conditions?.join(", ") || "None recorded"} detail={reportVerification(c, "reported_conditions")} />
      <ReportSection title="Explicitly stated suspected conditions" text={c.suspected_conditions?.join(", ") || "None reported"} detail={reportVerification(c, "suspected_conditions")} />
      <ReportSection title="Diagnosis stated in transcript" text={c.confirmed_diagnoses?.join(", ") || "None reported"} detail={reportVerification(c, "confirmed_diagnoses") || "Not independently verified by a clinician"} />
      <ReportSection title="Observations" text={c.conditions.length ? c.conditions.join(", ") : "No observations yet"} detail={reportVerification(c, "observations")} />
      <ReportSection title="Procedures / interventions" text={interventions || "None recorded"} detail={reportVerification(c, "interventions") || reportVerification(c, "procedures")} />
      <ReportSection title="Medications / fluids" text={medications} detail={reportVerification(c, "medications")} />
      <ReportSection title="Hospital handover notes" text={handover} detail={reportVerification(c, "hospital_handover_items") || reportVerification(c, "handover_notes")} />
      {c.uncertain_details && Object.keys(c.uncertain_details).length > 0 && <ReportSection title="Other verified details" text={Object.entries(c.uncertain_details).map(([field, value]) => `${field.replace(/_/g, " ")}: ${value}`).join("; ")} />}
    </div>
  </section>;
}
function ReportSection({ title, text, detail }: { title: string; text: string; detail?: string }) {
  return <div className="report-section"><p>{title}</p><strong>{text}</strong>{detail && <small>{detail}</small>}</div>;
}

function VerificationCard({ c, verify, isVerifying }: { c: PatientCase; verify: (eventId: string, field: string, value: string | number, correction?: boolean) => Promise<void>; isVerifying: (eventId: string, field: string) => boolean }) {
  const pending = (c.events || []).flatMap(e => e.requires_verification.map(v => ({ event: e, ...v }))).filter(v => v.status === "pending" || v.status === "uncertain");
  if (!pending.length) return null;
  return <section className="card verification-card"><div className="card-heading"><div><p className="eyebrow">Clinical verification</p><h3>{pending.length} field{pending.length > 1 ? "s" : ""} need confirmation</h3></div><CircleAlert /></div>{pending.map((item) => {
    const busy = isVerifying(item.event.id, item.field);
    return <div className="verify-row" key={`${item.event.id}-${item.field}`}><div><p>Verify <b>{item.field}</b></p><strong>{item.value ?? "Value unclear — correct before confirming"}</strong><small className="verification-source">Transcript: {item.event.source_transcript}</small></div><div><button className="secondary" disabled={busy} onClick={() => void verify(item.event.id, item.field, item.value ?? "", true)}>{busy ? "Saving…" : "Correct"}</button><button className="confirm" disabled={busy || item.value == null} onClick={() => void verify(item.event.id, item.field, item.value!)}><Check /> {busy ? "Saving…" : "Confirm"}</button></div></div>;
  })}</section>;
}

function TimelineCard({ c }: { c: PatientCase }) {
  return <section className="card timeline-card"><div className="card-heading"><div><p className="eyebrow">Chronological record</p><h3>Event timeline</h3></div><Radio /></div><div className="timeline">{c.observations.length ? [...c.observations].reverse().map((observation, i) => <div className="timeline-item" key={`${observation.timestamp}-${i}`}><span /><div><time>{new Date(observation.timestamp).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</time><p>{observation.text}</p><b className={observation.status === "confirmed" || observation.status === "corrected" ? "green-text" : observation.status === "superseded" || observation.status === "ignored" ? "muted-text" : "amber-text"}>{observation.status === "confirmed" ? "Confirmed" : observation.status === "corrected" ? "Corrected after verification" : observation.status === "reported" ? "Reported" : observation.status === "superseded" ? "Superseded by newer reading" : observation.status === "ignored" ? "No supported field update" : "Pending verification"}</b></div></div>) : <p className="placeholder">No events recorded yet.</p>}</div></section>;
}

function HandoverReviewPanel({ review, current, requests, loading, error, onRequest, onResolve }: {
  review: HandoverReview | null; current: boolean; requests: ClarificationRequest[]; loading: boolean; error: string;
  onRequest: (finding: ReviewFinding) => Promise<void>; onResolve: (requestId: string) => Promise<void>;
}) {
  return <section className="card handover-review-panel">
    <div className="card-heading"><div><p className="eyebrow">Clinical handover check</p><h3>Review and clarification</h3></div><ClipboardCheck /></div>
    {!review && <p className="review-guidance">Start a review to check verification status, recorded trends, missing optional details, and clarification requests before acknowledgement.</p>}
    {review && !current && <p className="review-stale">New case information arrived after this review. Review the updated report before acknowledging.</p>}
    {review && current && <div className="review-findings">
      {review.findings.length ? review.findings.map((finding, index) => {
        const openRequest = requests.find((request) =>
          request.field.toLowerCase() === finding.field.toLowerCase()
          && request.status !== "resolved",
        );
        return <article className={`review-finding ${finding.required ? "required" : "informational"}`} key={`${finding.field}-${index}`}>
          <div className="review-finding-heading"><strong>{finding.title}</strong><span>{finding.required ? "Action required" : "For awareness"}</span></div>
          <p>{finding.detail}</p>
          {finding.evidence.map((item, evidenceIndex) => <blockquote key={`${item.timestamp}-${evidenceIndex}`}>
            {item.transcript && <span>“{item.transcript}”</span>}
            {item.value != null && <b>Recorded value: {item.value}</b>}
            {item.timestamp && <time>{new Date(item.timestamp).toLocaleString()}</time>}
          </blockquote>)}
          {finding.required && !openRequest && <button className="secondary" disabled={loading} onClick={() => void onRequest(finding)}>Request clarification from ambulance</button>}
        </article>;
      }) : <p className="review-clear">No unresolved required issues were found. Review the report and acknowledge when ready.</p>}
      <p className="review-timestamp">Reviewed {new Date(review.reviewed_at).toLocaleString()}</p>
    </div>}
    {requests.length > 0 && <div className="clarification-list"><h4>Clarification requests</h4>{requests.map((request) => <article className="clarification-review-row" key={request.id}>
      <div><strong>{request.field}</strong><p>{request.reason}</p><span className={`clarification-status ${request.status}`}>{request.status.replace("_", " ")}</span></div>
      {request.response_transcript && <blockquote><b>Paramedic response</b><span>“{request.response_transcript}”</span><time>{request.responded_at ? new Date(request.responded_at).toLocaleString() : ""}</time></blockquote>}
      {request.status === "response_received" && <button className="confirm" disabled={loading} onClick={() => void onResolve(request.id)}>Mark clarification resolved</button>}
    </article>)}</div>}
    {error && <p className="form-error">{error}</p>}
  </section>;
}

function HospitalDashboard({ cases, selected, setSelectedId, refresh }: { cases: PatientCase[]; selected?: PatientCase; setSelectedId: (id: string) => void; refresh: () => Promise<void> }) {
  const [review, setReview] = useState<HandoverReview | null>(null);
  const [reviewLoading, setReviewLoading] = useState(false);
  const [reviewError, setReviewError] = useState("");
  const activeCases = cases.filter((item) => !item.closed_at);
  const currentEventIds = (selected?.events || []).map((event) => event.id);
  const reviewIsCurrent = !!selected?.handover_review && !!review
    && selected.handover_review.reviewed_at === review.reviewed_at
    && review.reviewed_event_ids.length === currentEventIds.length
    && review.reviewed_event_ids.every((id) => currentEventIds.includes(id));

  useEffect(() => {
    setReview(null);
    setReviewError("");
  }, [selected?.id]);

  async function startReview() {
    if (!selected) return;
    setReviewLoading(true);
    setReviewError("");
    try {
      const result = await api(`/api/cases/${selected.id}/handover-review`, { method: "POST" });
      setReview(result.review);
      await refresh();
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "Could not review this handover.");
    } finally {
      setReviewLoading(false);
    }
  }

  async function requestClarification(issue: ReviewFinding) {
    if (!selected) return;
    setReviewLoading(true);
    setReviewError("");
    try {
      await api(`/api/cases/${selected.id}/clarifications`, {
        method: "POST",
        body: JSON.stringify({ field: issue.field, reason: issue.detail }),
      });
      setReview(null);
      await refresh();
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "Could not send the clarification request.");
    } finally {
      setReviewLoading(false);
    }
  }

  async function resolveClarification(requestId: string) {
    if (!selected) return;
    setReviewLoading(true);
    setReviewError("");
    try {
      await api(`/api/cases/${selected.id}/clarifications/${requestId}/resolve`, { method: "POST" });
      setReview(null);
      await refresh();
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "Could not resolve this clarification.");
    } finally {
      setReviewLoading(false);
    }
  }

  async function acknowledge() {
    if (!selected) return;
    setReviewLoading(true);
    setReviewError("");
    try {
      const result = await api(`/api/cases/${selected.id}/acknowledge`, { method: "POST" });
      if (result.acknowledged) setReview(null);
      else setReview(result.review);
      await refresh();
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "Could not acknowledge this handover.");
    } finally {
      setReviewLoading(false);
    }
  }
  return (
    <>
      <Topbar title="Hospital Dashboard" subtitle={selected?.destination || "Incoming patient review"} />
      <div className="content hospital-layout">
        <aside className="case-list">
          <div className="case-list-heading"><div><p className="eyebrow">Incoming cases</p><h2>Ambulances</h2></div><span>{activeCases.length}</span></div>
          {activeCases.map((c) => <button key={c.id} className={`case-row ${selected?.id === c.id ? "active" : ""}`} onClick={() => setSelectedId(c.id)}>
            <div className="case-row-icon"><Ambulance /></div>
            <div className="case-row-detail">
              <h3>{c.ambulance_id}</h3>
              <p>Patient ID: {c.patient.patient_id || "Not provided"}</p>
              <p>Case ID: {c.id}</p>
              <p>{c.patient.age ? `${c.patient.age}-year-old ${c.patient.gender || "patient"}` : "Patient details not provided"}</p>
              <p className="case-summary-text">{caseSummary(c)}</p>
              <p>Paramedic: {c.paramedic_name || "Not provided"}</p>
              <p>Status: {c.status || "Not provided"}</p>
              <p>Distance: {distanceLabel(c)}</p>
              <p>ETA: {c.eta_minutes ?? c.estimated_arrival_minutes ?? "Not available"}{c.eta_minutes != null || c.estimated_arrival_minutes != null ? " min" : ""}</p>
              {c.ambulance_location && <small>Location updated {new Date(c.ambulance_location.last_location_update).toLocaleTimeString()}</small>}
              <span className={c.handover_status === "Acknowledged" ? "ack" : "incoming"}>{c.handover_status}</span>
            </div>
            <ChevronRight />
          </button>)}
        </aside>
        {selected ? <div className="hospital-report">
          <section className="card hospital-summary"><div><p className="eyebrow">Incoming patient · {selected.ambulance_id}</p><h2>{selected.patient.name || (selected.patient.age != null ? `${selected.patient.age}-year-old ${selected.patient.gender || "patient"}` : "Patient details not provided")}</h2><p>{selected.patient.age != null ? `${selected.patient.age}-year-old ${selected.patient.gender || "patient"} · ` : ""}Patient ID: {selected.patient.patient_id || "Not provided"}{selected.patient.external_identifier ? ` · External ID: ${selected.patient.external_identifier}` : ""} · {caseSummary(selected)}</p><p>Case ID: {selected.id} · Paramedic: {selected.paramedic_name || "Not provided"} · Status: {selected.status || "Not provided"}</p></div><div className="eta"><p>ETA</p><strong>{selected.eta_minutes ?? selected.estimated_arrival_minutes ?? "Not available"}{selected.eta_minutes != null || selected.estimated_arrival_minutes != null ? " min" : ""}</strong><p>{distanceLabel(selected)}</p></div></section>
          <VitalsCard c={selected} refresh={refresh} />
          <ReportCard c={selected} />
          <HandoverReviewPanel
            review={review}
            current={reviewIsCurrent}
            requests={selected.clarification_requests || []}
            loading={reviewLoading}
            error={reviewError}
            onRequest={requestClarification}
            onResolve={resolveClarification}
          />
          <div className="hospital-bottom"><TimelineCard c={selected} /><section className="card ack-card"><div className="ack-icon"><ClipboardCheck /></div><p className="eyebrow">Handover status</p><h3>{selected.handover_status}</h3><p>{selected.handover_status === "Acknowledged" ? `Acknowledged ${selected.acknowledged_at ? new Date(selected.acknowledged_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : ""}` : reviewIsCurrent ? review?.can_acknowledge ? "Review complete. Confirm acknowledgement to finish the handover." : "Resolve each required clarification before acknowledgement." : "Review the current report and any unresolved information before accepting the handover."}</p><button className="primary" disabled={selected.handover_status === "Acknowledged" || reviewLoading || (reviewIsCurrent && !review?.can_acknowledge)} onClick={() => reviewIsCurrent && review?.can_acknowledge ? void acknowledge() : void startReview()}>{selected.handover_status === "Acknowledged" ? <><Check /> Acknowledged</> : reviewIsCurrent && review?.can_acknowledge ? <><Check /> Acknowledge handover</> : reviewIsCurrent ? "Resolve required issues" : "Review handover"}</button>{reviewError && <p className="form-error">{reviewError}</p>}</section></div>
        </div> : <div className="card empty-hospital"><Hospital /><h2>No incoming cases</h2><p>Start an emergency in the ambulance console.</p></div>}
      </div>
    </>
  );
}

createRoot(document.getElementById("root")!).render(<App />);
