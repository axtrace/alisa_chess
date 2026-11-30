"""Идемпотентно создаёт отдельный дашборд YDB; требует административный SDK, не runtime."""

import subprocess
import time

FOLDER = 'b1gft06jh7u3p9509dqb'
NAME = 'alice-chess-ydb'


def queries():
    def metric(name):
        return f'{{project="folder__{FOLDER}",cluster="default",service="__ydb__",name="{name}"}}'

    used, limit = metric('resources.storage.used_bytes'), metric('resources.storage.limit_bytes')
    return [
        ('Размер YDB, байты', [used, limit]),
        ('Заполнение YDB, % — пороги 70 / 85', [f'100 * {used} / {limit}']),
        ('Прирост за 24 часа, байты', [f'{used} - shift({used}, 1d)']),
        ('Размер базы данных, байты', [metric('database_size')]),
    ]


def configure():
    import grpc
    from yandex.cloud.monitoring.v3.dashboard_pb2 import Dashboard
    from yandex.cloud.monitoring.v3.dashboard_service_pb2 import (
        CreateDashboardRequest,
        GetDashboardRequest,
        ListDashboardsRequest,
        UpdateDashboardRequest,
    )
    from yandex.cloud.monitoring.v3.dashboard_service_pb2_grpc import DashboardServiceStub
    from yandex.cloud.monitoring.v3.widget_pb2 import Widget
    from yandex.cloud.operation.operation_service_pb2 import GetOperationRequest
    from yandex.cloud.operation.operation_service_pb2_grpc import OperationServiceStub

    token = subprocess.run(
        ['yc', 'iam', 'create-token'], capture_output=True, text=True, check=True, timeout=30
    ).stdout.strip()
    credentials = grpc.composite_channel_credentials(
        grpc.ssl_channel_credentials(), grpc.access_token_call_credentials(token)
    )
    channel = grpc.secure_channel('monitoring.api.cloud.yandex.net:443', credentials)
    client = DashboardServiceStub(channel)
    existing = [
        d for d in client.List(ListDashboardsRequest(folder_id=FOLDER), timeout=15).dashboards if d.name == NAME
    ]
    widgets = []
    for index, (title, selectors) in enumerate(queries()):
        widget = Widget()
        widget.position.x, widget.position.y = (index % 2) * 18, (index // 2) * 8
        widget.position.w, widget.position.h = 18, 8
        widget.chart.id = f'chess{index}'
        widget.chart.title = title
        for selector in selectors:
            widget.chart.queries.targets.add(query=selector, text_mode=True)
        widgets.append(widget)
    common = dict(name=NAME, title='Голосовые шахматы — YDB', labels={'app': 'alice-chess'}, widgets=widgets)
    if existing:
        current = existing[0]
        if current.labels.get('app') != 'alice-chess':
            raise RuntimeError('Refusing to overwrite an unrelated dashboard')
        if list(current.widgets) == widgets and current.title == common['title']:
            print('Dashboard verified:', current.id)
            return current.id
        operation = client.Update(
            UpdateDashboardRequest(dashboard_id=current.id, etag=current.etag, **common), timeout=15
        )
    else:
        operation = client.Create(CreateDashboardRequest(folder_id=FOLDER, **common), timeout=15)
    operations = OperationServiceStub(channel)
    for _ in range(30):
        if operation.done:
            break
        time.sleep(0.2)
        operation = operations.Get(GetOperationRequest(operation_id=operation.id), timeout=15)
    if not operation.done or operation.HasField('error'):
        raise RuntimeError(f'Dashboard operation failed: {operation.error.code}: {operation.error.message[:200]}')
    result = Dashboard()
    operation.response.Unpack(result)
    saved = client.Get(GetDashboardRequest(dashboard_id=result.id), timeout=15)
    assert len(saved.widgets) == 4
    print('Dashboard verified:', saved.id)
    return saved.id


if __name__ == '__main__':
    configure()
