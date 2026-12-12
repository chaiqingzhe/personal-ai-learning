/** curriculum 模块的数据获取。只依赖 kernel，不 import 其他 feature 模块。 */
import { api } from '../../kernel/api/client';

export interface CurriculumTopic {
  id: string;
  title: string;
  stage_tag: string;
  subject: string;
  goal: string | null;
  status: 'draft' | 'generating' | 'ready' | 'failed';
  error: string | null;
  graph_version: number;
  created_at: string;
}

export interface TopicList {
  items: CurriculumTopic[];
  total: number;
}

export interface OutlineNode {
  code: string;
  name: string;
  summary: string;
  difficulty: number;
  prereqs: string[];
}

export interface Outline {
  topic_id: string;
  version: number;
  title: string;
  nodes: OutlineNode[];
  model: string | null;
  prompt_version: string;
  created_at: string;
}

export interface MaterializeResult {
  topic_id: string;
  nodes_written: number;
  edges_written: number;
  graph_version: number;
}

export interface PathNode {
  code: string;
  name: string;
  difficulty: number;
  depth: number;
  /** 该节点在知识图谱里的 id；null = 这门课还没写入图谱。 */
  knowledge_point_id: string | null;
  /** 读时派生的掌握度，仅用于展示。 */
  mastery_level: string | null;
  mastery_prob: number | null;
  /** 服务端权威判定，前端不重算。 */
  mastered: boolean;
  /** 已审核的配套题数；0 = 这一节缺题，页面必须给出口而不是死路。 */
  question_count: number;
}

/** 掌握度来源：states=读到本人状态；unmapped=未写入图谱；unavailable=服务缺失。 */
export type MasterySource = 'states' | 'unmapped' | 'unavailable';

export interface StudyPath {
  topic_id: string;
  ordered_codes: string[];
  nodes: PathNode[];
  total: number;
  /** 本轮应从哪个节点开始；null 仅当全部已掌握。 */
  start_code: string | null;
  mastery_source: MasterySource;
}

export interface CreateTopicPayload {
  title: string;
  stage_tag: string;
  subject: string;
  goal?: string | null;
}

export function listTopics(): Promise<TopicList> {
  return api.get<TopicList>('/curriculum/topics');
}

export function createTopic(payload: CreateTopicPayload): Promise<CurriculumTopic> {
  return api.post<CurriculumTopic>('/curriculum/topics', payload);
}

export function generateOutline(topicId: string): Promise<Outline> {
  // 大纲是一次真模型调用（实测 30–40s），默认 20s 会被前端主动 abort，
  // 用户只看到「请求超时」。给足 90s，并保持与后端网关超时一致。
  return api.post<Outline>(
    `/curriculum/topics/${encodeURIComponent(topicId)}/generate`,
    undefined,
    { timeoutMs: 90_000 },
  );
}

export function materializeTopic(topicId: string): Promise<MaterializeResult> {
  return api.post<MaterializeResult>(
    `/curriculum/topics/${encodeURIComponent(topicId)}/materialize`,
  );
}

export function fetchStudyPath(topicId: string, target?: string): Promise<StudyPath> {
  return api.get<StudyPath>(`/curriculum/topics/${encodeURIComponent(topicId)}/path`, {
    query: target ? { target } : undefined,
  });
}


/** ``CourseNextResume``：本人上次在这个主题里学的节点（持久化会话推出）。 */
export interface CourseNextResume {
  code: string;
  name: string;
  position: number;
  session_id: string;
  last_active_at: string | null;
}

export interface CourseNextSource {
  chunk_id: string;
  locator: string | null;
  page: number | null;
  bbox: number[] | null;
  precision: string;
  source_version: string | null;
  title: string | null;
  /** Z7：只读材料页地址（/library/search?chunk=…）。 */
  href: string | null;
}

export interface CourseNext {
  topic_id: string;
  graph_version: number;
  next_node: {
    node_id: string | null;
    code: string;
    name: string;
    summary: string | null;
    difficulty: number;
    position: number;
  } | null;
  reason: string;
  sources: CourseNextSource[];
  content_gap: boolean;
  content_gap_reason: string | null;
  progress: { completed: number; total: number; current: string | null; percent: number; resumed: boolean };
  resume: CourseNextResume | null;
  style: string | null;
}

/** 「下一节学什么 + 上次学到哪」：课程页顶部的继续入口与材料定位都用它。 */
export function fetchCourseNext(topicId: string): Promise<CourseNext> {
  return api.get<CourseNext>(`/curriculum/topics/${encodeURIComponent(topicId)}/next`);
}
