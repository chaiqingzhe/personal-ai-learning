/**
 * 题库选题 → 会话的「选题原因 + 材料定位」（B3 验收 3）。
 *
 * 原则：材料定位只写 ``source_ref`` 里**真实存在**的字段（教材 / 章节 / 单元 / 页码），
 * 缺哪项就不写哪项。宁可少写一句，也不在前端编一个看起来像证据的位置。
 */
import type { Question } from '../../kernel/api/types';
import type { CreateSessionOptions, SessionMaterial } from './api';
import { stemPreview } from './labels';

function refText(ref: Record<string, unknown>, key: string): string {
  const value = ref[key];
  return typeof value === 'string' ? value.trim() : '';
}

/** 材料定位：教材名 + 章节/单元/页码（有的才写）。 */
export function materialFor(question: Question): SessionMaterial {
  const ref: Record<string, unknown> = question.source_ref ?? {};
  const locatorParts: string[] = [];
  const chapter = refText(ref, 'chapter');
  const unit = refText(ref, 'unit');
  if (chapter) locatorParts.push(chapter);
  if (unit) locatorParts.push(unit);
  const page = ref['page'];
  if (typeof page === 'string' || typeof page === 'number') {
    const pageText = String(page).trim();
    if (pageText) locatorParts.push(`第 ${pageText} 页`);
  }

  const title = question.source.trim() || stemPreview(question.stem);
  return {
    title,
    locator: locatorParts.length > 0 ? locatorParts.join(' · ') : null,
  };
}

/** 选题原因：如实说明「用户在题库里主动选的」，并带上学科与难度。 */
export function selectionReasonFor(question: Question): string {
  const difficulty = question.difficulty === null ? '未标注' : String(question.difficulty);
  return `你在题库里主动选的这道题（${question.subject} · 难度 ${difficulty}）`;
}

export function sessionContextFor(question: Question): CreateSessionOptions {
  return {
    selectionReason: selectionReasonFor(question),
    material: materialFor(question),
  };
}