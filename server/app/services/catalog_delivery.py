import subprocess
import copy
import hashlib
import uuid

from fastapi import HTTPException

from shared.contracts import digest
from server.app.generator_catalog import catalog, fields, validate_parameters
from server.app.catalog_contract import validate, validate_artifact, SCHEMA, EDITABLE_SCHEMA
from server.app.services.central_delivery import CentralDelivery
from server.app.services.catalog_ai import build_recommender, compare_script
from server.app.services.catalog_generator import generate
from server.app.services.ai import AIError


class CatalogDelivery(CentralDelivery):
    def options(self, record, lines=2):
        options = catalog(record['snapshot'])
        for option in options:
            option['fields'] = fields(option['id'], record['snapshot'], lines)
        return options

    def inspect(self, document):
        record = super().inspect(document)
        return self.analyze(record['id'])

    def analyze(self, id):
        record = super().read(id)
        if record['status'] != 'inspected':
            raise HTTPException(409, 'Carga un nuevo diagnóstico.')
        record['options'] = self.options(record)
        try:
            result = build_recommender(self.ops.settings).invoke({'snapshot': record['snapshot'], 'options': record['options']})
            record['recommendations'] = result['recommendations']
            record.pop('analysis_error', None)
            record.pop('analysis_error_message', None)
        except AIError as exc:
            record.pop('recommendations', None)
            record['analysis_error'] = exc.code
            from server.app.services.openrouter import ERROR_MESSAGES
            record['analysis_error_message'] = ('La IA respondió sin analizar el diagnóstico. La respuesta fue descartada; reintenta el análisis o elige una configuración manualmente.'
                                                if exc.code == 'ai_irrelevant_analysis' else ERROR_MESSAGES.get(exc.code, 'No se pudo consultar la IA. Puedes reintentar o elegir del catálogo.'))
        record['ai_mode'] = self.ops.settings.ai_mode
        with self.ops.store.transaction() as db:
            latest = self.ops.required(db, 'delivery', id)
            if latest['status'] != 'inspected':
                raise HTTPException(409, 'La entrega ya fue preparada.')
            self.ops.store.put(db, 'delivery', id, record)
            self.ops.audit(db, id, self.ops.settings.technician_id, 'catalog_analyzed' if 'recommendations' in record else 'catalog_ai_error')
        return record

    def prepare_selection(self, id, procedure, parameters, confirmed, existing_action='original'):
        if not confirmed:
            raise HTTPException(422, 'Confirma los parámetros para continuar.')
        record = super().read(id)
        if record['status'] != 'inspected':
            raise HTTPException(409, 'Carga un nuevo diagnóstico.')
        if existing_action == 'preserve':
            raise HTTPException(409, 'El flujo actual genera el script original completo de PHP. Actualiza la interfaz y revisa una nueva propuesta; no se sustituye automáticamente por operaciones de laboratorio.')
        if existing_action not in ('original', 'reapply'):
            raise HTTPException(422, 'Selecciona el script original del generador.')
        try:
            parameters = validate_parameters(procedure, parameters)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        option = next(o for o in self.options(record) if o['id'] == procedure)
        try:
            artifact = generate(procedure, parameters)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else 'No se pudo ejecutar el generador PHP.') from None
        request = {'procedure': procedure, 'parameters': parameters, 'artifact': artifact,
                   'snapshot_hash': digest(record['snapshot']), 'execution_policy': 'original_php',
                   'generator_family': 'original', 'compatibility_note': option['note']}
        request['binding_hash'] = digest({'id': id, 'request': request})
        with self.ops.store.transaction() as db:
            current = self.ops.required(db, 'delivery', id)
            if current['status'] != 'inspected':
                raise HTTPException(409, 'La entrega ya fue preparada.')
            current.update(status='await_approval', catalog_delivery=True, request=request)
            self.ops.store.put(db, 'delivery', id, current)
            self.ops.audit(db, id, self.ops.settings.technician_id, 'catalog_php_generated:' + procedure)
        return current

    def retry_selection(self, id, procedure, parameters, confirmed, existing_action):
        record = self.read(id)
        if record['status'] not in ('inspected', 'ai_error', 'invalid_plan', 'intervention_required'):
            raise HTTPException(409, 'Esta entrega ya fue preparada o autorizada. Abre una nueva revisión.')
        if record['status'] != 'inspected':
            record = self.revise(id)
        return self.prepare_selection(record['id'], procedure, parameters, confirmed, existing_action)

    def original_script(self, id):
        record = self.read(id)
        request = record.get('request', {})
        if not record.get('catalog_delivery') or request.get('generator_family', 'original') != 'original':
            raise HTTPException(409, 'Esta es una entrega anterior de laboratorio. Crea una nueva propuesta para obtener el original del generador.')
        source = request.get('source_artifact', request.get('artifact'))
        if not source:
            raise HTTPException(409, 'Genera primero el script original de PHP.')
        return source['script']

    def compare_with_ai(self, id, confirmed, binding_hash):
        if confirmed is not True:
            raise HTTPException(422, 'Solicita explícitamente la versión IA para comparar.')
        record = self.read(id)
        request = record.get('request', {})
        if record['status'] not in ('await_approval', 'approved') or request.get('binding_hash') != binding_hash:
            raise HTTPException(409, 'La propuesta cambió. Revisa su versión actual antes de comparar.')
        self.original_script(id)
        try:
            comparison = compare_script(self.ops.settings, record['snapshot'], request)
        except AIError as exc:
            messages = {
                'ai_comparison_sensitive_template': 'Esta plantilla puede contener credenciales o datos personales. No se envía a la IA; conserva y revisa el original localmente.',
                'ai_comparison_requires_provider': 'Configura OpenRouter u OpenAI para solicitar una versión IA. El modo simulado conserva únicamente el original.',
                'ai_comparison_source_too_large': 'El script es demasiado extenso para esta comparación. El original permanece disponible.',
                'ai_comparison_invalid_output': 'La IA no devolvió un script de comparación válido. Puedes reintentar; el original no cambió.',
            }
            from server.app.services.openrouter import ERROR_MESSAGES
            raise HTTPException(422, messages.get(exc.code, ERROR_MESSAGES.get(exc.code,
                'No se pudo obtener la versión IA. Puedes reintentar; el original no cambió.'))) from None
        source = request.get('source_artifact', request['artifact'])
        comparison.update(original_script_hash=source['script_hash'], binding_hash=binding_hash,
                          provider=self.ops.settings.ai_mode, comparison_only=True)
        with self.ops.store.transaction() as db:
            current = self.ops.required(db, 'delivery', id)
            if current.get('request', {}).get('binding_hash') != binding_hash or current['status'] not in ('await_approval', 'approved'):
                raise HTTPException(409, 'La propuesta cambió durante la consulta. Solicita otra comparación.')
            current['ai_comparison'] = comparison
            self.ops.store.put(db, 'delivery', id, current)
            self.ops.audit(db, id, self.ops.settings.technician_id, 'catalog_ai_comparison_requested')
        return current

    def edit_script(self, id, script, binding_hash):
        """Bind explicit technician edits; an approved delivery remains immutable."""
        with self.ops.store.transaction() as db:
            record = copy.deepcopy(self.ops.required(db, 'delivery', id))
            request = record.get('request', {})
            if record['status'] not in ('await_approval', 'approved') or request.get('binding_hash') != binding_hash:
                raise HTTPException(409, 'La propuesta cambió. Vuelve a abrirla antes de editar.')
            artifact = {'script': script, 'script_hash': hashlib.sha256(script.encode()).hexdigest(),
                        'attachment': request['artifact'].get('attachment', '')}
            try:
                validate_artifact(artifact)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            source = request.get('source_artifact') or {
                'script': request['artifact']['script'], 'script_hash': request['artifact']['script_hash'],
                'attachment': request['artifact'].get('attachment', '')}
            if record['status'] == 'approved':
                record.update(id=str(uuid.uuid4()), created=self.ops.clock(), source_delivery_id=id)
                record.pop('package', None)
            family = request.get('generator_family', 'v7-lab' if record['snapshot']['version'].startswith('7.')
                                 and not record.get('catalog_delivery') else 'original')
            parameters = {k: v for k, v in request['parameters'].items() if k != 'tipo'}
            new_request = dict(procedure=request.get('procedure', 'ECMP'), parameters=parameters,
                               artifact=artifact, source_artifact=source, generator_family=family,
                               snapshot_hash=digest(record['snapshot']), execution_policy='technician_script',
                               compatibility_note=request.get('compatibility_note', ''))
            new_request['binding_hash'] = digest({'id': record['id'], 'request': new_request})
            record.pop('ai_comparison', None)
            record.update(status='await_approval', catalog_delivery=True, request=new_request)
            self.ops.store.put(db, 'delivery', record['id'], record)
            self.ops.audit(db, record['id'], self.ops.settings.technician_id, 'catalog_script_edited_by_technician')
        return record

    def revise(self, id):
        with self.ops.store.transaction() as db:
            record = copy.deepcopy(self.ops.required(db, 'delivery', id))
            record.update(id=str(uuid.uuid4()), created=self.ops.clock(), status='inspected', source_delivery_id=id)
            for key in ('request', 'package', 'catalog_delivery', 'ai_comparison'):
                record.pop(key, None)
            self.ops.store.put(db, 'delivery', record['id'], record)
            self.ops.audit(db, record['id'], self.ops.settings.technician_id, 'catalog_revision_created')
        return self.read(record['id'])

    def decide(self, id, decision, binding_hash):
        record = super().read(id)
        if not record.get('catalog_delivery'):
            return super().decide(id, decision, binding_hash)
        with self.ops.store.transaction() as db:
            record = self.ops.required(db, 'delivery', id)
            request = record.get('request', {})
            if record['status'] != 'await_approval' or request.get('binding_hash') != binding_hash:
                raise HTTPException(409, 'La propuesta cambió o ya fue decidida.')
            if decision == 'reject':
                record['status'] = 'rejected'
            elif decision == 'approve':
                option = next(o for o in self.options(record) if o['id'] == request['procedure'])
                if request.get('generator_family') != 'v7-lab' and option['note']:
                    raise HTTPException(409, option['note'] + ' El original puede revisarse y descargarse como script, pero no autorizarse para este router.')
                now = self.ops.clock()
                package = dict(schema=SCHEMA, id=id, created=record['created'], approved_at=now,
                               expires_at=now + 86400, snapshot=record['snapshot'], snapshot_hash=request['snapshot_hash'],
                               procedure=request['procedure'], parameters=request['parameters'], artifact=request['artifact'],
                               mode=record['mode'], ai_mode=record['ai_mode'])
                if 'source_artifact' in request:
                    package.update(schema=EDITABLE_SCHEMA, source_artifact=request['source_artifact'],
                                   generator_family=request['generator_family'], execution_policy=request['execution_policy'])
                package['package_hash'] = digest(package)
                validate(package, now)
                record.update(status='approved', package=package)
            else:
                raise HTTPException(422, 'Decisión inválida.')
            self.ops.store.put(db, 'delivery', id, record)
            self.ops.audit(db, id, self.ops.settings.technician_id, 'catalog_' + record['status'])
        return record

    def package(self, id):
        record = super().read(id)
        if not record.get('catalog_delivery'):
            return super().package(id)
        if record['status'] != 'approved':
            raise HTTPException(409, 'Autoriza la propuesta antes de descargar.')
        try:
            return validate(record['package'], self.ops.clock())
        except ValueError:
            raise HTTPException(409, 'Entrega vencida o inválida. Genera una nueva.') from None

    def executable(self, id):
        record = super().read(id)
        if not record.get('catalog_delivery'):
            return super().executable(id)
        return super().executable(id, runner='catalog_runner.py', filename='Configuracion-cliente')
