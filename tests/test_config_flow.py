"""Exercise the Toyota forms without contacting Toyota."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from custom_components.toyota_na import config_flow

CREDENTIALS = {"username": "driver@example.com", "password": "fake"}


def fake_client():
    return Mock(auth=Mock(
        authorize=AsyncMock(),
        login=AsyncMock(),
        get_id_info=AsyncMock(return_value={"email": CREDENTIALS["username"]}),
        get_tokens=Mock(return_value={"access_token": "fake"}),
    ))


class TestStartOver(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.first, self.second = fake_client(), fake_client()
        self.enterContext(patch.object(
            config_flow, "ToyotaOneClient", side_effect=[self.first, self.second]
        ))
        self.flow = config_flow.ToyotaNAConfigFlow()
        self.form = await self.flow.async_step_reauth({})
        self.assertEqual(self.form["step_id"], "user")
        await self.submit(**CREDENTIALS)
        self.assertEqual(self.form["step_id"], "otp")

    async def submit(self, **values):
        """Validate the input using the schema shown to Home Assistant."""
        values = self.form["data_schema"](values)
        step = getattr(self.flow, "async_step_" + self.form["step_id"])
        self.form = await step(values)

    async def test_restart_after_rejection(self):
        self.first.auth.login.side_effect = config_flow.AuthError()
        with self.assertLogs(config_flow.__name__, level="ERROR"):
            await self.submit(code="000000")
        self.assertEqual(self.form["errors"], {"base": "otp_not_logged_in"})
        await self.submit(start_over=True)
        self.assertEqual(self.form["step_id"], "user")
        self.first.auth.login.assert_awaited_once()
        await self.submit(**CREDENTIALS)
        self.assertEqual(self.form["step_id"], "otp")
        self.second.auth.authorize.assert_awaited_once_with(
            CREDENTIALS["username"], CREDENTIALS["password"]
        )
        with patch.object(self.flow, "async_create_or_update_entry") as save:
            await self.submit(code=" 012345 ")
            save.assert_awaited_once()
        self.second.auth.login.assert_awaited_once_with(
            CREDENTIALS["username"], CREDENTIALS["password"], "012345"
        )

    async def test_restart_ignores_prefilled_code(self):
        await self.submit(start_over=True, code="123456")
        self.assertEqual(self.form["step_id"], "user")
        self.first.auth.login.assert_not_awaited()

    async def test_missing_code(self):
        for values in ({}, {"code": "  "}):
            await self.submit(**values)
            self.assertEqual(self.form["errors"], {"code": "missing_code"})
        self.first.auth.login.assert_not_awaited()
