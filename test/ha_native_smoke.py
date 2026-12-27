"""Run with an actual Home Assistant Python environment, no device/cloud calls.

From repo: PYTHONPATH=. <HA-venv>/bin/python test/ha_native_smoke.py
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.data_entry_flow import AbortFlow
from custom_components.xiaomi_home import config_flow as cfg
from custom_components.xiaomi_home import climate, device_tracker, water_heater


class NativeFlowTests(unittest.IsolatedAsyncioTestCase):
    def make_flow(self):
        flow = cfg.XiaomiMihomeConfigFlow()
        flow._virtual_did = 'fixture'
        flow.hass = SimpleNamespace(data={cfg.DOMAIN: {'fixture': {}}})
        flow._miot_oauth = SimpleNamespace(deinit_async=AsyncMock())
        flow._miot_http = SimpleNamespace(
            get_devices_async=AsyncMock(return_value={'uid': 'fixture-user'}),
            deinit_async=AsyncMock())
        flow._miot_storage = SimpleNamespace(update_user_config_async=AsyncMock())
        flow._auth_info = {'access_token': 'fixture-only'}
        flow._cc_fut_oauth_code = asyncio.get_running_loop().create_future()
        flow.hass.data[cfg.DOMAIN]['fixture'].update(
            oauth_owner=flow, oauth_state='fixture-state',
            fut_oauth_code=flow._cc_fut_oauth_code)
        return flow

    async def test_duplicate_does_not_persist_and_closes_sessions(self):
        flow = self.make_flow()
        http, oauth = flow._miot_http, flow._miot_oauth
        flow._cc_fut_oauth_code.set_result('fixture')
        with patch.object(flow, 'async_set_unique_id', AsyncMock()), \
             patch.object(flow, '_abort_if_unique_id_configured',
                          side_effect=AbortFlow('already_configured')), \
             patch.object(cfg, 'webhook_async_unregister') as unregister:
            with self.assertRaises(AbortFlow):
                await flow._XiaomiMihomeConfigFlow__check_oauth_async()
            unregister.assert_called_once()
        flow._miot_storage.update_user_config_async.assert_not_awaited()
        http.deinit_async.assert_awaited_once()
        oauth.deinit_async.assert_awaited_once()
        self.assertFalse(flow.hass.data[cfg.DOMAIN]['fixture'])

    async def test_cancel_closes_sessions_and_clears_callback(self):
        flow = self.make_flow()
        http, oauth = flow._miot_http, flow._miot_oauth
        with patch.object(cfg, 'webhook_async_unregister'):
            task = asyncio.create_task(
                flow._XiaomiMihomeConfigFlow__check_oauth_async())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        http.deinit_async.assert_awaited_once()
        oauth.deinit_async.assert_awaited_once()
        self.assertFalse(flow.hass.data[cfg.DOMAIN]['fixture'])

    async def test_wrong_state_and_replay_do_not_consume_fresh_callback(self):
        flow = self.make_flow()
        future = flow._cc_fut_oauth_code
        with patch.object(cfg, 'oauth_redirect_page', AsyncMock(return_value='ok')):
            await cfg._handle_oauth_webhook(flow.hass, 'fixture',
                SimpleNamespace(query={'state': 'wrong', 'code': 'fixture'}))
            self.assertFalse(future.done())
            await cfg._handle_oauth_webhook(flow.hass, 'fixture',
                SimpleNamespace(query={'state': 'fixture-state', 'code': 'first'}))
            self.assertEqual(future.result(), 'first')
            await cfg._handle_oauth_webhook(flow.hass, 'fixture',
                SimpleNamespace(query={'state': 'fixture-state', 'code': 'second'}))
            self.assertEqual(future.result(), 'first')

    async def test_successful_auth_result_does_not_start_second_flow(self):
        flow = self.make_flow()
        flow._miot_oauth = None
        flow._cc_task_oauth = asyncio.create_task(asyncio.sleep(0))
        await flow._cc_task_oauth
        with patch.object(flow, 'async_show_progress_done', Mock()) as done, \
             patch.object(cfg, 'MIoTOauthClient') as create:
            await flow.async_step_oauth()
            done.assert_called_once_with(next_step_id='homes_select')
            create.assert_not_called()

    async def test_final_commit_checks_duplicate_before_writes(self):
        flow = self.make_flow()
        flow._miot_storage.save_async = AsyncMock(return_value=True)
        with patch.object(flow, '_abort_if_unique_id_configured',
                          side_effect=AbortFlow('already_configured')):
            with self.assertRaises(AbortFlow):
                await flow.config_flow_done()
        flow._miot_storage.save_async.assert_not_awaited()
        flow._miot_storage.update_user_config_async.assert_not_awaited()
        flow._miot_storage.update_user_config_async.return_value = True
        with patch.object(flow, '_abort_if_unique_id_configured'), \
             patch.object(flow, 'async_create_entry', Mock()) as create:
            await flow.config_flow_done()
        flow._miot_storage.save_async.assert_awaited_once()
        flow._miot_storage.update_user_config_async.assert_awaited_once()
        create.assert_called_once()

    async def test_expired_grant_configure_opens_oauth_form(self):
        entry = SimpleNamespace(entry_id='test-entry', data={
            'virtual_did': 'fixture', 'uid': 'fixture-user',
            'storage_path': '/unused', 'cloud_server': 'cn',
            'home_selected': {'fixture-home': {}}})
        flow = cfg.OptionsFlowHandler(entry)
        flow.hass = SimpleNamespace(data={})
        client = Mock(
            miot_network=Mock(get_network_status_async=AsyncMock(return_value=True)),
            refresh_oauth_info_async=AsyncMock(return_value=False),
            oauth_reauth_required=False, oauth_reauth_available=True)
        with patch.object(cfg, 'get_miot_instance_async',
                          AsyncMock(return_value=client)):
            result = await flow.async_step_init()
        self.assertEqual(result['step_id'], 'auth_config')
        self.assertTrue(flow._need_reload)

    async def test_transient_error_without_reauth_eligibility_stays_network_error(self):
        entry = SimpleNamespace(entry_id='test-entry', data={
            'virtual_did': 'fixture', 'uid': 'fixture-user',
            'storage_path': '/unused', 'cloud_server': 'cn',
            'home_selected': {'fixture-home': {}}})
        flow = cfg.OptionsFlowHandler(entry)
        flow.hass = SimpleNamespace(data={})
        client = Mock(
            miot_network=Mock(get_network_status_async=AsyncMock(return_value=True)),
            refresh_oauth_info_async=AsyncMock(return_value=False),
            oauth_reauth_required=False, oauth_reauth_available=False)
        with patch.object(cfg, 'get_miot_instance_async',
                          AsyncMock(return_value=client)):
            with self.assertRaises(AbortFlow) as exc:
                await flow.async_step_init()
            self.assertEqual(exc.exception.reason, 'network_connect_error')

    async def test_existing_entry_grant_replacement_closes_probe_and_serializes(self):
        entry = SimpleNamespace(entry_id='test-entry', data={
            'virtual_did': 'fixture', 'uuid': 'fixture-uuid', 'uid': 'fixture-user',
            'storage_path': '/unused', 'cloud_server': 'cn',
            'home_selected': {'fixture-home': {}}})
        flow = cfg.OptionsFlowHandler(entry)
        flow.hass = SimpleNamespace(data={})
        flow._cc_fut_oauth_code = asyncio.get_running_loop().create_future()
        flow._cc_fut_oauth_code.set_result('fixture-code')
        grant = {'access_token': 'fixture-access', 'refresh_token': 'fixture-refresh'}
        flow._reauth_oauth = Mock(get_access_token_async=AsyncMock(return_value=grant))
        flow._miot_http = Mock()
        flow._miot_storage = Mock(update_user_config_async=AsyncMock())
        flow._miot_client = Mock(replace_oauth_info_async=AsyncMock(return_value=True))
        probe = Mock(get_uid_async=AsyncMock(return_value='fixture-user'),
                     deinit_async=AsyncMock())
        with patch.object(cfg, 'get_system_info_str', AsyncMock(return_value='fixture')), \
             patch.object(cfg, 'MIoTHttpClient', return_value=probe):
            await flow._OptionsFlowHandler__check_oauth_impl_async()
        probe.deinit_async.assert_awaited_once()
        flow._miot_client.replace_oauth_info_async.assert_awaited_once_with(grant)
        flow._miot_http.update_http_header.assert_not_called()
        flow._miot_storage.update_user_config_async.assert_not_awaited()
        self.assertEqual(flow._auth_info, grant)

    async def test_existing_entry_wrong_account_does_not_replace_grant(self):
        entry = SimpleNamespace(entry_id='test-entry', data={
            'virtual_did': 'fixture', 'uuid': 'fixture-uuid', 'uid': 'fixture-user',
            'storage_path': '/unused', 'cloud_server': 'cn',
            'home_selected': {'fixture-home': {}}})
        flow = cfg.OptionsFlowHandler(entry)
        flow.hass = SimpleNamespace(data={})
        flow._cc_fut_oauth_code = asyncio.get_running_loop().create_future()
        flow._cc_fut_oauth_code.set_result('fixture-code')
        flow._reauth_oauth = Mock(get_access_token_async=AsyncMock(return_value={'access_token':'fixture'}))
        flow._miot_client = Mock(replace_oauth_info_async=AsyncMock())
        probe = Mock(get_uid_async=AsyncMock(return_value='wrong-user'),
                     deinit_async=AsyncMock())
        with patch.object(cfg, 'get_system_info_str', AsyncMock(return_value='fixture')), \
             patch.object(cfg, 'MIoTHttpClient', return_value=probe):
            with self.assertRaises(AbortFlow) as err:
                await flow._OptionsFlowHandler__check_oauth_impl_async()
        self.assertEqual(err.exception.reason, 'inconsistent_account')
        probe.deinit_async.assert_awaited_once()
        flow._miot_client.replace_oauth_info_async.assert_not_awaited()

    async def test_native_temperature_and_tracker_contract(self):
        self.assertIn('native_target_temperature', climate.FeatureTargetTemperature.__dict__)
        self.assertIn('native_current_temperature', climate.FeatureTemperature.__dict__)
        self.assertIn('native_target_temperature', water_heater.WaterHeater.__dict__)
        self.assertIn('native_current_temperature', water_heater.WaterHeater.__dict__)
        self.assertNotIn('battery_level', device_tracker.DeviceTracker.__dict__)
        self.assertNotIn('location_name', device_tracker.DeviceTracker.__dict__)
        self.assertIn('state', device_tracker.DeviceTracker.__dict__)
        self.assertIn('extra_state_attributes', device_tracker.DeviceTracker.__dict__)


if __name__ == '__main__':
    unittest.main(verbosity=2)
