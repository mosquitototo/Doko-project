import { api } from "./client";
import { ensureCsrf } from "./auth";

export type ChatSession = {
  id: string;
  title: string;
  surface: "dedicated" | "contextual";
  page_type?: string;
  object_id?: string;
  customer_id?: string;
  client_tab_id: string;
  created_at: string;
  updated_at: string;
  messages?: ChatMessage[];
  older_cursor?: string | null;
  active_run?: ChatRun | null;
};

export type ChatMessage = {
  id: string;
  role: "user" | "assistant" | "system";
  content: string;
  metadata?: Record<string, unknown>;
  created_at: string;
};

export function orderChatMessages(messages: ChatMessage[]): ChatMessage[] {
  const userRequestIds = new Set(
    messages
      .filter((message) => message.role === "user")
      .map((message) => String(message.metadata?.request_id || ""))
      .filter(Boolean)
  );
  const responsesByRequest = new Map<string, ChatMessage[]>();
  const pairedMessageIds = new Set<string>();

  for (const message of messages) {
    if (message.role !== "assistant") continue;
    const requestId = String(message.metadata?.request_id || "");
    if (!requestId || !userRequestIds.has(requestId)) continue;
    responsesByRequest.set(requestId, [
      ...(responsesByRequest.get(requestId) || []),
      message,
    ]);
    pairedMessageIds.add(message.id);
  }

  const ordered: ChatMessage[] = [];
  for (const message of messages) {
    if (pairedMessageIds.has(message.id)) continue;
    ordered.push(message);
    if (message.role !== "user") continue;
    const requestId = String(message.metadata?.request_id || "");
    ordered.push(...(responsesByRequest.get(requestId) || []));
    responsesByRequest.delete(requestId);
  }

  return ordered;
}

export function withChatResponse(messages: ChatMessage[], run: ChatRun | null): ChatMessage[] {
  if (run?.status !== "completed" || !run.response_text || messages.some(message =>
    message.role === "assistant" && message.metadata?.run_id === run.id &&
    message.metadata.message_kind !== "cancel_progress"
  )) return messages;
  return [...messages, {
    id: `run-${run.id}`,
    role: "assistant",
    content: run.response_text,
    created_at: run.completed_at || run.created_at || new Date().toISOString(),
    metadata: { run_id: run.id, request_id: run.request_id },
  }];
}

export type ChatDraft = {
  id: string;
  target_type: "case_comment" | "alert_comment" | "hunt_note";
  target_id: string;
  content: string;
  is_posted: boolean;
  posted_at?: string | null;
  created_at?: string;
};

export type ChatAction = {
  code: string;
  name: string;
  description: string;
  chat_command: string;
  command_help: string;
  entity_type: string;
  target_kind: string;
  soar_provider_name?: string;
  default_variables: Record<string, unknown>;
  allowed_variables_schema: Record<string, unknown>;
  prompt_overrides_schema: Record<string, unknown>;
};

export type ChatProgressStep = {
  label: string;
  updated_at?: string;
};

export type ChatRunProgress = {
  label?: string;
  preview?: string;
  updated_at?: string;
  steps?: ChatProgressStep[];
};

export type ChatActionRun = {
  id: string;
  status:
    | "queued"
    | "running"
    | "completed"
    | "failed"
    | "cancelled";
  template_name: string;
  template_code: string;
  remote_run_id: string;
  remote_status: string;
  error_message: string;
  started_at?: string | null;
  completed_at?: string | null;
  created_at: string;
  updated_at: string;
};


export type ChatRun = {
  id: string;
  request_id: string;
  client_tab_id: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled";
  prompt: string;
  response_text: string;
  error_message: string;
  selected_template_code?: string;
  selected_command?: string;
  progress?: ChatRunProgress;
  provider_execution?: {
    ui_progress?: Omit<ChatRunProgress, "steps">;
    ui_progress_history?: ChatProgressStep[];
  };
  cancel_requested?: boolean;
  cancel_requested_at?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  created_at: string;
  updated_at: string;
  drafts?: ChatDraft[];
  actions?: ChatActionRun[];
};

type Paginated<T> = {
  count: number;
  next: string | null;
  previous: string | null;
  results: T[];
};

function unwrapList<T>(data: unknown): T[] {
  if (Array.isArray(data)) return data as T[];
  if (
    data &&
    typeof data === "object" &&
    "results" in data &&
    Array.isArray((data as Paginated<T>).results)
  ) {
    return (data as Paginated<T>).results;
  }
  return [];
}

export async function getDrawerSession(clientTabId: string): Promise<ChatSession> {
  const { data } = await api.get("/api/chat/sessions", {
    params: { surface: "contextual", client_tab_id: clientTabId },
  });
  const existing = unwrapList<ChatSession>(data).find(item =>
    item.surface === "contextual" && item.client_tab_id === clientTabId &&
    item.page_type === "global" && !item.object_id && !item.customer_id
  );
  return existing ?? createChatSession({
    title: "Assistant", surface: "contextual", page_type: "global", client_tab_id: clientTabId,
  });
}

export async function listDedicatedChatSessions(offset = 0): Promise<{ results: ChatSession[]; next_offset: number | null }> {
  const { data } = await api.get("/api/chat/sessions", { params: { surface: "dedicated", offset } });
  return data;
}

export async function fetchChatSession(sessionId: string, before?: string): Promise<ChatSession> {
  const { data } = await api.get(`/api/chat/sessions/${sessionId}`, { params: before ? { before } : undefined });
  return data;
}

export async function deleteChatSession(sessionId: string): Promise<void> {
  const csrfToken = await ensureCsrf();
  await api.delete(`/api/chat/sessions/${sessionId}`, { headers: { "X-CSRFToken": csrfToken } });
}

export async function renameChatSession(sessionId: string, title: string): Promise<Pick<ChatSession, "id" | "title">> {
  const csrfToken = await ensureCsrf();
  const { data } = await api.patch(`/api/chat/sessions/${sessionId}`, { title }, { headers: { "X-CSRFToken": csrfToken } });
  return data;
}

export async function createChatSession(payload: {
  title?: string;
  surface: "dedicated" | "contextual";
  page_type?: string;
  object_id?: string;
  customer_id?: string;
  client_tab_id: string;
}): Promise<ChatSession> {
  const csrfToken = await ensureCsrf();
  const { data } = await api.post("/api/chat/sessions", payload, {
    headers: {
      "X-CSRFToken": csrfToken,
    },
  });
  return data;
}

export async function createChatRun(sessionId: string, payload: {
  client_tab_id: string;
  request_id: string;
  message: string;
  page_type?: string;
  object_id?: string;
  current_tab?: string;
  inclusions?: string[];
  customer_id?: string;
  template_code?: string;
  chat_command?: string;
  variables?: Record<string, unknown>;
}): Promise<ChatRun> {
  const csrfToken = await ensureCsrf();
  const { data } = await api.post(`/api/chat/sessions/${sessionId}/runs`, payload, {
    headers: {
      "X-CSRFToken": csrfToken,
    },
  });
  return data;
}

export async function fetchChatRun(runId: string, signal?: AbortSignal): Promise<ChatRun> {
  const { data } = await api.get(`/api/chat/runs/${runId}`, { signal, timeout: 15000 });
  return data;
}

export async function generateDraft(runId: string, payload: {
  target_type: "case_comment" | "alert_comment" | "hunt_note";
  target_id: string;
}): Promise<ChatDraft> {
  const csrfToken = await ensureCsrf();
  const { data } = await api.post(`/api/chat/runs/${runId}/drafts`, payload, {
    headers: {
      "X-CSRFToken": csrfToken,
    },
  });
  return data;
}

export async function postDraft(draftId: string): Promise<void> {
  const csrfToken = await ensureCsrf();
  await api.post(
    `/api/chat/drafts/${draftId}/post`,
    {},
    {
      headers: {
        "X-CSRFToken": csrfToken,
      },
    }
  );
}

export async function clearChatSession(
  sessionId: string
): Promise<ChatSession> {
  const csrfToken = await ensureCsrf();

  const { data } = await api.post(
    `/api/chat/sessions/${sessionId}/clear`,
    {},
    {
      headers: {
        "X-CSRFToken": csrfToken,
      },
    }
  );

  return data;
}

export async function archiveChatSession(sessionId: string): Promise<void> {
  const csrfToken = await ensureCsrf();
  await api.post(
    `/api/chat/sessions/${sessionId}/archive/`,
    {},
    {
      headers: {
        "X-CSRFToken": csrfToken,
      },
    }
  );
}

export async function listChatActions(params?: {
  page_type?: string;
  object_id?: string;
  customer_id?: string;
}): Promise<ChatAction[]> {
  const { data } = await api.get("/api/chat/actions", { params });
  return unwrapList<ChatAction>(data);
}

export async function cancelChatRun(runId: string): Promise<ChatRun> {
  const csrfToken = await ensureCsrf();
  const { data } = await api.post(
    `/api/chat/runs/${runId}/cancel`,
    {},
    {
      headers: {
        "X-CSRFToken": csrfToken,
      },
    }
  );
  return data;
}
