"""Offline contracts for original PHP and explicitly approved technician edits."""
import hashlib
import time
from uuid import UUID

from shared.contracts import digest
from server.app.offline_contract import canonical_snapshot
from server.app.generator_catalog import LABELS, validate_parameters, catalog

SCHEMA = 'php-generator-offline/1'
EDITABLE_SCHEMA = 'php-generator-offline/2'


def validate_artifact(artifact):
    if not isinstance(artifact, dict) or set(artifact) != {'script', 'script_hash', 'attachment'}:
        raise ValueError('Artefacto inválido.')
    script = artifact['script']
    if not isinstance(script, str) or not script.strip() or len(script) > 500000 or '\x00' in script:
        raise ValueError('Script inválido.')
    if hashlib.sha256(script.encode()).hexdigest() != artifact['script_hash']:
        raise ValueError('Script alterado.')
    if not isinstance(artifact['attachment'], str) or len(artifact['attachment']) > 100000:
        raise ValueError('Adjunto inválido.')


def validate(package, now=None):
    expected = {'schema', 'id', 'procedure', 'parameters', 'snapshot', 'snapshot_hash', 'artifact',
                'created', 'approved_at', 'expires_at', 'mode', 'ai_mode', 'package_hash'}
    extended = isinstance(package, dict) and package.get('schema') == EDITABLE_SCHEMA
    if extended:
        expected.update({'source_artifact', 'generator_family', 'execution_policy'})
    if not isinstance(package, dict) or set(package) != expected or package['schema'] not in (SCHEMA, EDITABLE_SCHEMA):
        raise ValueError('Paquete inválido.')
    UUID(package['id'])
    if digest({k: v for k, v in package.items() if k != 'package_hash'}) != package['package_hash']:
        raise ValueError('El paquete fue alterado.')
    now = time.time() if now is None else now
    if any(type(package[k]) not in (int, float) for k in ('created', 'approved_at', 'expires_at')):
        raise ValueError('Fechas inválidas.')
    if not (package['created'] <= package['approved_at'] <= now < package['expires_at']
            and package['expires_at'] - package['approved_at'] == 86400):
        raise ValueError('Entrega vencida. Genera una nueva.')
    if package['mode'] not in ('real', 'simulated') or package['ai_mode'] not in ('openai', 'openrouter', 'simulated'):
        raise ValueError('Modo inválido.')
    snapshot = canonical_snapshot(package['snapshot'])
    if digest(snapshot) != package['snapshot_hash']:
        raise ValueError('Diagnóstico alterado.')
    validate_parameters(package['procedure'], package['parameters'])
    option = next(o for o in catalog(snapshot) if o['id'] == package['procedure'])
    lab = extended and package['generator_family'] == 'v7-lab'
    if option['note'] and not lab:
        raise ValueError(option['note'])
    validate_artifact(package['artifact'])
    if extended:
        validate_artifact(package['source_artifact'])
        if package['generator_family'] not in ('original', 'v7-lab'):
            raise ValueError('Generador inválido.')
        if package['execution_policy'] not in ('original_php', 'technician_script'):
            raise ValueError('Política inválida.')
        if package['execution_policy'] == 'original_php' and package['artifact'] != package['source_artifact']:
            raise ValueError('El script original cambió sin revisión manual.')
        if package['artifact']['attachment'] != package['source_artifact']['attachment']:
            raise ValueError('Adjunto alterado.')
        if lab:
            from server.app.services.discovery import recommend
            from server.app.existing_ecmp import reconcile
            if package['procedure'] != 'ECMP':
                raise ValueError('Variante de laboratorio inválida.')
            target = recommend(snapshot, 'router-1', package['mode'], True)['target']
            reconcile(snapshot, target, {'tipo': 'ECMP', **package['parameters']}, package['mode'], True)
    return package
