"""Approval and provenance checks for technician-edited offline deliveries."""
import copy
import subprocess
import sys

import pytest

from server.tests.test_generator_catalog import catalog_client, prepared, parameters, ScriptRouter
from server.tests.test_continue_existing import central_existing, populate
from server.app.services.catalog_generator import generate
from server.app.catalog_contract import validate
from server.app.catalog_runner import execute
from server.app.services.ai import Interpreter
from server.app.services.catalog_ai import Recommendations
from server.app.services.catalog_delivery import CatalogDelivery
from tests.integration.test_v7_flow import LabAPIDouble
from tests.conftest import php_server


def approve(client, url, record):
    response = client.post(url + '/decision', json={
        'decision': 'approve', 'binding_hash': record['request']['binding_hash']})
    assert response.status_code == 200, response.text
    return response.json()['package']


def test_edit_binds_final_script_and_executes_exact_text(catalog_client, tmp_path):
    record, url = prepared(catalog_client)
    source = copy.deepcopy(record['request']['artifact'])
    text = source['script'] + '\n# Revisado manualmente\n'
    response = catalog_client.post(url + '/script', json={
        'script': text, 'binding_hash': record['request']['binding_hash']})
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited['request']['source_artifact'] == source
    assert edited['request']['artifact']['script'] == text
    assert catalog_client.post(url + '/decision', json={
        'decision': 'approve', 'binding_hash': record['request']['binding_hash']}).status_code == 409
    package = approve(catalog_client, url, edited)
    validate(package)
    assert package['schema'] == 'php-generator-offline/2'
    router = ScriptRouter(package['snapshot'])
    assert execute(package, router, tmp_path, lambda _: True)['status'] == 'script_executed'
    assert next(args['source'] for cmd, args in router.calls if cmd.endswith('/add')) == text


def test_edit_approved_delivery_creates_new_approval(catalog_client):
    record, url = prepared(catalog_client)
    original = approve(catalog_client, url, record)
    edited = catalog_client.post(url + '/script', json={
        'script': original['artifact']['script'] + '\n# Otra revisión',
        'binding_hash': record['request']['binding_hash']}).json()
    assert edited['id'] != record['id']
    assert edited['status'] == 'await_approval'
    assert 'package' not in edited
    assert catalog_client.get(url + '/package').json() == original
    new_url = '/central/catalog/' + edited['id']
    assert catalog_client.get(new_url + '/package').status_code == 409
    package = approve(catalog_client, new_url, edited)
    assert package['artifact']['script'] != original['artifact']['script']
    assert package['source_artifact'] == original['artifact']


@pytest.mark.parametrize('text', ['', '   ', '\x00bad'])
def test_empty_or_invalid_script_rejected(catalog_client, text):
    record, url = prepared(catalog_client)
    assert catalog_client.post(url + '/script', json={
        'script': text, 'binding_hash': record['request']['binding_hash']}).status_code == 422
    assert catalog_client.get('/central/deliveries/' + record['id']).json()['request'] == record['request']


def test_revise_parameters_leaves_old_delivery_intact(catalog_client):
    record, url = prepared(catalog_client)
    original = approve(catalog_client, url, record)
    revised = catalog_client.post(url + '/revise', json={}).json()
    assert revised['status'] == 'inspected' and revised['id'] != record['id']
    values = parameters('Firewall') | {'puertos_tcp': '8291,8728,443'}
    result = catalog_client.post('/central/catalog/' + revised['id'] + '/prepare', json={
        'procedure': 'Firewall', 'parameters': values, 'confirmed': True})
    assert result.status_code == 200, result.text
    assert result.json()['request']['artifact'] == generate('Firewall', values)
    assert catalog_client.get(url + '/package').json() == original


def test_dynamic_wan_fields_follow_requested_line_count(catalog_client):
    record = catalog_client.post('/central/catalog/diagnostics', json=LabAPIDouble().snapshot()).json()
    url = '/central/catalog/' + record['id']
    rows = catalog_client.get(url + '/options?lines=3').json()
    for procedure in ('ECMP', 'PCCrV7'):
        specs = next(row['fields'] for row in rows if row['id'] == procedure)
        assert next(f['default'] for f in specs if f['name'] == 'lineas') == 3
        assert {'gw3', 'ip3', 'vel3'} <= {f['name'] for f in specs}


def test_ai_analysis_preserves_long_text_and_php_script(catalog_client, monkeypatch):
    catalog_client.app.state.service.settings.ai_mode = 'openai'
    summary = 'Advertencia y análisis del diagnóstico. ' * 25
    reason = 'Motivo completo con sus limitaciones. ' * 12
    monkeypatch.setattr(Interpreter, '_parse', lambda *args: Recommendations(
        summary=summary, suggestions=[{'procedure': 'Firewall', 'reason': reason}]))
    record = catalog_client.post('/central/catalog/diagnostics', json=LabAPIDouble().snapshot()).json()
    assert record['recommendations']['summary'] == summary
    assert record['recommendations']['suggestions'][0]['reason'] == reason
    values = parameters('Firewall')
    result = catalog_client.post('/central/catalog/' + record['id'] + '/prepare', json={
        'procedure': 'Firewall', 'parameters': values, 'confirmed': True}).json()
    assert result['request']['artifact'] == generate('Firewall', values)


@pytest.mark.parametrize('summary', ['hola', 'Hola, ¿en qué puedo ayudarte hoy?', 'Gracias por tu consulta, estoy aquí para ayudarte.'])
def test_irrelevant_ai_retry_is_rejected_and_diagnostic_preserved(catalog_client, monkeypatch, summary):
    record = catalog_client.post('/central/catalog/diagnostics', json=LabAPIDouble().snapshot()).json()
    catalog_client.app.state.service.settings.ai_mode = 'openai'
    seen = []
    def respond(self, schema, prompt, data):
        seen.append(data)
        return Recommendations(summary=summary, suggestions=[])
    monkeypatch.setattr(Interpreter, '_parse', respond)
    url = '/central/catalog/' + record['id']
    failed = catalog_client.post(url + '/analyze', json={}).json()
    assert failed['analysis_error'] == 'ai_irrelevant_analysis'
    assert 'recommendations' not in failed
    assert failed['snapshot'] == record['snapshot']
    assert seen[0]['diagnostic']['tables']['/ip/route']
    monkeypatch.setattr(Interpreter, '_parse', lambda *args: Recommendations(
        summary='El diagnóstico muestra dos enlaces WAN y rutas conectadas.', suggestions=[]))
    retried = catalog_client.post(url + '/analyze', json={}).json()
    assert 'analysis_error' not in retried
    assert retried['recommendations']['summary'].startswith('El diagnóstico')


def test_retry_failed_proposal_from_same_step(catalog_client):
    record = catalog_client.post('/central/catalog/diagnostics', json=LabAPIDouble().snapshot()).json()
    service = catalog_client.app.state.service
    with service.store.transaction() as db:
        record.update(status='ai_error', request={'parameters': {'tipo': 'ECMP'}})
        service.store.put(db, 'delivery', record['id'], record)
    response = catalog_client.post('/central/catalog/' + record['id'] + '/retry', json={
        'procedure': 'Firewall', 'parameters': parameters('Firewall'), 'confirmed': True, 'existing_action': 'reapply'})
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'await_approval'
    assert response.json()['id'] != record['id']


def test_central_page_not_cached_and_revision_exposed(catalog_client):
    assert 'no-store' in catalog_client.get('/').headers['cache-control']
    assert catalog_client.get('/central/status').json()['ui_revision'] == '2026-11-30.1'


def test_generation_failure_can_retry_same_diagnostic(catalog_client, monkeypatch):
    from server.app.services import catalog_delivery
    record = catalog_client.post('/central/catalog/diagnostics', json=LabAPIDouble().snapshot()).json()
    url = '/central/catalog/' + record['id']
    body = dict(procedure='Firewall', parameters=parameters('Firewall'), confirmed=True)
    original = catalog_delivery.generate
    def fail(*args, **kwargs):
        raise ValueError('PHP no produjo un script válido para estos parámetros.')
    monkeypatch.setattr(catalog_delivery, 'generate', fail)
    assert catalog_client.post(url + '/prepare', json=body).status_code == 422
    assert catalog_client.get('/central/deliveries/' + record['id']).json()['status'] == 'inspected'
    monkeypatch.setattr(catalog_delivery, 'generate', original)
    assert catalog_client.post(url + '/prepare', json=body).json()['status'] == 'await_approval'


def test_existing_ecmp_generates_original_with_nat_and_mangle(central_existing):
    client, device = central_existing
    populate(device, True)
    record = client.post('/central/catalog/diagnostics', json=device.snapshot()).json()
    values = {k: v for k, v in record['recommendation']['parameters'].items() if k != 'tipo'}
    values.update(vel1='10M', vel2='20M')
    url = '/central/catalog/' + record['id']
    response = client.post(url + '/prepare', json={
        'procedure': 'ECMP', 'parameters': values, 'confirmed': True})
    assert response.status_code == 200, response.text
    prepared_record = response.json()
    assert prepared_record['request']['artifact'] == generate('ECMP', values)
    assert prepared_record['request']['generator_family'] == 'original'
    script = prepared_record['request']['artifact']['script']
    assert '/ ip firewall nat' in script
    assert '/ ip firewall mangle' in script
    assert 'mark-connection' in script and 'mark-routing' in script
    assert 'ECMP7-LAB' not in script
    assert 'executable' not in prepared_record['request']
    assert prepared_record['request']['compatibility_note']
    assert client.get(url + '/original-script').text == script
    assert client.post(url + '/decision', json={'decision': 'approve',
        'binding_hash': prepared_record['request']['binding_hash']}).status_code == 409
    assert client.get(url + '/package').status_code == 409
    assert not device.writes


def test_old_preserve_action_cannot_silently_select_a_different_script(central_existing):
    client, device = central_existing
    record = client.post('/central/catalog/diagnostics', json=device.snapshot()).json()
    values = {k: v for k, v in record['recommendation']['parameters'].items() if k != 'tipo'}
    response = client.post('/central/catalog/' + record['id'] + '/prepare', json={
        'procedure': 'ECMP', 'parameters': values, 'confirmed': True, 'existing_action': 'preserve'})
    assert response.status_code == 409
    assert not device.writes


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows executable')
def test_build_edited_catalog_executable(catalog_client):
    record, url = prepared(catalog_client)
    edited = catalog_client.post(url + '/script', json={
        'script': record['request']['artifact']['script'] + '\n# Versión final del técnico\n',
        'binding_hash': record['request']['binding_hash']}).json()
    package = approve(catalog_client, url, edited)
    path = CatalogDelivery(catalog_client.app.state.service).executable(package['id'])
    result = subprocess.run([str(path), '--validate-only'], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Paquete integrado' in result.stdout
