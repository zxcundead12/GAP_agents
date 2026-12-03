"""Receipt-bound calculation of the teacher's existing GAP tutorial model."""
import hashlib
import os
import uuid

from gap_agent.storage import RunStore, digest, now
from .http_client import ApiError, ClientError, GapClient, ModelNotReady, NativeJobFailed, qoil_tag_for_separator


class RemoteGapService:
    def __init__(self, root, client_factory=GapClient):
        self.store = RunStore(root, folder='outputs/remote_gap')
        self.client_factory = client_factory

    def client(self):
        url = os.environ.get('GAP_API_URL', '').strip()
        token = os.environ.get('GAP_API_TOKEN', '').strip()
        if not url or not token:
            raise ClientError('Задайте GAP_API_URL и GAP_API_TOKEN в локальном .env.')
        separator = os.environ.get('GAP_REMOTE_SEPARATOR', 'Sep1').strip()
        qoil_tag_for_separator(separator)
        client = self.client_factory(url, token, timeout=10, quiet=True)
        client.separator_name = separator
        return client

    @staticmethod
    def binding(client):
        # Bind approval to the selected endpoint AND account, without saving the token.
        return hashlib.sha256((client.url + '\0' + client.token + '\0' + client.separator_name).encode()).hexdigest()

    @staticmethod
    def calculation_attempted(client):
        if client is None:
            return False
        started = getattr(client, 'run_started', None)
        return client.job_attempted if started is None else started

    @staticmethod
    def result(status, message, **fields):
        return {'execution_status': status, 'message': message, 'trace_id': uuid.uuid4().hex, **fields}

    def health(self):
        try:
            client = self.client()
            health = client.health()
            return self.result('SUCCESS', 'HTTP API GAP готов.', health={
                key: health.get(key) for key in ('api', 'calculation_verified', 'apps', 'max_in_flight')})
        except ClientError as exc:
            return self.result('NOT_READY', str(exc))

    def prepare(self):
        try:
            client = self.client()
            jobs = []
            if client.separator_name != 'Sep1':
                jobs.append({'op': 'get', 'tag': 'GAP.MOD[0].SEP[$].Label'})
            jobs.extend([{'op': 'run', 'command_id': 'solve_network'},
                         {'op': 'get', 'tag': qoil_tag_for_separator(client.separator_name)}])
            plan = {
                'run_id': 'run_' + uuid.uuid4().hex, 'created_at': now(),
                'backend': 'http', 'binding': self.binding(client),
                'target_model_path': client.url + ' — существующая учебная модель GAP',
                'actions': {'model': 'existing_only', 'jobs': jobs,
                    'separator': client.separator_name,
                    'session': 'open_then_close', 'job_count': len(jobs),
                    'units': 'Определяются настройками модели GAP; API не задаёт единицы.'},
            }
            sha = self.store.create_plan(plan)
            return self.result('SUCCESS', 'Подготовлен план удалённого расчёта; сервер ещё не вызывался.',
                               plan_id=plan['run_id'], plan_sha256=sha,
                               target_model_path=plan['target_model_path'], summary=plan['actions'])
        except (ClientError, ValueError, OSError):
            return self.result('NOT_READY', 'Проверьте локальные настройки URL и токена GAP API.')

    def _load_plan(self, plan_id):
        row, plan = self.store.load(plan_id)
        try:
            binding = self.binding(self.client())
        except ClientError:
            raise ValueError('Remote settings missing') from None
        if plan.get('backend') != 'http' or plan.get('binding') != binding:
            raise ValueError('Remote endpoint/account changed; prepare a new plan')
        return {**row, 'plan_sha256': row['plan_hash']}, plan

    def approve_plan(self, plan_id, operator):
        try:
            if not isinstance(operator, str) or not operator.strip():
                raise ValueError('Named operator required')
            row, _ = self._load_plan(plan_id)
            receipt = self.store.approve(plan_id, {
                'plan_sha256': row['plan_hash'], 'approved_by': operator.strip(),
                'approved_at': now(), 'approval_id': 'approval_' + uuid.uuid4().hex})
            return self.result('SUCCESS', 'Удалённый план подтверждён локально.', approval_id=receipt['approval_id'])
        except (ClientError, OSError, ValueError, KeyError):
            return self.result('CONFIRMATION_REQUIRED', 'План изменён или не ожидает подтверждения.')

    def execute(self, plan_id, approval_id=''):
        try:
            row, _ = self._load_plan(plan_id)
            import json
            receipt = json.loads(row['receipt']) if row['receipt'] else {}
            if not approval_id or receipt.get('approval_id') != approval_id:
                return self.result('CONFIRMATION_REQUIRED', 'Нет локального подтверждения конкретного плана.')
            state, prior = self.store.claim(plan_id)
            if state == 'CACHED':
                return {**prior, 'idempotent_reuse': True}
            if state != 'CLAIMED':
                return self.result('NOT_READY', 'Выполнение уже начато или требует ручной проверки.')
        except (ClientError, OSError, ValueError, KeyError):
            return self.result('NOT_READY', 'План не найден, изменён или настройки подключения поменялись.')

        client = None
        try:
            client = self.client()
            client.health()
            value = client.run(create_if_missing=False, wait_seconds=60)
            result = self.result('SUCCESS', 'Расчёт GAP выполнен, Qoil прочитан.',
                                 qoil=value, separator=client.separator_name,
                                 qoil_tag=qoil_tag_for_separator(client.separator_name),
                                 units=None, assessment_status='NOT_ASSESSED')
        except ModelNotReady as exc:
            result = self.result('NOT_READY', str(exc), assessment_status='NOT_ASSESSED')
        except NativeJobFailed as exc:
            result = self.result('API_ERROR', str(exc), failed_job_id=exc.job_id,
                                 native_error=exc.code, assessment_status='NOT_ASSESSED')
        except ApiError as exc:
            status = 'TIMEOUT' if self.calculation_attempted(client) else 'API_ERROR'
            if exc.status == 409 and not self.calculation_attempted(client):
                status = 'SESSION_BUSY'
            result = self.result(status, str(exc))
        except ClientError as exc:
            status = 'TIMEOUT' if self.calculation_attempted(client) and not client.known_job_failure else 'API_ERROR'
            result = self.result(status, str(exc))
        except Exception:
            result = self.result('TIMEOUT', 'Исход удалённого выполнения не определён; автоматического повтора нет.')
        if client:
            result.update(job_ids=list(client.job_ids), warnings=list(client.warnings))
            # Do not let a faulty endpoint echo the credential into artifacts/stdout.
            import json
            result = json.loads(client.safe(json.dumps(result, ensure_ascii=False, allow_nan=False)))
        result.update(plan_id=plan_id, idempotent_reuse=False)
        path = self.store.save(plan_id, 'remote_result.json', result)
        result['result_path'] = str(path)
        self.store.finish(plan_id, result)
        self.store.journal(plan_id, 'remote_finished', result=result)
        return result

    def acknowledge_unknown(self, plan_id, operator, note):
        try:
            self._load_plan(plan_id)
            self.store.resolve(plan_id, operator, note)
            return self.result('SUCCESS', 'Ручной разбор записан; старый расчёт не повторяется.')
        except (ClientError, OSError, ValueError):
            return self.result('NOT_READY', 'Нужны неопределённый запуск и результаты ручной проверки.')

    def retire_approved(self, plan_id, operator, note):
        self._load_plan(plan_id)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("UPDATE runs SET state='RESOLVED_NO_RETRY' WHERE id=? AND state='APPROVED'", (plan_id,)).rowcount
            if changed != 1:
                raise ValueError('Plan already started; inspect its state again')
        self.store.journal(plan_id, 'retired_before_delivery', reviewed_by=operator, note=note)
