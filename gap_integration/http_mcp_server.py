"""Restricted MCP facade for the teacher HTTP API; no raw tags or commands."""
import argparse
from pathlib import Path
from typing import Any

from .mcp_server import MCPServer, ToolAnnotations
from .http_service import RemoteGapService

TOOL_NAMES = frozenset({'gap_remote_health', 'gap_remote_prepare_solve', 'gap_remote_execute'})


def create_server(root, service=None):
    if MCPServer is None:
        raise RuntimeError('Установите зависимости MCP из requirements-integration.lock.txt')
    service = service or RemoteGapService(root)
    server = MCPServer(name='gap-teacher-http', version='0.1.0', log_level='WARNING',
                       instructions='Только расчёт существующей учебной модели и чтение Qoil. '
                       'Подтверждение точного плана выполняется человеком локально, вне MCP.')

    @server.tool(structured_output=True, annotations=ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=True))
    def gap_remote_health() -> dict[str, Any]:
        """GET /health: проверить готовность API без открытия сессии и заданий."""
        return service.health()

    @server.tool(structured_output=True)
    def gap_remote_prepare_solve() -> dict[str, Any]:
        """Подготовить локальный план solve_network и чтения Qoil; HTTP не вызывается."""
        return service.prepare()

    @server.tool(structured_output=True, annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True))
    def gap_remote_execute(plan_id: str, approval_id: str = '') -> dict[str, Any]:
        """Выполнить ранее подтверждённый точный план; повтор возвращает сохранённый результат."""
        return service.execute(plan_id, approval_id)

    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--workspace', type=Path, required=True)
    args = parser.parse_args()
    from gap_agent.settings import load_env
    load_env(args.workspace)
    create_server(args.workspace).run(transport='stdio')


if __name__ == '__main__':
    main()
