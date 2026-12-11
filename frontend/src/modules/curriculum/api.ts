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
  return api.post<Outline>(`/curriculum/topics/${encodeURIComponent(topicId)}/generate`);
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
