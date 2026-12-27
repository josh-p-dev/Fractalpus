export const SEVEN_NOULS = [
  "slop_drift",
  "secret_leak",
  "tdd_theater",
  "invented_cap",
  "god_file_bloat",
  "dead_wiring",
  "security_boundary",
] as const;

export type NoulCategory = (typeof SEVEN_NOULS)[number];

export interface Env {
  EXORCISM_COORDINATOR: DurableObjectNamespace<ExorcismCoordinatorRpc>;
  ASSETS?: Fetcher;
  OPENROUTER_API_KEY?: string;
  JEV_API_KEY?: string;
  GITHUB_TOKEN?: string;
  OPENROUTER_MODEL?: string;
  JEV_MODEL?: string;
  DEFAULT_SPEND_GUARD_USD?: string;
  TARGET_AUDIT_COST_USD?: string;
  PRODUCT_PRICE_LOW_USD?: string;
  PRODUCT_PRICE_HIGH_USD?: string;
}

export interface RepoTreeFile {
  path: string;
  content?: string;
  bytes?: number;
}

export interface ExorciseRequest {
  repoUrl: string;
  ref?: string;
  spendGuardUsd?: number;
  tier?: "starter_9" | "pro_29";
  treeFiles?: RepoTreeFile[];
}

export interface SpendGuardDecision {
  allowed: boolean;
  spentUsd: number;
  limitUsd: number;
  remainingUsd: number;
  reason?: string;
}

export interface RedactionReport {
  redactedText: string;
  redactionsApplied: number;
  categories: string[];
}

export interface NoulTriageResult {
  filePath: string;
  noul: NoulCategory;
  probability: number;
  severity: "p0" | "p1" | "p2" | "clean";
  model: string;
  costUsd: number;
}

export interface MicroMindFinding {
  id: string;
  filePath: string;
  category: NoulCategory;
  severity: "p0" | "p1" | "p2";
  summary: string;
  remediation: string;
  model: string;
  confidence: number;
  costUsd: number;
}

export interface ExorcismJob {
  jobId: string;
  repoUrl: string;
  ref: string;
  status: "queued" | "running" | "completed" | "budget_halted" | "failed";
  executionMode: "live_api" | "offline_heuristic";
  createdAt: string;
  updatedAt: string;
  filesScanned: number;
  mindsDispatched: number;
  tokenCostUsd: number;
  spendGuardUsd: number;
  estimatedRevenueUsd: number;
  marginPct: number;
  redactionsApplied: number;
  noulSummary: Record<NoulCategory, number>;
  triage: NoulTriageResult[];
  findings: MicroMindFinding[];
  error?: string;
}

export interface ClusterScore {
  id: number;
  name: string;
  domain: string;
  score: number;
  status: "verified_live" | "unit_verified" | "in_progress";
  deltaPct: number;
}

export interface ScorecardPayload {
  issueRef: "#368";
  title: string;
  updatedAt: string;
  overallFoomScore: number;
  clusters: ClusterScore[];
}

export interface MetabolicLedgerEntry {
  jobId: string;
  repoUrl: string;
  tokenUsd: number;
  earnedUsd: number;
  roiMultiple: number;
  recordedAt: string;
}

export interface MetabolicRoiPayload {
  updatedAt: string;
  totalAudits: number;
  totalTokenSpendUsd: number;
  totalUsdEarned: number;
  roiMultiple: number;
  grossMarginPct: number;
  avgCostPerAuditUsd: number;
  pricingRangeUsd: { min: number; max: number };
  ledgerEntries: MetabolicLedgerEntry[];
}

export interface GeniusCapsule {
  schema: "GeniusCapsuleV1";
  id: string;
  name: string;
  domain: string;
  version: string;
  description: string;
  targetNouls: NoulCategory[];
  avgAuditCostUsd: number;
  verifiedReceipts: number;
}

export interface StructuredLogEvent {
  ts: string;
  level: "info" | "warn" | "error";
  service: "exorcist-cloud";
  event: string;
  jobId?: string;
  traceId?: string;
  durationMs?: number;
  costUsd?: number;
  meta?: Record<string, unknown>;
}

export interface WsProgressEvent {
  type: "job_started" | "file_triaged" | "mind_finding" | "spend_update" | "job_completed" | "job_halted";
  jobId: string;
  ts: string;
  progressPct: number;
  payload: Record<string, unknown>;
}

export interface ExorcismCoordinatorRpc {
  startExorcism(req: ExorciseRequest): Promise<ExorcismJob>;
  getJob(jobId: string): Promise<ExorcismJob | null>;
  listJobs(limit?: number): Promise<ExorcismJob[]>;
  getScorecard(): Promise<ScorecardPayload>;
  getMetabolicRoi(): Promise<MetabolicRoiPayload>;
  listCapsules(): Promise<GeniusCapsule[]>;
  fetch(request: Request): Promise<Response>;
}
