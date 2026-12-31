from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class LogoutConfirmModalTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="logout-modal-user",
            email="logout-modal@example.com",
            password="test-password-123",
        )

    def test_logout_confirm_requires_login(self):
        response = self.client.get(reverse("logout_confirm"))

        self.assertRedirects(
            response,
            "{}?next={}".format(
                reverse("account_login"), reverse("logout_confirm")
            ),
        )

    def test_logout_confirm_renders_modal_posting_to_account_logout(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("logout_confirm"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "account/logout_modal.html")
        self.assertContains(response, "<h2>Log out?</h2>", html=True)
        self.assertContains(
            response,
            '<form method="post" action="{}">'.format(
                reverse("account_logout")
            ),
        )
        self.assertContains(response, "csrfmiddlewaretoken")
        self.assertContains(response, "data-modal-close")
        self.assertContains(
            response,
            '<button class="modal-cancel" type="button" data-modal-close>'
            "Cancel</button>",
            html=True,
        )
        self.assertContains(
            response,
            '<button type="submit" class="button-create">Log out</button>',
            html=True,
        )

    def test_sidebar_logout_link_opens_modal_and_keeps_page_fallback(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("purchase_list"))

        self.assertContains(
            response,
            (
                '<a href="{logout}" hx-get="{confirm}" '
                'hx-target="#modal-content">Logout</a>'
            ).format(
                logout=reverse("account_logout"),
                confirm=reverse("logout_confirm"),
            ),
            html=True,
        )

    def test_posting_to_account_logout_ends_the_session(self):
        self.client.force_login(self.user)

        response = self.client.post(reverse("account_logout"))

        self.assertRedirects(response, reverse("home"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_account_logout_page_remains_available_as_fallback(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("account_logout"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "account/logout.html")
        self.assertContains(response, "Sign Out")

    def test_logout_confirm_rejects_anonymous_after_logout(self):
        self.client.force_login(self.user)
        self.client.post(reverse("account_logout"))

        response = self.client.get(reverse("logout_confirm"))

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response["Location"].startswith(reverse("account_login"))
        )
