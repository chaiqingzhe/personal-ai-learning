import type { ReactElement } from 'react';
import { Link, useParams } from 'react-router-dom';

import { useAsyncData } from '../../kernel/hooks/useAsyncData';
import { knowledgeLabel, useKnowledgeNames } from '../../kernel/hooks/useKnowledgeNames';
import { ErrorState } from '../../kernel/ui/ErrorState';
import { LoadingBlock } from '../../kernel/ui/Loading';
import { MathText } from '../../kernel/ui/MathText';
import { getQuestion } from './api';
import QuestionAssets from './QuestionAssets';
import {
  answerKeyLabel,
  difficultyMeta,
  formatAnswer,
  formatSolutionSteps,
  gradeTone,
  normalizeOptions,
  questionTypeLabel,
  scopeLabel,
} from './format';
import './questions.css';

export default function QuestionDetailPage(): ReactElement {
  const { questionId } = useParams<{ questionId: string }>();
  const questionState = useAsyncData(
    () =>
      questionId
        ? getQuestion(questionId)
        : Promise.reject(new Error('缺少 questionId 路由参数')),
    [questionId],
    { enabled: Boolean(questionId) },
  );
  const { names } = useKnowledgeNames(Boolean(questionId));

  const question = questionState.data;

  if (questionState.loading) {
    return (
      <div className="page page--narrow">
        <LoadingBlock label="加载题目详情…" />
      </div>
    );
  }

  if (questionState.error || question === null) {
    return (
      <div className="page page--narrow">
        <Link to="/questions" className="btn btn--ghost btn--sm">
          ← 返回题库
        </Link>
        <ErrorState
          error={questionState.error}
          title="题目详情加载失败"
          onRetry={questionState.reload}
          hint="404 通常意味着该题不在当前 space / 学段范围内（后端按可见性过滤）。"
        />
      </div>
    );
  }

  const options = normalizeOptions(question.options);
  const answers = formatAnswer(question.answer);
  const steps = formatSolutionSteps(question.solution_steps);
  const difficulty = difficultyMeta(question.difficulty);

  return (
    <div className="page page--narrow">
      <div className="row row--between">
        <Link to="/questions" className="btn btn--ghost btn--sm">
          ← 返回题库
        </Link>
        <Link
          to={`/practice?questionId=${encodeURIComponent(question.question_id)}`}
          className="btn btn--primary btn--sm"
        >
          去练习这道题
        </Link>
      </div>

      <article className="card q-detail">
        <div className="row">
          <span className="badge badge--outline">{scopeLabel(question.scope)}</span>
          <span className="badge badge--violet">{questionTypeLabel(question.question_type)}</span>
          <span className={`badge badge--${gradeTone(question.quality_grade)}`}>
            质量 {question.quality_grade}
          </span>
          {difficulty ? (
            <span className={`badge badge--${difficulty.tone}`}>{difficulty.label}</span>
          ) : null}
          <span className="badge badge--outline">v{question.version}</span>
        </div>

        <h1 className="q-detail__stem">
          <MathText text={question.stem} />
        </h1>

        {/* 题干配图：独立请求（一次），无资产时组件返回 null，不占位。 */}
        <QuestionAssets questionId={question.question_id} />

        {options.length > 0 ? (
          <ul className="q-options">
            {options.map((option) => (
              <li key={option.key} className="q-option">
                <span className="q-option__key">{option.key}</span>
                <MathText className="q-option__label" text={option.label} />
              </li>
            ))}
          </ul>
        ) : null}

        <dl className="q-meta">
          <div>
            <dt>学段</dt>
            <dd>{question.stage_tag}</dd>
          </div>
          <div>
            <dt>学科</dt>
            <dd>{question.subject}</dd>
          </div>
          <div>
            <dt>状态</dt>
            <dd>{question.status}</dd>
          </div>
          <div>
            <dt>来源</dt>
            <dd>{question.source}</dd>
          </div>
        </dl>

        {question.knowledge_point_ids.length > 0 ? (
          <div className="q-kp">
            <span className="muted">知识点</span>
            <ul className="q-kp__list">
              {question.knowledge_point_ids.map((id) => (
                <li key={id}>
                  <span className="badge badge--sky">
                    {knowledgeLabel(names, id)}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {/* B4-D1：学员请求走 student 投影，answer/solution_steps 被擦空；
            空答案时整块折叠区不渲染，避免用标题把「有标准答案」暗示出来。 */}
        {answers.length > 0 ? (
          <details className="fold">
            <summary className="fold__summary">
              标准答案
              <span className="muted">（默认折叠；先自己想一想）</span>
            </summary>
            <div className="fold__body">
              <dl className="q-meta">
                {answers.map((entry) => (
                  <div key={entry.key}>
                    <dt>{answerKeyLabel(entry.key)}</dt>
                    <dd className="mono">
                      <MathText text={entry.value} />
                    </dd>
                  </div>
                ))}
              </dl>
            </div>
          </details>
        ) : null}

        {steps.length > 0 ? (
          <details className="fold">
            <summary className="fold__summary">
              解析步骤
              <span className="muted">（{steps.length} 步）</span>
            </summary>
            <div className="fold__body">
              <ol className="q-steps">
                {steps.map((step, index) => (
                  <li key={index}>
                    <MathText text={step} />
                  </li>
                ))}
              </ol>
            </div>
          </details>
        ) : null}

        <p className="q-id mono">question_id: {question.question_id}</p>
      </article>
    </div>
  );
}