"""Run the actual entrypoint/service against official Turnstile dummy keys only.
No third-party protected site, production sitekey, proxy, or CAPTCHA challenge is
used. Keys below are Cloudflare's public integration-testing fixtures.
"""
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / 'checks/live-test-key-results.json'
LOG = ROOT / 'checks/live-http-service.log'


def request_json(url, *, payload=None, key=None, timeout=75):
    headers = {}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers['Content-Type'] = 'application/json'
    if key:
        headers['X-API-Key'] = key
    request = urllib.request.Request(url, data=data, headers=headers)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.load(response), round(time.monotonic()-started, 2)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read()), round(time.monotonic()-started, 2)


def main():
    report = {'scope': 'Real local HTTP service + official dummy/test keys only; not a production challenge solve.',
              'checks': []}
    process = None
    with tempfile.TemporaryDirectory(prefix='http-test-', dir=os.environ.get('TMPDIR')) as directory:
        temp = Path(directory)
        key = secrets.token_urlsafe(32)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        environment = dict(os.environ)
        environment.update(PORT=str(port), MAX_WORKERS='1', API_KEY=key,
                           DB_PATH=str(temp/'test.db'), TS_PROFILE_DIR=str(temp/'profile'),
                           SOLVER_PROXY='', CHALLENGE_PROXY_URL='', HEADLESS='false',
                           XVFB_DISPLAY='94', LOG_LEVEL='INFO')
        environment['PATH'] = str(Path(sys.executable).parent)+os.pathsep+environment.get('PATH','')
        try:
            with LOG.open('w') as logfile:
                process = subprocess.Popen(['bash','entrypoint.sh'], cwd=ROOT, env=environment,
                                           stdout=logfile, stderr=subprocess.STDOUT, start_new_session=True)
                deadline = time.monotonic()+70
                while True:
                    if process.poll() is not None:
                        raise RuntimeError('Actual service exited during startup; inspect service log.')
                    try:
                        status, body, elapsed = request_json(base+'/health', timeout=2)
                        if status == 200:
                            break
                    except (OSError, ValueError):
                        pass
                    if time.monotonic()>deadline:
                        raise RuntimeError('Actual service did not become healthy within startup budget.')
                    time.sleep(0.4)
                report['build'] = body.get('build')
                report['checks'].append({'name':'entrypoint_startup_health','status':status,'ok':body.get('browser_ready') is True})
                status, _, _ = request_json(base+'/stats')
                report['checks'].append({'name':'auth_missing_key','status':status,'ok':status==401})

                for name, sitekey, expect in [
                    ('visible_test_key_success','1x00000000000000000000AA',200),
                    ('invisible_test_key_success','1x00000000000000000000BB',200),
                    ('always_fail_key_expected_timeout','2x00000000000000000000AB',504),
                    ('success_after_expected_failure','1x00000000000000000000AA',200),
                ]:
                    status, data, elapsed = request_json(
                        base+'/solve', key=key,
                        payload={'sitekey':sitekey,'siteurl':'https://example.com/',
                                 'timeout':5 if expect==504 else 25})
                    token = data.get('token','')
                    is_dummy = 'DUMMY' in token
                    ok = status==expect and (expect!=200 or bool(token))
                    entry={'name':name,'status':status,'elapsed_seconds':elapsed,'ok':ok,
                           'token_length':len(token),'dummy_token_marker':is_dummy,
                           'error_code':data.get('error_code'),'error_stage':data.get('error_stage')}
                    report['checks'].append(entry)
                    print(json.dumps(entry),flush=True)

                # Validate only the known dummy token with PUBLIC testing secrets.
                # No production secret or real visitor token is accepted here.
                if token != 'XXXX.DUMMY.TOKEN.XXXX':
                    raise RuntimeError('Expected official dummy token before Siteverify testing.')
                for validation_name, secret, expected_success in [
                    ('siteverify_public_pass_secret', '1x0000000000000000000000000000000AA', True),
                    ('siteverify_public_fail_secret', '2x0000000000000000000000000000000AA', False),
                ]:
                    validation_request = urllib.request.Request(
                        'https://challenges.cloudflare.com/turnstile/v0/siteverify',
                        data=urllib.parse.urlencode({'secret':secret,'response':token}).encode())
                    with urllib.request.urlopen(validation_request,timeout=20) as response:
                        verification=json.load(response)
                        report['checks'].append({'name':validation_name,'status':response.status,
                                                 'success':verification.get('success'),
                                                 'error_codes':verification.get('error-codes',[]),
                                                 'ok':verification.get('success') is expected_success})

                status, health, elapsed = request_json(base+'/health',timeout=5)
                report['checks'].append({'name':'health_after_all_requests','status':status,
                                        'ok':status==200 and health.get('browser_ready') is True,
                                        'restart_required':health.get('restart_required')})
                report['all_passed'] = all(check['ok'] for check in report['checks'])
        except Exception as error:
            report['all_passed'] = False
            report['test_error_type'] = type(error).__name__
            report['test_error'] = str(error)
        finally:
            if process is not None and process.poll() is None:
                os.killpg(process.pid,signal.SIGTERM)
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid,signal.SIGKILL)
                    process.wait(timeout=5)
            REPORT.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2),flush=True)
    return 0 if report.get('all_passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
