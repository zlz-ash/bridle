// Mirror of backend Pydantic schemas.

export type NodeStatus =
  | 'pending'
  | 'ready'
  | 'running'
  | 'blocked'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'archived'
  | 'proposed'
  | 'ratified'
  | 'mapping'
  | 'executing'
  | 'verifying'
  | 'drifted';

export interface NodeTestDetail {
  command: string;
  purpose: string;
}

export interface NodeRead {
  id: string;
  plan_id: string;
  plan_node_id: string;
  title: string;
  goal: string;
  node_type: string | null;
  order: number;
  depends_on: string[];
  files: string[];
  tests: string[];
  test_details: NodeTestDetail[];
  test_count: number;
  metrics: Record<string, unknown>;
  constraints: Record<string, unknown>;
  review_checks: string[];
  expected_outputs: Record<string, unknown>;
  interfaces: Record<string, unknown>;
  read_set: string[];
  write_set: string[];
  readonly_context: string[];
  conflict_contributions: unknown[];
  status: NodeStatus;
  created_at: string;
  updated_at: string;
}

export interface ChatMessage {
  id: string;
  session_id: string;
  role: 'user' | 'assistant' | 'system' | 'tool';
  content: string;
  tool_calls: unknown[] | null;
  tool_result: Record<string, unknown> | null;
  created_at: string;
}

export type MapScanStatus =
  | 'not_scanned'
  | 'scanning_structure'
  | 'structure_ready'
  | 'semantic_scanning'
  | 'needs_arbitration'
  | 'ready'
  | 'failed'
  | 'stale';

export type MapScanJobStatus =
  | 'queued'
  | 'running'
  | 'cancelling'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'interrupted';

export interface MapScanJob {
  job_id: string;
  project_id: string;
  status: MapScanJobStatus;
  phase: string;
  attempt: number;
  retry_of_job_id: string | null;
  cancel_requested_at: string | null;
  progress: Record<string, unknown>;
  scan_status: MapScanStatus;
  entity_count: number;
  error_code: string | null;
  recovery_reason: string | null;
  retryable: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string;
}

export interface ProjectRead {
  id: string;
  path: string;
  name: string;
  available: boolean;
  scan_status: MapScanStatus;
  can_chat: boolean;
  can_edit_plan: boolean;
  readiness_reason: string | null;
  last_opened_at: string;
}

export interface ProjectSession {
  id: string;
  project_id: string;
  project_path: string;
  title: string;
  role: 'planning' | 'executing' | 'mapping' | 'sidecar';
  status: string;
  available: boolean;
  readonly_reason: string | null;
  created_at: string;
  updated_at: string;
}

export type TurnStatus =
  | 'queued'
  | 'running'
  | 'retrying'
  | 'waiting_child'
  | 'completed'
  | 'blocked'
  | 'failed'
  | 'interrupted'
  | 'cancelled';

export const TERMINAL_TURN_STATUSES: ReadonlySet<TurnStatus> = new Set([
  'completed',
  'blocked',
  'failed',
  'interrupted',
  'cancelled',
]);

export interface TurnSubmit {
  content: string;
  node_id?: string;
  idempotency_key: string;
}

/** Stable public snapshot; execution context and provider payloads never enter the browser. */
export interface Turn {
  turn_id: string;
  session_id: string;
  project_id: string;
  user_message_id: string;
  status: TurnStatus;
  attempt: number;
  version: number;
  snapshot_hash: string;
  role: ProjectSession['role'];
  node_id: string | null;
  candidate_id: string | null;
  map_revision: string | null;
  provider_request_state: string;
  result_message_id: string | null;
  error_code: string | null;
  error_summary: string | null;
  retryable: boolean;
  cancel_requested_at: string | null;
  queued_at: string;
  started_at: string | null;
  provider_started_at: string | null;
  waiting_child_at: string | null;
  finished_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface PlanMapNode {
  id: string;
  parent_id: string | null;
  order: number;
  status: NodeStatus;
  node_type: string;
  title: string;
  goal: string;
  depends_on: string[];
  [key: string]: unknown;
}

export interface PlanMapOverview {
  project_id: string;
  scan_status: MapScanStatus;
  can_chat: boolean;
  can_edit_plan: boolean;
  readiness_reason: string | null;
  plan_node_count: number;
  code_entity_count: number;
  roots: PlanMapNode[];
  change_seq: number;
}

export interface PlanMapPage {
  items: PlanMapNode[];
  next_cursor: string | null;
}

export interface PlanMapChanges {
  items: Array<{
    change_seq: number;
    entity_type: string;
    entity_id: string;
    operation: string;
    payload: Record<string, unknown>;
    created_at: string;
  }>;
  last_seq: number;
}

export interface CodeEntity {
  id: string;
  path: string;
  kind: string;
  name: string;
  parent_id: string | null;
  payload: Record<string, unknown>;
}

export interface CodeEntityPage {
  items: CodeEntity[];
  next_cursor: string | null;
  has_more?: boolean;
}

export interface PathSlice {
  path: string;
  entities: CodeEntity[];
  relations: CodeRelation[];
  blind_spots: BlindSpot[];
}

export interface CodeRelation {
  source_id: string;
  target_id: string;
  kind: string;
  payload: Record<string, unknown>;
}

export interface CodeRelationPage {
  items: CodeRelation[];
  next_cursor: string | null;
  has_more?: boolean;
}

export interface SemanticAnnotation {
  id: string;
  source_id: string;
  summary: string;
  evidence: Record<string, unknown>;
  model: string;
  confidence: number;
  file_hash: string;
  status: 'active' | 'pending' | 'rejected' | 'stale';
}

export interface SemanticAnnotationPage {
  items: SemanticAnnotation[];
  next_cursor: string | null;
  has_more?: boolean;
}

export interface BlindSpot {
  id: string;
  kind: string;
  file_path: string | null;
  range: Record<string, unknown>;
  detail: Record<string, unknown>;
  source: string;
  status: string;
}

export interface BlindSpotPage {
  items: BlindSpot[];
  truncated: boolean;
}

export interface BoundaryConflict {
  path_a: string;
  path_b: string;
  module_a: string;
  module_b: string;
  weight: number;
  reason: string;
}

export interface BoundaryOverview {
  items: BoundaryConflict[];
  debt_nodes: string[];
}

export interface ModuleCandidateFile {
  file_path: string;
  role: string;
  file_hash: string;
  evidence: Record<string, unknown>;
}

export interface ModuleCandidate {
  id: string;
  run_id: string;
  module_id: string;
  name: string;
  status: 'candidate' | 'confirmed' | 'rejected' | 'stale';
  confidence: number;
  evidence_id: string;
  metrics: Record<string, unknown>;
  file_fingerprint: string;
  is_execution_boundary: boolean;
  created_at: string;
  confirmed_at: string | null;
  files?: ModuleCandidateFile[];
  source?: 'static' | 'ai';
  member_entity_ids?: string[];
}

export interface ModuleEdge {
  id: string;
  run_id?: string;
  source_candidate_id: string;
  target_candidate_id: string;
  source_module?: string;
  target_module?: string;
  kind: string;
  weight: number;
  evidence?: Record<string, unknown>;
}

export interface ModuleCandidatePage {
  items: ModuleCandidate[];
  edges?: ModuleEdge[];
}

export interface ModuleInterfaceCandidate {
  id: string;
  run_id: string;
  from_module: string;
  to_module: string;
  from_candidate_id: string;
  to_candidate_id: string;
  symbol: string;
  signature: Record<string, unknown>;
  evidence: Record<string, unknown>;
  contract_file_path: string;
  contract_hash: string;
  confidence: number;
  status: 'candidate' | 'confirmed' | 'rejected' | 'stale';
  created_at: string;
  confirmed_at: string | null;
}

export interface ModuleInterfaceCandidatePage {
  items: ModuleInterfaceCandidate[];
}

export interface InterfaceContractArtifact {
  id: string;
  interface_candidate_id: string;
  file_path: string;
  file_hash: string;
  status: 'generated' | 'confirmed' | 'rejected' | 'stale';
  payload: Record<string, unknown>;
  created_at: string;
}

export interface InterfaceContractArtifactPage {
  items: InterfaceContractArtifact[];
}

export interface MapArbitrationItem {
  id: string;
  objection_type: string;
  status: 'pending' | 'resolved' | 'superseded';
  related_node_ids: string[];
  evidence: Record<string, unknown>;
  suggested_resolution: Record<string, unknown>;
  created_at: string;
  resolved_at: string | null;
}

export interface MapArbitrationPage {
  items: MapArbitrationItem[];
}

export interface MapArbitrationResolution {
  id: string;
  status: 'resolved';
  decision: 'accepted' | 'rejected' | 'manual';
  result_id: string;
}
