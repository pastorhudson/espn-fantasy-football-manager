import base64
import hashlib
import time
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from starlette.testclient import TestClient

from config.asgi import application
from leagues.espn.client import ESPNError
from leagues.mcp_auth import DjangoOAuthProvider, approve_request, token_hash
from leagues.mcp_server import (
    get_lineup_action_status,
    get_sync_status,
    mcp,
    preview_lineup_changes,
    submit_lineup,
    trigger_sync,
)
from leagues.models import McpOAuthClient, McpOAuthGrant
from roster_actions.models import AuditEvent, RosterAction
from roster_actions.service import approve_mcp_lineup, execute_lineup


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
        'get_lineup_action_status',
        'get_my_roster',
        'get_sync_status',
        'get_trade_offer',
        'list_league_teams',
        'list_player_projections',
        'list_trade_offers',
        'preview_lineup_changes',
        'submit_lineup',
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
    with TestClient(application, base_url='http://localhost:8000', follow_redirects=False) as client:
        auth = client.get('/.well-known/oauth-authorization-server').json()
        resource = client.get('/.well-known/oauth-protected-resource/mcp').json()
        assert auth['code_challenge_methods_supported'] == ['S256']
        assert auth['scopes_supported'] == ['league:read', 'league:lineup']
        assert resource['resource'].endswith('/mcp')
        assert resource['scopes_supported'] == ['league:read', 'league:lineup']
        root_resource = client.get('/.well-known/oauth-protected-resource')
        assert root_resource.status_code == 200
        assert root_resource.json() == resource
        root_unauthorized = client.post('/', json={})
        assert root_unauthorized.status_code == 401
        assert 'resource_metadata=' in root_unauthorized.headers['www-authenticate']
        assert 'scope="league:read league:lineup"' in root_unauthorized.headers['www-authenticate']
        assert client.get('/').status_code == 200
        response = client.post('/mcp', json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {'protocolVersion': '2025-03-26', 'capabilities': {},
                       'clientInfo': {'name': 'test', 'version': '1'}},
        })
        assert response.status_code == 401
        assert 'resource_metadata=' in response.headers['www-authenticate']
        assert 'scope="league:read league:lineup"' in response.headers['www-authenticate']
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
            'get_lineup_action_status',
            'get_my_roster',
            'get_sync_status',
            'get_trade_offer',
            'list_league_teams',
            'list_player_projections',
            'list_trade_offers',
            'preview_lineup_changes',
            'submit_lineup',
            'trigger_sync',
        }
        registration_path = urlparse(auth['registration_endpoint']).path
        registration_response = client.post(registration_path, json={
            'redirect_uris': ['https://chatgpt.com/aip/callback'],
            'token_endpoint_auth_method': 'none',
        })
        assert registration_response.status_code == 201
        default_client = registration_response.json()
        default_client_id = default_client['client_id']
        assert default_client['scope'] == 'league:read league:lineup'

        read_client_id = 'read-only-chatgpt'
        McpOAuthClient.objects.create(
            client_id=read_client_id,
            metadata={
                'client_id': read_client_id,
                'redirect_uris': ['https://chatgpt.com/aip/callback'],
                'token_endpoint_auth_method': 'none',
                'scope': 'league:read',
            },
        )
        full_client_id = 'full-scope-client'
        McpOAuthClient.objects.create(
            client_id=full_client_id,
            metadata={
                'client_id': full_client_id,
                'redirect_uris': ['https://chatgpt.com/aip/callback'],
                'token_endpoint_auth_method': 'none',
                'scope': 'league:read league:sync league:lineup',
            },
        )
        code_verifier = 'a' * 43
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode()).digest(),
        ).rstrip(b'=').decode()
        base_params = {
            'response_type': 'code',
            'redirect_uri': 'https://chatgpt.com/aip/callback',
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
            'resource': 'http://localhost:8000/mcp',
        }
        read_response = client.get('/authorize', params={
            **base_params,
            'client_id': read_client_id,
            'scope': 'league:read',
            'state': 'read-state',
        })
        assert read_response.status_code == 302
        read_request = parse_qs(urlparse(read_response.headers['location']).query)['request'][0]
        assert McpOAuthGrant.objects.get(
            token_hash=token_hash(read_request), kind='request',
        ).scopes == ['league:read']
        approval_client = Client()
        approval_client.force_login(admin_user)
        approval = approval_client.post(reverse('mcp-authorize'), {'request': read_request})
        assert approval.status_code == 302
        callback = parse_qs(urlparse(approval['Location']).query)
        assert callback['state'] == ['read-state']
        token_response = client.post('/token', data={
            'grant_type': 'authorization_code',
            'client_id': read_client_id,
            'code': callback['code'][0],
            'redirect_uri': base_params['redirect_uri'],
            'code_verifier': code_verifier,
        })
        assert token_response.status_code == 200
        assert token_response.json()['scope'] == 'league:read'

        over_scope_response = client.get('/authorize', params={
            **base_params,
            'client_id': read_client_id,
            'scope': 'league:read league:sync league:lineup',
            'state': 'over-scope-state',
        })
        over_scope_callback = parse_qs(urlparse(over_scope_response.headers['location']).query)
        assert over_scope_response.status_code == 302
        assert over_scope_callback['error'] == ['invalid_scope']
        assert over_scope_callback['state'] == ['over-scope-state']

        full_scope_response = client.get('/authorize', params={
            **base_params,
            'client_id': full_client_id,
            'scope': 'league:read league:sync league:lineup',
            'state': 'full-state',
        })
        assert full_scope_response.status_code == 302
        full_request = parse_qs(urlparse(full_scope_response.headers['location']).query)['request'][0]
        assert McpOAuthGrant.objects.get(
            token_hash=token_hash(full_request), kind='request',
        ).scopes == ['league:read', 'league:sync', 'league:lineup']

        default_response = client.get('/authorize', params={
            **base_params,
            'client_id': default_client_id,
            'state': 'default-state',
        })
        assert default_response.status_code == 302
        default_request = parse_qs(urlparse(default_response.headers['location']).query)['request'][0]
        default_grant = McpOAuthGrant.objects.get(
            token_hash=token_hash(default_request), kind='request',
        )
        assert default_grant.scopes == ['league:read', 'league:lineup']

        approval_client = Client()
        approval_client.force_login(admin_user)
        consent = approval_client.get(reverse('mcp-authorize'), {'request': default_request})
        assert consent.status_code == 200
        assert b'league:read league:lineup' in consent.content
        assert b'approve each exact preview in Marvn' in consent.content
        approval = approval_client.post(reverse('mcp-authorize'), {'request': default_request})
        assert approval.status_code == 302
        default_callback = parse_qs(urlparse(approval['Location']).query)
        assert default_callback['state'] == ['default-state']
        default_token_response = client.post('/token', data={
            'grant_type': 'authorization_code',
            'client_id': default_client_id,
            'code': default_callback['code'][0],
            'redirect_uri': base_params['redirect_uri'],
            'code_verifier': code_verifier,
        })
        assert default_token_response.status_code == 200
        assert default_token_response.json()['scope'] == 'league:read league:lineup'

        legacy_default_response = client.get('/authorize', params={
            **base_params,
            'client_id': read_client_id,
            'state': 'legacy-default-state',
        })
        assert legacy_default_response.status_code == 302
        legacy_request = parse_qs(urlparse(legacy_default_response.headers['location']).query)['request'][0]
        assert McpOAuthGrant.objects.get(
            token_hash=token_hash(legacy_request), kind='request',
        ).scopes == ['league:read']


@pytest.mark.django_db(transaction=True)
def test_oauth_authorization_code_flow(admin_user):
    provider = DjangoOAuthProvider()
    client = OAuthClientInformationFull(
        client_id='chatgpt-test', client_secret='secret',
        redirect_uris=['https://chatgpt.com/aip/callback'],
        token_endpoint_auth_method='client_secret_post',
        scope='league:read league:sync league:lineup',
    )
    async_to_sync(provider.register_client)(client)
    params = AuthorizationParams(
        state='state-1', scopes=['league:read', 'league:sync', 'league:lineup'],
        code_challenge='challenge',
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
    assert access.scopes == ['league:read', 'league:sync', 'league:lineup']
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
def test_mcp_lineup_scope_and_permission_are_required(admin_user, django_user_model):
    read_token = SimpleNamespace(
        subject=str(admin_user.pk), scopes=['league:read'], client_id='test-client',
    )
    with patch('leagues.mcp_server.get_access_token', return_value=read_token):
        missing_scope = async_to_sync(preview_lineup_changes)(1, {'1': 20})
    assert missing_scope['status'] == 'forbidden'
    assert missing_scope['reason'] == 'missing_scope'

    reader = django_user_model.objects.create_user(username='lineup-reader')
    lineup_token = SimpleNamespace(
        subject=str(reader.pk), scopes=['league:read', 'league:lineup'],
        client_id='test-client',
    )
    with patch('leagues.mcp_server.get_access_token', return_value=lineup_token):
        missing_permission = async_to_sync(preview_lineup_changes)(1, {'1': 20})
    assert missing_permission['status'] == 'forbidden'
    assert missing_permission['reason'] == 'missing_permission'


@pytest.mark.django_db(transaction=True)
def test_mcp_lineup_preview_validates_snapshot_moves_and_client_binding(admin_user, lineup):
    snapshot, _, _ = lineup
    access_token = SimpleNamespace(
        subject=str(admin_user.pk), scopes=['league:read', 'league:lineup'],
        client_id='test-client',
    )
    with patch('leagues.mcp_server.get_access_token', return_value=access_token):
        preview = async_to_sync(preview_lineup_changes)(
            snapshot.pk, {'1': 20, '2': 0},
        )
        stale = async_to_sync(preview_lineup_changes)(
            snapshot.pk + 1, {'1': 20, '2': 0},
        )
        invalid_player = async_to_sync(preview_lineup_changes)(
            snapshot.pk, {'999': 0},
        )

    assert preview['status'] == 'previewed'
    assert preview['snapshot_id'] == snapshot.pk
    assert len(preview['changes']) == 2
    assert preview['approval_url'].endswith(reverse('lineup-confirm', args=[
        RosterAction.objects.get().pk,
    ]))
    action = RosterAction.objects.get()
    assert action.payload['mcp_client_id'] == 'test-client'
    assert action.payload['mcp_approved'] is False
    assert stale['status'] == 'rejected'
    assert 'roster changed' in stale['message']
    assert invalid_player['status'] == 'rejected'
    assert 'roster player ID' in invalid_player['message']

    other_client = SimpleNamespace(
        subject=str(admin_user.pk), scopes=['league:read', 'league:lineup'],
        client_id='different-client',
    )
    with patch('leagues.mcp_server.get_access_token', return_value=other_client):
        hidden_action = async_to_sync(get_lineup_action_status)(preview['action_id'])
    assert hidden_action['status'] == 'not_found'


@pytest.mark.django_db(transaction=True)
def test_mcp_lineup_requires_browser_approval_and_submits_once(admin_user, lineup):
    snapshot, data, schedule = lineup
    access_token = SimpleNamespace(
        subject=str(admin_user.pk), scopes=['league:read', 'league:lineup'],
        client_id='test-client',
    )
    with patch('leagues.mcp_server.get_access_token', return_value=access_token):
        preview = async_to_sync(preview_lineup_changes)(
            snapshot.pk, {'1': 20, '2': 0},
        )
        before_approval = async_to_sync(submit_lineup)(preview['action_id'])
    assert before_approval['status'] == 'awaiting_approval'
    action = RosterAction.objects.get()
    with pytest.raises(ESPNError, match='approval'):
        execute_lineup(action, admin_user, mcp_client_id='test-client')

    browser = Client(enforce_csrf_checks=True)
    browser.force_login(admin_user)
    confirm_url = reverse('lineup-confirm', args=[action.pk])
    page = browser.get(confirm_url)
    assert page.status_code == 200
    assert b'Approval records your consent only' in page.content
    assert b'Confirm changes in ESPN' not in page.content
    csrf_token = browser.cookies['csrftoken'].value
    assert browser.post(confirm_url).status_code == 403
    approved = browser.post(confirm_url, HTTP_X_CSRFTOKEN=csrf_token)
    assert approved.status_code == 302
    action.refresh_from_db()
    assert action.status == RosterAction.Status.PROPOSED
    assert action.payload['mcp_approved'] is True
    assert AuditEvent.objects.filter(action=action, kind='lineup.mcp_approved').exists()
    with pytest.raises(ESPNError, match='requesting connection'):
        execute_lineup(action, admin_user, mcp_client_id='different-client')

    verified = deepcopy(data)
    verified['teams'][0]['roster']['entries'][0]['lineupSlotId'] = 20
    verified['teams'][0]['roster']['entries'][1]['lineupSlotId'] = 0
    with (
        patch('roster_actions.service.ESPNClient') as factory,
        patch('roster_actions.service.fetch_json', return_value=schedule),
        patch('leagues.mcp_server.get_access_token', return_value=access_token),
    ):
        espn = factory.return_value.__enter__.return_value
        espn.league.side_effect = [data, verified]
        submitted = async_to_sync(submit_lineup)(preview['action_id'])
        replay = async_to_sync(submit_lineup)(preview['action_id'])
        status = async_to_sync(get_lineup_action_status)(preview['action_id'])

    assert submitted['status'] == 'verified'
    assert replay['status'] == 'verified'
    assert status['status'] == 'verified'
    espn.move_lineup.assert_called_once()
    action.refresh_from_db()
    assert action.status == RosterAction.Status.COMPLETED


@pytest.mark.django_db(transaction=True)
def test_mcp_lineup_expiry_and_uncertain_submission_cannot_be_retried(admin_user, lineup):
    snapshot, data, schedule = lineup
    access_token = SimpleNamespace(
        subject=str(admin_user.pk), scopes=['league:read', 'league:lineup'],
        client_id='test-client',
    )
    with patch('leagues.mcp_server.get_access_token', return_value=access_token):
        expired_preview = async_to_sync(preview_lineup_changes)(
            snapshot.pk, {'1': 20, '2': 0},
        )
    expired_action = RosterAction.objects.get()
    RosterAction.objects.filter(pk=expired_action.pk).update(
        created_at=timezone.now() - timedelta(minutes=6),
    )
    with patch('leagues.mcp_server.get_access_token', return_value=access_token):
        expired = async_to_sync(submit_lineup)(expired_preview['action_id'])
    assert expired['status'] == 'expired'

    snapshot.refresh_from_db()
    with patch('leagues.mcp_server.get_access_token', return_value=access_token):
        preview = async_to_sync(preview_lineup_changes)(
            snapshot.pk, {'1': 20, '2': 0},
        )
    action = RosterAction.objects.get(idempotency_key=preview['action_id'])
    approve_mcp_lineup(action, admin_user)
    with (
        patch('roster_actions.service.ESPNClient') as factory,
        patch('roster_actions.service.fetch_json', return_value=schedule),
        patch('leagues.mcp_server.get_access_token', return_value=access_token),
    ):
        espn = factory.return_value.__enter__.return_value
        espn.league.return_value = data
        from leagues.espn.client import ESPNWriteUncertain

        espn.move_lineup.side_effect = ESPNWriteUncertain('write outcome uncertain')
        uncertain = async_to_sync(submit_lineup)(preview['action_id'])
        replay = async_to_sync(submit_lineup)(preview['action_id'])
        status = async_to_sync(get_lineup_action_status)(preview['action_id'])

    assert uncertain['status'] == 'uncertain'
    assert 'do not resubmit' in uncertain['message']
    assert replay['status'] == 'uncertain'
    assert status['status'] == 'uncertain'
    assert 'do not resubmit' in replay['message']
    espn.move_lineup.assert_called_once()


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
