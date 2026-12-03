# Transport for the teacher GAP HTTP API.
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

QOIL_TAG = "GAP.MOD[0].SEP[{Sep1}].SOLVERRESULTS[0].Qoil"


class ClientError(Exception):
    pass


class NativeJobFailed(ClientError):
    def __init__(self, job_id, code=None):
        self.job_id = job_id
        # OpenServer errors are positive 32-bit integers; reject bools and payload text.
        self.code = code if type(code) is int and 0 < code <= 2**31 - 1 else None
        native_error = f" (OpenServer {self.code})" if self.code is not None else ""
        super().__init__(f"Задание {job_id} завершилось с failed{native_error}. "
                         "Передайте job_id преподавателю; автоматического повтора нет.")


class ModelNotReady(ClientError):
    pass


def qoil_tag_for_separator(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", name):
        raise ClientError("Имя выходного сепаратора: латинская буква, затем буквы, цифры или подчёркивания; до 32 символов.")
    return "GAP.MOD[0].SEP[{" + name + "}].SOLVERRESULTS[0].Qoil"


class ApiError(ClientError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Do not forward credentials to a redirected address.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GapClient:
    def __init__(self, url, token="", timeout=30, quiet=False):
        parsed = urllib.parse.urlsplit(url.strip())
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise ClientError("Укажите адрес API без логина, пароля, query и фрагмента.")
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ClientError("Для удалённого API используйте https://, чтобы защитить токен.")
        self.url = url.strip().rstrip("/")
        self.token = token
        self.timeout = timeout
        self.session_id = None
        self.quiet = quiet
        self.job_ids = []
        self.warnings = []
        self.job_attempted = False
        self.known_job_failure = False
        self.separator_name = "Sep1"
        self.run_started = None
        self.opener = urllib.request.build_opener(NoRedirect())

    def safe(self, value):
        message = str(value)
        return message.replace(self.token, "[TOKEN]") if self.token else message

    def request(self, method, path, body=None):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.session_id:
            headers["X-Session-Id"] = self.session_id
        data = None
        if body is not None:
            data = json.dumps(body, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(2_000_001)
        except urllib.error.HTTPError as exc:
            hints = {
                401: "Проверьте токен из файла доступа.",
                403: "Доступ запрещён; уточните права токена у преподавателя.",
                404: "Маршрут или объект не найден. Проверьте актуальный адрес API.",
                409: "Конфликт состояния. Для /v1/session: сессия уже занята; дождитесь её завершения.",
                429: "Достигнут лимит или заполнена очередь. Подождите перед следующим запуском.",
            }
            hint = hints.get(exc.code, "Передайте код ошибки и маршрут преподавателю.")
            exc.close()
            raise ApiError(exc.code, f"HTTP {exc.code}: {method} {path}. {hint}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            # Avoid including network exceptions that might contain credentials.
            raise ClientError(f"Не удалось выполнить {method} {path}. Проверьте сеть и адрес туннеля. "
                              "Запрос автоматически не повторялся.") from None
        if not raw:
            return {}
        if len(raw) > 2_000_000:
            raise ClientError("Ответ GAP API слишком большой.")
        try:
            result = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (ValueError, UnicodeError):
            raise ClientError(f"{method} {path}: сервер вернул не JSON.") from None
        if not isinstance(result, dict):
            raise ClientError(f"{method} {path}: ожидался JSON-объект.")
        return result

    def health(self):
        result = self.request("GET", "/health")
        if (result.get("api") != "ready" or result.get("calculation_verified") is not True
                or not isinstance(result.get("apps"), list) or "GAP" not in result["apps"]):
            raise ClientError("/health доступен, но готовность расчётов GAP не подтверждена.")
        return result

    @staticmethod
    def identifier(result, key):
        value = result.get(key)
        if not isinstance(value, str) or not value or len(value) > 256 or any(ord(c) < 32 for c in value):
            raise ClientError(f"В ответе API отсутствует корректный {key}.")
        return value

    def job(self, body, wait_seconds):
        self.job_attempted = True
        job_id = self.identifier(self.request("POST", "/v1/jobs", body), "job_id")
        self.job_ids.append(job_id)
        if not self.quiet:
            print("Задание:", self.safe(job_id))
        path = "/v1/jobs/" + urllib.parse.quote(job_id, safe="")
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            result = self.request("GET", path)
            status = result.get("status")
            if status == "done":
                return result
            if status == "failed":
                self.known_job_failure = True
                payload = result.get("result")
                code = payload.get("openserver_code") if isinstance(payload, dict) else None
                raise NativeJobFailed(self.safe(job_id), code)
            if not isinstance(status, str) or not status:
                raise ClientError(f"Задание {self.safe(job_id)}: ответ не содержит status.")
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        raise ClientError(f"Истекло время ожидания задания {self.safe(job_id)}. "
                          "Сервер мог продолжить выполнение; не запускайте расчёт повторно сразу.")

    def run(self, create_if_missing=False, wait_seconds=180):
        tag = qoil_tag_for_separator(self.separator_name)
        self.run_started = False
        session = self.request("POST", "/v1/session")
        self.session_id = self.identifier(session, "session_id")
        try:
            try:
                self.request("GET", "/v1/model")
            except ApiError as exc:
                if exc.status != 404:
                    raise
                if not create_if_missing:
                    raise ClientError("Учебная модель не найдена. Для однократного создания "
                                      "запустите с --run --create-if-missing.") from None
                self.request("POST", "/v1/model", {"app": "GAP"})
            if self.separator_name != "Sep1":
                inventory = self.job({"op": "get", "tag": "GAP.MOD[0].SEP[$].Label"}, wait_seconds)
                names = inventory.get("result", {}).get("value")
                if not isinstance(names, str) or names.split("|").count(self.separator_name) != 1:
                    raise ModelNotReady("Не найден единственный выходной SEP " + self.separator_name + ". Настройте выход участка; расчёт не запускался.")
            self.run_started = True
            try:
                self.job({"op": "run", "command_id": "solve_network"}, wait_seconds)
            except ApiError as exc:
                if exc.status in (401, 403, 404, 409, 422, 429):
                    self.run_started = False
                raise
            result = self.job({"op": "get", "tag": tag}, wait_seconds)
            payload = result.get("result")
            if not isinstance(payload, dict) or "value" not in payload:
                raise ClientError("Задание done, но в ответе нет result.value.")
            try:
                numeric = float(payload["value"])
            except (TypeError, ValueError, OverflowError):
                raise ModelNotReady("Qoil не содержит численного результата.") from None
            if not math.isfinite(numeric) or abs(numeric) >= 1e30:
                raise ModelNotReady("GAP вернул неопределённое значение Qoil; результат участка не подтверждён.")
            return payload["value"]
        finally:
            try:
                self.request("DELETE", "/v1/session")
            except ClientError as exc:
                self.warnings.append("Не удалось подтвердить закрытие сессии: " + self.safe(exc))
                if not self.quiet:
                    print(self.warnings[-1], file=sys.stderr)
            finally:
                self.session_id = None
