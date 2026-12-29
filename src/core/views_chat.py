from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Prefetch, Q
from uuid import UUID
from django.utils import timezone

from .models import ChatGeneratedDraft, ChatRun, ChatSession, InvestigationTemplate
from .rbac import user_has_perm, get_accessible_customer_ids
from .serializers_chat import ChatRunSerializer, ChatSessionSerializer
from .services_chat import create_chat_run, generate_comment_draft, parse_chat_command
from .chat_limits import reserve_prompt
from .services_chat_posting import post_generated_draft, user_has_draft_target_permission
from .celerytasks import execute_chat_run_task


def _forbidden():
    return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)


@transaction.atomic
def _create_limited_prompt_run(**kwargs):
    user = kwargs["user"]
    get_user_model().objects.select_for_update().get(pk=user.pk)
    reserve_prompt(user.pk)
    run = create_chat_run(**kwargs)
    run.provider_execution = {**(run.provider_execution or {}), "interactive_llm": True}
    run.save(update_fields=["provider_execution"])
    return run


def _has_any_chat_run_perm(user):
    return (
        user_has_perm(user, "chat.use")
        or user_has_perm(user, "chat.llm.use")
        or user_has_perm(user, "chat.soar.use")
    )


class ChatSessionListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not user_has_perm(request.user, "chat.use"):
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        if request.query_params.get("surface") == "dedicated":
            try:
                offset = max(0, int(request.query_params.get("offset", 0)))
            except (ValueError, TypeError):
                return Response({"detail": "Invalid offset"}, status=status.HTTP_400_BAD_REQUEST)
            items = list(ChatSession.objects.filter(user=request.user, surface="dedicated", is_archived=False).order_by("-updated_at", "-id")[offset:offset + 51])
            return Response({
                "results": ChatSessionSerializer(items[:50], many=True, context={"summary_only": True}).data,
                "next_offset": offset + 50 if len(items) > 50 else None,
            })
        sessions = ChatSession.objects.filter(user=request.user, is_archived=False)
        tab_id = request.query_params.get("client_tab_id")
        limit = 50
        if request.query_params.get("surface") == "contextual" and tab_id:
            sessions = sessions.filter(surface="contextual", client_tab_id=tab_id, page_type="global", object_id="", customer_id="")
            limit = 1
        qs = (
            sessions.prefetch_related(
                Prefetch(
                    "runs",
                    queryset=ChatRun.objects.filter(status__in=["queued", "running"]).order_by("-created_at"),
                    to_attr="active_chat_runs",
                )
            )
            .order_by("-updated_at")[:limit]
        )
        return Response(ChatSessionSerializer(qs, many=True).data)

    def post(self, request):
        if not user_has_perm(request.user, "chat.use"):
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        client_tab_id = (request.data.get("client_tab_id") or "").strip()
        if not client_tab_id:
            return Response({"detail": "client_tab_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        customer_id = str(request.data.get("customer_id") or "").strip()
        if customer_id and not request.user.is_staff:
            allowed = set(str(x) for x in get_accessible_customer_ids(request.user))
            if customer_id not in allowed:
                return _forbidden()
            
        session = ChatSession.objects.create(
            user=request.user,
            title=(request.data.get("title") or "").strip(),
            surface=request.data.get("surface") or "dedicated",
            page_type=request.data.get("page_type") or "",
            object_id=request.data.get("object_id") or "",
            customer_id=customer_id,
            client_tab_id=client_tab_id,
        )
        return Response(ChatSessionSerializer(session).data, status=status.HTTP_201_CREATED)


class ChatSessionDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request, session_id):
        if not user_has_perm(request.user, "chat.use"):
            return _forbidden()
        session = ChatSession.objects.select_for_update().filter(pk=session_id, user=request.user, surface="dedicated", is_archived=False).first()
        if not session:
            return Response({"detail": "Session not found"}, status=status.HTTP_404_NOT_FOUND)
        title = request.data.get("title")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 255:
            return Response({"detail": "Title must contain between 1 and 255 characters."}, status=status.HTTP_400_BAD_REQUEST)
        session.title = title.strip()
        session.save(update_fields=["title"])
        return Response({"id": str(session.id), "title": session.title})

    def get(self, request, session_id):
        if not user_has_perm(request.user, "chat.use"):
            return _forbidden()
        session = ChatSession.objects.filter(pk=session_id, user=request.user, surface="dedicated", is_archived=False).first()
        if not session:
            return Response({"detail": "Session not found"}, status=status.HTTP_404_NOT_FOUND)
        session.active_chat_runs = list(session.runs.filter(status__in=["queued", "running"]).order_by("-created_at")[:1])
        messages = session.messages.order_by("-created_at", "-id")
        before = request.query_params.get("before")
        if before:
            try:
                cursor = session.messages.filter(pk=UUID(before)).first()
            except (ValueError, TypeError):
                cursor = None
            if cursor is None:
                return Response({"detail": "Invalid message cursor"}, status=status.HTTP_400_BAD_REQUEST)
            messages = messages.filter(Q(created_at__lt=cursor.created_at) | Q(created_at=cursor.created_at, id__lt=cursor.id))
        page = list(messages[:101])
        data = dict(ChatSessionSerializer(session, context={"messages_page": list(reversed(page[:100]))}).data)
        data["older_cursor"] = str(page[99].id) if len(page) > 100 else None
        return Response(data)

    @transaction.atomic
    def delete(self, request, session_id):
        if not user_has_perm(request.user, "chat.use"):
            return _forbidden()
        session = ChatSession.objects.select_for_update().filter(pk=session_id, user=request.user, surface="dedicated", is_archived=False).first()
        if not session:
            return Response({"detail": "Session not found"}, status=status.HTTP_404_NOT_FOUND)
        if session.runs.filter(status__in=["queued", "running"]).exists():
            return Response({"detail": "Wait for the current response to finish or cancel it before deleting this conversation."}, status=status.HTTP_409_CONFLICT)
        session.runs.all().delete()
        session.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ChatSessionArchiveView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        if not user_has_perm(request.user, "chat.use"):
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

        session = ChatSession.objects.filter(id=session_id, user=request.user, is_archived=False).first()
        if not session:
            return Response({"detail": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

        session.is_archived = True
        session.save(update_fields=["is_archived", "updated_at"])
        return Response({"ok": True})
    

class ChatSessionClearView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, session_id):
        if not user_has_perm(
            request.user,
            "chat.use",
        ):
            return _forbidden()

        session = ChatSession.objects.filter(
            id=session_id,
            user=request.user,
            is_archived=False,
        ).first()

        if not session:
            return Response(
                {"detail": "Session not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        replacement_values = {
            "title": session.title,
            "surface": session.surface,
            "page_type": session.page_type,
            "object_id": session.object_id,
            "customer_id": session.customer_id,
            "client_tab_id": session.client_tab_id,
        }
        ChatRun.objects.filter(session=session).delete()
        session.delete()

        replacement = ChatSession.objects.create(
            user=request.user,
            **replacement_values,
        )

        return Response(
            ChatSessionSerializer(replacement).data,
            status=status.HTTP_200_OK,
        )
    

class ChatRunCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, session_id):
        if not user_has_perm(request.user, "chat.use"):
            return _forbidden()

        if not user_has_perm(request.user, "chat.llm.use"):
            return _forbidden()
        
        session = ChatSession.objects.filter(
            id=session_id,
            user=request.user,
            is_archived=False,
        ).first()
        if not session:
            return Response({"detail": "Session not found"}, status=status.HTTP_404_NOT_FOUND)
        client_tab_id = (request.data.get("client_tab_id") or "").strip()
        request_id = (request.data.get("request_id") or "").strip()
        message = (request.data.get("message") or "").strip()
        if not client_tab_id or not request_id or not message:
            return Response(
                {"detail": "client_tab_id, request_id and message are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(message) > 20000:
            return Response({"detail": "Message is too long"}, status=status.HTTP_400_BAD_REQUEST)

        existing_run = ChatRun.objects.filter(session=session, request_id=request_id).first()
        if existing_run:
            return Response(ChatRunSerializer(existing_run).data, status=status.HTTP_200_OK)

        active_run = (
            ChatRun.objects.filter(session=session, status__in=["queued", "running"])
            .order_by("-created_at")
            .first()
        )
        if active_run:
            return Response(
                {
                    "detail": "A response is already being generated for this conversation.",
                    "run": ChatRunSerializer(active_run).data,
                },
                status=status.HTTP_409_CONFLICT,
            )
        
        template_code = str(request.data.get("template_code") or "").strip()
        chat_command = str(request.data.get("chat_command") or "").strip()
        is_command_run = message.startswith("/") or bool(template_code) or bool(chat_command)

        if is_command_run and not user_has_perm(request.user, "chat.soar.use"):
            return _forbidden()
        
        customer_id = request.data.get("customer_id") or session.customer_id or None
        if customer_id and not request.user.is_staff:
            allowed = set(str(x) for x in get_accessible_customer_ids(request.user))
            if str(customer_id) not in allowed:
                return _forbidden()
            
        parsed_command, _, _ = parse_chat_command(message)
        templates = InvestigationTemplate.objects.filter(is_enabled=True, soar_provider__is_enabled=True)
        known_command = bool(
            (template_code and templates.filter(code=template_code).exists())
            or ((chat_command or parsed_command) and templates.filter(chat_command=(chat_command or parsed_command).lower()).exists())
        )
        create_run = create_chat_run if known_command else _create_limited_prompt_run
        try:
            run = create_run(
                user=request.user,
                session=session,
                request_id=request_id,
                client_tab_id=client_tab_id,
                page_type=request.data.get("page_type") or session.page_type,
                object_id=request.data.get("object_id") or session.object_id,
                current_tab=request.data.get("current_tab") or "",
                inclusions=request.data.get("inclusions") or [],
                customer_id=customer_id,
                message=message,
                template_code=template_code or None,
                chat_command=chat_command or None,
                variables=request.data.get("variables") or None,
            )
        except ChatSession.DoesNotExist:
            return Response({"detail": "Session not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            task = execute_chat_run_task.delay(str(run.id))
            run.worker_task_id = task.id or ""
            queued_at = timezone.now().isoformat()

            run.provider_execution = {
                **(run.provider_execution or {}),
                "ui_progress": {
                    "label": "Queued…",
                    "preview": "",
                    "updated_at": queued_at,
                },
                "ui_progress_history": [
                    {
                        "label": "Queued…",
                        "updated_at": queued_at,
                    }
                ],
            }
            run.save(update_fields=["worker_task_id", "provider_execution", "updated_at"])
        except Exception:
            run.status = "failed"
            run.error_message = "The background worker is unavailable."
            run.completed_at = timezone.now()
            run.save(update_fields=["status", "error_message", "completed_at", "updated_at"])
            return Response(ChatRunSerializer(run).data, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        run.refresh_from_db()
        return Response(ChatRunSerializer(run).data, status=status.HTTP_201_CREATED)


class ChatRunDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, run_id):
        if not _has_any_chat_run_perm(request.user):
            return _forbidden()
        
        run = ChatRun.objects.filter(id=run_id, user=request.user).first()
        if not run:
            return Response({"detail": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

        return Response(ChatRunSerializer(run).data)


class ChatRunCancelView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, run_id):
        if not _has_any_chat_run_perm(request.user):
            return _forbidden()
        
        run = ChatRun.objects.filter(id=run_id, user=request.user).first()
        if not run:
            return Response({"detail": "Run not found"}, status=status.HTTP_404_NOT_FOUND)

        if run.status in {"completed", "failed", "cancelled"}:
            return Response(ChatRunSerializer(run).data, status=status.HTTP_200_OK)

        run.cancel_requested = True
        run.cancel_requested_at = timezone.now()
        run.save(update_fields=["cancel_requested", "cancel_requested_at", "updated_at"])

        return Response(ChatRunSerializer(run).data, status=status.HTTP_200_OK)
    

class ChatGenerateDraftView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, run_id):
        if not user_has_perm(request.user, "chat.use"):
            return _forbidden()
        
        run = ChatRun.objects.filter(id=run_id, user=request.user).first()
        if not run:
            return Response({"detail": "Run not found"}, status=status.HTTP_404_NOT_FOUND)
        target_type = request.data.get("target_type")
        target_id = str(request.data.get("target_id") or "").strip()

        allowed_target_types = {"case_comment", "alert_comment", "hunt_note"}
        if target_type not in allowed_target_types:
            return Response({"detail": "Invalid target_type."}, status=status.HTTP_400_BAD_REQUEST)

        if not target_id:
            return Response({"detail": "target_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        

        if not user_has_draft_target_permission(
            request.user,
            target_type,
            target_id,
            "generate",
        ):
            return _forbidden()

        draft = generate_comment_draft(run=run, target_type=target_type, target_id=target_id)
        return Response({
            "id": str(draft.id),
            "target_type": draft.target_type,
            "target_id": draft.target_id,
            "content": draft.content,
            "is_posted": draft.is_posted,
        }, status=status.HTTP_201_CREATED)


class ChatPostDraftView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, draft_id):
        if not user_has_perm(request.user, "chat.use"):
            return _forbidden()
        
        draft = ChatGeneratedDraft.objects.filter(id=draft_id, run__user=request.user).select_related("run").first()
        if not draft:
            return Response({"detail": "Draft not found"}, status=status.HTTP_404_NOT_FOUND)

        allowed_target_types = {"case_comment", "alert_comment", "hunt_note"}
        if draft.target_type not in allowed_target_types:
            return Response({"detail": "Invalid target_type."}, status=status.HTTP_400_BAD_REQUEST)
        
        
        if not user_has_draft_target_permission(
            request.user,
            draft.target_type,
            draft.target_id,
            "post",
        ):
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        
        post_generated_draft(user=request.user, draft=draft)
        return Response({"ok": True})


class ChatActionListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not (
            user_has_perm(request.user, "chat.soar.use")
            or user_has_perm(request.user, "chat.template.manage")
        ):
            return _forbidden()
        
        templates = (
            InvestigationTemplate.objects
            .filter(is_enabled=True)
            .select_related("soar_provider")
            .order_by("name")
        )

        data = [
            {
                "code": item.code,
                "name": item.name,
                "description": item.description,
                "chat_command": item.chat_command or "",
                "command_help": item.command_help or "",
                "entity_type": item.entity_type,
                "target_kind": item.target_kind,
                "soar_provider_name": item.soar_provider.name if item.soar_provider_id else "",
                "default_variables": item.default_variables or {},
                "allowed_variables_schema": item.allowed_variables_schema or {},
                "prompt_overrides_schema": item.prompt_overrides_schema or {},
            }
            for item in templates
            if item.chat_command
        ]

        return Response(data)
