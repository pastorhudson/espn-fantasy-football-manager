import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import Permission
from django.utils import timezone
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from starlette.testclient import TestClient

from config.asgi import application
from leagues.mcp_auth import DjangoOAuthProvider, approve_request, token_hash
from leagues.mcp_server import get_sync_status, mcp, trigger_sync
from leagues.models import McpOAuthClient, McpOAuthGrant


def test_mcp_advertises_league_tools():
    tools = async_to_sync(mcp.list_tools)()
    assert {tool.name for tool in tools} == {
        'get_my_matchup',
        'get_league_matchups',
        'get_league_schedule',
        'get_league_transactions',
        'get_nfl_schedule',
        'get_player_schedule',
        'get_league_rosters',
        'get_my_roster',
        'get_sync_status',
        'get_trade_offer',
        'list_league_teams',
        'list_player_projections',
        'list_trade_offers',
        'trigger_sync',
    }


@pytest.mark.django_db(transaction=True)
def test_mcp_discovery_authentication_and_tool_listing(admin_user):
    oauth_client = McpOAuthClient.objects.create(
        client_id='transport-test',
        metadata={
            'client_id': 'transport-test',
            'redirect_uris': ['https://chatgpt.com/aip/callback'],
            'token_endpoint_auth_method': 'none',
        },
    )
    token = 'transport-access-token'
    McpOAuthGrant.objects.create(
        token_hash=token_hash(token),
        kind='access',
        client=oauth_client,
        user=admin_user,
        scopes=['league:read'],
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    with TestClient(application, base_url='http://localhost:8000') as client:
        auth = client.get('/.well-known/oauth-authorization-server').json()
        resource = client.get('/.well-known/oauth-protected-resource/mcp').json()
        assert auth['code_challenge_methods_supported'] == ['S256']
        assert auth['scopes_supported'] == ['league:read', 'league:sync']
        assert resource['resource'].endswith('/mcp')
        root_resource = client.get('/.well-known/oauth-protected-resource')
        assert root_resource.status_code == 200
        assert root_resource.json() == resource
        root_unauthorized = client.post('/', json={})
        assert root_unauthorized.status_code == 401
        assert 'resource_metadata=' in root_unauthorized.headers['www-authenticate']
        assert client.get('/').status_code == 200
        response = client.post('/mcp', json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {'protocolVersion': '2025-03-26', 'capabilities': {},
                       'clientInfo': {'name': 'test', 'version': '1'}},
        })
        assert response.status_code == 401
        assert 'resource_metadata=' in response.headers['www-authenticate']
        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/json, text/event-stream',
        }
        initialized = client.post('/mcp', headers=headers, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {
                'protocolVersion': '2025-03-26',
                'capabilities': {},
                'clientInfo': {'name': 'transport-test', 'version': '1'},
            },
        })
        assert initialized.status_code == 200
        listed = client.post('/mcp', headers=headers, json={
            'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {},
        })
        assert listed.status_code == 200
        triggered = client.post('/mcp', headers=headers, json={
            'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
            'params': {'name': 'trigger_sync', 'arguments': {}},
        })
        assert triggered.status_code == 200
        assert 'league:sync' in triggered.json()['result']['content'][0]['text']
        root_listed = client.post('/', headers=headers, json={
            'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list', 'params': {},
        })
        assert root_listed.status_code == 200
        assert root_listed.json()['result'] == listed.json()['result']
        assert {tool['name'] for tool in listed.json()['result']['tools']} == {
            'get_my_matchup',
            'get_league_matchups',
            'get_league_schedule',
            'get_league_transactions',
            'get_nfl_schedule',
            'get_player_schedule',
            'get_league_rosters',
            'get_my_roster',
            'get_sync_status',
            'get_trade_offer',
            'list_league_teams',
            'list_player_projections',
            'list_trade_offers',
            'trigger_sync',
        }


@pytest.mark.django_db(transaction=True)
def test_oauth_authorization_code_flow(admin_user):
    provider = DjangoOAuthProvider()
    client = OAuthClientInformationFull(
        client_id='chatgpt-test', client_secret='secret',
        redirect_uris=['https://chatgpt.com/aip/callback'],
        token_endpoint_auth_method='client_secret_post', scope='league:read league:sync',
    )
    async_to_sync(provider.register_client)(client)
    params = AuthorizationParams(
        state='state-1', scopes=['league:read', 'league:sync'], code_challenge='challenge',
        redirect_uri='https://chatgpt.com/aip/callback',
        redirect_uri_provided_explicitly=True, resource='http://localhost:8000/mcp',
    )
    authorize_url = async_to_sync(provider.authorize)(client, params)
    request_token = parse_qs(urlparse(authorize_url).query)['request'][0]
    callback = approve_request(request_token, admin_user)
    query = parse_qs(urlparse(callback).query)
    assert query['state'] == ['state-1']
    code = async_to_sync(provider.load_authorization_code)(client, query['code'][0])
    token = async_to_sync(provider.exchange_authorization_code)(client, code)
    access = async_to_sync(provider.load_access_token)(token.access_token)
    assert access.subject == str(admin_user.pk)
    assert access.scopes == ['league:read', 'league:sync']
    assert access.expires_at > time.time()


@pytest.mark.django_db(transaction=True)
def test_sync_status_tool_returns_saved_status(settings):
    settings.ESPN_LEAGUE_ID = 123
    settings.ESPN_TEAM_ID = 1
    settings.ESPN_SEASON = 2026

    result = async_to_sync(get_sync_status)()

    assert result['configured'] is True
    assert result['last_successful_sync'] is None
    assert result['manager_roster'] is None


@pytest.mark.django_db(transaction=True)
def test_trigger_sync_requires_sync_scope(admin_user):
    access_token = SimpleNamespace(subject=str(admin_user.pk), scopes=['league:read'])
    with (
        patch('leagues.mcp_server.get_access_token', return_value=access_token),
        patch('leagues.mcp_server.enqueue_update') as enqueue,
    ):
        result = async_to_sync(trigger_sync)()

    assert result['status'] == 'forbidden'
    assert result['reason'] == 'missing_scope'
    enqueue.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_trigger_sync_requires_update_permissions_and_queues(django_user_model):
    user = django_user_model.objects.create_user(username='sync-manager')
    access_token = SimpleNamespace(
        subject=str(user.pk), scopes=['league:read', 'league:sync'],
    )
    view_permission = Permission.objects.get(
        content_type__app_label='decisions', codename='view_decision',
    )
    sync_permission = Permission.objects.get(
        content_type__app_label='leagues', codename='request_sync',
    )
    user.user_permissions.add(view_permission)
    with (
        patch('leagues.mcp_server.get_access_token', return_value=access_token),
        patch('leagues.mcp_server.enqueue_update') as enqueue,
    ):
        denied = async_to_sync(trigger_sync)()
        user.user_permissions.add(sync_permission)
        enqueue.return_value = {
            'enqueued': True, 'phase': 'queued', 'message': 'Queued for refresh.',
        }
        queued = async_to_sync(trigger_sync)()
        enqueue.return_value = {
            'enqueued': False, 'phase': 'scheduled', 'message': 'Scheduled shortly.',
        }
        not_queued = async_to_sync(trigger_sync)()

    assert denied['status'] == 'forbidden'
    assert denied['reason'] == 'missing_permission'
    assert queued['status'] == 'queued'
    assert queued['queued'] is True
    assert not_queued['status'] == 'not_queued'
    assert not_queued['queued'] is False
    assert not_queued['phase'] == 'scheduled'
    assert enqueue.call_count == 2
