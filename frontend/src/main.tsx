import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  Activity, Ambulance, ArrowRight, Check, ChevronRight, CircleAlert,
  ClipboardCheck, HeartPulse, Hospital, LayoutDashboard, Mic, MicOff,
  Radio, RefreshCw, ShieldCheck, Siren, Stethoscope, UserRound, Wifi,
  WifiOff, X,
} from "lucide-react";
import "./styles.css";

type Vital = { value: string | number; status: string; updated_at: string };
type PatientCase = {
  id: string; ambulance_id: string; ambulance_type: string; destination: string;
  patient: { age?: number; gender?: string; patient_id?: string };
  incident: { type?: string; location?: string; time?: string };
  observations: { timestamp: string; text: string; status: string }[];
  conditions: string[]; procedures: string[]; medications: { name: string; dosage?: string }[];
  vitals: Record<string, Vital>; vital_history: Record<string, string | number>[] & { timestamp: string }[];
  eta_minutes?: number; status: string; handover_status: string; acknowledged_at?: string;
  created_at: string; updated_at: string; pipeline_stage: string;
  events?: EventRow[];
};
type EventRow = {
  id: string; timestamp: string; source_transcript: string; verification_status: string;
  requires_verification: { field: string; value: string | number; status: string }[];
  extracted: Record<string, unknown>; correction?: { action: string; value: string; timestamp: string };
};

const API = "";
const demoPhrases = [
  "We have a 19-year-old male road accident patient.",
  "Accident occurred at 10:15 am. Patient has a neck injury and active bleeding.",
  "Blood pressure is 90/60, pulse 110, oxygen saturation 92%, oxygen administered.",
  "Patient's BP has dropped to 80/50. Severe bleeding continues.",
  "We are five minutes away from the hospital.",
];

async function api(path: string, options?: RequestInit) {
  const res = await fetch(`${API}${path}`, {
    headers: { "Content-Type": "application/json", ...(options?.headers || {}) },
    ...options,
  });
  if (!res.ok) throw new Error((await res.json()).detail || "Request failed");
  return res.json();
}

declare global {
  interface Window {
    SpeechRecognition?: new () => BrowserSpeechRecognition;
    webkitSpeechRecognition?: new () => BrowserSpeechRecognition;
  }
}

interface BrowserSpeechRecognition {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  onresult: ((event: BrowserSpeechResultEvent) => void) | null;
  onerror: (() => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
}
interface BrowserSpeechResultEvent {
  resultIndex: number;
  results: {
    length: number;
    [index: number]: { isFinal: boolean; [index: number]: { transcript: string } };
  };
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

  useEffect(() => {
    api("/api/cases").then(setCases).catch(() => setConnected(false));
    const timer = window.setInterval(() => {
      api("/api/cases").then((data) => { setCases(data); setConnected(true); }).catch(() => setConnected(false));
    }, 3000);
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    let socket: WebSocket | null = null;
    try {
      socket = new WebSocket(`${protocol}//${window.location.host}/ws`);
      socket.onopen = () => setConnected(true);
      socket.onmessage = (message) => {
        const update = JSON.parse(message.data);
        if (update.case) {
          setCases((current) => {
            const others = current.filter((item) => item.id !== update.case.id);
            return [update.case, ...others].sort((a, b) =>
              b.updated_at.localeCompare(a.updated_at),
            );
          });
        }
        if (update.cases) setCases(update.cases);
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
    setCases(data);
  }

  const selected = cases.find((item) => item.id === selectedId) || cases[0];

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand"><div className="brand-mark"><HeartPulse size={21} /></div><span>PulseLink</span></div>
        <nav>
          <button className={view === "overview" ? "active" : ""} onClick={() => setView("overview")}><LayoutDashboard />Overview</button>
          <button className={view === "ambulance" ? "active" : ""} onClick={() => setView("ambulance")}><Ambulance />Ambulance</button>
          <button className={view === "hospital" ? "active" : ""} onClick={() => setView("hospital")}><Hospital />Hospital</button>
        </nav>
        <div className="sidebar-status">
          <div className={connected ? "online" : "offline"}><span />{connected ? "Systems connected" : "Offline mode"}</div>
          <small>Demo workspace</small>
        </div>
      </aside>
      <main>
        {view === "overview" && <Overview cases={cases} setView={setView} setSelectedId={setSelectedId} />}
        {view === "ambulance" && <AmbulanceConsole cases={cases} selected={selected} setSelectedId={setSelectedId} refresh={refreshCases} />}
        {view === "hospital" && <HospitalDashboard cases={cases} selected={selected} setSelectedId={setSelectedId} refresh={refreshCases} />}
      </main>
    </div>
  );
}

function Topbar({ title, subtitle }: { title: string; subtitle: string }) {
  return (
    <header className="topbar">
      <div><p className="eyebrow">Emergency operations</p><h1>{title}</h1></div>
      <div className="topbar-right"><span className="status-pill"><Wifi size={14} /> Live sync</span><div className="avatar">AA</div></div>
    </header>
  );
}

function Overview({ cases, setView, setSelectedId }: { cases: PatientCase[]; setView: (v: "overview" | "ambulance" | "hospital") => void; setSelectedId: (id: string) => void }) {
  async function initDemos(reset = true) {
    await api("/api/demo/init", { method: "POST", body: JSON.stringify({ reset }) });
  }
  return (
    <>
      <Topbar title="Control Overview" subtitle="Emergency network status" />
      <div className="content">
        <div className="demo-controls">
          <div><p className="eyebrow">Synthetic demonstration</p><b>Three independent emergency scenarios</b></div>
          <button className="secondary" onClick={() => initDemos(true)}>Reset demo environment</button>
        </div>
        <div className="metric-grid">
          <Metric icon={<Ambulance />} label="Active ambulances" value={String(cases.length || 0)} tone="blue" />
          <Metric icon={<Siren />} label="Incoming cases" value={String(cases.filter(c => c.handover_status !== "Acknowledged").length)} tone="orange" />
          <Metric icon={<ClipboardCheck />} label="Acknowledged" value={String(cases.filter(c => c.handover_status === "Acknowledged").length)} tone="green" />
          <Metric icon={<CircleAlert />} label="Need verification" value={String(cases.reduce((n, c) => n + (c.events || []).filter(e => e.verification_status === "pending_verification").length, 0))} tone="red" />
        </div>
        <div className="overview-grid">
          <section className="card route-card">
            <div className="card-heading"><div><p className="eyebrow">Live operations</p><h2>Incoming ambulance</h2></div><button className="text-button" onClick={() => setView("hospital")}>Open hospital <ArrowRight /></button></div>
            {cases.length ? <div className="overview-cases">{cases.slice(0, 3).map((c) => (
              <button className="overview-case-row" key={c.id} onClick={() => { setSelectedId(c.id); setView("hospital"); }}>
                <div className="case-row-icon"><Ambulance /></div>
                <div><b>{c.ambulance_id}</b><p>{c.patient.age ? `${c.patient.age}y ${c.patient.gender || ""}` : "Patient pending"} · {c.ambulance_type}</p></div>
                <span>{c.eta_minutes ? `${c.eta_minutes} min` : "ETA pending"}</span>
                <ChevronRight />
              </button>
            ))}</div> : <EmptyState onStart={() => setView("ambulance")} />}
          </section>
          <section className="card">
            <div className="card-heading"><div><p className="eyebrow">Network</p><h2>Hospital status</h2></div></div>
            <div className="hospital-status">
              <div className="hospital-icon"><Hospital /></div>
              <div><h3>Apollo Emergency</h3><p><span className="green-dot" /> Trauma team ready</p></div>
              <span className="eta-badge">ETA 5 min</span>
            </div>
          </section>
        </div>
      </div>
    </>
  );
}

function Metric({ icon, label, value, tone }: { icon: React.ReactNode; label: string; value: string; tone: string }) {
  return <div className="metric-card"><div className={`metric-icon ${tone}`}>{icon}</div><div><strong>{value}</strong><p>{label}</p></div></div>;
}

function EmptyState({ onStart }: { onStart: () => void }) {
  return <div className="empty-state"><Ambulance /><h3>No active patient yet</h3><p>Start a simulated emergency case in the ambulance console.</p><button className="primary" onClick={onStart}>Start emergency case</button></div>;
}

function IncomingCase({ c, setView, setSelectedId }: { c: PatientCase; setView: (v: "overview" | "ambulance" | "hospital") => void; setSelectedId: (id: string) => void }) {
  return (
    <div className="incoming">
      <div className="route"><div className="route-point">Amb</div><div className="route-line"><Ambulance /></div><div className="route-point hospital-point"><Hospital /></div></div>
      <div className="incoming-details">
        <div><p className="label">Case</p><h3>{c.id}</h3></div>
        <div><p className="label">Patient</p><h3>{c.patient.age ? `${c.patient.age}y ${c.patient.gender || ""}` : "Details pending"}</h3></div>
        <div><p className="label">Latest vitals</p><h3>{c.vitals.bp?.value || "--"} BP <span>{c.vitals.spo2?.value ? `${c.vitals.spo2.value}% SpO₂` : ""}</span></h3></div>
        <button className="secondary" onClick={() => { setSelectedId(c.id); setView("hospital"); }}>Review report <ChevronRight /></button>
      </div>
    </div>
  );
}

function AmbulanceConsole({ cases, selected, setSelectedId, refresh }: { cases: PatientCase[]; selected?: PatientCase; setSelectedId: (id: string) => void; refresh: () => Promise<void> }) {
  const [creating, setCreating] = useState(false);
  const [listening, setListening] = useState(false);
  const [transcript, setTranscript] = useState("");
  const [liveLine, setLiveLine] = useState("");
  const [demoMode, setDemoMode] = useState(true);
  const [dictationText, setDictationText] = useState("");
  const [inputMode, setInputMode] = useState<"wispr" | "browser" | "demo">("demo");
  const [processing, setProcessing] = useState(false);
  const recognitionRef = useRef<BrowserSpeechRecognition | null>(null);
  const lastSubmissionRef = useRef("");

  async function createCase() {
    setCreating(true);
    try {
      const c = await api("/api/cases", { method: "POST", body: JSON.stringify({
        ambulance_id: "AMB-MH-01",
        ambulance_type: "ALS",
        destination: "Apollo Emergency",
        incident_location: "Mumbai Western Expressway",
      }) });
      setSelectedId(c.id);
      await refresh();
    } finally { setCreating(false); }
  }

  async function initDemos() {
    await api("/api/demo/init", { method: "POST", body: JSON.stringify({ reset: true }) });
    await refresh();
  }

  async function submitTranscript(text: string, source = "demo") {
    if (!selected) return;
    const normalized = text.trim();
    if (!normalized) return;
    if (lastSubmissionRef.current === `${selected.id}|${source}|${normalized}`) return;
    lastSubmissionRef.current = `${selected.id}|${source}|${normalized}`;
    setTranscript(text);
    setProcessing(true);
    try {
      await api(`/api/cases/${selected.id}/transcript`, {
        method: "POST",
        body: JSON.stringify({
          transcript: text,
          source,
          language: source === "browser" ? "browser-detected" : null,
        }),
      });
      await refresh();
    } finally {
      setProcessing(false);
    }
  }

  function toggleMic() {
    if (demoMode) {
      setInputMode("demo");
      setListening(!listening);
      if (!listening) setLiveLine("Demo listening mode — choose a phrase");
      else setLiveLine("");
      return;
    }
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition) {
      setDemoMode(true);
      setInputMode("demo");
      setListening(true);
      setLiveLine("Browser speech not available — demo mode enabled");
      return;
    }
    if (listening) {
      recognitionRef.current?.stop();
      setListening(false);
      return;
    }
    const recognition = new Recognition();
    recognition.continuous = true;
    recognition.interimResults = true;
    recognition.lang = "en-IN";
    recognition.onresult = (event) => {
      let interim = "";
      let finalText = "";
      for (let i = event.resultIndex; i < event.results.length; i++) {
        if (event.results[i].isFinal) finalText += event.results[i][0].transcript;
        else interim += event.results[i][0].transcript;
      }
      setLiveLine(interim);
      if (finalText) submitTranscript(finalText, "browser");
    };
    recognition.onerror = () => { setListening(false); setDemoMode(true); setLiveLine("Speech unavailable — demo mode enabled"); };
    recognition.onend = () => setListening(false);
    recognitionRef.current = recognition;
    recognition.start();
    setInputMode("browser");
    setListening(true);
  }

  async function verify(eventId: string, field: string, value: string | number, correction = false) {
    if (!selected) return;
    const corrected = correction ? window.prompt(`Correct ${field}`, String(value)) : String(value);
    if (corrected == null) return;
    await api(`/api/cases/${selected.id}/verify`, { method: "POST", body: JSON.stringify({
      event_id: eventId, field, confirmed_value: corrected, action: correction ? "correction" : "confirm",
    }) });
    await refresh();
  }

  return (
    <>
      <Topbar title="Ambulance Console" subtitle={selected?.ambulance_id || "No active ambulance"} />
      <div className="content ambulance-layout">
        <div className="left-column">
          {!selected ? (
            <section className="card start-card"><div className="start-icon"><Ambulance /></div><p className="eyebrow">New emergency</p><h2>Start patient handover</h2><p>Create a new live case or load the three synthetic demonstrations.</p><button className="primary" disabled={creating} onClick={createCase}>{creating ? "Creating..." : "Start new patient"}</button><button className="secondary" onClick={initDemos}>Load three demo cases</button></section>
          ) : (
            <>
              {cases.length > 1 && (
                <section className="card case-selector">
                  <label htmlFor="active-case">Active patient case</label>
                  <select id="active-case" value={selected.id} onChange={(event) => setSelectedId(event.target.value)}>
                    {cases.map((item) => <option key={item.id} value={item.id}>{item.id} · {item.patient.age ? `${item.patient.age}y ${item.patient.gender || ""}` : "Details pending"} · {item.ambulance_id}</option>)}
                  </select>
                </section>
              )}
              <section className="voice-card">
                <div className="voice-heading"><div><p className="eyebrow">Voice capture</p><h2>{processing ? "Processing..." : listening ? "Listening..." : "Ready to listen"}</h2></div><button className={`demo-toggle ${demoMode ? "on" : ""}`} onClick={() => { setDemoMode(!demoMode); setInputMode(demoMode ? "browser" : "demo"); }}>{demoMode ? "Demo input" : "Browser speech"}</button></div>
                <button className={`mic-button ${listening ? "listening" : ""}`} onClick={toggleMic}>{listening ? <MicOff /> : <Mic />}<span>{listening ? "Stop listening" : "Start listening"}</span></button>
                <div className="transcript-box"><p className="label">Live transcription</p><p className={liveLine ? "live-text" : "placeholder"}>{liveLine || "Transcript appears here as the team speaks..."}</p></div>
              </section>
              <section className="card dictation-card">
                <div className="card-heading"><div><p className="eyebrow">Desktop dictation input</p><h3>Wispr Flow / inserted text</h3></div><span className="demo-label">Text receives source: Wispr desktop</span></div>
                <textarea
                  value={dictationText}
                  onChange={(event) => setDictationText(event.target.value)}
                  onPaste={(event) => setInputMode("wispr")}
                  onInput={() => setInputMode("wispr")}
                  placeholder="Focus this field, then use the configured Wispr shortcut..."
                />
                <div className="dictation-actions">
                  <span>Active source: <b>{inputMode === "wispr" ? "Wispr desktop dictation" : inputMode === "browser" ? "Browser microphone" : "Demo input"}</b></span>
                  <button className="primary" disabled={!dictationText.trim() || processing} onClick={() => submitTranscript(dictationText, inputMode === "wispr" ? "wispr" : "manual").then(() => setDictationText(""))}>Process transcript</button>
                </div>
              </section>
              {demoMode && (
                <section className="card demo-card"><div className="card-heading"><div><p className="eyebrow">Simulated voice phrases</p><h3>Repeat the demo scenario</h3></div><span className="demo-label">Not live transcription</span></div><div className="phrase-list">{demoPhrases.map((phrase) => <button key={phrase} onClick={() => submitTranscript(phrase, "demo")}><Mic /><span>{phrase}</span><ChevronRight /></button>)}</div></section>
              )}
              {transcript && <section className="card recent-transcript"><p className="label">Last submitted</p><p>{transcript}</p></section>}
            </>
          )}
        </div>
        {selected && (
          <div className="right-column">
            <section className="card patient-card">
              <div className="card-heading"><div><p className="eyebrow">Current patient</p><h2>{selected.patient.age ? `${selected.patient.age}-year-old ${selected.patient.gender || "patient"}` : "Patient details pending"}</h2></div><span className="case-badge">{selected.id}</span></div>
              <div className="patient-meta"><span><Ambulance /> {selected.ambulance_id}</span><span><UserRound /> {selected.ambulance_type}</span><span><Hospital /> {selected.destination}</span></div>
              <Pipeline stage={selected.pipeline_stage} />
            </section>
            <VitalsCard c={selected} refresh={refresh} />
            <ReportCard c={selected} />
            <VerificationCard c={selected} verify={verify} />
            <TimelineCard c={selected} />
          </div>
        )}
      </div>
    </>
  );
}

function VitalsCard({ c, refresh }: { c: PatientCase; refresh?: () => Promise<void> }) {
  const vitals = [
    ["bp", "Blood pressure", "mmHg"],
    ["pulse", "Pulse", "bpm"],
    ["spo2", "SpO₂", "%"],
    ["respiratory_rate", "Resp. rate", "/min"],
  ] as const;
  async function editVital(key: string, label: string, current: string | number | undefined) {
    const value = window.prompt(`Manual correction — ${label}`, current == null ? "" : String(current));
    if (value == null) return;
    await api(`/api/cases/${c.id}/corrections`, { method: "POST", body: JSON.stringify({
      field: label, value: value.trim(), note: `Manual edit of ${label}`, source: "manual",
    }) });
    await refresh?.();
  }
  return <section className="card vitals-card"><div className="card-heading"><div><p className="eyebrow">Latest vitals</p><h3>Live measurements</h3></div><Activity /></div><div className="vital-grid">{vitals.map(([key, label, unit]) => {
    const vital = c.vitals[key];
    return <button type="button" className="vital" key={key} onClick={() => editVital(key, label, vital?.value)} title={`Manually edit ${label}`}><p>{label}</p><strong>{vital?.value ?? "--"} <small>{unit}</small></strong><span className={vital?.status === "confirmed" ? "confirmed" : "pending"}>{vital?.status || "Not recorded"}</span></button>;
  })}</div></section>;
}

function ReportCard({ c }: { c: PatientCase }) {
  return <section className="card report-card"><div className="card-heading"><div><p className="eyebrow">Structured report</p><h3>Clinical handover</h3></div><ShieldCheck /></div>
    <div className="report-sections">
      <ReportSection title="Incident" text={c.incident.type || "Not recorded"} detail={c.incident.location || "Location pending"} />
      <ReportSection title="Observations" text={c.conditions.length ? c.conditions.join(", ") : "No observations yet"} />
      <ReportSection title="Procedures" text={c.procedures.length ? c.procedures.join(", ") : "None recorded"} />
      <ReportSection title="Medications" text={c.medications.length ? c.medications.map(m => `${m.name}${m.dosage ? ` ${m.dosage}` : ""}`).join(", ") : "None recorded"} />
    </div>
  </section>;
}
function ReportSection({ title, text, detail }: { title: string; text: string; detail?: string }) {
  return <div className="report-section"><p>{title}</p><strong>{text}</strong>{detail && <small>{detail}</small>}</div>;
}

function VerificationCard({ c, verify }: { c: PatientCase; verify: (eventId: string, field: string, value: string | number, correction?: boolean) => Promise<void> }) {
  const pending = (c.events || []).flatMap(e => e.requires_verification.map(v => ({ event: e, ...v }))).filter(v => v.status === "pending");
  if (!pending.length) return null;
  return <section className="card verification-card"><div className="card-heading"><div><p className="eyebrow">Clinical verification</p><h3>{pending.length} value{pending.length > 1 ? "s" : ""} need confirmation</h3></div><CircleAlert /></div>{pending.map((item) => <div className="verify-row" key={`${item.event.id}-${item.field}`}><div><p>I heard <b>{item.field}</b> as</p><strong>{item.value}</strong></div><div><button className="secondary" onClick={() => verify(item.event.id, item.field, item.value, true)}>Correct</button><button className="confirm" onClick={() => verify(item.event.id, item.field, item.value)}><Check /> Confirm</button></div></div>)}</section>;
}

function TimelineCard({ c }: { c: PatientCase }) {
  return <section className="card timeline-card"><div className="card-heading"><div><p className="eyebrow">Chronological record</p><h3>Event timeline</h3></div><Radio /></div><div className="timeline">{c.observations.length ? [...c.observations].reverse().map((observation, i) => <div className="timeline-item" key={`${observation.timestamp}-${i}`}><span /><div><time>{new Date(observation.timestamp).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</time><p>{observation.text}</p><b className={observation.status === "confirmed" ? "green-text" : "amber-text"}>{observation.status === "confirmed" ? "Confirmed" : "Pending verification"}</b></div></div>) : <p className="placeholder">No events recorded yet.</p>}</div></section>;
}

function HospitalDashboard({ cases, selected, setSelectedId, refresh }: { cases: PatientCase[]; selected?: PatientCase; setSelectedId: (id: string) => void; refresh: () => Promise<void> }) {
  async function acknowledge() {
    if (!selected) return;
    await api(`/api/cases/${selected.id}/acknowledge`, { method: "POST" });
    await refresh();
  }
  return (
    <>
      <Topbar title="Hospital Dashboard" subtitle="Apollo Emergency" />
      <div className="content hospital-layout">
        <aside className="case-list"><div className="case-list-heading"><div><p className="eyebrow">Incoming</p><h2>Active ambulances</h2></div><span>{cases.length}</span></div>{cases.map(c => <button key={c.id} className={`case-row ${selected?.id === c.id ? "active" : ""}`} onClick={() => setSelectedId(c.id)}><div className="case-row-icon"><Ambulance /></div><div><h3>{c.id}</h3><p>{c.patient.age ? `${c.patient.age}y ${c.patient.gender || ""}` : "Patient pending"} · {c.ambulance_type}</p><span className={c.handover_status === "Acknowledged" ? "ack" : "incoming"}>{c.handover_status}</span></div><ChevronRight /></button>)}</aside>
        {selected ? <div className="hospital-report">
          <section className="card hospital-summary"><div><p className="eyebrow">Incoming patient</p><h2>{selected.patient.age ? `${selected.patient.age}-year-old ${selected.patient.gender || "patient"}` : "Patient details pending"}</h2><p>{selected.id} · {selected.ambulance_id}</p></div><div className="eta"><p>Estimated arrival</p><strong>{selected.eta_minutes ? `${selected.eta_minutes} min` : "Calculating"}</strong></div></section>
          <VitalsCard c={selected} refresh={refresh} />
          <ReportCard c={selected} />
          <div className="hospital-bottom"><TimelineCard c={selected} /><section className="card ack-card"><div className="ack-icon"><ClipboardCheck /></div><p className="eyebrow">Handover status</p><h3>{selected.handover_status}</h3><p>{selected.handover_status === "Acknowledged" ? `Acknowledged ${selected.acknowledged_at ? new Date(selected.acknowledged_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : ""}` : "Review the report before accepting the patient handover."}</p><button className="primary" disabled={selected.handover_status === "Acknowledged"} onClick={acknowledge}><Check /> {selected.handover_status === "Acknowledged" ? "Acknowledged" : "Acknowledge handover"}</button></section></div>
        </div> : <div className="card empty-hospital"><Hospital /><h2>No incoming cases</h2><p>Start an emergency in the ambulance console.</p></div>}
      </div>
    </>
  );
}

createRoot(document.getElementById("root")!).render(<App />);
