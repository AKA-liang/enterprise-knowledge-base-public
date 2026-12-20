"""Optional work-list filters only narrow current qualifications; commands keep their policy."""

from app.core.errors import ApiError
from app.restart import documents
from app.restart.models import Department
from app.restart.schemas import WorkScopeView


def options(db, context):
    if context.kind != "employee":
        return []
    result = [
        WorkScopeView(key="all", kind="all", label="全部有权工作"),
        WorkScopeView(key="mine", kind="mine", label="我的资料与申请"),
    ]
    if context.has_role("company_knowledge_admin"):
        result.append(WorkScopeView(key="company", kind="company", label="公司知识治理"))
    for role, identity in sorted(context.roles, key=lambda value: (value[0], value[1] or "")):
        if role == "department_knowledge_admin" and identity:
            department = db.get(Department, identity)
            if department and department.status == "active":
                result.append(
                    WorkScopeView(
                        key="department:" + identity,
                        kind="department",
                        department_id=identity,
                        label=department.name + " · 部门知识治理",
                    )
                )
    return result


def authorize(context, query):
    if (
        context.kind != "employee"
        or (query.work_scope == "company" and not context.has_role("company_knowledge_admin"))
        or (
            query.work_scope == "department"
            and not context.has_role("department_knowledge_admin", str(query.department_id))
        )
    ):
        raise ApiError(403, "ACTION_FORBIDDEN", "This work scope is not currently available.")


def document_matches(db, context, query, doc):
    if query.work_scope == "all":
        return True
    if query.work_scope == "mine":
        return context.user_id in {
            doc.original_uploader_id,
            doc.maintainer_id,
            doc.personal_owner_id,
        }
    if query.work_scope == "company":
        return documents.governance_route(db, doc)[0] == "company"
    return any(
        grant.target_kind == "department" and grant.department_id == str(query.department_id)
        for grant in documents.live_grants(db, doc.id, ("active", "suspended_unlisted"))
    )


def review_matches(db, context, query, req, doc, target):
    if query.work_scope == "all":
        return True
    if query.work_scope == "mine":
        return req.submitted_by == context.user_id
    if req.action == "restore":
        from app.restart.lifecycle_reviews import request_route

        route = request_route(db, req)
    elif target.target_kind == "document":
        route = documents.governance_route(db, doc)
    else:
        route = (target.review_route, target.target_id)
    return bool(
        route
        and route[0] == query.work_scope
        and (query.work_scope != "department" or route[1] == str(query.department_id))
    )
