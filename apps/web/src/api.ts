import type {
  ApiErrorEnvelope,
  AuthTokenResponse,
  CancelSubmissionResponse,
  CreateSubmissionRequest,
  CreateSubmissionResponse,
  HealthResponse,
  ProblemDetail,
  ProblemSummary,
  ReadyzResponse,
  SubmissionAttempt,
  SubmissionDetail,
  SubmissionListResponse,
  SubmissionStatus,
  SubmissionStatusEvent,
  SystemOverview,
  UserInfo,
  Verdict,
} from "./types";

export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/+$/, "");

// Trade-off note: the backend currently returns refresh_token in the JSON body
// rather than an HttpOnly cookie. We keep the short-lived access_token strictly
// in memory and persist only the rotatable refresh_token in localStorage so
// sessions survive page reloads. Switching to HttpOnly SameSite=Strict cookies
// on the API would further harden against XSS token theft.
const REFRESH_TOKEN_KEY = "forgerun.refresh_token";

let accessTokenMemory: string | null = null;
let refreshInFlight: Promise<string | null> | null = null;
let onSessionExpired: (() => void) | null = null;

export class ApiError extends Error {
  status: number;
  code: string;
  correlationId?: string;
  retryAfterSec?: number;

  constructor(
    status: number,
    code: string,
    message: string,
    correlationId?: string,
    retryAfterSec?: number
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.correlationId = correlationId;
    this.retryAfterSec = retryAfterSec;
  }
}

export function setSessionExpiredHandler(handler: (() => void) | null): void {
  onSessionExpired = handler;
}

export function getAccessToken(): string | null {
  return accessTokenMemory;
}

export function getStoredRefreshToken(): string | null {
  try {
    return localStorage.getItem(REFRESH_TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setTokens(accessToken: string, refreshToken: string): void {
  accessTokenMemory = accessToken;
  try {
    localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken);
  } catch {
    // Ignore storage errors
  }
}

export function clearTokens(): void {
  accessTokenMemory = null;
  try {
    localStorage.removeItem(REFRESH_TOKEN_KEY);
  } catch {
    // Ignore storage errors
  }
}

function parseRetryAfter(response: Response): number | undefined {
  const raw = response.headers.get("Retry-After");
  if (!raw) return undefined;
  const parsed = Number.parseInt(raw, 10);
  if (Number.isFinite(parsed) && parsed > 0) return parsed;
  const dateMs = Date.parse(raw);
  if (!Number.isNaN(dateMs)) {
    const delta = Math.ceil((dateMs - Date.now()) / 1000);
    return delta > 0 ? delta : 1;
  }
  return undefined;
}

async function buildApiError(response: Response): Promise<ApiError> {
  const retryAfterSec = response.status === 429 ? parseRetryAfter(response) ?? 5 : undefined;
  let code = `HTTP_${response.status}`;
  let message = response.statusText || `Request failed with status ${response.status}`;
  let correlationId = response.headers.get("X-Correlation-Id") || undefined;

  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    try {
      const body = (await response.json()) as ApiErrorEnvelope & { detail?: unknown };
      if (body?.error) {
        code = body.error.code || code;
        message = body.error.message || message;
        correlationId = body.error.correlation_id || correlationId;
      } else if (typeof body?.detail === "string") {
        message = body.detail;
      }
    } catch {
      // Fallback to default message
    }
  } else {
    try {
      const text = await response.text();
      if (text && text.length < 240) message = text;
    } catch {
      // Ignore
    }
  }

  return new ApiError(response.status, code, message, correlationId, retryAfterSec);
}

/**
 * Single-flight refresh so concurrent 401s never replay the same refresh token
 * and accidentally trigger backend token-family revocation.
 */
export async function refreshAccessToken(): Promise<string | null> {
  if (refreshInFlight) return refreshInFlight;

  const stored = getStoredRefreshToken();
  if (!stored) return null;

  refreshInFlight = (async () => {
    try {
      const res = await fetch(`${API_BASE_URL}/api/v1/auth/refresh`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: stored }),
      });
      if (!res.ok) {
        clearTokens();
        if (onSessionExpired) onSessionExpired();
        return null;
      }
      const data = (await res.json()) as AuthTokenResponse;
      setTokens(data.access_token, data.refresh_token);
      return data.access_token;
    } catch {
      return null;
    } finally {
      refreshInFlight = null;
    }
  })();

  return refreshInFlight;
}

interface RequestOptions extends RequestInit {
  auth?: boolean;
  skipAuthRefresh?: boolean;
}

async function apiFetch<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { auth = false, skipAuthRefresh = false, headers: rawHeaders, ...rest } = options;

  const makeHeaders = (token: string | null): Headers => {
    const headers = new Headers(rawHeaders);
    if (rest.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    if (auth && token) {
      headers.set("Authorization", `Bearer ${token}`);
    }
    return headers;
  };

  let token = accessTokenMemory;
  if (auth && !token && getStoredRefreshToken() && !skipAuthRefresh) {
    token = await refreshAccessToken();
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...rest,
      headers: makeHeaders(token),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, "NETWORK_ERROR", "API unreachable. Verify the backend server is running.");
  }

  if (response.status === 401 && auth && !skipAuthRefresh && getStoredRefreshToken()) {
    const refreshed = await refreshAccessToken();
    if (refreshed) {
      try {
        response = await fetch(`${API_BASE_URL}${path}`, {
          ...rest,
          headers: makeHeaders(refreshed),
        });
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") throw err;
        throw new ApiError(
          0,
          "NETWORK_ERROR",
          "API unreachable. Verify the backend server is running."
        );
      }
    }
  }

  if (!response.ok) {
    throw await buildApiError(response);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

// --- Auth ---

export function registerAccount(email: string, password: string): Promise<AuthTokenResponse> {
  return apiFetch<AuthTokenResponse>("/api/v1/auth/register", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
}

export function loginAccount(email: string, password: string): Promise<AuthTokenResponse> {
  return apiFetch<AuthTokenResponse>("/api/v1/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
}

export async function logoutAccount(refreshToken: string | null): Promise<void> {
  if (!refreshToken) return;
  try {
    await apiFetch<void>("/api/v1/auth/logout", {
      method: "POST",
      body: JSON.stringify({ refresh_token: refreshToken }),
      skipAuthRefresh: true,
    });
  } catch {
    // Best-effort revocation; local tokens are still cleared
  }
}

export function fetchMe(): Promise<UserInfo> {
  return apiFetch<UserInfo>("/api/v1/me", { auth: true });
}

// --- Problems ---

export function fetchProblems(signal?: AbortSignal): Promise<ProblemSummary[]> {
  return apiFetch<ProblemSummary[]>("/api/v1/problems", { signal });
}

export function fetchProblemDetail(slug: string, signal?: AbortSignal): Promise<ProblemDetail> {
  return apiFetch<ProblemDetail>(`/api/v1/problems/${encodeURIComponent(slug)}`, { signal });
}

// --- Submissions ---

export function createSubmission(payload: CreateSubmissionRequest): Promise<CreateSubmissionResponse> {
  return apiFetch<CreateSubmissionResponse>("/api/v1/submissions", {
    method: "POST",
    auth: true,
    body: JSON.stringify(payload),
  });
}

export interface SubmissionQueryParams {
  problem_id?: string;
  status?: SubmissionStatus;
  verdict?: Verdict;
  limit?: number;
  offset?: number;
}

export function fetchSubmissions(
  params: SubmissionQueryParams = {},
  signal?: AbortSignal
): Promise<SubmissionListResponse> {
  const query = new URLSearchParams();
  if (params.problem_id) query.set("problem_id", params.problem_id);
  if (params.status) query.set("status", params.status);
  if (params.verdict) query.set("verdict", params.verdict);
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  const qs = query.toString();
  return apiFetch<SubmissionListResponse>(`/api/v1/submissions${qs ? `?${qs}` : ""}`, {
    auth: true,
    signal,
  });
}

export function fetchSubmissionDetail(
  submissionId: string,
  signal?: AbortSignal
): Promise<SubmissionDetail> {
  return apiFetch<SubmissionDetail>(`/api/v1/submissions/${encodeURIComponent(submissionId)}`, {
    auth: true,
    signal,
  });
}

export function fetchSubmissionAttempts(
  submissionId: string,
  signal?: AbortSignal
): Promise<SubmissionAttempt[]> {
  return apiFetch<SubmissionAttempt[]>(
    `/api/v1/submissions/${encodeURIComponent(submissionId)}/attempts`,
    { auth: true, signal }
  );
}

export function cancelSubmission(submissionId: string): Promise<CancelSubmissionResponse> {
  return apiFetch<CancelSubmissionResponse>(
    `/api/v1/submissions/${encodeURIComponent(submissionId)}/cancel`,
    { method: "POST", auth: true }
  );
}

// --- Fetch-based SSE stream (Authorization header; NEVER puts JWT in query string) ---

export interface StreamHandlers {
  onStatus: (event: SubmissionStatusEvent) => void;
  onError?: (err: unknown) => void;
  onClose?: () => void;
}

export async function streamSubmissionEvents(
  submissionId: string,
  signal: AbortSignal,
  handlers: StreamHandlers
): Promise<void> {
  const url = `${API_BASE_URL}/api/v1/submissions/${encodeURIComponent(submissionId)}/events`;
  const openStream = async (token: string | null): Promise<Response> => {
    const headers = new Headers({ Accept: "text/event-stream" });
    if (token) headers.set("Authorization", `Bearer ${token}`);
    return fetch(url, { method: "GET", headers, signal });
  };

  try {
    let token = accessTokenMemory;
    if (!token && getStoredRefreshToken()) {
      token = await refreshAccessToken();
    }
    let response = await openStream(token);
    if (response.status === 401 && getStoredRefreshToken()) {
      const refreshed = await refreshAccessToken();
      if (refreshed) {
        response = await openStream(refreshed);
      }
    }

    if (!response.ok || !response.body) {
      throw await buildApiError(response);
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    const dispatchBlock = (block: string) => {
      let eventType = "message";
      const dataLines: string[] = [];
      for (const rawLine of block.split(/\r?\n/)) {
        if (!rawLine || rawLine.startsWith(":")) continue;
        const colonIdx = rawLine.indexOf(":");
        if (colonIdx === -1) continue;
        const field = rawLine.slice(0, colonIdx);
        let value = rawLine.slice(colonIdx + 1);
        if (value.startsWith(" ")) value = value.slice(1);
        if (field === "event") eventType = value;
        else if (field === "data") dataLines.push(value);
      }
      if (dataLines.length === 0) return;
      if (eventType === "status" || eventType === "message") {
        try {
          const parsed = JSON.parse(dataLines.join("\n")) as SubmissionStatusEvent;
          handlers.onStatus(parsed);
        } catch {
          // Ignore malformed event payload
        }
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let boundary = buffer.search(/\r?\n\r?\n/);
      while (boundary !== -1) {
        const block = buffer.slice(0, boundary);
        const matchLen = buffer.slice(boundary).startsWith("\r\n\r\n") ? 4 : 2;
        buffer = buffer.slice(boundary + matchLen);
        dispatchBlock(block);
        boundary = buffer.search(/\r?\n\r?\n/);
      }
    }
    buffer += decoder.decode();
    let finalBoundary = buffer.search(/\r?\n\r?\n/);
    while (finalBoundary !== -1) {
      const block = buffer.slice(0, finalBoundary);
      const matchLen = buffer.slice(finalBoundary).startsWith("\r\n\r\n") ? 4 : 2;
      buffer = buffer.slice(finalBoundary + matchLen);
      dispatchBlock(block);
      finalBoundary = buffer.search(/\r?\n\r?\n/);
    }
    if (buffer.trim()) {
      dispatchBlock(buffer);
    }
  } catch (err) {
    if (signal.aborted) return;
    if (handlers.onError) handlers.onError(err);
  } finally {
    if (!signal.aborted && handlers.onClose) handlers.onClose();
  }
}

// --- System / Health ---

export function fetchSystemOverview(signal?: AbortSignal): Promise<SystemOverview> {
  return apiFetch<SystemOverview>("/api/v1/system/overview", { signal });
}

export function fetchHealthz(signal?: AbortSignal): Promise<HealthResponse> {
  return apiFetch<HealthResponse>("/healthz", { signal });
}

export async function fetchReadyz(signal?: AbortSignal): Promise<{
  ok: boolean;
  data: ReadyzResponse | null;
  status: number;
}> {
  try {
    const res = await fetch(`${API_BASE_URL}/readyz`, { signal });
    const data = (await res.json()) as ReadyzResponse;
    return { ok: res.ok, data, status: res.status };
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    return { ok: false, data: null, status: 0 };
  }
}
