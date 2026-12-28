"""Offline regressions for cloud auth and cancellation on slow links."""
import asyncio
import json
import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

pytestmark = [pytest.mark.github, pytest.mark.asyncio]


@pytest.fixture
def client_module(monkeypatch):
    # The only HA imports in miot_client are used by get_miot_instance_async.
    # Exercise the real MIoTClient without booting HA or discovering hardware.
    for name in ('homeassistant', 'homeassistant.core',
                 'homeassistant.components'):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    sys.modules['homeassistant.core'].HomeAssistant = object
    sys.modules['homeassistant.components'].zeroconf = Mock()
    from miot import miot_client
    return miot_client


def make_token(name, expired=False):
    return {'access_token': name + '-access', 'refresh_token': name + '-refresh',
            'expires_ts': int(time.time()) + (-1 if expired else 3600)}


@pytest_asyncio.fixture
async def client(client_module):
    from miot.miot_network import MIoTNetwork
    from miot.miot_storage import MIoTStorage
    from miot.miot_mdns import MipsService
    network = Mock(spec=MIoTNetwork, network_status=True)
    storage = Mock(spec=MIoTStorage)
    old = make_token('old', expired=True)
    state = {'auth_info': old}

    async def update(**kwargs):
        state.update(kwargs['config'])
        return True

    storage.load_user_config_async = AsyncMock(side_effect=lambda **_: dict(state))
    storage.update_user_config_async = AsyncMock(side_effect=update)
    c = client_module.MIoTClient(
        'entry', {'uid': 'fake', 'cloud_server': 'cn'},
        network, storage, Mock(spec=MipsService), Mock(init_done=False),
        loop=Mock(wraps=asyncio.get_running_loop()))
    c._main_loop.call_later = Mock(side_effect=lambda *_: Mock())
    c._oauth = Mock()
    c._oauth.refresh_access_token_async = AsyncMock(return_value=make_token('new'))
    c._http = Mock(read_retry_after=0.0)
    c._mips_cloud = Mock(mips_state=False)
    c._user_config = dict(state)
    c._i18n = Mock()
    c._persistence_notify = Mock()
    c.refresh_user_cert_async = AsyncMock(return_value=True)
    c._test_state = state
    return c


async def test_timeout_recovers_without_network_transition(client):
    client._oauth.refresh_access_token_async.side_effect = [
        TimeoutError(), make_token('new')]
    assert not await client.refresh_oauth_info_async()
    assert client._refresh_token_timer is not None
    delay, _ = client._main_loop.call_later.call_args.args
    assert 10 <= delay <= 13
    client._mips_cloud.connect.assert_not_called()
    await client._MIoTClient__refresh_auth_timer_async()
    assert client._cloud_auth_ready
    client._mips_cloud.connect.assert_called_once()
    client.refresh_user_cert_async.assert_awaited_once()
    assert not client.oauth_reauth_required


async def test_rejected_token_stops_retry_until_changed(client, caplog):
    from miot.miot_error import MIoTOauthError, MIoTErrorCode
    client._oauth.refresh_access_token_async.side_effect = MIoTOauthError(
        'fake-sensitive-content', MIoTErrorCode.CODE_OAUTH_UNAUTHORIZED)
    assert not await client.refresh_oauth_info_async()
    assert client.oauth_reauth_required
    assert client._refresh_token_timer is None
    assert not await client.refresh_oauth_info_async()
    client._oauth.refresh_access_token_async.assert_awaited_once()
    assert 'fake-sensitive-content' not in caplog.text
    client._test_state['auth_info'] = make_token('reauthorized')
    assert await client.refresh_oauth_info_async()
    assert not client.oauth_reauth_required
    client._mips_cloud.connect.assert_called_once()


async def test_single_rotation_and_save_before_http(client):
    async def refresh(**_):
        await asyncio.sleep(0)
        return make_token('new')
    client._oauth.refresh_access_token_async.side_effect = refresh
    client._http.update_http_header.side_effect = lambda **kwargs: (
        client._test_state['auth_info']['access_token'] == kwargs['access_token']
        or pytest.fail('token published before storage'))
    assert all(await asyncio.gather(client.refresh_oauth_info_async(),
                                    client.refresh_oauth_info_async()))
    client._oauth.refresh_access_token_async.assert_awaited_once()
    client._mips_cloud.connect.assert_called_once()


async def test_storage_failure_does_not_rotate_old_token_again(client):
    client._storage.update_user_config_async.side_effect = [False, True]
    assert not await client.refresh_oauth_info_async()
    client._http.update_http_header.assert_not_called()
    assert await client.refresh_oauth_info_async()
    client._oauth.refresh_access_token_async.assert_awaited_once()
    client._http.update_http_header.assert_called_once_with(
        access_token='new-access')


async def test_401_forces_refresh_even_before_expiry(client):
    client._test_state['auth_info'] = make_token('old')
    assert await client.refresh_oauth_info_async()
    client._oauth.refresh_access_token_async.assert_not_called()
    client._MIoTClient__on_http_unauthorized()
    client._MIoTClient__on_http_unauthorized()
    assert not client._cloud_auth_ready
    assert client._auth_force_refresh
    assert await client.refresh_oauth_info_async()
    client._oauth.refresh_access_token_async.assert_awaited_once()
    client._MIoTClient__on_http_unauthorized()
    delay, _ = client._main_loop.call_later.call_args.args
    assert delay >= 9


@pytest.mark.parametrize('value', [0, False, ''])
async def test_falsy_values_do_not_fallback(client, value):
    client._cloud_auth_ready = True
    client._device_list_cache = {'1': {}}
    client._device_list_lan = {'1': {'online': True}}
    client._http.get_prop_async = AsyncMock(return_value=value)
    client._miot_lan.get_prop_async = AsyncMock()
    assert await client.get_prop_async('1', 2, 1) == value
    client._miot_lan.get_prop_async.assert_not_awaited()


async def test_local_read_and_write_while_auth_unavailable(client):
    client._device_list_cache = {'1': {}}
    client._device_list_lan = {'1': {'online': True}}
    client._miot_lan.get_prop_async = AsyncMock(return_value=False)
    client._miot_lan.set_prop_async = AsyncMock(return_value={'code': 0})
    assert await client.get_prop_async('1', 2, 1) is False
    assert await client.set_prop_async('1', 2, 1, True)
    client._http.get_prop_async.assert_not_called()
    client._http.set_prop_async.assert_not_called()


@pytest.mark.parametrize('result', [None, {}, {'devices': None}])
async def test_invalid_device_list_never_mutates_cache(client, result):
    client._cloud_auth_ready = True
    client._http.get_devices_async = AsyncMock(return_value=result)
    client._MIoTClient__update_devices_from_cloud_async = AsyncMock()
    await client._MIoTClient__refresh_cloud_devices_async()
    client._MIoTClient__update_devices_from_cloud_async.assert_not_awaited()
    assert client._refresh_cloud_devices_timer is not None


async def test_lan_fallback_keeps_original_keys_and_no_coroutines(client):
    client._miot_lan.init_done = True
    client._device_list_lan = {'1': {'online': True}}
    client._refresh_props_list = {
        '1|2|3': {'did': '1', 'siid': 2, 'piid': 3},
        '2|2|3': {'did': '2', 'siid': 2, 'piid': 3}}
    client._miot_lan.get_prop_async = AsyncMock(return_value=None)
    assert not await client._MIoTClient__refresh_props_from_lan()
    assert set(client._refresh_props_list) == {'1|2|3', '2|2|3'}
    assert all('fut' not in item for item in client._refresh_props_list.values())


@pytest.mark.parametrize('status,body', [(200, {'code': 96009}),
                                            (200, {'code': '96009'}), (401, {})])
async def test_oauth_unauthorized_is_typed(status, body):
    from miot.miot_cloud import MIoTOauthClient
    from miot.miot_error import MIoTOauthError, MIoTErrorCode
    oauth = MIoTOauthClient('123', 'http://localhost', 'cn', 'uuid')
    try:
        oauth._session.get = AsyncMock(return_value=SimpleNamespace(
            status=status, text=AsyncMock(return_value=json.dumps(body)),
            release=Mock()))
        with pytest.raises(MIoTOauthError) as exc:
            await oauth.refresh_access_token_async('fake-refresh')
        assert exc.value.code == MIoTErrorCode.CODE_OAUTH_UNAUTHORIZED
    finally:
        await oauth.deinit_async()


async def test_cancelled_reader_does_not_poison_shared_future():
    from miot.miot_cloud import MIoTHttpClient
    http = MIoTHttpClient('cn', 'app', 'fake-token', 'uuid')
    try:
        http.get_props_async = AsyncMock(return_value=[
            {'did': '1', 'siid': 2, 'piid': 3, 'value': False},
            {'did': '1', 'siid': 2, 'piid': 3, 'value': True}])
        first = asyncio.create_task(http.get_prop_async('1', 2, 3))
        second = asyncio.create_task(http.get_prop_async('1', 2, 3))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await asyncio.wait_for(second, 2) is False
        assert http._get_prop_list == {}
        http.get_props_async.assert_awaited_once()
    finally:
        await http.deinit_async()


async def test_stale_401_does_not_refresh_new_access_token():
    from miot.miot_cloud import MIoTHttpClient
    from miot.miot_error import MIoTHttpError
    http = MIoTHttpClient('cn', 'app', 'old', 'uuid')
    try:
        http.on_unauthorized = Mock()
        async def post(**_):
            http.update_http_header(access_token='new')
            return SimpleNamespace(status=401, release=Mock())
        http._session.post = AsyncMock(side_effect=post)
        with pytest.raises(MIoTHttpError):
            await http.get_props_async([])
        http.on_unauthorized.assert_not_called()
        with pytest.raises(MIoTHttpError):
            await http.get_props_async([])
        http.on_unauthorized.assert_called_once()
    finally:
        await http.deinit_async()


async def test_read_cooldown_fast_fail_and_half_open():
    from miot.miot_cloud import MIoTHttpClient
    from miot.miot_error import MIoTHttpError
    http = MIoTHttpClient('cn', 'app', 'fake-token', 'uuid')
    try:
        entered = asyncio.Event()
        release = asyncio.Event()
        async def slow_success(**_):
            entered.set()
            await release.wait()
            return {'result': []}
        request = AsyncMock(side_effect=[TimeoutError()])
        http._MIoTHttpClient__mihome_api_post_async = request
        with pytest.raises(TimeoutError):
            await http.get_props_async([])
        for _ in range(20):
            with pytest.raises(MIoTHttpError):
                await http.get_props_async([])
        request.assert_awaited_once()
        # Advance the cooldown without waiting on real time.
        http._read_retry_at = http._main_loop.time() - 1
        request.side_effect = slow_success
        probe = asyncio.create_task(http.get_props_async([]))
        await entered.wait()
        with pytest.raises(MIoTHttpError):
            await http.get_props_async([])
        release.set()
        assert await probe == []
        assert http._read_retry_at == 0
        assert http._read_retry_delay == http.READ_RETRY_MIN
        assert request.await_count == 2
    finally:
        await http.deinit_async()


async def test_read_cooldown_does_not_block_or_retry_write():
    from miot.miot_cloud import MIoTHttpClient
    http = MIoTHttpClient('cn', 'app', 'fake-token', 'uuid')
    try:
        request = AsyncMock(side_effect=TimeoutError())
        http._MIoTHttpClient__mihome_api_post_async = request
        with pytest.raises(TimeoutError):
            await http.get_props_async([])
        with pytest.raises(TimeoutError):
            await http.set_prop_async([{'did': '1', 'siid': 2,
                                        'piid': 3, 'value': True}])
        assert request.await_count == 2
        assert request.call_args.kwargs['url_path'].endswith('/prop/set')
    finally:
        await http.deinit_async()


async def test_gateway_partial_failure_preserves_failed_property(client):
    client._device_list_gateway = {
        '1': {'online': True, 'specv2_access': True, 'group_id': 'gw'},
        '2': {'online': True, 'specv2_access': True, 'group_id': 'gw'}}
    gateway = Mock(get_prop_async=AsyncMock(side_effect=[False, TimeoutError()]))
    client._mips_local = {'gw': gateway}
    client._refresh_props_list = {
        '1|2|3': {'did': '1', 'siid': 2, 'piid': 3},
        '2|2|3': {'did': '2', 'siid': 2, 'piid': 3}}
    client._MIoTClient__on_prop_msg = Mock()
    assert await client._MIoTClient__refresh_props_from_gw()
    assert set(client._refresh_props_list) == {'2|2|3'}
    assert client._MIoTClient__on_prop_msg.call_args.kwargs['params']['value'] is False


async def test_network_down_during_token_refresh_does_not_reconnect(client):
    async def refresh(**_):
        client._network.network_status = False
        return make_token('new')
    client._oauth.refresh_access_token_async.side_effect = refresh
    assert not await client.refresh_oauth_info_async()
    assert client._test_state['auth_info']['access_token'] == 'new-access'
    client._mips_cloud.connect.assert_not_called()
    assert client._refresh_token_timer is None
    client._network.network_status = True
    assert await client.refresh_oauth_info_async()
    client._oauth.refresh_access_token_async.assert_awaited_once()
    client._mips_cloud.connect.assert_called_once()


async def test_no_auth_retry_after_unload(client):
    client._closing = True
    assert not await client.refresh_oauth_info_async()
    client._oauth.refresh_access_token_async.assert_not_awaited()
    client._mips_cloud.connect.assert_not_called()


async def test_atomic_auth_storage_preserves_existing_on_replace_error(
        tmp_path, monkeypatch):
    from miot.miot_storage import MIoTStorage
    from miot import miot_storage
    storage = MIoTStorage(str(tmp_path))
    old = make_token('old')
    assert await storage.update_user_config_async(
        'fake', 'cn', {'auth_info': old})
    cfg = tmp_path / 'miot_config' / 'fake_cn.dict'
    original_bytes = cfg.read_bytes()
    monkeypatch.setattr(miot_storage.os, 'replace',
                        Mock(side_effect=OSError('disk write failure')))
    assert not await storage.update_user_config_async(
        'fake', 'cn', {'auth_info': make_token('new')})
    assert cfg.read_bytes() == original_bytes
    assert sorted(p.name for p in cfg.parent.iterdir()) == [cfg.name]


async def test_pending_rotation_does_not_overwrite_new_reauth(client):
    client._storage.update_user_config_async.side_effect = [False]
    assert not await client.refresh_oauth_info_async()
    client._test_state['auth_info'] = make_token('manual')
    assert await client.refresh_oauth_info_async()
    client._http.update_http_header.assert_called_once_with(
        access_token='manual-access')
    client._storage.update_user_config_async.assert_awaited_once()
    client._oauth.refresh_access_token_async.assert_awaited_once()


async def test_concurrent_device_lists_are_coalesced(client):
    client._cloud_auth_ready = True
    entered = asyncio.Event()
    release = asyncio.Event()
    async def get_devices(**_):
        entered.set()
        await release.wait()
        return {'devices': {}}
    client._http.get_devices_async = AsyncMock(side_effect=get_devices)
    client._MIoTClient__update_devices_from_cloud_async = AsyncMock()
    task = asyncio.create_task(client._MIoTClient__refresh_cloud_devices_async())
    await entered.wait()
    await client._MIoTClient__refresh_cloud_devices_async()
    release.set()
    await task
    client._http.get_devices_async.assert_awaited_once()


async def test_mqtt_loss_does_not_disable_working_http_or_local(client):
    client._cloud_auth_ready = True
    client._device_list_cache = {'1': {'online': True},
                                 '2': {'online': True}}
    client._device_list_cloud = {'1': {'online': True},
                                 '2': {'online': True}}
    client._device_list_lan = {'2': {'online': True}}
    await client._MIoTClient__on_mips_cloud_state_changed('fake', False)
    assert all(d['online'] for d in client._device_list_cache.values())
    client._http.get_devices_async = AsyncMock(side_effect=TimeoutError())
    await client._MIoTClient__refresh_cloud_devices_async()
    assert all(d['online'] for d in client._device_list_cache.values())
    await client._MIoTClient__refresh_cloud_devices_async()
    assert client._device_list_cache['1']['online'] is False
    assert client._device_list_cache['2']['online'] is True


async def test_mqtt_loss_http_success_schedules_coarse_health_check(client):
    client._cloud_auth_ready = True
    client._http.get_devices_async = AsyncMock(return_value={'devices': {}})
    client._MIoTClient__update_devices_from_cloud_async = AsyncMock()
    await client._MIoTClient__refresh_cloud_devices_async()
    delay, _ = client._main_loop.call_later.call_args.args
    assert 60 <= delay <= 70
    assert client._refresh_cloud_devices_timer is not None
    client._mips_cloud.mips_state = True
    await client._MIoTClient__refresh_cloud_devices_async()
    assert client._refresh_cloud_devices_timer is None


async def test_write_timeout_is_not_replayed_over_cloud(client):
    client._cloud_auth_ready = True
    client._device_list_cache = {'1': {}}
    client._device_list_lan = {'1': {'online': True}}
    client._device_list_cloud = {'1': {'online': True}}
    client._miot_lan.set_prop_async = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await client.set_prop_async('1', 2, 3, True)
    client._miot_lan.set_prop_async.assert_awaited_once()
    client._http.set_prop_async.assert_not_called()


async def test_partial_cloud_batch_only_reads_missing_local_properties(client):
    client._cloud_auth_ready = True
    client._miot_lan.init_done = True
    client._device_list_lan = {'1': {'online': True}, '2': {'online': True}}
    client._refresh_props_list = {
        '1|2|3': {'did': '1', 'siid': 2, 'piid': 3},
        '2|2|3': {'did': '2', 'siid': 2, 'piid': 3},
        '2|2|4': {'did': '2', 'siid': 2, 'piid': 4}}
    client._http.get_props_async = AsyncMock(return_value=[
        {'did': '1', 'siid': 2, 'piid': 3, 'value': False},
        {'did': 'unexpected', 'siid': 2, 'piid': 3, 'value': True}])
    client._miot_lan.get_prop_async = AsyncMock(return_value=0)
    client._MIoTClient__on_prop_msg = Mock()
    assert await client._MIoTClient__refresh_props_from_cloud()
    client._http.get_props_async.assert_awaited_once()
    client._miot_lan.get_prop_async.assert_awaited_once_with(
        did='2', siid=2, piid=3, timeout_ms=6000)
    assert client._MIoTClient__on_prop_msg.call_count == 2
    assert client._refresh_props_list == {}


async def test_cloud_only_mode_does_not_use_local_fallback(client, client_module):
    client._ctrl_mode = client_module.CtrlMode.CLOUD
    client._miot_lan.init_done = True
    client._device_list_lan = {'1': {'online': True}}
    client._refresh_props_list = {'1|2|3': {'did': '1', 'siid': 2, 'piid': 3}}
    client._miot_lan.get_prop_async = AsyncMock()
    assert not await client._MIoTClient__refresh_props_from_lan()
    client._miot_lan.get_prop_async.assert_not_awaited()


async def test_cancelled_auth_caller_does_not_lose_rotated_token(client):
    entered = asyncio.Event()
    release = asyncio.Event()
    async def refresh(**_):
        entered.set()
        await release.wait()
        return make_token('new')
    client._oauth.refresh_access_token_async.side_effect = refresh
    first = asyncio.create_task(client.refresh_oauth_info_async())
    await entered.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(client.refresh_oauth_info_async())
    release.set()
    assert await second
    client._oauth.refresh_access_token_async.assert_awaited_once()
    assert client._test_state['auth_info']['access_token'] == 'new-access'


async def test_offline_options_can_check_valid_cached_credentials(client):
    client._test_state['auth_info'] = make_token('old')
    client._network.network_status = False
    assert await client.refresh_oauth_info_async()
    client._oauth.refresh_access_token_async.assert_not_awaited()
    client._mips_cloud.connect.assert_not_called()


async def test_new_oauth_grant_waits_for_inflight_rotation(client):
    entered, release = asyncio.Event(), asyncio.Event()

    async def rotate(**_):
        entered.set()
        await release.wait()
        return make_token('rotated')

    client._oauth.refresh_access_token_async.side_effect = rotate
    first = asyncio.create_task(client.refresh_oauth_info_async())
    await entered.wait()
    new_grant = make_token('fresh-grant')
    replace = asyncio.create_task(client.replace_oauth_info_async(new_grant))
    await asyncio.sleep(0)
    assert not replace.done()
    release.set()
    assert await first
    assert await replace
    assert client._test_state['auth_info'] == new_grant
    assert client._user_config['auth_info'] == new_grant
    client._http.update_http_header.assert_called_with(
        access_token=new_grant['access_token'])
    assert client._oauth.refresh_access_token_async.await_count == 1


async def test_empty_lan_candidate_list_is_not_failure_log(client, caplog):
    client._miot_lan.init_done = True
    client._device_list_lan = {}
    client._refresh_props_list = {'1|2|3': {'did': '1', 'siid': 2, 'piid': 3}}
    client._miot_lan.get_prop_async = AsyncMock()
    assert not await client._MIoTClient__refresh_props_from_lan()
    client._miot_lan.get_prop_async.assert_not_awaited()
    assert 'LAN read unresolved' not in caplog.text


async def test_proactive_refresh_timeout_retains_valid_access(client):
    old = make_token('old', expired=True)
    old['expires_at'] = int(time.time()) + 600
    client._test_state['auth_info'] = old
    client._user_config['auth_info'] = old
    client._cloud_auth_ready = True
    client._oauth.refresh_access_token_async.side_effect = TimeoutError()
    assert await client.refresh_oauth_info_async()
    assert client._cloud_auth_ready
    assert client._refresh_token_timer is not None
    client._mips_cloud.disconnect.assert_not_called()
    # Explicit rejection must not keep the previously applied access token.
    client._auth_force_refresh = True
    assert not await client.refresh_oauth_info_async()
    assert not client._cloud_auth_ready


async def test_refresh_timeout_after_actual_expiry_stops_cloud(client):
    old = make_token('old', expired=True)
    old['expires_at'] = int(time.time()) - 1
    client._test_state['auth_info'] = old
    client._user_config['auth_info'] = old
    client._cloud_auth_ready = True
    client._oauth.refresh_access_token_async.side_effect = TimeoutError()
    assert not await client.refresh_oauth_info_async()
    assert not client._cloud_auth_ready


async def test_cloud_read_metrics_are_bounded_and_do_not_expose_payload(caplog):
    from miot.miot_cloud import MIoTHttpClient
    http = MIoTHttpClient('cn', 'fixture', 'secret-token', 'fixture')
    try:
        http._read_stats_since -= 61
        with caplog.at_level('INFO'):
            http._record_read('ok', 20, 3, 2)
            http._record_read('failed', 100, 3)
            http._record_read('suppressed')
        assert caplog.text.count('Cloud read window:') == 1
        assert 'secret-token' not in caplog.text
        assert http._read_stats['failed'] == 1
        assert http._read_stats['suppressed'] == 1
    finally:
        await http.deinit_async()


async def test_refresh_waits_for_breaker_and_recovers_pending_properties(client):
    from miot.miot_cloud import MIoTHttpClient
    http = MIoTHttpClient('cn', 'app', 'fake-token', 'uuid')
    client._http = http
    client._cloud_auth_ready = True
    pending = {'1|2|3': {'did': '1', 'siid': 2, 'piid': 3}}
    client._refresh_props_list = dict(pending)
    client._MIoTClient__on_prop_msg = Mock()
    handler = client._MIoTClient__refresh_props_handler
    request = AsyncMock(side_effect=[TimeoutError(), TimeoutError(),
                                      TimeoutError(), {'result': [
        {'did': '1', 'siid': 2, 'piid': 3, 'value': False}]}])
    http._MIoTHttpClient__mihome_api_post_async = request
    try:
        for attempts, cooldown in enumerate((5, 10, 20), 1):
            await handler()
            assert request.await_count == attempts
            assert client._refresh_props_retry_count == attempts
            assert client._refresh_props_list == pending
            delay, _ = client._main_loop.call_later.call_args.args
            assert cooldown - 0.1 <= delay <= cooldown
            # Even an early wake must not consume a real retry.
            await handler()
            assert request.await_count == attempts
            assert client._refresh_props_retry_count == attempts
            assert client._refresh_props_list == pending
            http._read_retry_at = http._main_loop.time() - 1
        await handler()
        assert request.await_count == 4
        assert client._refresh_props_list == {}
        assert client._refresh_props_retry_count == 0
        assert client._refresh_props_timer is None
        assert client._MIoTClient__on_prop_msg.call_args.kwargs['params']['value'] is False
    finally:
        await http.deinit_async()


async def test_refresh_deferred_while_half_open_probe_uses_local_route(client):
    from miot.miot_cloud import MIoTHttpClient
    http = MIoTHttpClient('cn', 'app', 'fake-token', 'uuid')
    client._http = http
    client._cloud_auth_ready = True
    client._miot_lan.init_done = True
    client._device_list_lan = {'1': {'online': True}}
    client._miot_lan.get_prop_async = AsyncMock(return_value=0)
    client._MIoTClient__on_prop_msg = Mock()
    client._refresh_props_list = {
        '1|2|3': {'did': '1', 'siid': 2, 'piid': 3},
        '2|2|3': {'did': '2', 'siid': 2, 'piid': 3}}
    http._read_probe_in_flight = True
    http._MIoTHttpClient__mihome_api_post_async = AsyncMock()
    try:
        await client._MIoTClient__refresh_props_handler()
        http._MIoTHttpClient__mihome_api_post_async.assert_not_awaited()
        client._miot_lan.get_prop_async.assert_awaited_once()
        assert set(client._refresh_props_list) == {'2|2|3'}
        assert client._refresh_props_retry_count == 0
        delay, _ = client._main_loop.call_later.call_args.args
        assert delay >= 3
    finally:
        await http.deinit_async()


async def test_refresh_retry_budget_still_bounded_for_real_failures(client):
    from miot.miot_cloud import MIoTHttpClient
    http = MIoTHttpClient('cn', 'app', 'fake-token', 'uuid')
    client._http = http
    client._cloud_auth_ready = True
    client._refresh_props_list = {'1|2|3': {'did': '1', 'siid': 2, 'piid': 3}}
    request = AsyncMock(side_effect=TimeoutError())
    http._MIoTHttpClient__mihome_api_post_async = request
    try:
        for _ in range(4):
            await client._MIoTClient__refresh_props_handler()
            http._read_retry_at = http._main_loop.time() - 1
        assert request.await_count == 4
        assert client._refresh_props_list == {}
        assert client._refresh_props_retry_count == 0
        assert client._refresh_props_timer is None
    finally:
        await http.deinit_async()


async def test_expired_grant_allows_interactive_reauth_on_unknown_error(client):
    from miot.miot_error import MIoTOauthError
    old = make_token('old', expired=True)
    old['expires_at'] = int(time.time()) - 1
    client._test_state['auth_info'] = old
    client._user_config['auth_info'] = old
    client._oauth.refresh_access_token_async.side_effect = MIoTOauthError('unknown')
    assert not await client.refresh_oauth_info_async()
    assert not client.oauth_reauth_required
    assert client.oauth_reauth_available
    assert client._test_state['auth_info'] == old


async def test_actual_expiry_not_proactive_threshold_controls_manual_reauth(client):
    old = make_token('old', expired=True)
    old['expires_at'] = int(time.time()) + 600
    client._user_config['auth_info'] = old
    assert not client.oauth_reauth_available
    old.pop('expires_at')
    old['expires_in'] = 3600
    assert not client.oauth_reauth_available
    old['expires_ts'] = int(time.time()) - 1500
    assert client.oauth_reauth_available


async def test_numeric_oauth_diagnostics_without_provider_message(client, caplog):
    from miot.miot_cloud import MIoTOauthClient
    from miot.miot_error import MIoTOauthError
    oauth = MIoTOauthClient('123', 'http://localhost', 'cn', 'uuid')
    try:
        oauth._session.get = AsyncMock(return_value=SimpleNamespace(
            status=200, text=AsyncMock(return_value=json.dumps(
                {'code': '12345', 'message': 'fake-sensitive-payload'})),
            release=Mock()))
        with pytest.raises(MIoTOauthError) as exc:
            await oauth.refresh_access_token_async('fake-refresh')
        assert exc.value.http_status == 200
        assert exc.value.provider_code == 12345
        client._oauth.refresh_access_token_async.side_effect = exc.value
        assert not await client.refresh_oauth_info_async()
        assert 'http_status=200' in caplog.text
        assert 'provider_code=12345' in caplog.text
        assert 'fake-sensitive-payload' not in caplog.text
    finally:
        await oauth.deinit_async()


async def test_oauth_accepts_string_success_code():
    from miot.miot_cloud import MIoTOauthClient
    oauth = MIoTOauthClient('123', 'http://localhost', 'cn', 'uuid')
    try:
        oauth._session.get = AsyncMock(return_value=SimpleNamespace(
            status=200, text=AsyncMock(return_value=json.dumps({
                'code': '0', 'result': {'access_token': 'fake',
                'refresh_token': 'fake-refresh', 'expires_in': 3600}})),
            release=Mock()))
        result = await oauth.refresh_access_token_async('fake-refresh')
        assert result['expires_at'] > result['expires_ts']
    finally:
        await oauth.deinit_async()


async def test_oauth_endpoint_diagnostics_and_authorize_url():
    from miot.miot_cloud import MIoTOauthClient
    from miot.miot_error import MIoTOauthError
    from urllib.parse import parse_qs, urlsplit
    oauth = MIoTOauthClient('123','http://localhost','cn','uuid')
    try:
        # Same as upstream v0.5.0; other values broke the code exchange.
        query = parse_qs(urlsplit(oauth.gen_auth_url()).query)
        assert query['state'] == [oauth.state]
        assert query['skip_confirm'] == ['False']
        transport = Mock(get_extra_info=Mock(return_value=('192.0.2.1',443)))
        oauth._session.get = AsyncMock(return_value=SimpleNamespace(
            status=200, text=AsyncMock(return_value=json.dumps(
                {'code':-6,'message':'fake-sensitive-payload'})),
            connection=SimpleNamespace(transport=transport)))
        with pytest.raises(MIoTOauthError) as err:
            await oauth.get_access_token_async('fake-code')
        assert err.value.peer == '192.0.2.1'
        assert err.value.http_status == 200
        assert err.value.provider_code == -6
        assert 'fake-sensitive-payload' not in str(err.value)
        oauth._session.get.assert_awaited_once()
    finally:
        await oauth.deinit_async()
