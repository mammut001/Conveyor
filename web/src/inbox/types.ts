export type RoutineHook = {
  hook_id: string;
  created_at: string;
  last_fired_at?: string | null;
  fire_count: number;
};

export type Routine = {
  id: number;
  name: string;
  schedule: string;
  schedule_cron?: string;
  prompt: string;
  deliver: string[];
  enabled: boolean;
  created_at: string;
  updated_at: string;
  last_run_at?: string | null;
  next_run_at?: string | null;
  last_run_status?: string | null;
  consecutive_failures?: number;
  hook?: RoutineHook | null;
  agent_id?: string | null;
};

export type Reminder = {
  id: number;
  text: string;
  due_at: string;
  channel?: string;
};

export type InboxItem = {
  id: number;
  routine_id: number;
  routine_name: string;
  started_at: string;
  finished_at: string;
  status: string;
  output: string;
  approval_id?: string | null;
  delivery?: Record<string, string>;
  read_at?: string | null;
  trigger?: string;
  approval?: {
    id: string;
    status: string;
    expires_at?: string;
  } | null;
};

export type CreatedHookInfo = {
  routineId: number;
  routineName: string;
  hook_id: string;
  secret: string;
  path: string;
};

export type ConfirmHookAction = {
  routineId: number;
  action: 'rotate' | 'delete';
};

export type Tone = 'success' | 'danger' | 'warning' | 'muted';
