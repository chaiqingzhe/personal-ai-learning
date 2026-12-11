"""HTTP routes; mounted automatically at ``/api/v1/curriculum``.

Identity/space always come from :class:`RequestContext` (middleware), never
from request bodies. All paths are relative; the registry adds the prefix.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import ServiceNotFound
from app.kernel.http.security import space_guard
from app.modules.curriculum.schemas import (
    CourseNextResponse,
    MaterializeResponse,
    OutlineResponse,
    PathResponse,
    TopicCreateRequest,
    TopicListResponse,
    TopicResponse,
)
from app.modules.curriculum.service import CurriculumService

router = APIRouter()


def get_curriculum_service(request: Request) -> CurriculumService:
    """Resolve the module singleton registered during ``startup``."""

    module_ctx = request.app.state.ctx.with_module("curriculum")
    service = module_ctx.get_service(CurriculumService)
    if not isinstance(service, CurriculumService):
        raise ServiceNotFound(message="curriculum 服务实现未注册")
    return service


@router.post("/topics", response_model=TopicResponse, status_code=status.HTTP_201_CREATED)
async def create_topic(
    payload: TopicCreateRequest,
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> TopicResponse:
    """Register a learning goal; no model call happens yet."""

    return await service.create_topic(ctx, payload)


@router.get("/topics", response_model=TopicListResponse)
async def list_topics(
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> TopicListResponse:
    return await service.list_topics(ctx)


@router.get("/topics/{topic_id}", response_model=TopicResponse)
async def get_topic(
    topic_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> TopicResponse:
    return await service.get_topic(ctx, topic_id)


@router.delete("/topics/{topic_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_topic(
    topic_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> Response:
    await service.delete_topic(ctx, topic_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/topics/{topic_id}/generate", response_model=OutlineResponse)
async def generate_outline(
    topic_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> OutlineResponse:
    """Ask the model for an outline and validate it before storing."""

    return await service.generate_outline(ctx, topic_id)


@router.post("/topics/{topic_id}/materialize", response_model=MaterializeResponse)
async def materialize(
    topic_id: UUID,
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> MaterializeResponse:
    """Write the outline into the shared knowledge graph."""

    return await service.materialize(ctx, topic_id)


@router.get("/topics/{topic_id}/path", response_model=PathResponse)
async def learning_path(
    topic_id: UUID,
    target: str | None = Query(
        default=None,
        description="逗号分隔的目标 code；省略则覆盖全部节点",
    ),
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> PathResponse:
    """Return the from-scratch study order for this topic."""

    targets = [item.strip() for item in target.split(",") if item.strip()] if target else None
    return await service.learning_path(ctx, topic_id, targets)


@router.get("/topics/{topic_id}/next", response_model=CourseNextResponse)
async def course_next(
    topic_id: UUID,
    style: str | None = Query(
        default=None,
        description="讲解偏好（concise/detailed/socratic/exam）；只影响 reason 文案",
    ),
    limit: int = Query(default=3, ge=1, le=10, description="返回题目数上限"),
    ctx: RequestContext = Depends(space_guard),
    service: CurriculumService = Depends(get_curriculum_service),
) -> CourseNextResponse:
    """Read-only next-node card: node, reason, sources, questions, progress."""

    return await service.course_next(ctx, topic_id, style=style, question_limit=limit)
