import asyncio, hashlib, json, logging, time, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.xiaomi_home.miot.miot_client import MIoTClient
from custom_components.xiaomi_home.miot.miot_cloud import MIoTHttpClient
from custom_components.xiaomi_home.miot.miot_network import MIoTNetwork
from custom_components.xiaomi_home.miot.miot_storage import MIoTStorage
from custom_components.xiaomi_home.miot.miot_mdns import MipsService
from custom_components.xiaomi_home.miot.const import OAUTH2_CLIENT_ID

logging.basicConfig(level=logging.CRITICAL)

def load(path):
    raw = path.read_bytes()
    assert hashlib.sha256(raw[:-32]).digest() == raw[-32:]
    return json.loads(raw[:-32])

def key(p):
    return str(p['did']), p['siid'], p['piid']

async def main():
    cfg = Path(sys.argv[1])
    store = cfg / '.storage'
    root = store / 'xiaomi_home'
    entries = json.loads((store/'core.config_entries').read_text())['data']['entries']
    entry, = [e for e in entries if e['domain']=='xiaomi_home' and e['data']['cloud_server']=='cn' and not e.get('disabled_by')]
    edata = entry['data']
    region = edata['cloud_server']
    account = f"{edata['uid']}_{region}.dict"
    auth = load(root/'miot_config'/account)['auth_info']
    assert auth.get('expires_at', auth['expires_ts']) > time.time()+120, 'token too close to expiration'
    devices = load(root/'miot_devices'/account)
    params = []
    types = set()
    for did, dev in devices.items():
        if not dev.get('online'):
            continue
        urn = dev['urn']
        typ = urn.split(':')[3]
        if typ not in ('light','fan','air-purifier','humidifier') or typ in types:
            continue
        path = root/'miot_specs'/f'{urn}_en.dict'
        if not path.is_file(): continue
        spec = load(path)
        available = [{'did':str(did),'siid':s['iid'],'piid':p['iid']} for s in spec['services']
                     if s['name']==typ for p in s.get('properties',[])
                     if p['name']=='on' and 'read' in p['access'] and not p.get('need_filter')]
        if available:
            params.append(available[0]); types.add(typ)
        if len(params)==3: break
    assert len(params) >= 2
    http = MIoTHttpClient(region, OAUTH2_CLIENT_ID, auth['access_token'], edata['uuid'])
    del auth
    post = http._session.post
    upstream = 0
    injected = 0
    events = []
    loop = asyncio.get_running_loop()
    phase = 'baseline'
    start = loop.time()
    def record(kind, **kw):
        # All output is aggregate; do not print IDs or returned values.
        print(json.dumps({'event':kind,'elapsed_s':round(loop.time()-start,3),**kw}), flush=True)
    async def controlled_post(**kwargs):
        nonlocal upstream, injected
        assert kwargs['url'].endswith('/app/v2/miotspec/prop/get')
        assert kwargs['url'].startswith('https://')
        if phase == 'recovery' and injected < 2:
            injected += 1
            if injected == 1:
                record('injected_timeout')
                await asyncio.sleep(.25)
                raise TimeoutError()
            record('injected_http_503')
            return SimpleNamespace(status=503, release=Mock())
        upstream += 1
        record('real_request', number=upstream, properties=len(kwargs['json']['params']))
        t = loop.time()
        try:
            res = await post(**kwargs)
            record('real_http_headers', status=res.status, latency_ms=round((loop.time()-t)*1000))
            return res
        except Exception as e:
            record('real_transport_error', kind_detail=type(e).__name__)
            raise
    http._session.post = controlled_post
    client = None
    try:
        record('selected', properties=len(params),device_types=len(types))
        t = loop.time()
        response = await http.get_props_async(params)
        wanted = {key(p) for p in params}
        matched = {key(p) for p in response if isinstance(p,dict) and 'value' in p and key(p) in wanted}
        record('baseline_complete', returned=len(response), matched=len(matched), latency_ms=round((loop.time()-t)*1000))
        assert matched, 'no successful baseline property'
        actual = [p for p in params if key(p) in matched]
        # Exercise the production scheduler with real loop timers, but no HA
        # write, OAuth refresh, MQTT connection, or local device discovery.
        client = MIoTClient(entry['entry_id'], edata, Mock(spec=MIoTNetwork,network_status=True),
                            Mock(spec=MIoTStorage),Mock(spec=MipsService),Mock(init_done=False))
        client._http = http
        client._cloud_auth_ready = True
        client._device_list_cache = {p['did']: {} for p in actual}
        collected = set()
        def delivered(params,ctx):
            collected.add(key(params))
            record('property_delivered',count=len(collected))
        client._MIoTClient__on_prop_msg = delivered
        phase = 'recovery'
        start = loop.time()
        # Intentionally trigger an early handler while breaker is open.
        # Cancel current scheduled handle first to avoid concurrent handlers.
        for p in actual:
            client.request_refresh_prop(p['did'],p['siid'],p['piid'])
        while injected < 1:
            await asyncio.sleep(.05)
        while client._refresh_props_retry_count == 0:
            await asyncio.sleep(.05)
        await asyncio.sleep(.5)
        client._refresh_props_timer.cancel()
        before = client._refresh_props_retry_count
        await client._MIoTClient__refresh_props_handler()
        assert client._refresh_props_retry_count == before
        assert len(client._refresh_props_list)==len(actual)
        record('early_wake_deferred',retry_budget_used=before,queued=len(client._refresh_props_list))
        deadline=loop.time()+90
        while client._refresh_props_timer is not None and loop.time()<deadline:
            await asyncio.sleep(.1)
        record('recovery_complete', expected=len(actual), delivered=len(collected), real_requests=upstream,
               injected=injected, pending=len(client._refresh_props_list), retry_count=client._refresh_props_retry_count,
               breaker_reset=(http._read_retry_at==0),completed=(client._refresh_props_timer is None),
               stats={k:v for k,v in http._read_stats.items() if k in ['ok','failed','suppressed','requested','returned']})
        assert collected == matched
        assert http._read_retry_at == 0
        assert not client._refresh_props_list
        assert client._refresh_props_retry_count==0
        record('PASS')
    finally:
        if client and client._refresh_props_timer:
            client._refresh_props_timer.cancel()
        await http.deinit_async()

try:
    asyncio.run(main())
except BaseException as err:
    print(json.dumps({'event':'FAIL','error_type':type(err).__name__, 'code':getattr(getattr(err,'code',None),'name',None)}),flush=True)
    sys.exit(1)
