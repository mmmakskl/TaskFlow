from __future__ import annotations

import builtins
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from app.models import AuditEvent, ScoreEvent, Task, TaskLink, TaskTemplate, User
from app.models.entities import Tag, TaskTag, TemplateTag
from app.repositories.base import Repository
from app.services.rules import DomainError
from app.utils.time import utcnow


@dataclass(frozen=True)
class TaskSummary:
    todo_points: int
    in_progress_points: int
    pending_count: int
    completed_points: int

    @property
    def planned_points(self) -> int:
        return self.todo_points + self.in_progress_points


FILTERS = {
    "all": ("BACKLOG", "TODO", "IN_PROGRESS"),
    "any": ("BACKLOG", "TODO", "IN_PROGRESS", "DONE", "CANCELLED"),
    "active": ("BACKLOG", "TODO", "IN_PROGRESS"),
    "work": ("IN_PROGRESS",),
    "todo": ("TODO",),
    "backlog": ("BACKLOG",),
    "done": ("DONE",),
    "archive": ("CANCELLED",),
    "overdue": ("BACKLOG", "TODO", "IN_PROGRESS"),
}


class TaskRepository(Repository):
    async def task_tag_names(self, task_id: int) -> builtins.list[str]:
        return list(
            await self.session.scalars(
                select(Tag.name)
                .join(TaskTag, TaskTag.tag_id == Tag.id)
                .where(TaskTag.task_id == task_id)
                .order_by(Tag.name)
            )
        )

    async def search(self, actor: User, query: str, page: int = 0) -> tuple[list[Task], int]:
        if type(page) is not int or not 0 <= page <= 100000:
            raise DomainError("Недопустимая страница.")
        term = query.strip()
        if not term or len(term) > 100:
            raise DomainError("Введите название задачи длиной до 100 символов.")
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        contains = f"%{escaped}%"
        starts = f"{escaped}%"
        word_starts = f"% {escaped}%"
        conditions = (
            Task.deleted_at.is_(None),
            self.visible(),
            Task.title.ilike(contains, escape="\\"),
        )
        count = int(await self.session.scalar(select(func.count(Task.id)).where(*conditions)) or 0)
        page = min(page, max(0, (count - 1) // 5))
        rank = case(
            (Task.title.ilike(starts, escape="\\"), 0),
            (Task.title.ilike(word_starts, escape="\\"), 1),
            else_=2,
        )
        rows = await self.session.scalars(
            select(Task).where(*conditions).order_by(rank, Task.id.desc()).offset(page * 5).limit(5)
        )
        return list(rows), count

    async def calendar_day(
        self, actor: User, start: datetime, end: datetime, page: int = 0
    ) -> tuple[list[Task], int]:
        """Visible tasks due or completed on one local calendar day."""
        if not 0 <= page <= 100000:
            raise DomainError("Недопустимая страница.")
        active = Task.status.in_(("BACKLOG", "TODO", "IN_PROGRESS"))
        late = active & (Task.deadline < start)
        relevant = or_(
            (Task.deadline >= start) & (Task.deadline < end),
            (Task.status == "DONE") & (Task.completed_at >= start) & (Task.completed_at < end),
        )
        conditions = (
            Task.deleted_at.is_(None),
            Task.parent_task_id.is_(None),
            self.visible(),
            relevant,
        )
        count = int(await self.session.scalar(select(func.count(Task.id)).where(*conditions)) or 0)
        page = min(page, max(0, (count - 1) // 20))
        rows = await self.session.scalars(
            select(Task)
            .where(*conditions)
            .order_by(case((late, 0), else_=1), Task.deadline.asc().nulls_last(), Task.id.desc())
            .offset(page * 20)
            .limit(20)
        )
        return list(rows), count

    async def dashboard_counts(
        self, actor: User, week_start: datetime, week_end: datetime
    ) -> dict[str, int]:
        conditions = (self.scope(actor, "mine"), Task.deleted_at.is_(None), self.visible())
        rows = await self.session.execute(
            select(Task.status, func.count(Task.id)).where(*conditions).group_by(Task.status)
        )
        counts = {status.lower(): int(count) for status, count in rows}
        counts["done_week"] = int(
            await self.session.scalar(
                select(func.count(Task.id)).where(
                    *conditions,
                    Task.status == "DONE",
                    Task.completed_at >= week_start,
                    Task.completed_at < week_end,
                )
            )
            or 0
        )
        return counts

    async def list(
        self,
        actor: User,
        filter_name: str = "all",
        page: int = 0,
        pending: bool = False,
        scope: str = "mine",
        tag_id: int | None = None,
        search: str | None = None,
        include_subtasks: bool = False,
    ) -> tuple[list[Task], int]:
        if type(page) is not int or not 0 <= page <= 100000 or filter_name not in FILTERS:
            raise DomainError("Недопустимая страница.")
        scope_condition = (
            Task.evaluator_user_id == actor.id if pending else self.scope(actor, scope)
        )
        term = search.strip() if search else ""
        statuses = ("BACKLOG",) if pending else FILTERS[filter_name]
        if term and filter_name == "all" and not pending:
            statuses = ("BACKLOG", "TODO", "IN_PROGRESS", "DONE", "CANCELLED")
        conditions: tuple[ColumnElement[bool], ...] = (
            scope_condition,
            Task.deleted_at.is_(None),
            Task.status.in_(statuses),
            self.visible(),
        )
        if tag_id is not None:
            conditions += (Task.id.in_(select(TaskTag.task_id).where(TaskTag.tag_id == tag_id)),)
        if term:
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions += (Task.title.ilike(f"%{escaped}%", escape="\\"),)
        if not pending and not include_subtasks:
            conditions += (Task.parent_task_id.is_(None),)
        if filter_name == "overdue" and not pending:
            conditions += (
                Task.deadline.is_not(None),
                or_(
                    (Task.status == "DONE") & (Task.completed_at > Task.deadline),
                    (Task.status.in_(("BACKLOG", "TODO", "IN_PROGRESS")))
                    & (Task.deadline < utcnow()),
                ),
            )
        count = int(await self.session.scalar(select(func.count(Task.id)).where(*conditions)) or 0)
        page = min(page, max(0, (count - 1) // 5))
        rows = await self.session.scalars(
            select(Task).where(*conditions).order_by(Task.id.desc()).offset(page * 5).limit(5)
        )
        return list(rows), count

    async def template_tag_ids(self, template_id: int) -> builtins.list[int]:
        return list(
            await self.session.scalars(
                select(TemplateTag.tag_id).where(TemplateTag.template_id == template_id)
            )
        )

    async def tags_by_ids(self, ids: builtins.list[int]) -> builtins.list[Tag]:
        return list(
            await self.session.scalars(
                select(Tag)
                .where(Tag.id.in_(ids))
                .order_by(Tag.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )

    async def children(self, parent_id: int, *, lock: bool = False) -> builtins.list[Task]:
        query = (
            select(Task)
            .where(Task.parent_task_id == parent_id, Task.deleted_at.is_(None))
            .order_by(Task.id)
        )
        if lock:
            query = query.with_for_update()
        return list(await self.session.scalars(query))

    async def links_for(self, task_id: int) -> builtins.list[TaskLink]:
        return list(
            await self.session.scalars(
                select(TaskLink)
                .where(
                    TaskLink.removed_at.is_(None),
                    (TaskLink.task_a_id == task_id) | (TaskLink.task_b_id == task_id),
                )
                .order_by(TaskLink.id)
            )
        )

    async def blockers(self, task_id: int) -> builtins.list[Task]:
        return list(
            await self.session.scalars(
                select(Task)
                .join(TaskLink, TaskLink.task_a_id == Task.id)
                .where(
                    TaskLink.task_b_id == task_id,
                    TaskLink.kind == "DEPENDS_ON",
                    TaskLink.removed_at.is_(None),
                )
                .order_by(Task.id)
            )
        )

    async def active_dependency_edges(self) -> builtins.list[tuple[int, int]]:
        rows = await self.session.execute(
            select(TaskLink.task_a_id, TaskLink.task_b_id).where(
                TaskLink.kind == "DEPENDS_ON", TaskLink.removed_at.is_(None)
            )
        )
        edges = [(int(blocker), int(dependent)) for blocker, dependent in rows]
        hierarchy = await self.session.execute(
            select(Task.id, Task.parent_task_id).where(Task.parent_task_id.is_not(None))
        )
        edges.extend((int(child_id), int(parent_id or 0)) for child_id, parent_id in hierarchy)
        return edges

    async def link_by_operation(self, key: str) -> TaskLink | None:
        return await self.session.scalar(select(TaskLink).where(TaskLink.operation_key == key))

    async def graph_operation(self, key: str) -> AuditEvent | None:
        return await self.session.scalar(
            select(AuditEvent)
            .where(AuditEvent.new_data["operation_key"].astext == key)
            .order_by(AuditEvent.id)
            .limit(1)
        )

    @staticmethod
    def visible() -> ColumnElement[bool]:
        participants = select(User.id).where(User.role.in_(("max", "vika")))
        return (
            Task.creator_user_id.in_(participants)
            & Task.owner_user_id.in_(participants)
            & Task.evaluator_user_id.in_(participants)
            & Task.proposal_by_user_id.in_(participants)
            & or_(Task.rated_by_user_id.is_(None), Task.rated_by_user_id.in_(participants))
            & or_(Task.shared_user_id.is_(None), Task.shared_user_id.in_(participants))
            & or_(
                Task.template_id.is_(None),
                Task.template_id.in_(
                    select(TaskTemplate.id).where(TaskTemplate.creator_user_id.in_(participants))
                ),
            )
        )

    def scope(self, actor: User, name: str) -> ColumnElement[bool]:
        mine = or_(Task.owner_user_id == actor.id, Task.shared_user_id == actor.id)
        if name == "mine":
            return mine
        if name == "peer":
            return or_(Task.owner_user_id != actor.id, Task.kind == "SHARED")
        if name == "shared":
            return Task.kind == "SHARED"
        if name == "assigned":
            return (Task.creator_user_id == actor.id) & (Task.owner_user_id != actor.id)
        if name == "all":
            return Task.id.is_not(None)
        raise DomainError("Недопустимый список.")

    async def summary(self, actor: User, scope: str = "mine") -> TaskSummary:
        conditions = (self.scope(actor, scope), Task.deleted_at.is_(None), self.visible())
        totals = []
        for status in ("TODO", "IN_PROGRESS"):
            totals.append(
                int(
                    await self.session.scalar(
                        select(func.coalesce(func.sum(Task.rated_points), 0)).where(
                            *conditions, Task.status == status
                        )
                    )
                    or 0
                )
            )
        pending = int(
            await self.session.scalar(
                select(func.count(Task.id)).where(*conditions, Task.status == "BACKLOG")
            )
            or 0
        )
        user_id = actor.id
        if scope == "peer":
            user_id = int(
                await self.session.scalar(
                    select(User.id).where(User.id != actor.id, User.role.in_(("max", "vika")))
                )
                or 0
            )
        completed = int(
            await self.session.scalar(
                select(func.coalesce(func.sum(ScoreEvent.points), 0)).where(
                    ScoreEvent.user_id == user_id, ScoreEvent.category == "task"
                )
            )
            or 0
        )
        return TaskSummary(totals[0], totals[1], pending, completed)

    async def pending_next(self, actor: User, after_id: int = 0) -> tuple[Task | None, int]:
        if type(after_id) is not int or not 0 <= after_id <= 2147483647:
            raise DomainError("Недопустимая позиция списка.")
        conditions = (
            self.visible(),
            Task.evaluator_user_id == actor.id,
            Task.status == "BACKLOG",
            Task.deleted_at.is_(None),
        )
        count = int(await self.session.scalar(select(func.count(Task.id)).where(*conditions)) or 0)
        row = await self.session.scalar(
            select(Task).where(*conditions, Task.id > after_id).order_by(Task.id).limit(1)
        )
        if row is None:
            row = await self.session.scalar(
                select(Task).where(*conditions).order_by(Task.id).limit(1)
            )
        return row, count

    async def by_operation(self, key: str) -> Task | None:
        return await self.session.scalar(select(Task).where(Task.operation_key == key))

    async def enqueue_rating(self, evaluator_id: int, debounce_seconds: int) -> None:
        from app.repositories.notifications import NotificationRepository

        await NotificationRepository(self.session).enqueue_rating(evaluator_id, debounce_seconds)
