import json
import threading
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from core.audit import sanitize_audit_metadata
from core.crypto_secrets import encrypt_secret
from core.models import AIProvider, Alert, AlertComment, AuditLog, AutomationExecutionLog, AutomationRule, Case, CaseExchange, ChatActionRun, ChatContextSnapshot, ChatGeneratedDraft, ChatMessage, ChatRun, ChatSession, Comment, ConnectorAllowlistDomain, ConnectorEndpoint, ConnectorInstance, ConnectorResult, Customer, CustomerAccess, Hunt, HuntJournalEntry, InstanceProxySettings, InstanceSplunkHecSettings, InvestigationTemplate, Permission, Role, Severity, Classification, SOARProvider, Task, UserRole, WorkbookInstance, WorkbookTemplate, WorkbookTemplateItem
from core.outbound_proxy import build_outbound_proxies
from core.rbac import get_permitted_customer_ids, user_has_perm
from core.serializers_chat import ChatSessionSerializer
from core.serializers_settings import AutomationRuleSerializer, RoleSerializer
from core.services_automation import AutomationContext, evaluate_rule_conditions, run_automation_rules_for_event
from core.services_chat_context import ChatContextRequest, build_chat_context_snapshot, _minimize_context
from core.services_chat_posting import post_generated_draft, user_has_draft_target_permission
from core.services_chat import _build_recent_conversation_history, _format_prompt, _wait_for_action_completion, execute_chat_run
from core.services_llm import LLMService
from core.services_soar import SOARService, _sanitize_soar_data
from core.services_splunk_hec import build_audit_log_hec_payload, send_payload_to_splunk_hec, test_splunk_hec_connection


User = get_user_model()


class ChatContextTextLimitTests(SimpleTestCase):
    def test_context_preserves_text_up_to_50000_characters(self):
        for size in (4001, 49999, 50000):
            with self.subTest(size=size):
                text = "é" * size
                self.assertEqual(_minimize_context({"description": text}), {"description": text})

    def test_context_truncates_longer_text_and_still_redacts_secrets(self):
        result = _minimize_context({"description": "a" * 50000 + "end", "token": "private"})
        self.assertEqual(result["description"], "a" * 50000)
        self.assertEqual(result["token"], "[redacted]")
        self.assertEqual(len(_minimize_context(list(range(60)))), 50)


class DokoSecurityAndFunctionTests(APITestCase):
    def setUp(self):
        self.customer_a = Customer.objects.create(name="Customer A")
        self.customer_b = Customer.objects.create(name="Customer B")
        self.user_a = User.objects.create_user(username="usera", password="StrongPass-123!")
        self.user_b = User.objects.create_user(username="userb", password="StrongPass-456!")

    def grant(self, user, customer, *codes):
        role = Role.objects.create(name=f"role-{user.id}-{customer.id}-{Role.objects.count()}")
        permissions = []
        for code in codes:
            permission, _ = Permission.objects.get_or_create(code=code, defaults={"label": code})
            permissions.append(permission)
        role.permissions.set(permissions)
        UserRole.objects.create(user=user, role=role)
        CustomerAccess.objects.create(role=role, customer=customer)
        return role

    def authenticate(self, user):
        self.client.force_authenticate(user=user)

    def test_owned_task_comments_follow_task_edit_permissions(self):
        from core.models import TaskComment
        self.grant(self.user_a, self.customer_a, "task.view", "task.add")
        self.authenticate(self.user_a)
        own = Task.objects.create(title="Own", owner=self.user_a)
        own.customers.add(self.customer_a)
        response = self.client.post(f"/api/tasks/{own.id}/comments/", {"text": "Own note"})
        self.assertEqual(response.status_code, 201)
        cid = response.data["id"]
        self.assertIn("author_avatar_url", response.data)
        self.assertEqual(self.client.patch(f"/api/task-comments/{cid}/", {"text": "Changed"}).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/task-comments/{cid}/").status_code, 204)
        self.assertFalse(TaskComment.objects.filter(pk=cid).exists())
        for owner, customers in ((self.user_b, [self.customer_a]), (self.user_a, [self.customer_b]), (self.user_a, [self.customer_a, self.customer_b])):
            task = Task.objects.create(title="Denied", owner=owner)
            task.customers.set(customers)
            task.members.add(self.user_a)
            comment = TaskComment.objects.create(task=task, author=self.user_b, text="Keep")
            self.assertEqual(self.client.post(f"/api/tasks/{task.id}/comments/", {"text": "Denied"}).status_code, 403, f"owner={owner.username}, customers={[c.name for c in customers]}")
            self.assertEqual(self.client.patch(f"/api/task-comments/{comment.id}/", {"text": "Denied"}).status_code, 403)
            self.assertEqual(self.client.delete(f"/api/task-comments/{comment.id}/").status_code, 403)
            comment.refresh_from_db()
            self.assertEqual(comment.text, "Keep")

    def test_manage_all_task_comments_stays_scoped_and_view_is_read_only(self):
        from core.models import TaskComment
        self.grant(self.user_a, self.customer_a, "task.view", "task.manage")
        self.grant(self.user_b, self.customer_a, "task.view")
        task = Task.objects.create(title="Other owner", owner=self.user_b)
        task.customers.add(self.customer_a)
        comment = TaskComment.objects.create(task=task, author=self.user_b, text="Keep")
        self.authenticate(self.user_b)
        self.assertEqual(self.client.post(f"/api/tasks/{task.id}/comments/", {"text": "Denied"}).status_code, 403)
        self.assertEqual(self.client.patch(f"/api/task-comments/{comment.id}/", {"text": "Denied"}).status_code, 403)
        self.authenticate(self.user_a)
        self.assertEqual(self.client.post(f"/api/tasks/{task.id}/comments/", {"text": "Allowed"}).status_code, 201)
        self.assertEqual(self.client.patch(f"/api/task-comments/{comment.id}/", {"text": "Allowed"}).status_code, 200)
        task.customers.set([self.customer_b])
        self.assertEqual(self.client.delete(f"/api/task-comments/{comment.id}/").status_code, 403)

    def test_task_comment_avatar_and_permission_label(self):
        from django.core.management import call_command
        from core.models import TaskComment
        from core.serializers import TaskCommentSerializer
        self.user_a.profile.avatar = "avatars/author.png"
        self.user_a.profile.save()
        task = Task.objects.create(title="Avatar", owner=self.user_a)
        comment = TaskComment.objects.create(task=task, author=self.user_a, text="Note")
        self.assertEqual(TaskCommentSerializer(comment).data.get("author_avatar_url"), "/media/avatars/author.png")
        permission, _ = Permission.objects.get_or_create(code="task.add", defaults={"label": "Add tasks"})
        call_command("seed_permissions", verbosity=0)
        permission.refresh_from_db()
        self.assertEqual(permission.label, "Manage own tasks")
        self.assertEqual(Permission.objects.get(code="task.manage").label, "Manage all tasks")

    def test_created_date_range_includes_whole_days_and_preserves_customer_scope(self):
        self.grant(self.user_a, self.customer_a, "alert.view", "case.view")
        self.authenticate(self.user_a)
        with timezone.override("Europe/Paris"):
            for model, collection in ((Alert, "alerts"), (Case, "cases")):
                expected = []
                for index, stamp in enumerate((
                    "2026-10-24T23:59:59.999999", "2026-10-25T00:00:00",
                    "2026-10-25T23:59:59.999999", "2026-10-26T00:00:00",
                )):
                    item = model.objects.create(title=f"Range {index}", customer=self.customer_a)
                    model.objects.filter(pk=item.pk).update(created_at=datetime.fromisoformat(stamp).replace(tzinfo=ZoneInfo("Europe/Paris")))
                    if index in (1, 2):
                        expected.append(str(item.pk))
                hidden = model.objects.create(title="Hidden", customer=self.customer_b)
                model.objects.filter(pk=hidden.pk).update(created_at=datetime(2026, 10, 25, 12, tzinfo=ZoneInfo("Europe/Paris")))
                params = {"created_from": "2026-10-25", "created_to": "2026-10-25", "ordering": "created_at", "page_size": 1}
                response = self.client.get(f"/api/{collection}/", params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 2)
                self.assertEqual(str(response.data["results"][0]["id"]), expected[0])
                second = self.client.get(f"/api/{collection}/", {**params, "page": 2})
                self.assertEqual(str(second.data["results"][0]["id"]), expected[1])
                self.assertEqual(self.client.get(f"/api/{collection}/").data["count"], 4)

    def test_created_date_range_rejects_invalid_or_incomplete_ranges(self):
        self.grant(self.user_a, self.customer_a, "alert.view", "case.view")
        self.authenticate(self.user_a)
        for collection in ("alerts", "cases"):
            for params in (
                {"created_from": "2026-09-23", "created_to": "2026-09-22"},
                {"created_from": "2026-02-30", "created_to": "2026-03-01"},
                {"created_from": "invalid", "created_to": "2026-03-01"},
                {"created_from": "2026-09-22"},
            ):
                with self.subTest(collection=collection, params=params):
                    self.assertEqual(self.client.get(f"/api/{collection}/", params).status_code, 400)

    def test_case_create_read_update_and_hard_delete(self):
        self.grant(self.user_a, self.customer_a, "case.add", "case.view", "case.update", "case.delete")
        self.authenticate(self.user_a)
        response = self.client.post(
            "/api/cases/",
            {"title": "Case A", "description": "Description", "customer": str(self.customer_a.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        case_id = response.data["id"]
        self.assertEqual(self.client.get(f"/api/cases/{case_id}/").status_code, 200)
        self.assertEqual(
            self.client.patch(f"/api/cases/{case_id}/", {"status": "in_progress"}, format="json").status_code,
            200,
        )
        self.assertEqual(self.client.delete(f"/api/cases/{case_id}/").status_code, 204)
        self.assertFalse(Case.objects.filter(id=case_id).exists())

    def test_alert_list_filters_alerts_created_after_timestamp(self):
        self.grant(self.user_a, self.customer_a, "alert.view")
        self.authenticate(self.user_a)

        older = Alert.objects.create(
            title="Older alert",
            description="Older description",
            customer=self.customer_a,
            owner=self.user_a,
        )
        threshold = timezone.now()
        newer = Alert.objects.create(
            title="Newer alert",
            description="Newer description",
            customer=self.customer_a,
            owner=self.user_a,
        )

        response = self.client.get(
            "/api/alerts/",
            {"created_after": threshold.isoformat()},
        )

        self.assertEqual(response.status_code, 200)
        results = response.data.get("results", response.data)
        ids = {str(item["id"]) for item in results}
        self.assertNotIn(str(older.id), ids)
        self.assertIn(str(newer.id), ids)

    def test_primary_lists_honor_page_size_and_keep_filtered_count(self):
        admin = User.objects.create_user(
            username="pagination-admin",
            password="StrongPass-Pagination!",
            is_staff=True,
        )
        self.authenticate(admin)

        for index in range(7):
            Alert.objects.create(
                title=f"Open alert {index}",
                customer=self.customer_a,
                status=Alert.Status.OPEN,
            )
            Case.objects.create(
                title=f"Open case {index}",
                customer=self.customer_a,
                status=Case.Status.OPEN,
            )
            Hunt.objects.create(
                title=f"Open hunt {index}",
                customer=self.customer_a,
                status=Hunt.Status.TO_DO,
            )

        Alert.objects.create(
            title="Closed alert",
            customer=self.customer_a,
            status=Alert.Status.CLOSED,
        )
        Case.objects.create(
            title="Closed case",
            customer=self.customer_a,
            status=Case.Status.CLOSED,
        )
        Hunt.objects.create(
            title="Completed hunt",
            customer=self.customer_a,
            status=Hunt.Status.COMPLETED,
        )

        requests = (
            ("/api/alerts/", {"status": Alert.Status.OPEN, "page_size": 5}),
            ("/api/cases/", {"status": Case.Status.OPEN, "page_size": 5}),
            ("/api/hunts/", {"status": Hunt.Status.TO_DO, "page_size": 5}),
        )

        for path, params in requests:
            with self.subTest(path=path):
                response = self.client.get(path, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 7)
                self.assertEqual(len(response.data["results"]), 5)

    @patch(
        "core.services_chat.poll_soar_execution",
        return_value={"status": "running", "poll_response": {}},
    )
    def test_chat_run_detail_is_read_only_while_worker_waits_for_soar(self, poll_soar):
        self.grant(self.user_a, self.customer_a, "chat.use")
        self.authenticate(self.user_a)
        ai_provider = AIProvider.objects.create(
            name="Read-only run provider",
            code="read-only-run-provider",
            base_url="http://127.0.0.1:1/v1",
            default_model="test",
        )
        soar_provider = SOARProvider.objects.create(
            name="Read-only SOAR provider",
            code="read-only-soar-provider",
            base_url="https://soar.example.test",
            auth_type="none",
        )
        template = InvestigationTemplate.objects.create(
            code="read-only-template",
            name="Read-only template",
            entity_type="ip",
            target_kind="single",
            soar_provider=soar_provider,
            remote_template_code="investigate",
        )
        session = ChatSession.objects.create(user=self.user_a, client_tab_id="read-only-run")
        snapshot = ChatContextSnapshot.objects.create(
            session=session,
            user=self.user_a,
            context_payload={},
        )
        run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            provider=ai_provider,
            request_id="read-only-request",
            client_tab_id="read-only-run",
            prompt="/investigate 203.0.113.10",
            status="running",
            provider_execution={"external_run_id": "remote-1"},
        )
        ChatActionRun.objects.create(
            run=run,
            template=template,
            status="running",
            remote_run_id="remote-1",
            remote_status="running",
        )

        response = self.client.get(f"/api/chat/runs/{run.id}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "running")
        poll_soar.assert_not_called()

    @patch("core.services_chat.time.sleep")
    @patch("core.services_chat.collect_soar_result", return_value={"result": "completed"})
    @patch(
        "core.services_chat.poll_soar_execution",
        return_value={"status": "completed", "poll_response": {"status": "completed"}},
    )
    @patch(
        "core.services_chat.launch_soar_execution",
        return_value={
            "external_run_id": "remote-worker-1",
            "status": "running",
            "launch_request": {"method": "POST"},
            "launch_response": {"status": "running"},
        },
    )
    @patch("core.services_chat.LLMService.generate", return_value="Final SOAR response")
    def test_worker_waits_for_soar_and_publishes_one_final_chat_response(
        self,
        generate,
        _launch,
        _poll,
        _collect,
        _sleep,
    ):
        ai_provider = AIProvider.objects.create(
            name="Worker wait provider",
            code="worker-wait-provider",
            base_url="http://127.0.0.1:1/v1",
            default_model="test",
        )
        soar_provider = SOARProvider.objects.create(
            name="Worker wait SOAR",
            code="worker-wait-soar",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
            timeout_seconds=30,
        )
        InvestigationTemplate.objects.create(
            code="worker-wait-template",
            name="Worker wait template",
            entity_type="ip",
            target_kind="single",
            chat_command="/worker_wait",
            soar_provider=soar_provider,
            remote_template_code="local/worker_wait",
        )
        session = ChatSession.objects.create(user=self.user_a, client_tab_id="worker-wait")
        snapshot = ChatContextSnapshot.objects.create(
            session=session,
            user=self.user_a,
            context_payload={},
        )
        run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            provider=ai_provider,
            request_id="worker-wait-request",
            client_tab_id="worker-wait",
            prompt="203.0.113.10",
            provider_execution={
                "request_hints": {
                    "chat_command": "/worker_wait",
                    "variables": {"doko_output": "203.0.113.10"},
                }
            },
        )

        execute_chat_run(run)

        run.refresh_from_db()
        messages = list(ChatMessage.objects.filter(session=session, role="assistant"))
        self.assertEqual(run.status, "completed")
        self.assertEqual(run.response_text, "Final SOAR response")
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].metadata["message_kind"], "chat_response")

    def test_legacy_event_routes_remain_operational(self):
        admin = User.objects.create_user(
            username="legacy-event-admin",
            password="StrongPass-Legacy!",
            is_staff=True,
        )
        case = Case.objects.create(title="Legacy Event routes", customer=self.customer_a, owner=admin)
        self.authenticate(admin)

        self.assertEqual(self.client.get(f"/api/events/{case.id}/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/events/{case.id}/timeline-items/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/events/{case.id}/comments/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/events/{case.id}/attachments/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/events/{case.id}/alerts/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/events/{case.id}/tasks/").status_code, 200)
        self.assertEqual(self.client.post(f"/api/events/{case.id}/archive/").status_code, 200)
        self.assertEqual(self.client.post(f"/api/events/{case.id}/unarchive/").status_code, 200)
        self.assertEqual(self.client.post(f"/api/events/{case.id}/delete/").status_code, 204)
        self.assertFalse(Case.objects.filter(id=case.id).exists())

    def test_case_cannot_move_to_an_unauthorized_customer(self):
        self.grant(self.user_a, self.customer_a, "case.view", "case.update")
        case = Case.objects.create(title="Scoped", customer=self.customer_a, owner=self.user_a)
        self.authenticate(self.user_a)
        response = self.client.patch(
            f"/api/cases/{case.id}/",
            {"customer": str(self.customer_b.id)},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        case.refresh_from_db()
        self.assertEqual(case.customer_id, self.customer_a.id)

    def test_customer_scoped_chat_permission_does_not_cross_customers(self):
        self.grant(self.user_a, self.customer_a, "chat.read.case", "case.view")
        self.assertTrue(user_has_perm(self.user_a, "chat.read.case", customer_id=self.customer_a.id))
        self.assertFalse(user_has_perm(self.user_a, "chat.read.case", customer_id=self.customer_b.id))
        self.assertFalse(user_has_perm(self.user_a, "chat.read.case"))

    def test_direct_customer_access_applies_assigned_role_permissions(self):
        permission, _ = Permission.objects.get_or_create(code="case.view", defaults={"label": "View cases"})
        role = Role.objects.create(name="direct-customer-role")
        role.permissions.add(permission)
        UserRole.objects.create(user=self.user_a, role=role)
        CustomerAccess.objects.create(user=self.user_a, customer=self.customer_a)

        self.assertTrue(user_has_perm(self.user_a, "case.view", customer_id=self.customer_a.id))
        self.assertFalse(user_has_perm(self.user_a, "case.view", customer_id=self.customer_b.id))

    def test_task_manager_scope_does_not_leak_other_customer_tasks(self):
        self.grant(self.user_a, self.customer_a, "task.manage")
        visible = Task.objects.create(title="Visible", owner=self.user_b)
        visible.customers.add(self.customer_a)
        hidden = Task.objects.create(title="Hidden", owner=self.user_b)
        hidden.customers.add(self.customer_b)
        self.authenticate(self.user_a)
        response = self.client.get("/api/tasks/?scope=all")
        self.assertEqual(response.status_code, 200)
        results = response.data.get("results", response.data)
        ids = {str(item["id"]) for item in results}
        self.assertIn(str(visible.id), ids)
        self.assertNotIn(str(hidden.id), ids)

    def test_user_manager_cannot_take_over_administrator(self):
        admin = User.objects.create_user(
            username="administrator",
            password="StrongPass-789!",
            is_staff=True,
        )
        permission, _ = Permission.objects.get_or_create(
            code="settings.access.users.manage",
            defaults={"label": "Manage users"},
        )
        role = Role.objects.create(name="user-manager")
        role.permissions.add(permission)
        UserRole.objects.create(user=self.user_a, role=role)
        self.authenticate(self.user_a)
        self.assertEqual(
            self.client.post(f"/api/settings/users/{admin.id}/password-reset-link/").status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/api/settings/users/{admin.id}/api-tokens/", {}, format="json").status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/settings/users/{admin.id}/",
                {"is_active": False},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"/api/settings/users/{admin.id}/api-tokens/").status_code,
            403,
        )

    def test_user_delete_is_permanent(self):
        admin = User.objects.create_user(
            username="admin",
            password="StrongPass-Admin!",
            is_staff=True,
        )
        target = User.objects.create_user(username="target", password="StrongPass-Target!")
        self.authenticate(admin)
        response = self.client.post(f"/api/settings/users/{target.id}/delete/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(User.objects.filter(id=target.id).exists())

    def test_delete_endpoints_hard_delete_core_entities(self):
        admin = User.objects.create_user(
            username="delete-admin",
            password="StrongPass-Delete!",
            is_staff=True,
        )
        self.authenticate(admin)

        case = Case.objects.create(title="Delete case", customer=self.customer_a, owner=admin)
        comment = Comment.objects.create(case=case, author=admin, text="Delete comment")
        alert = Alert.objects.create(title="Delete alert", customer=self.customer_a, owner=admin)
        hunt = Hunt.objects.create(title="Delete hunt", customer=self.customer_a, owner=admin)
        customer = Customer.objects.create(name="Delete customer")
        role = Role.objects.create(name="Delete role")

        self.assertEqual(self.client.delete(f"/api/comments/{comment.id}/").status_code, 204)
        self.assertEqual(self.client.delete(f"/api/alerts/{alert.id}/").status_code, 204)
        self.assertEqual(self.client.delete(f"/api/hunts/{hunt.id}/").status_code, 204)
        self.assertEqual(self.client.delete(f"/api/settings/customers/{customer.id}/").status_code, 204)
        self.assertEqual(self.client.delete(f"/api/settings/roles/{role.id}/").status_code, 204)

        self.assertFalse(Comment.objects.filter(id=comment.id).exists())
        self.assertFalse(Alert.objects.filter(id=alert.id).exists())
        self.assertFalse(Hunt.objects.filter(id=hunt.id).exists())
        self.assertFalse(Customer.objects.filter(id=customer.id).exists())
        self.assertFalse(Role.objects.filter(id=role.id).exists())

    def test_duplicate_exchange_message_id_returns_conflict(self):
        admin = User.objects.create_user(
            username="exchange-admin",
            password="StrongPass-Exchange!",
            is_staff=True,
        )
        case = Case.objects.create(title="Exchange conflict", customer=self.customer_a, owner=admin)
        CaseExchange.objects.create(
            case=case,
            direction="outbound",
            message_id="duplicate-message-id",
        )
        self.authenticate(admin)
        payload = {
            "direction": "outbound",
            "subject": "Duplicate",
            "body": "Duplicate body",
            "message_id": "duplicate-message-id",
        }

        create_response = self.client.post(
            f"/api/cases/{case.id}/exchanges/",
            payload,
            format="json",
        )
        send_response = self.client.post(
            f"/api/cases/{case.id}/exchanges/send/",
            payload,
            format="json",
        )

        self.assertEqual(create_response.status_code, 409)
        self.assertEqual(send_response.status_code, 409)
        self.assertEqual(CaseExchange.objects.filter(case=case, message_id="duplicate-message-id").count(), 1)

    def test_admin_is_exposed_with_clear_business_name(self):
        admin = User.objects.create_user(
            username="admin2",
            password="StrongPass-Admin2!",
            is_staff=True,
        )
        self.authenticate(admin)
        response = self.client.get("/api/me/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["is_admin"])
        self.assertNotIn("is_staff", response.data)

    def test_audit_metadata_redacts_sensitive_content(self):
        sanitized = sanitize_audit_metadata(
            {
                "case_id": "123",
                "payload": {"description": "secret case content"},
                "authorization": "Bearer secret",
            }
        )
        self.assertEqual(sanitized["case_id"], "123")
        self.assertEqual(sanitized["payload"], "[redacted]")
        self.assertEqual(sanitized["authorization"], "[redacted]")

    def test_case_chat_context_only_contains_requested_sections(self):
        self.grant(self.user_a, self.customer_a, "chat.read.case", "case.view")
        case = Case.objects.create(
            title="Scoped context",
            description="Requested summary",
            customer=self.customer_a,
            owner=self.user_a,
            iocs=[{"type": "ip", "value": "203.0.113.5"}],
            assets=[{"type": "host", "value": "host-a"}],
        )
        Comment.objects.create(case=case, author=self.user_a, text="Private comment")

        summary = build_chat_context_snapshot(
            ChatContextRequest(
                user=self.user_a,
                page_type="case",
                object_id=str(case.id),
                current_tab="summary",
                inclusions=["summary"],
                customer_id=str(self.customer_a.id),
            )
        )
        self.assertEqual(summary["header"]["description"], "Requested summary")
        self.assertEqual(summary["iocs"], [])
        self.assertEqual(summary["assets"], [])
        self.assertEqual(summary["comments"], [])

        indicators = build_chat_context_snapshot(
            ChatContextRequest(
                user=self.user_a,
                page_type="case",
                object_id=str(case.id),
                current_tab="indicators",
                inclusions=["iocs"],
                customer_id=str(self.customer_a.id),
            )
        )
        self.assertEqual(indicators["header"], {})
        self.assertEqual(indicators["iocs"], case.iocs)
        self.assertEqual(indicators["comments"], [])

    def test_global_chat_context_does_not_store_recent_record_content(self):
        self.grant(self.user_a, self.customer_a, "chat.use", "chat.read.case", "case.view")
        Case.objects.create(
            title="Do not snapshot this record",
            description="Sensitive investigation detail",
            customer=self.customer_a,
            owner=self.user_a,
        )
        payload = build_chat_context_snapshot(
            ChatContextRequest(
                user=self.user_a,
                page_type="global",
                object_id=None,
                current_tab=None,
                inclusions=[],
                customer_id=str(self.customer_a.id),
            )
        )
        self.assertEqual(payload["recent_cases"], [])
        self.assertNotIn("Sensitive investigation detail", str(payload))

    def test_soar_response_sanitizer_redacts_credentials(self):
        sanitized = _sanitize_soar_data(
            {
                "status": "completed",
                "access_token": "secret-token",
                "nested": {"authorization": "Bearer secret"},
            }
        )
        self.assertEqual(sanitized["status"], "completed")
        self.assertEqual(sanitized["access_token"], "[redacted]")
        self.assertEqual(sanitized["nested"]["authorization"], "[redacted]")

    def test_outbound_proxy_builds_authenticated_urls_without_exposing_password(self):
        settings_obj = InstanceProxySettings.get_solo()
        settings_obj.enabled = True
        settings_obj.host = "https://proxy.example.test"
        settings_obj.port = 8443
        settings_obj.username = "proxy user"
        settings_obj.set_password("proxy p@ss")
        settings_obj.save()

        expected = "https://proxy%20user:proxy%20p%40ss@proxy.example.test:8443"
        self.assertEqual(build_outbound_proxies(), {"http": expected, "https": expected})

        admin = User.objects.create_user(username="proxy-admin", password="StrongPass-Proxy!", is_staff=True)
        self.authenticate(admin)
        response = self.client.get("/api/settings/instance/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("password", response.data["proxy"])
        self.assertNotIn("proxy p@ss", str(response.data))

    def test_proxy_settings_reject_credentials_or_port_embedded_in_host(self):
        admin = User.objects.create_user(username="proxy-validator", password="StrongPass-Proxy2!", is_staff=True)
        self.authenticate(admin)

        credentials = self.client.put(
            "/api/settings/instance/proxy/",
            {"enabled": True, "host": "http://user:secret@proxy.example.test", "port": 8080},
            format="json",
        )
        embedded_port = self.client.put(
            "/api/settings/instance/proxy/",
            {"enabled": True, "host": "proxy.example.test:8080", "port": 8080},
            format="json",
        )

        self.assertEqual(credentials.status_code, 400)
        self.assertEqual(embedded_port.status_code, 400)

    @patch("core.services_splunk_hec.requests.post")
    def test_splunk_hec_uses_proxy_auth_and_sanitized_audit_payload(self, post):
        proxy = InstanceProxySettings.get_solo()
        proxy.enabled = True
        proxy.host = "proxy.example.test"
        proxy.port = 8080
        proxy.username = "proxy-user"
        proxy.set_password("proxy-secret")
        proxy.save()

        splunk = InstanceSplunkHecSettings.get_solo()
        splunk.enabled = True
        splunk.endpoint = "http://splunk.example.test:8088/services/collector"
        splunk.index = "doko"
        splunk.set_token("hec-secret")
        splunk.save()

        audit_log = AuditLog.objects.create(
            created_at=timezone.now(),
            action="case.updated",
            object_type="case",
            object_id="case-id",
            object_repr="sensitive case title",
            metadata={"description": "sensitive description", "case_id": "case-id"},
        )
        payload = build_audit_log_hec_payload(audit_log, splunk)
        response = Mock(status_code=200)
        response.json.return_value = {"code": 0, "text": "Success"}
        post.return_value = response

        send_payload_to_splunk_hec(splunk, payload)

        post.assert_called_once_with(
            splunk.endpoint,
            headers={"Authorization": "Splunk hec-secret", "Content-Type": "application/json"},
            json=payload,
            timeout=10,
            verify=True,
            proxies={
                "http": "http://proxy-user:proxy-secret@proxy.example.test:8080",
                "https": "http://proxy-user:proxy-secret@proxy.example.test:8080",
            },
        )
        self.assertNotIn("object_repr", payload["event"])
        self.assertEqual(payload["event"]["metadata"]["description"], "[redacted]")

    def test_splunk_hec_reaches_collector_through_configured_proxy(self):
        received = {}

        class ProxyHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received["path"] = self.path
                received["headers"] = dict(self.headers)
                received["body"] = json.loads(self.rfile.read(length))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"text":"Success","code":0}')

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            proxy = InstanceProxySettings.get_solo()
            proxy.enabled = True
            proxy.host = "127.0.0.1"
            proxy.port = server.server_port
            proxy.username = "proxy-user"
            proxy.set_password("proxy-secret")
            proxy.save()

            ok, detail = test_splunk_hec_connection(
                {
                    "endpoint": "http://splunk.example.test:8088/services/collector",
                    "token": "hec-secret",
                    "index": "doko",
                }
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertTrue(ok)
        self.assertEqual(detail, "Connection successful.")
        self.assertEqual(received["path"], "http://splunk.example.test:8088/services/collector")
        self.assertEqual(received["headers"]["Authorization"], "Splunk hec-secret")
        self.assertTrue(received["headers"]["Proxy-Authorization"].startswith("Basic "))
        self.assertEqual(received["body"]["index"], "doko")

    def test_internal_http_llm_request_and_response(self):
        received = {}

        class LlmHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received["path"] = self.path
                received["authorization"] = self.headers.get("Authorization")
                received["body"] = json.loads(self.rfile.read(length))
                body = json.dumps({"choices": [{"message": {"content": "Mock answer"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), LlmHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            provider = AIProvider.objects.create(
                name="Local test LLM",
                code="local-test-llm",
                provider_kind="openai_compatible",
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                default_model="test-model",
            )
            provider.set_api_key("llm-secret")
            provider.save(update_fields=["api_key_secret_ref"])
            answer = LLMService(provider).generate(system_prompt="System", user_prompt="User")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(answer, "Mock answer")
        self.assertEqual(received["path"], "/v1/chat/completions")
        self.assertEqual(received["authorization"], "Bearer llm-secret")
        self.assertEqual(received["body"]["model"], "test-model")
        self.assertEqual(received["body"]["messages"][1]["content"], "User")

    def test_internal_http_soar_template_execution(self):
        received = {}

        class SoarHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received["path"] = self.path
                received["authorization"] = self.headers.get("Authorization")
                received["body"] = json.loads(self.rfile.read(length))
                body = json.dumps(
                    {
                        "run_id": "run-1",
                        "status": "completed",
                        "outputs": {"verdict": "benign"},
                        "access_token": "remote-secret",
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), SoarHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            provider = SOARProvider.objects.create(
                name="Local test SOAR",
                code="local-test-soar",
                provider_kind="generic_http",
                base_url=f"http://127.0.0.1:{server.server_port}",
                auth_type="bearer",
                auth_secret_ref=encrypt_secret("soar-secret"),
                request_config={
                    "method": "POST",
                    "url_template": "{base_url}/launch",
                    "body_template": {
                        "playbook": "{template.remote_template_code}",
                        "target": "{variables.target}",
                    },
                },
            )
            template = InvestigationTemplate.objects.create(
                code="local-test-template",
                name="Local test template",
                entity_type="ip",
                target_kind="single",
                soar_provider=provider,
                remote_template_code="enrich-ip",
            )
            result = SOARService(provider).execute_template(template, {"target": "203.0.113.10"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(result["status"], "success")
        self.assertEqual(received["path"], "/launch")
        self.assertEqual(received["authorization"], "Bearer soar-secret")
        self.assertEqual(received["body"]["playbook"], "enrich-ip")
        self.assertEqual(received["body"]["remote_template_code"], "enrich-ip")
        self.assertEqual(received["body"]["target"], "203.0.113.10")
        self.assertEqual(result["response"]["access_token"], "[redacted]")

    def _capture_soar_launch(
        self,
        provider,
        template,
        variables=None,
        *,
        prompt="Investigate",
        run=None,
    ):
        service = SOARService(provider)
        with patch.object(
            service,
            "_perform_request",
            return_value={
                "request": {"method": "POST"},
                "response": {"run_id": "run-1", "status": "running"},
            },
        ) as perform_request:
            result = service.launch_execution(
                run=run,
                template=template,
                variables=variables or {},
                prompt=prompt,
            )

        request_config, context = perform_request.call_args.args[:2]
        body = service._render_value(request_config.get("body_template"), context)
        return request_config, body, result

    def test_explicit_chat_command_sends_trailing_text_as_doko_output(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-command-output",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
        )
        template = InvestigationTemplate(
            code="user-activity",
            name="User activity",
            entity_type="user",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="local/user_activity",
            default_variables={"container_id": "47005"},
            input_mapping={
                "inputs": {
                    "doko_output": {"from_variable": "doko_output"},
                },
            },
            execution_config={
                "launch_fields": {
                    "target_object_field": "container_id",
                    "input_payload_field": "inputs",
                    "input_variable_name": "doko_output",
                },
            },
        )
        run = Mock(
            id="run-1",
            request_id="request-1",
            provider_execution={
                "request_hints": {"chat_command": "/user_activity"},
            },
        )

        _, body, _ = self._capture_soar_launch(
            provider,
            template,
            prompt="toto",
            run=run,
        )

        self.assertEqual(
            body,
            {
                "run": True,
                "playbook_id": "local/user_activity",
                "container_id": 47005,
                "inputs": {"doko_output": "toto"},
            },
        )

    def test_explicit_chat_command_sends_empty_doko_output_without_trailing_text(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-empty-command-output",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
        )
        template = InvestigationTemplate(
            code="user-activity-empty",
            name="User activity empty",
            entity_type="user",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="local/user_activity",
            default_variables={"container_id": "47005"},
            input_mapping={
                "inputs": {
                    "doko_output": {"from_variable": "doko_output"},
                },
            },
            execution_config={
                "launch_fields": {
                    "target_object_field": "container_id",
                    "input_payload_field": "inputs",
                    "input_variable_name": "doko_output",
                },
            },
        )
        run = Mock(
            id="run-2",
            request_id="request-2",
            provider_execution={
                "request_hints": {"chat_command": "/user_activity"},
            },
        )

        _, body, _ = self._capture_soar_launch(
            provider,
            template,
            prompt="",
            run=run,
        )

        self.assertEqual(
            body,
            {
                "run": True,
                "playbook_id": "local/user_activity",
                "container_id": 47005,
                "inputs": {"doko_output": ""},
            },
        )

    def test_non_command_soar_launch_does_not_send_prompt_as_doko_output(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-no-command-output",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
        )
        template = InvestigationTemplate(
            code="user-activity-no-command",
            name="User activity no command",
            entity_type="user",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="local/user_activity",
            default_variables={"container_id": "47005"},
            input_mapping={
                "inputs": {
                    "doko_output": {"from_variable": "doko_output"},
                },
            },
            execution_config={
                "launch_fields": {
                    "target_object_field": "container_id",
                    "input_payload_field": "inputs",
                    "input_variable_name": "doko_output",
                },
            },
        )
        run = Mock(
            id="run-3",
            request_id="request-3",
            provider_execution={},
        )

        _, body, _ = self._capture_soar_launch(
            provider,
            template,
            prompt="conversation content that must stay in Doko",
            run=run,
        )

        self.assertEqual(
            body,
            {
                "run": True,
                "playbook_id": "local/user_activity",
                "container_id": 47005,
            },
        )

    def test_explicit_splunk_chat_command_waits_with_provider_defaults(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-command-wait",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
            timeout_seconds=30,
        )
        template = InvestigationTemplate(
            code="user-activity-wait",
            name="User activity wait",
            entity_type="user",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="local/user_activity",
            execution_mode="provider_default",
            execution_config={},
        )
        run = Mock(
            provider_execution={
                "request_hints": {"chat_command": "/user_activity"},
            },
        )
        action = Mock(
            template=template,
            status="running",
            remote_status="running",
        )

        def complete_action(current_action, **_kwargs):
            current_action.status = "completed"
            current_action.remote_status = "success"
            current_action.output_payload = {"outputs": ["result"]}
            return current_action

        with patch("core.services_chat.time.sleep"), patch(
            "core.services_chat._refresh_run_or_raise_cancelled",
            return_value=run,
        ), patch(
            "core.services_chat.refresh_chat_action_run",
            side_effect=complete_action,
        ) as refresh_action:
            result = _wait_for_action_completion(run, action)

        refresh_action.assert_called_once_with(action, publish_result=False)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.output_payload, {"outputs": ["result"]})

    def test_explicit_n8n_chat_command_waits_with_provider_defaults(self):
        provider = SOARProvider(
            name="n8n",
            code="n8n-command-wait",
            provider_kind="n8n",
            base_url="https://n8n.example.test",
            auth_type="none",
            timeout_seconds=30,
        )
        template = InvestigationTemplate(
            code="n8n-user-activity-wait",
            name="n8n user activity wait",
            entity_type="user",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="user-activity",
            execution_mode="provider_default",
            execution_config={},
        )
        run = Mock(
            provider_execution={
                "request_hints": {"chat_command": "/user_activity"},
            },
        )
        action = Mock(
            template=template,
            status="running",
            remote_run_id="n8n-run-1",
            remote_status="running",
        )

        def complete_action(current_action, **_kwargs):
            current_action.status = "completed"
            current_action.remote_status = "success"
            current_action.output_payload = {"outputs": ["result"]}
            return current_action

        with patch("core.services_chat.time.sleep"), patch(
            "core.services_chat._refresh_run_or_raise_cancelled",
            return_value=run,
        ), patch(
            "core.services_chat.refresh_chat_action_run",
            side_effect=complete_action,
        ) as refresh_action:
            result = _wait_for_action_completion(run, action)

        self.assertEqual(refresh_action.call_count, 1)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.output_payload, {"outputs": ["result"]})

    def test_splunk_soar_poll_uses_playbook_run_endpoint_by_default(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-default-poll",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
            status_config={},
        )
        template = InvestigationTemplate(
            code="user-activity-poll",
            name="User activity poll",
            entity_type="user",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="local/user_activity",
        )
        service = SOARService(provider)

        with patch.object(
            service,
            "_perform_request",
            return_value={
                "request": {"method": "GET"},
                "response": {
                    "id": 17,
                    "status": "success",
                    "outputs": ['{"user_id": [23]}'],
                },
            },
        ) as perform_request:
            result = service.poll_execution(
                template=template,
                provider_execution={
                    "external_run_id": "17",
                    "remote_template_code": "local/user_activity",
                    "status": "running",
                    "variables": {},
                    "launch_request": {"method": "POST"},
                    "launch_response": {
                        "playbook_run_id": "17",
                        "received": True,
                    },
                },
            )

        request_config = perform_request.call_args.args[0]
        self.assertEqual(request_config["method"], "GET")
        self.assertEqual(
            request_config["url_template"],
            "{base_url}/rest/playbook_run/{remote_run_id}",
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["poll_response"]["outputs"], ['{"user_id": [23]}'])

    def test_splunk_soar_launch_protects_template_playbook_and_default_container(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-soar",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
            request_config={
                "method": "POST",
                "url_template": "{base_url}",
                "body_template": {"payload": "{variables}"},
            },
        )
        template = InvestigationTemplate(
            code="splunk-template",
            name="Splunk template",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="local/test",
            default_variables={"target_object_id": "47005", "container_id": "47005"},
            input_mapping={
                "playbook_id": {"from_variable": "playbook_id"},
                "container_id": {"from_variable": "container_id"},
                "scope": {"value": "all"},
                "inputs": {"value": {"doko_output": "safe"}},
            },
            execution_config={
                "launch_fields": {
                    "remote_template_field": "playbook_id",
                    "target_object_field": "container_id",
                },
                "required_launch_fields": ["container_id"],
            },
        )

        request_config, body, result = self._capture_soar_launch(
            provider,
            template,
            {
                "playbook_id": "local/other",
                "playbook_name": "local/other",
                "target_object_id": "12345",
                "container_id": "12345",
                "unrequested_data": "must-not-leave-doko",
            },
        )

        self.assertEqual(request_config["method"], "POST")
        self.assertEqual(request_config["url_template"], "{base_url}/rest/playbook_run")
        self.assertEqual(
            body,
            {
                "run": True,
                "playbook_id": "local/test",
                "container_id": 47005,
                "scope": "all",
                "inputs": {"doko_output": "safe"},
            },
        )
        self.assertEqual(result["remote_template_code"], "local/test")

    def test_splunk_soar_launch_uses_runtime_container_without_template_default(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-runtime-target",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
        )
        template = InvestigationTemplate(
            code="runtime-target",
            name="Runtime target",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="local/runtime",
            execution_config={
                "launch_fields": {"target_object_field": "container_id"},
                "required_launch_fields": ["container_id"],
            },
        )

        _, body, _ = self._capture_soar_launch(
            provider,
            template,
            {"target_object_id": "12345"},
        )

        self.assertEqual(body["container_id"], 12345)

    def test_splunk_soar_launch_rejects_invalid_container_before_network(self):
        provider = SOARProvider(
            name="Splunk SOAR",
            code="splunk-invalid-target",
            provider_kind="splunk_soar",
            base_url="https://soar.example.test",
            auth_type="none",
        )

        for target in ("", "abc", "0", "-1"):
            with self.subTest(target=target):
                template = InvestigationTemplate(
                    code=f"invalid-{target or 'empty'}",
                    name="Invalid target",
                    entity_type="ip",
                    target_kind="single",
                    soar_provider=provider,
                    remote_template_code="local/test",
                    default_variables={"container_id": target},
                    execution_config={
                        "launch_fields": {"target_object_field": "container_id"},
                    },
                )
                service = SOARService(provider)
                with patch.object(service, "_perform_request") as perform_request:
                    with self.assertRaises(ValidationError):
                        service.launch_execution(
                            run=None,
                            template=template,
                            variables={},
                            prompt="Investigate",
                        )
                perform_request.assert_not_called()

    def test_n8n_launch_uses_relative_webhook_path(self):
        provider = SOARProvider(
            name="n8n",
            code="n8n",
            provider_kind="n8n",
            base_url="https://n8n.example.test",
            auth_type="none",
            request_config={
                "method": "POST",
                "url_template": "{base_url}/rest/playbook_run",
            },
        )
        template = InvestigationTemplate(
            code="n8n-template",
            name="n8n template",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="doko/investigate",
            input_mapping={"observable": {"from_variable": "observable"}},
        )

        request_config, body, _ = self._capture_soar_launch(
            provider,
            template,
            {"observable": "203.0.113.10"},
        )

        self.assertEqual(request_config["url_template"], "{base_url}/webhook/doko/investigate")
        self.assertEqual(body, {"observable": "203.0.113.10"})

    def test_soar_runtime_empty_value_preserves_template_default(self):
        provider = SOARProvider(
            name="n8n",
            code="n8n-default-value",
            provider_kind="n8n",
            base_url="https://n8n.example.test",
            auth_type="none",
        )
        template = InvestigationTemplate(
            code="default-value",
            name="Default value",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="investigate",
            default_variables={"observable": "203.0.113.10"},
            input_mapping={"observable": {"from_variable": "observable"}},
        )

        _, body, _ = self._capture_soar_launch(
            provider,
            template,
            {"observable": ""},
        )

        self.assertEqual(body, {"observable": "203.0.113.10"})

    def test_n8n_launch_rejects_unsafe_webhook_paths_before_network(self):
        provider = SOARProvider(
            name="n8n",
            code="n8n-unsafe",
            provider_kind="n8n",
            base_url="https://n8n.example.test",
            auth_type="none",
        )

        for path in ("https://evil.test/hook", "hook?x=1", "hook#fragment", "hook\\child", "../hook", "/hook", "hook/", "hook//child"):
            with self.subTest(path=path):
                template = InvestigationTemplate(
                    code="unsafe-path",
                    name="Unsafe path",
                    entity_type="ip",
                    target_kind="single",
                    soar_provider=provider,
                    remote_template_code=path,
                    input_mapping={"observable": {"value": "203.0.113.10"}},
                )
                service = SOARService(provider)
                with patch.object(service, "_perform_request") as perform_request:
                    with self.assertRaises(ValidationError):
                        service.launch_execution(
                            run=None,
                            template=template,
                            variables={},
                            prompt="Investigate",
                        )
                perform_request.assert_not_called()

    def test_generic_soar_requires_explicit_launch_request(self):
        provider = SOARProvider(
            name="Generic",
            code="generic-missing-request",
            provider_kind="generic_http",
            base_url="https://generic.example.test",
            auth_type="none",
        )
        template = InvestigationTemplate(
            code="generic-template",
            name="Generic template",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="remote-template",
        )
        service = SOARService(provider)

        with patch.object(service, "_perform_request") as perform_request:
            with self.assertRaisesMessage(
                ValidationError,
                "Generic SOAR provider launch request is not configured.",
            ):
                service.launch_execution(
                    run=None,
                    template=template,
                    variables={},
                    prompt="Investigate",
                )

        perform_request.assert_not_called()

    def test_generic_soar_payload_placeholders_receive_validated_launch_payload(self):
        for placeholder in ("{variables}", "{launch_payload}"):
            with self.subTest(placeholder=placeholder):
                provider = SOARProvider(
                    name="Generic",
                    code="generic-payload",
                    provider_kind="generic_http",
                    base_url="https://generic.example.test",
                    auth_type="none",
                    request_config={
                        "method": "POST",
                        "url_template": "{base_url}/launch",
                        "body_template": {
                            "payload": placeholder,
                            "source": "doko",
                        },
                    },
                )
                template = InvestigationTemplate(
                    code="generic-payload-template",
                    name="Generic payload template",
                    entity_type="ip",
                    target_kind="single",
                    soar_provider=provider,
                    remote_template_code="remote-template",
                    default_variables={"container_id": "47005"},
                    input_mapping={
                        "container_id": {"from_variable": "container_id"},
                        "observable": {"from_variable": "observable"},
                    },
                    execution_config={
                        "launch_fields": {"target_object_field": "container_id"},
                        "required_launch_fields": ["container_id"],
                    },
                )

                _, body, _ = self._capture_soar_launch(
                    provider,
                    template,
                    {"container_id": "12345", "observable": "203.0.113.10"},
                )

                self.assertEqual(
                    body,
                    {
                        "payload": {
                            "container_id": "47005",
                            "observable": "203.0.113.10",
                        },
                        "source": "doko",
                    },
                )

    def test_generic_soar_preserves_existing_body_merge_modes(self):
        cases = (
            (
                {
                    "method": "POST",
                    "url_template": "{base_url}/launch",
                },
                {"observable": "203.0.113.10"},
            ),
            (
                {
                    "method": "POST",
                    "url_template": "{base_url}/launch",
                    "body_template": {"source": "doko"},
                },
                {"observable": "203.0.113.10", "source": "doko"},
            ),
            (
                {
                    "method": "POST",
                    "url_template": "{base_url}/launch",
                    "body_template": {"payload": {"source": "doko"}},
                },
                {
                    "payload": {
                        "observable": "203.0.113.10",
                        "source": "doko",
                    }
                },
            ),
        )

        for request_config, expected_body in cases:
            with self.subTest(request_config=request_config):
                provider = SOARProvider(
                    name="Generic",
                    code="generic-body-merge",
                    provider_kind="generic_http",
                    base_url="https://generic.example.test",
                    auth_type="none",
                    request_config=request_config,
                )
                template = InvestigationTemplate(
                    code="generic-body-template",
                    name="Generic body template",
                    entity_type="ip",
                    target_kind="single",
                    soar_provider=provider,
                    remote_template_code="remote-template",
                    input_mapping={
                        "observable": {"from_variable": "observable"},
                    },
                )

                _, body, _ = self._capture_soar_launch(
                    provider,
                    template,
                    {"observable": "203.0.113.10"},
                )

                self.assertEqual(body, expected_body)

    def test_legacy_xsoar_provider_keeps_generic_request_behavior(self):
        provider = SOARProvider(
            name="Legacy XSOAR",
            code="legacy-xsoar",
            provider_kind="xsoar",
            base_url="https://xsoar.example.test",
            auth_type="none",
            request_config={
                "method": "POST",
                "url_template": "{base_url}/legacy-launch",
                "body_template": {"payload": "{launch_payload}"},
            },
        )
        template = InvestigationTemplate(
            code="legacy-template",
            name="Legacy template",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="legacy-playbook",
        )

        request_config, body, _ = self._capture_soar_launch(provider, template)

        self.assertEqual(request_config["url_template"], "{base_url}/legacy-launch")
        self.assertEqual(body, {"payload": {"remote_template_code": "legacy-playbook"}})

    def test_unknown_soar_provider_kind_is_rejected_before_network(self):
        provider = SOARProvider(
            name="Unknown",
            code="unknown-provider",
            provider_kind="unexpected",
            base_url="https://unknown.example.test",
            auth_type="none",
            request_config={
                "method": "POST",
                "url_template": "{base_url}/launch",
                "body_template": {"payload": "{variables}"},
            },
        )
        template = InvestigationTemplate(
            code="unknown-template",
            name="Unknown template",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="remote-template",
        )
        service = SOARService(provider)

        with patch.object(service, "_perform_request") as perform_request:
            with self.assertRaises(ValidationError):
                service.launch_execution(
                    run=None,
                    template=template,
                    variables={},
                    prompt="Investigate",
                )

        perform_request.assert_not_called()

    @patch("core.services_splunk_hec.requests.post")
    def test_splunk_hec_test_reports_success_and_hides_network_details(self, post):
        post.return_value = Mock(status_code=200)
        post.return_value.json.return_value = {"code": 0, "text": "Success"}
        ok, detail = test_splunk_hec_connection(
            {"endpoint": "http://splunk.example.test:8088/services/collector", "token": "hec-secret"}
        )
        self.assertTrue(ok)
        self.assertEqual(detail, "Connection successful.")

        import requests

        post.side_effect = requests.exceptions.ProxyError("proxy-user:proxy-secret@proxy.example.test")
        ok, detail = test_splunk_hec_connection(
            {"endpoint": "http://splunk.example.test:8088/services/collector", "token": "hec-secret"}
        )
        self.assertFalse(ok)
        self.assertIn("outbound proxy", detail)
        self.assertNotIn("proxy-secret", detail)

    def test_role_permission_update_rejects_unknown_ids(self):
        serializer = RoleSerializer(
            data={
                "name": "invalid-permission-role",
                "permission_ids": [999999],
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("permission_ids", serializer.errors)

    def test_permissions_from_different_roles_do_not_mix_customers(self):
        self.grant(self.user_a, self.customer_a, "case.view", "alert.view")
        self.grant(self.user_a, self.customer_b, "hunt.view")

        case_a = Case.objects.create(title="Visible case", customer=self.customer_a)
        case_b = Case.objects.create(title="Hidden case", customer=self.customer_b)
        alert_a = Alert.objects.create(title="Visible alert", customer=self.customer_a)
        alert_b = Alert.objects.create(title="Hidden alert", customer=self.customer_b)
        hunt_a = Hunt.objects.create(title="Hidden hunt", customer=self.customer_a)
        hunt_b = Hunt.objects.create(title="Visible hunt", customer=self.customer_b)

        self.assertEqual(
            {str(value) for value in get_permitted_customer_ids(self.user_a, "case.view")},
            {str(self.customer_a.id)},
        )

        self.authenticate(self.user_a)
        cases = self.client.get("/api/cases/").data
        alerts = self.client.get("/api/alerts/").data
        hunts = self.client.get("/api/hunts/").data

        case_results = cases.get("results", cases)
        alert_results = alerts.get("results", alerts)
        hunt_results = hunts.get("results", hunts)
        self.assertEqual({str(item["id"]) for item in case_results}, {str(case_a.id)})
        self.assertEqual({str(item["id"]) for item in alert_results}, {str(alert_a.id)})
        self.assertEqual({str(item["id"]) for item in hunt_results}, {str(hunt_b.id)})
        self.assertNotIn(str(case_b.id), str(cases))
        self.assertNotIn(str(alert_b.id), str(alerts))
        self.assertNotIn(str(hunt_a.id), str(hunts))

    def test_scoped_catbot_comment_permissions_apply_to_target_customer(self):
        self.grant(
            self.user_a,
            self.customer_a,
            "chat.use",
            "chat.comment.case.generate",
            "chat.comment.case.post",
            "case.view",
        )
        case_a = Case.objects.create(title="Allowed", customer=self.customer_a)
        case_b = Case.objects.create(title="Denied", customer=self.customer_b)
        provider = AIProvider.objects.create(
            name="Draft test provider",
            code="draft-test-provider",
            base_url="http://127.0.0.1:1/v1",
            default_model="test",
        )
        session = ChatSession.objects.create(user=self.user_a, client_tab_id="test")
        snapshot = ChatContextSnapshot.objects.create(
            session=session,
            user=self.user_a,
            page_type="case",
            object_id=str(case_a.id),
            context_payload={},
        )
        run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            request_id="request-1",
            client_tab_id="test",
            prompt="test",
            provider=provider,
        )
        draft = ChatGeneratedDraft.objects.create(
            run=run,
            target_type="case_comment",
            target_id=str(case_a.id),
            content="<p>Generated note</p>",
        )

        self.assertTrue(
            user_has_draft_target_permission(
                self.user_a,
                "case_comment",
                str(case_a.id),
                "post",
            )
        )
        self.assertFalse(
            user_has_draft_target_permission(
                self.user_a,
                "case_comment",
                str(case_b.id),
                "post",
            )
        )
        post_generated_draft(user=self.user_a, draft=draft)
        self.assertTrue(Comment.objects.filter(case=case_a, author_label="Catbot").exists())

    def test_catbot_uses_recent_conversation_without_crossing_sessions(self):
        provider = AIProvider.objects.create(
            name="History test provider",
            code="history-test-provider",
            base_url="http://127.0.0.1:1/v1",
            default_model="test",
        )
        session = ChatSession.objects.create(user=self.user_a, client_tab_id="history")
        snapshot = ChatContextSnapshot.objects.create(session=session, user=self.user_a, context_payload={})
        run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            provider=provider,
            request_id="current-request",
            client_tab_id="history",
            prompt="Continue",
        )
        for index in range(14):
            ChatMessage.objects.create(
                session=session,
                role="user" if index % 2 == 0 else "assistant",
                content=f"message-{index}",
                metadata={"request_id": f"previous-{index}"},
            )
        ChatMessage.objects.create(
            session=session,
            role="user",
            content="current-message",
            metadata={"request_id": "current-request"},
        )
        other_session = ChatSession.objects.create(user=self.user_a, client_tab_id="other")
        ChatMessage.objects.create(session=other_session, role="user", content="other-session-secret")

        history = _build_recent_conversation_history(run)
        prompt = _format_prompt({}, run.prompt, history)
        self.assertEqual(len(history), 12)
        self.assertEqual(history[0]["content"], "message-2")
        self.assertEqual(history[-1]["content"], "message-13")
        self.assertNotIn("current-message", prompt)
        self.assertNotIn("other-session-secret", prompt)
        self.assertIn("message-13", prompt)

    def test_catbot_pairs_each_response_with_its_request(self):
        provider = AIProvider.objects.create(
            name="Message ordering provider",
            code="message-ordering-provider",
            base_url="http://127.0.0.1:1/v1",
            default_model="test",
        )
        session = ChatSession.objects.create(user=self.user_a, client_tab_id="ordering")
        snapshot = ChatContextSnapshot.objects.create(
            session=session,
            user=self.user_a,
            context_payload={},
        )
        first_run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            provider=provider,
            request_id="request-1",
            client_tab_id="ordering",
            prompt="First",
            status="completed",
        )
        second_run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            provider=provider,
            request_id="request-2",
            client_tab_id="ordering",
            prompt="Second",
            status="completed",
        )
        ChatMessage.objects.create(
            session=session,
            role="user",
            content="user-1",
            metadata={"request_id": "request-1"},
        )
        ChatMessage.objects.create(
            session=session,
            role="user",
            content="user-2",
            metadata={"request_id": "request-2"},
        )
        ChatMessage.objects.create(
            session=session,
            role="assistant",
            content="assistant-1",
            metadata={"run_id": str(first_run.id)},
        )
        ChatMessage.objects.create(
            session=session,
            role="assistant",
            content="assistant-2",
            metadata={"run_id": str(second_run.id)},
        )

        data = ChatSessionSerializer(session).data

        self.assertEqual(
            [message["content"] for message in data["messages"]],
            ["user-1", "assistant-1", "user-2", "assistant-2"],
        )
        self.assertEqual(data["messages"][1]["metadata"]["request_id"], "request-1")
        self.assertEqual(data["messages"][3]["metadata"]["request_id"], "request-2")

    @patch("core.services_chat._select_investigation_template_with_llm")
    @patch("core.services_chat.plan_chat_read_operation", return_value={"operation": "none"})
    @patch("core.services_chat.LLMService.generate", return_value="Normal answer")
    def test_normal_catbot_prompt_does_not_select_soar_template(
        self,
        _generate,
        _plan,
        select_template,
    ):
        provider = AIProvider.objects.create(
            name="Normal prompt provider",
            code="normal-prompt-provider",
            base_url="http://127.0.0.1:1/v1",
            default_model="test",
        )
        session = ChatSession.objects.create(user=self.user_a, client_tab_id="normal-prompt")
        snapshot = ChatContextSnapshot.objects.create(
            session=session,
            user=self.user_a,
            context_payload={"page_type": "global"},
        )
        run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            provider=provider,
            request_id="normal-request",
            client_tab_id="normal-prompt",
            prompt="Summarize recent cases",
        )

        execute_chat_run(run)

        run.refresh_from_db()
        self.assertEqual(run.status, "completed")
        self.assertEqual(run.response_text, "Normal answer")
        self.assertIn("plain text", _generate.call_args.kwargs["system_prompt"])
        select_template.assert_not_called()

    def test_catbot_rejects_a_second_active_run_for_the_same_session(self):
        self.grant(self.user_a, self.customer_a, "chat.use", "chat.llm.use")
        self.authenticate(self.user_a)
        provider = AIProvider.objects.create(
            name="Concurrent run provider",
            code="concurrent-run-provider",
            base_url="http://127.0.0.1:1/v1",
            default_model="test",
        )
        session = ChatSession.objects.create(user=self.user_a, client_tab_id="concurrent")
        snapshot = ChatContextSnapshot.objects.create(
            session=session,
            user=self.user_a,
            context_payload={},
        )
        active_run = ChatRun.objects.create(
            session=session,
            snapshot=snapshot,
            user=self.user_a,
            provider=provider,
            request_id="active-request",
            client_tab_id="concurrent",
            prompt="First",
            status="running",
        )

        response = self.client.post(
            f"/api/chat/sessions/{session.id}/runs",
            {
                "client_tab_id": "concurrent",
                "request_id": "second-request",
                "message": "Second",
                "page_type": "global",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["run"]["id"], str(active_run.id))

    def test_automation_condition_operators(self):
        target = Case.objects.create(
            title="Suspicious endpoint activity",
            customer=self.customer_a,
            iocs=[{"key": "ip", "value": "203.0.113.1"}, {"key": "domain", "value": "example.test"}],
        )
        checks = [
            ("title", "EQUAL", "Suspicious endpoint activity"),
            ("title", "NOT EQUAL", "Benign"),
            ("title", "CONTAINS", "endpoint"),
            ("title", "DOES NOT CONTAIN", "benign"),
            ("ioc_count", "GREATER THAN", 1),
            ("ioc_count", "LESS THAN", 3),
            ("ioc_count", "BETWEEN", {"from": 1, "to": 2}),
        ]
        for field, operator, value in checks:
            with self.subTest(operator=operator):
                rule = AutomationRule(
                    scope="case",
                    conditions={
                        "operator": "AND",
                        "children": [{"field": field, "operator": operator, "value": value}],
                    },
                )
                self.assertTrue(
                    evaluate_rule_conditions(
                        rule,
                        AutomationContext(scope="case", target=target, event="case.updated"),
                    )
                )

    def test_automation_actions_execute_for_cases_alerts_and_hunts(self):
        Severity.objects.update_or_create(code="critical", defaults={"label": "Critical", "is_active": True})
        Classification.objects.update_or_create(code="malware", defaults={"label": "Malware", "is_active": True})
        workbook = WorkbookTemplate.objects.create(name="Automation workbook")
        WorkbookTemplateItem.objects.create(template=workbook, label="Review", order=0)
        case = Case.objects.create(title="Case automation", customer=self.customer_a)
        alert = Alert.objects.create(title="Alert automation", customer=self.customer_a, case=case)
        hunt = Hunt.objects.create(title="Hunt automation", customer=self.customer_a)

        rules = [
            AutomationRule.objects.create(
                name="case-actions",
                scope="case",
                conditions={"operator": "AND", "children": [{"field": "event", "operator": "EQUAL", "value": "case.updated"}]},
                actions=[
                    {"type": "add_comment", "body": "Case automation note"},
                    {"type": "change_status", "value": "in_progress"},
                    {"type": "change_classification", "value": "malware"},
                    {"type": "change_severity", "value": "critical"},
                    {"type": "apply_workbook_template", "workbook_template_id": str(workbook.id)},
                    {"type": "exchange_message", "body": "Saved Exchange", "send_mode": "save"},
                ],
            ),
            AutomationRule.objects.create(
                name="alert-actions",
                scope="alert",
                conditions={"operator": "AND", "children": [{"field": "event", "operator": "EQUAL", "value": "alert.updated"}]},
                actions=[
                    {"type": "add_comment", "body": "Alert automation note"},
                    {"type": "change_status", "value": "in_progress"},
                    {"type": "change_classification", "value": "malware"},
                    {"type": "change_severity", "value": "critical"},
                ],
            ),
            AutomationRule.objects.create(
                name="hunt-actions",
                scope="hunt",
                conditions={"operator": "AND", "children": [{"field": "event", "operator": "EQUAL", "value": "hunt.updated"}]},
                actions=[
                    {"type": "add_comment", "body": "Hunt automation note"},
                    {"type": "change_status", "value": "in_progress"},
                ],
            ),
        ]

        case_logs = run_automation_rules_for_event(scope="case", target=case, event="case.updated", rule_ids=[rules[0].id])
        alert_logs = run_automation_rules_for_event(scope="alert", target=alert, event="alert.updated", rule_ids=[rules[1].id])
        hunt_logs = run_automation_rules_for_event(scope="hunt", target=hunt, event="hunt.updated", rule_ids=[rules[2].id])

        self.assertEqual(case_logs[0].status, AutomationExecutionLog.Status.SUCCESS)
        self.assertEqual(alert_logs[0].status, AutomationExecutionLog.Status.SUCCESS)
        self.assertEqual(hunt_logs[0].status, AutomationExecutionLog.Status.SUCCESS)
        case.refresh_from_db()
        alert.refresh_from_db()
        hunt.refresh_from_db()
        self.assertEqual((case.status, case.classification, case.severity), ("in_progress", "malware", "critical"))
        self.assertEqual((alert.status, alert.classification, alert.severity), ("in_progress", "malware", "critical"))
        self.assertEqual(hunt.status, "in_progress")
        self.assertTrue(Comment.objects.filter(case=case, author_label="Doko Automation").exists())
        self.assertTrue(AlertComment.objects.filter(alert=alert, author_label="Doko Automation").exists())
        self.assertTrue(HuntJournalEntry.objects.filter(hunt=hunt).exists())
        self.assertTrue(WorkbookInstance.objects.filter(case=case, template=workbook).exists())
        self.assertTrue(CaseExchange.objects.filter(case=case, direction="outbound").exists())

    def test_automation_scope_validation_rejects_impossible_hunt_options(self):
        base = {
            "name": "invalid-hunt-rule",
            "scope": "hunt",
            "is_enabled": True,
            "conditions": {
                "operator": "AND",
                "children": [{"field": "classification", "operator": "EQUAL", "value": "malware"}],
            },
            "actions": [{"type": "change_classification", "value": "malware"}],
        }
        serializer = AutomationRuleSerializer(data=base)
        self.assertFalse(serializer.is_valid())

        base["conditions"] = {"operator": "AND", "children": []}
        base["actions"] = [{
            "type": "run_investigation_template",
            "template_id": "00000000-0000-0000-0000-000000000001",
            "target_source": "manual",
            "target_value": "203.0.113.5",
            "post_result_comment": True,
        }]
        serializer = AutomationRuleSerializer(data=base)
        self.assertFalse(serializer.is_valid())

    def test_automation_investigation_templates_run_for_all_scopes(self):
        provider = SOARProvider.objects.create(
            name="Automation SOAR",
            code="automation-soar",
            base_url="http://127.0.0.1:1",
            auth_type="none",
        )
        template = InvestigationTemplate.objects.create(
            code="automation-investigation",
            name="Automation investigation",
            entity_type="ip",
            target_kind="single",
            soar_provider=provider,
            remote_template_code="lookup-ip",
        )
        targets = {
            "case": Case.objects.create(title="Investigation case", customer=self.customer_a),
            "alert": Alert.objects.create(title="Investigation alert", customer=self.customer_a),
            "hunt": Hunt.objects.create(title="Investigation hunt", customer=self.customer_a),
        }

        with patch(
            "core.services_automation.SOARService.launch_execution",
            return_value={"status": "completed", "external_run_id": "run-1"},
        ) as launch_execution, patch(
            "core.services_automation.SOARService.collect_result",
            return_value={"status": "completed", "outputs": {"verdict": "benign"}},
        ):
            for scope, target in targets.items():
                event = f"{scope}.updated"
                rule = AutomationRule.objects.create(
                    name=f"{scope}-investigation",
                    scope=scope,
                    conditions={"operator": "AND", "children": [{"field": "event", "operator": "EQUAL", "value": event}]},
                    actions=[{
                        "type": "run_investigation_template",
                        "template_id": str(template.id),
                        "target_source": "manual",
                        "target_type": "ip",
                        "target_value": "203.0.113.15",
                    }],
                )
                logs = run_automation_rules_for_event(
                    scope=scope,
                    target=target,
                    event=event,
                    rule_ids=[rule.id],
                )
                self.assertEqual(logs[0].status, AutomationExecutionLog.Status.SUCCESS)

        self.assertEqual(launch_execution.call_count, 3)

    @patch("core.views._run_automation_safely")
    def test_alert_escalation_emits_generic_and_specific_case_events(self, run_automation):
        admin = User.objects.create_user(username="automation-admin", password="StrongPass-Automation!", is_staff=True)
        alert = Alert.objects.create(title="Escalate", customer=self.customer_a)
        self.authenticate(admin)
        response = self.client.post(f"/api/alerts/{alert.id}/escalate/", {}, format="json")
        self.assertEqual(response.status_code, 201)
        case_events = [
            call.kwargs["event"]
            for call in run_automation.call_args_list
            if call.kwargs.get("scope") == "case"
        ]
        self.assertIn("case.created", case_events)
        self.assertIn("case.created_from_alert_escalation", case_events)

    @patch("core.views_connectors.run_hub_request")
    @patch("core.views_connectors._normalize_base_url", return_value="https://api.example.test/")
    def test_connector_sends_only_selected_target_and_redacts_stored_secret(self, normalize_url, run_hub):
        admin = User.objects.create_user(username="connector-admin", password="StrongPass-Connector!", is_staff=True)
        case = Case.objects.create(
            title="Sensitive case title",
            description="Sensitive case description",
            customer=self.customer_a,
            iocs=[{"key": "ip", "value": "203.0.113.50"}],
            assets=[{"key": "host", "value": "host-secret"}],
        )
        instance = ConnectorInstance.objects.create(name="Test connector", created_by=admin)
        instance.encrypted_secret = encrypt_secret("connector-secret")
        instance.save(update_fields=["encrypted_secret"])
        endpoint = ConnectorEndpoint.objects.create(
            instance=instance,
            name="lookup",
            target_type="ioc",
            method="POST",
            base_url="https://api.example.test/",
            path_template="lookup/{{secret}}/{{value}}",
            headers_text=json.dumps({"X-Custom": "prefix-{{secret}}"}),
            body_template={"indicator": "{{value}}", "kind": "{{key}}", "token": "{{secret}}"},
        )
        ConnectorAllowlistDomain.objects.create(domain="api.example.test")
        run_hub.return_value = Mock(
            status_code=200,
            json=Mock(return_value={"results": [{"key": "ip", "value": "203.0.113.50", "http_status": 200, "data": {"ok": True}}]}),
        )
        self.authenticate(admin)

        with patch("core.views_connectors._require_connector_hub_config", return_value=("http://hub:8080", "hmac")):
            response = self.client.post(
                "/api/connectors/run/",
                {
                    "case_id": str(case.id),
                    "target_type": "ioc",
                    "targets": [{"key": "ip", "value": "203.0.113.50"}],
                    "connector_instance_id": str(instance.id),
                    "endpoint_id": str(endpoint.id),
                },
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        sent_payload = run_hub.call_args.kwargs["payload"]
        self.assertEqual(sent_payload["calls"][0]["body"]["indicator"], "203.0.113.50")
        self.assertNotIn(case.title, str(sent_payload))
        self.assertNotIn(case.description, str(sent_payload))
        self.assertNotIn("host-secret", str(sent_payload))
        stored = ConnectorResult.objects.get(case=case)
        self.assertNotIn("connector-secret", str(stored.request_payload))
        self.assertIn("[redacted]", str(stored.request_payload))

        with patch("core.views_connectors._require_connector_hub_config", return_value=("http://hub:8080", "hmac")):
            rejected = self.client.post(
                "/api/connectors/run/",
                {
                    "case_id": str(case.id),
                    "target_type": "ioc",
                    "targets": [{"key": "ip", "value": "198.51.100.99"}],
                    "connector_instance_id": str(instance.id),
                    "endpoint_id": str(endpoint.id),
                },
                format="json",
            )
        self.assertEqual(rejected.status_code, 400)
