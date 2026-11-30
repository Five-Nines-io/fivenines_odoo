"""Capture the module's Settings screen of a running Odoo, for the store page.

    python3 tools/screenshot_settings.py <odoo url> <database> <out.png> [login] [password]

Logs in through /web/session/authenticate, opens Settings > Fivenines Monitoring
in headless Chrome (DevTools protocol, a 1280x900 viewport at 2x) and saves a PNG. Needs
google-chrome, requests and websocket-client (both ship with Odoo).
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import requests
import websocket

CHROME = shutil.which('google-chrome') or shutil.which('chromium') or 'google-chrome'
PORT = 9333


def main(url, db, out, login='admin', password='admin'):
    session = requests.Session()
    r = session.post(url + '/web/session/authenticate', json={
        'jsonrpc': '2.0', 'params': {'db': db, 'login': login, 'password': password}}, timeout=30)
    r.raise_for_status()
    sid = session.cookies.get('session_id')
    if not sid:
        raise SystemExit('login failed: %s' % r.text[:300])
    profile = tempfile.mkdtemp()
    chrome = subprocess.Popen([
        CHROME, '--headless=new', '--disable-gpu', '--no-sandbox', '--hide-scrollbars',
        '--remote-debugging-port=%d' % PORT, '--user-data-dir=' + profile,
        '--window-size=1280,800', '--force-device-scale-factor=2', 'about:blank'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _i in range(50):
            try:
                targets = requests.get('http://127.0.0.1:%d/json' % PORT, timeout=2).json()
                page = next(t for t in targets if t.get('type') == 'page')
                break
            except Exception:  # noqa: BLE001 - Chrome still starting
                time.sleep(0.2)
        else:
            raise SystemExit('Chrome did not start')
        ws = websocket.create_connection(page['webSocketDebuggerUrl'], timeout=60)
        ids = iter(range(1, 10 ** 6))

        def call(method, **params):
            n = next(ids)
            ws.send(json.dumps({'id': n, 'method': method, 'params': params}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get('id') == n:
                    return msg.get('result', {})

        call('Emulation.setDeviceMetricsOverride', width=1280, height=900, deviceScaleFactor=2, mobile=False)
        call('Network.enable')
        call('Network.setCookie', name='session_id', value=sid, url=url)
        call('Page.navigate', url=url + '/web#action=fivenines_monitoring.action_fivenines_settings')
        time.sleep(6)  # the web client loads and renders the form
        data = call('Page.captureScreenshot', format='png')['data']
        with open(out, 'wb') as f:
            f.write(base64.b64decode(data))
        ws.close()
    finally:
        chrome.terminate()
        chrome.wait(10)
        shutil.rmtree(profile, ignore_errors=True)
    print('saved', out, os.path.getsize(out), 'bytes')


if __name__ == '__main__':
    main(*sys.argv[1:])
