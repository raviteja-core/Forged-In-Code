export type Language = "python" | "cpp" | "java" | "rust";

export type SubmissionStatus =
  | "CREATED"
  | "QUEUED"
  | "SCHEDULED"
  | "STARTING"
  | "COMPILING"
  | "RUNNING"
  | "JUDGING"
  | "COMPLETED"
  | "FAILED";

export type Verdict =
  | "ACCEPTED"
  | "WRONG_ANSWER"
  | "COMPILE_ERROR"
  | "RUNTIME_ERROR"
  | "TIME_LIMIT"
  | "MEMORY_LIMIT"
  | "OUTPUT_LIMIT"
  | "CANCELED"
  | "SANDBOX_ERROR"
  | "INFRASTRUCTURE_FAILURE";

export type ProblemDifficulty = "EASY" | "MEDIUM" | "HARD";

export interface UserInfo {
  id: string;
  email: string;
  role: string;
  created_at: string;
}

export interface AuthTokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
  user: UserInfo;
}

export interface ProblemExample {
  input: string;
  output: string;
  explanation?: string | null;
}

export interface ProblemSummary {
  id: string;
  slug: string;
  title: string;
  difficulty: ProblemDifficulty;
  status: string;
  supported_languages: Language[];
  time_limit_ms: number;
  memory_limit_mb: number;
  test_case_count: number;
}

export interface ProblemDetail extends ProblemSummary {
  version: number;
  statement_md: string;
  constraints: string[];
  examples: ProblemExample[];
  starter_code: Partial<Record<Language, string>>;
  max_output_bytes: number;
}

export interface CreateSubmissionRequest {
  problem_id: string;
  language: Language;
  source_code: string;
  client_request_id: string;
}

export interface CreateSubmissionResponse {
  submission_id: string;
  attempt_id: string;
  status: SubmissionStatus;
  created_at: string;
  duplicate: boolean;
}

export interface SingleTestResult {
  test_index: number;
  verdict: Verdict;
  execution_ms: number;
  memory_bytes: number;
  stdout_excerpt: string | null;
  stderr_excerpt: string | null;
}

export interface SubmissionAttempt {
  attempt_id: string;
  submission_id: string;
  attempt_no: number;
  status: SubmissionStatus;
  verdict: Verdict | null;
  execution_ms: number | null;
  cpu_ms: number | null;
  peak_memory_bytes: number | null;
  retry_count: number;
  pod_name: string | null;
  scheduled_at: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface SubmissionDetail {
  submission_id: string;
  user_id: string;
  problem_id: string;
  problem_slug?: string | null;
  problem_title?: string | null;
  language: Language;
  source_code: string;
  attempt_id: string;
  attempt_no: number;
  status: SubmissionStatus;
  verdict: Verdict | null;
  execution_ms: number | null;
  cpu_ms: number | null;
  peak_memory_bytes: number | null;
  retry_count: number;
  pod_name: string | null;
  compiler_error: string | null;
  test_results: SingleTestResult[];
  created_at: string;
  scheduled_at: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface SubmissionHistoryItem {
  submission_id: string;
  problem_id: string;
  problem_slug: string;
  problem_title: string;
  language: Language;
  attempt_id: string;
  attempt_no: number;
  status: SubmissionStatus;
  verdict: Verdict | null;
  execution_ms: number | null;
  peak_memory_bytes: number | null;
  created_at: string;
  finished_at: string | null;
}

export interface SubmissionListResponse {
  items: SubmissionHistoryItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface CancelSubmissionResponse {
  submission_id: string;
  attempt_id: string;
  status: SubmissionStatus;
  verdict: Verdict;
  finished_at: string;
}

export interface SubmissionStatusEvent {
  submission_id: string;
  attempt_id: string;
  status: SubmissionStatus;
  verdict: Verdict | null;
  execution_ms: number | null;
  updated_at: string;
}

export interface SystemOverview {
  total_submissions: number;
  submissions_by_language: Record<string, number>;
  attempts_by_status: Record<string, number>;
  verdict_counts: Record<string, number>;
  active_attempts: number;
  published_problems: number;
  unpublished_outbox_events: number;
  timestamp: string;
}

export interface HealthResponse {
  status: string;
  service: string;
}

export interface ReadyzResponse {
  status: string;
  service: string;
  checks: {
    database: string;
    redis: string;
  };
}

export interface ApiErrorEnvelope {
  error?: {
    code?: string;
    message?: string;
    correlation_id?: string;
  };
}

export const TERMINAL_STATUSES = new Set<SubmissionStatus>(["COMPLETED", "FAILED"]);

export function isTerminal(status: SubmissionStatus | null | undefined, verdict?: Verdict | null): boolean {
  return Boolean((status && TERMINAL_STATUSES.has(status)) || verdict);
}

export const ALL_STATUSES: SubmissionStatus[] = [
  "CREATED",
  "QUEUED",
  "SCHEDULED",
  "STARTING",
  "COMPILING",
  "RUNNING",
  "JUDGING",
  "COMPLETED",
  "FAILED",
];

export const ALL_VERDICTS: Verdict[] = [
  "ACCEPTED",
  "WRONG_ANSWER",
  "COMPILE_ERROR",
  "RUNTIME_ERROR",
  "TIME_LIMIT",
  "MEMORY_LIMIT",
  "OUTPUT_LIMIT",
  "CANCELED",
  "SANDBOX_ERROR",
  "INFRASTRUCTURE_FAILURE",
];

export const LANGUAGE_LABELS: Record<Language, string> = {
  python: "Python",
  cpp: "C++",
  java: "Java",
  rust: "Rust",
};

export const VERDICT_LABELS: Record<Verdict, string> = {
  ACCEPTED: "ACCEPTED",
  WRONG_ANSWER: "WRONG ANSWER",
  COMPILE_ERROR: "COMPILE ERROR",
  RUNTIME_ERROR: "RUNTIME ERROR",
  TIME_LIMIT: "TIME LIMIT",
  MEMORY_LIMIT: "MEMORY LIMIT",
  OUTPUT_LIMIT: "OUTPUT LIMIT",
  CANCELED: "CANCELED",
  SANDBOX_ERROR: "SANDBOX ERROR",
  INFRASTRUCTURE_FAILURE: "INFRA FAILURE",
};
