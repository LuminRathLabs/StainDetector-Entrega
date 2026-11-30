from pathlib import Path
import copy
import sys
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from local_runtime import local_config_payload


def test_local_profile_cannot_enable_plc_or_network(monkeypatch):
    monkeypatch.setenv('STAINDETECTOR_LOCAL', '1')
    payload = {'source_mode': 'RTSP', 'send_to_plc_enabled': True,
               'rtsp_out_enable': True, 'dashboard_widgets': [
                   {'type': 'plc_value'}, {'type': 'detection_count'}]}
    original = copy.deepcopy(payload)
    actual = local_config_payload(payload)
    assert payload == original
    assert actual['source_mode'] == 'Archivo'
    assert not actual['send_to_plc_enabled']
    assert not actual['rtsp_out_enable']
    assert actual['dashboard_widgets'] == [{'type': 'detection_count'}]


def test_factory_profile_is_unchanged(monkeypatch):
    monkeypatch.delenv('STAINDETECTOR_LOCAL', raising=False)
    payload = {'source_mode': 'RTSP', 'send_to_plc_enabled': True}
    assert local_config_payload(payload) is payload


def test_local_plc_tool_does_not_ping_or_connect(monkeypatch):
    monkeypatch.setenv('STAINDETECTOR_LOCAL', '1')
    import plc_bit_writer as module
    with patch.object(module.socket, 'create_connection') as connect:
        assert module.ping_tcp_102('192.0.2.1') is False
        assert module.PLC.connect(Mock(), '192.0.2.1', 0, 2) is False
        connect.assert_not_called()


def test_local_plc_service_cannot_start(monkeypatch):
    monkeypatch.setenv('STAINDETECTOR_LOCAL', '1')
    from sendToPLC_service import PLCClient, SendToPLCService
    client, service = Mock(), Mock()
    assert PLCClient._ensure_connected(client, '192.0.2.1', 0, 2) is False
    SendToPLCService.start(service)
    assert not client.mock_calls
    assert not service.mock_calls


def test_local_dashboard_does_not_poll(monkeypatch):
    monkeypatch.setenv('STAINDETECTOR_LOCAL', '1')
    from dashboard_widgets import DashboardWidgetManager
    assert DashboardWidgetManager._fetch_plc_value(Mock(), Mock()) == 'SIN PLC'


def test_local_mode_does_not_launch_mediamtx(monkeypatch):
    monkeypatch.setenv('STAINDETECTOR_LOCAL', '1')
    import utils
    with patch.object(utils.subprocess, 'check_output') as check, patch.object(utils.subprocess, 'Popen') as launch:
        utils.ensure_mediamtx_running()
        check.assert_not_called()
        launch.assert_not_called()


def test_local_queue_keeps_every_frame_under_backpressure():
    import queue
    import threading
    import time
    from local_runtime import put_frame_in_order
    target=queue.Queue(maxsize=1)
    received=[]
    def consume():
        for _ in range(4):
            time.sleep(0.08)
            received.append(target.get(timeout=1))
    worker=threading.Thread(target=consume)
    worker.start()
    for value in [0,1,2,None]:
        assert put_frame_in_order(target,value,lambda: True)
    worker.join(timeout=2)
    assert received == [0,1,2,None]


def test_local_queue_stop_cancels_wait_while_paused():
    import queue
    import threading
    from local_runtime import put_frame_in_order
    stopped=threading.Event()
    timer=threading.Timer(0.12,stopped.set)
    timer.start()
    target=queue.Queue(maxsize=1)
    assert not put_frame_in_order(target,42,lambda: not stopped.is_set(),lambda: True)
    timer.join()
    assert target.empty()
