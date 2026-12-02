import copy
import json
import subprocess
import sys

import pytest

from server.tests.test_generator_catalog import catalog_client, prepared, parameters
from server.app.services.ai import Interpreter, AIError
from server.app.services.catalog_ai import ScriptComparison
from server.app.catalog_contract import validate
from server.app.services.catalog_delivery import CatalogDelivery
from agent.app.router import SimulatedRouter


def decision(client, url, record):
    response = client.post(url + '/decision', json={
        'decision': 'approve', 'binding_hash': record['request']['binding_hash']})
    assert response.status_code == 200, response.text
    return response.json()['package']


def alternative():
    return ScriptComparison(explanation='Comparación solicitada por el técnico; revisar las reglas NAT.',
                            script='/ip firewall nat\nprint\n', warnings=['Sin pruebas en un router real.'])


def test_original_ecmp_does_not_call_ai_and_is_exact_php(catalog_client, monkeypatch):
    from server.app.services import catalog_delivery
    record = catalog_client.post('/central/catalog/diagnostics', json=SimulatedRouter().snapshot()).json()
    catalog_client.app.state.service.settings.ai_mode = 'openai'
    def forbidden(*args, **kwargs):
        pytest.fail('Generation/approval/download must not ask AI for a script')
    monkeypatch.setattr(Interpreter, '_parse', forbidden)
    real = catalog_delivery.generate
    generated = []
    def capture(procedure, values):
        result = real(procedure, values)
        generated.append(copy.deepcopy(result))
        return result
    monkeypatch.setattr(catalog_delivery, 'generate', capture)
    url = '/central/catalog/' + record['id']
    response = catalog_client.post(url + '/prepare', json={
        'procedure': 'ECMP', 'parameters': parameters('ECMP'), 'confirmed': True})
    assert response.status_code == 200, response.text
    record = response.json()
    assert record['request']['artifact'] == generated[0]
    assert 'ai_comparison' not in record
    package = decision(catalog_client, url, record)
    assert package['artifact'] == generated[0]
    assert catalog_client.get(url + '/original-script').text == generated[0]['script']
    validate(package)


def test_optional_comparison_never_changes_original_or_approved_package(catalog_client, monkeypatch):
    record, url = prepared(catalog_client, 'ECMP')
    package = decision(catalog_client, url, record)
    catalog_client.app.state.service.settings.ai_mode = 'openai'
    seen = []
    def respond(self, schema, prompt, data):
        seen.append(data)
        assert schema is ScriptComparison
        return alternative()
    monkeypatch.setattr(Interpreter, '_parse', respond)
    body = {'confirmed': True, 'binding_hash': record['request']['binding_hash']}
    result = catalog_client.post(url + '/ai-comparison', json=body)
    assert result.status_code == 200, result.text
    compared = result.json()
    assert compared['request'] == record['request']
    assert compared['status'] == 'approved'
    assert compared['ai_comparison']['comparison_only'] is True
    assert compared['ai_comparison']['script'] == alternative().script
    assert compared['ai_comparison']['original_script_hash'] == record['request']['artifact']['script_hash']
    assert seen[0]['original_script'] == record['request']['artifact']['script']
    assert 'identity' not in seen[0]['diagnostic']
    assert 'attachment' not in seen[0]
    assert catalog_client.get(url + '/package').json() == package
    assert catalog_client.get(url + '/original-script').text == package['artifact']['script']


def test_comparison_requires_explicit_current_request(catalog_client, monkeypatch):
    record, url = prepared(catalog_client)
    def forbidden(*args, **kwargs):
        pytest.fail('The provider must not be called without explicit confirmation and current binding')
    monkeypatch.setattr(Interpreter, '_parse', forbidden)
    assert catalog_client.post(url + '/ai-comparison', json={
        'confirmed': False, 'binding_hash': record['request']['binding_hash']}).status_code == 422
    assert catalog_client.post(url + '/ai-comparison', json={
        'confirmed': True, 'binding_hash': '0'*64}).status_code == 409
    assert catalog_client.post(url + '/ai-comparison', json={
        'binding_hash': record['request']['binding_hash']}).status_code == 422
    assert 'ai_comparison' not in catalog_client.get('/central/deliveries/' + record['id']).json()


@pytest.mark.parametrize('procedure', ['OpenVPN', 'Tickets', 'Hotspot', 'Residenciales'])
def test_templates_with_credentials_or_personal_data_do_not_leave_server(catalog_client, monkeypatch, procedure):
    record, url = prepared(catalog_client, procedure)
    catalog_client.app.state.service.settings.ai_mode = 'openai'
    def forbidden(*args, **kwargs):
        pytest.fail('Sensitive templates must not be sent to the provider')
    monkeypatch.setattr(Interpreter, '_parse', forbidden)
    result = catalog_client.post(url + '/ai-comparison', json={
        'confirmed': True, 'binding_hash': record['request']['binding_hash']})
    assert result.status_code == 422
    assert 'credenciales' in result.json()['detail']


@pytest.mark.parametrize('failure', ['timeout', 'invalid', 'changed'])
def test_comparison_failures_preserve_the_php_proposal(catalog_client, monkeypatch, failure):
    record, url = prepared(catalog_client)
    service = catalog_client.app.state.service
    service.settings.ai_mode = 'openai'
    def respond(*args):
        if failure == 'timeout':
            raise AIError('ai_timeout')
        if failure == 'invalid':
            return ScriptComparison(explanation='Una respuesta que requiere revisión.', script='hola', warnings=[])
        with service.store.transaction() as db:
            current = service.required(db, 'delivery', record['id'])
            current['status'] = 'rejected'
            service.store.put(db, 'delivery', record['id'], current)
        return alternative()
    monkeypatch.setattr(Interpreter, '_parse', respond)
    result = catalog_client.post(url + '/ai-comparison', json={
        'confirmed': True, 'binding_hash': record['request']['binding_hash']})
    assert result.status_code == (409 if failure == 'changed' else 422)
    latest = catalog_client.get('/central/deliveries/' + record['id']).json()
    assert latest['request'] == record['request']
    assert 'ai_comparison' not in latest


def test_manual_edit_retains_original_and_invalidates_comparison(catalog_client, monkeypatch):
    record, url = prepared(catalog_client)
    catalog_client.app.state.service.settings.ai_mode = 'openai'
    monkeypatch.setattr(Interpreter, '_parse', lambda *args: alternative())
    assert catalog_client.post(url + '/ai-comparison', json={
        'confirmed': True, 'binding_hash': record['request']['binding_hash']}).status_code == 200
    edited = catalog_client.post(url + '/script', json={
        'script': record['request']['artifact']['script'] + '\n# Revisión del técnico',
        'binding_hash': record['request']['binding_hash']}).json()
    assert 'ai_comparison' not in edited
    assert edited['request']['execution_policy'] == 'technician_script'
    assert catalog_client.get(url + '/original-script').text == record['request']['artifact']['script']


def test_simulated_mode_does_not_invent_an_ai_script(catalog_client):
    record, url = prepared(catalog_client)
    result = catalog_client.post(url + '/ai-comparison', json={
        'confirmed': True, 'binding_hash': record['request']['binding_hash']})
    assert result.status_code == 422
    assert 'modo simulado' in result.json()['detail']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows executable')
def test_build_original_ecmp_executable(catalog_client):
    record, url = prepared(catalog_client, 'ECMP')
    package = decision(catalog_client, url, record)
    executable = CatalogDelivery(catalog_client.app.state.service).executable(record['id'])
    embedded_source = json.loads((executable.parent.parent / 'delivery.json').read_text(encoding='utf-8'))
    assert embedded_source['artifact'] == package['artifact'] == record['request']['artifact']
    assert '/ ip firewall mangle' in embedded_source['artifact']['script']
    assert '/ ip firewall nat' in embedded_source['artifact']['script']
    checked = subprocess.run([str(executable), '--validate-only'], capture_output=True, text=True, timeout=60)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert 'Paquete integrado válido' in checked.stdout
