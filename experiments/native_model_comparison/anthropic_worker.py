"""One private, stateless Messages request for the frozen owned comparison."""
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import resource
import signal
import socket
import ssl
import stat
import sys

from autorouter import hosted_intent, model_intent
from . import hosted_packets


HOST = 'api.anthropic.com'
PATH = '/v1/messages'
FIXTURES = Path(__file__).with_name('wire-fixtures.json')
FIXTURES_SHA = 'ff4f8342649730f2c799b26d85f824a2a4ddbfd3a6d7ffa748d6a6e63a2bc396'
DEADLINE_SECONDS = 45


def _failure(reason, attempted=False, **details):
    return dict(status='error', attempted=attempted, billing='unknown' if attempted else 'none',
                reason=reason, **details)


def _frozen_body(body):
    if not isinstance(body, str) or not body.isascii() or len(body) > hosted_packets.INPUT_LIMIT:
        raise ValueError('invalid_packet')
    raw = FIXTURES.read_bytes()
    if hashlib.sha256(raw).hexdigest() != FIXTURES_SHA:
        raise ValueError('frozen_population_changed')
    pins = {row['request_sha256'] for row in json.loads(raw)['turns']}
    if hashlib.sha256(body.encode('ascii')).hexdigest() not in pins:
        raise ValueError('outside_frozen_population')
    packet = hosted_packets.messages_packet(body)
    # Geo follows the workspace. Standard-only prevents debit from a priority tier.
    packet['service_tier'] = 'standard_only'
    data = hosted_intent._encoded(packet)
    if len(data) + hosted_intent.INPUT_OVERHEAD_TOKENS > hosted_packets.INPUT_LIMIT:
        raise ValueError('oversized_packet')
    return data, [tool['name'] for tool in packet['tools']]


def _count(value):
    if type(value) is not int or not 0 <= value <= 2_000_000:
        raise ValueError('unknown_usage')
    return value


def _usage(value):
    required = {'input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens',
                'inference_geo'}
    optional = {'cache_creation', 'output_tokens_details', 'service_tier', 'speed', 'server_tool_use',
                'iterations'}
    if (not isinstance(value, dict) or not required <= value.keys() <= required | optional
            or value['inference_geo'] not in ('us', 'global') or value.get('service_tier', 'standard') != 'standard'
            or value.get('speed') not in (None, 'standard') or value.get('iterations') not in (None, [])):
        raise ValueError('unknown_usage')
    inp, writes, reads, out = (_count(value[key]) for key in
        ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens'))
    split = value.get('cache_creation')
    if split is None and writes == 0:
        short = long = 0
    else:
        if not isinstance(split, dict) or set(split) != {'ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'}:
            raise ValueError('unknown_cache_price')
        short, long = (_count(split[k]) for k in ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'))
        if short + long != writes:
            raise ValueError('unknown_cache_price')
    extra = value.get('server_tool_use')
    if extra is not None and (not isinstance(extra, dict)
            or extra.keys() - {'web_search_requests', 'web_fetch_requests'}
            or any(_count(n) != 0 for n in extra.values())):
        raise ValueError('unknown_server_tool_charge')
    detail = value.get('output_tokens_details')
    if detail is not None and (not isinstance(detail, dict) or set(detail) != {'thinking_tokens'}
                               or _count(detail['thinking_tokens']) > out):
        raise ValueError('unknown_thinking_charge')
    total_in = inp + writes + reads
    if not total_in:
        raise ValueError('empty_usage')
    cost = 100 * inp + 125 * short + 200 * long + 10 * reads + 500 * out
    if total_in > 100_000:
        cost *= 5
    if value['inference_geo'] == 'us':
        cost = (11 * cost + 9) // 10
    return dict(input_tokens=inp, cache_creation_input_tokens=writes, cache_read_input_tokens=reads,
                cache_creation_5m_input_tokens=short, cache_creation_1h_input_tokens=long,
                total_input_tokens=total_in, output_tokens=out, inference_geo=value['inference_geo']), cost


def _response(result, offered):
    if (not isinstance(result, dict) or result.get('model') != hosted_packets.HAIKU
            or result.get('type') != 'message' or result.get('role') != 'assistant'):
        return _failure('response_identity', True)
    try:
        usage, cost = _usage(result.get('usage'))
    except ValueError:
        return _failure('unknown_billing', True)
    record = dict(status='error', attempted=True, billing='known', model=hosted_packets.HAIKU,
                  usage=usage, cost_nano_usd=cost)
    if usage['total_input_tokens'] > hosted_packets.INPUT_LIMIT or usage['output_tokens'] > hosted_packets.OUTPUT_LIMIT:
        return dict(record, reason='usage_exceeded_reservation')
    try:
        name, arguments = hosted_packets.read_messages_decision(result, offered)
    except ValueError:
        return dict(record, reason='no_single_checked_tool')
    return dict(record, status='ok', name=name, arguments=arguments)


def _read_response(response):
    maximum = hosted_intent.MAX_RESPONSE_BYTES
    length = response.getheader('Content-Length')
    transfer = response.getheader('Transfer-Encoding', '').lower()
    if (response.getheader('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json'
            or response.getheader('Content-Encoding', 'identity').lower() != 'identity'
            or transfer not in ('', 'chunked') or (transfer and length is not None)
            or length is not None and (not re.fullmatch(r'[0-9]{1,8}', length) or int(length) > maximum)):
        raise ValueError('response_framing')
    raw = bytearray()
    while len(raw) <= maximum:
        part = response.read1(min(8192, maximum + 1 - len(raw)))
        if not part:
            break
        raw.extend(part)
    if len(raw) > maximum or length is not None and len(raw) != int(length):
        raise ValueError('response_size')
    return raw


def exchange(timeout, *, body=None, key=None, probe=False):
    attempted = False
    conn = response = payload = None
    try:
        if type(timeout) not in (int, float) or not 0 < timeout <= DEADLINE_SECONDS:
            return _failure('invalid_deadline')
        if probe:
            if body is not None or key is not None:
                return _failure('invalid_probe')
        else:
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,4096}', key):
                return _failure('invalid_private_key_input')
            payload, names = _frozen_body(body)
            if key.encode('ascii') in payload:
                return _failure('credential_in_packet')
        if any(k in os.environ for k in ('SSLKEYLOGFILE', 'SSL_CERT_FILE', 'SSL_CERT_DIR')):
            return _failure('unexpected_tls_environment')
        context = hosted_intent._tls_context()
        conn = http.client.HTTPSConnection(HOST, 443, timeout=timeout, context=context)
        conn.connect()
        if probe:
            return dict(status='ok', attempted=False, billing='none', HTTP_requests=0,
                        python=sys.version.split()[0], TLS_version=conn.sock.version(),
                        hostname_check=context.check_hostname, certificate_required=context.verify_mode==ssl.CERT_REQUIRED,
                        trust=getattr(context, '_copperpath_trust', 'python_default_verified_trust'))
        attempted = True
        conn.request('POST', PATH, body=payload, headers={
            'x-api-key':key, 'anthropic-version':'2023-06-01', 'Content-Type':'application/json',
            'Accept':'application/json', 'Accept-Encoding':'identity', 'Connection':'close'})
        response = conn.getresponse()
        if response.status != 200:
            reason = 'access_denied' if response.status in (401, 403) else 'http_error'
            return _failure(reason, True, http_status=response.status)
        raw = _read_response(response)
        if key.encode() in raw:
            return _failure('credential_in_response', True)
        result = _response(model_intent._strict_json(raw.decode('utf-8')), names)
        if key in json.dumps(result, ensure_ascii=False):
            return _failure('credential_in_response', True)
        return result
    except ssl.SSLCertVerificationError:
        return _failure('certificate_verification', attempted)
    except socket.gaierror:
        return _failure('name_resolution', attempted)
    except TimeoutError:
        return _failure('deadline', attempted)
    except ssl.SSLError:
        return _failure('tls_handshake', attempted)
    except (ValueError, TypeError, KeyError, RecursionError):
        return _failure('invalid_response' if attempted else 'local_preparation', attempted)
    except (OSError, http.client.HTTPException):
        return _failure('connection', attempted)
    except Exception:
        return _failure('worker_failure', attempted)
    finally:
        for opened in (response, conn):
            if opened is not None:
                try:
                    opened.close()
                except (OSError, http.client.HTTPException):
                    pass
        key = body = payload = None


def _expired(_signum, _frame):
    raise TimeoutError(errno.ETIMEDOUT, 'worker_deadline')


def _no_descendants(event, _arguments):
    if event in ('subprocess.Popen', 'os.fork', 'os.forkpty', 'os.posix_spawn', 'os.exec'):
        raise RuntimeError('worker_cannot_spawn')


def main(argv):
    raw = envelope = None
    result = _failure('invalid_private_input')
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        sys.addaudithook(_no_descendants)
        signal.signal(signal.SIGALRM, _expired)
        signal.setitimer(signal.ITIMER_REAL, DEADLINE_SECONDS)
        if argv == ['--probe']:
            result = exchange(10, probe=True)
        elif argv == ['--request'] and stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode):
            raw = sys.stdin.buffer.read(hosted_intent.MAX_ENVELOPE_BYTES + 1)
            if not 0 < len(raw) <= hosted_intent.MAX_ENVELOPE_BYTES:
                raise ValueError
            envelope = model_intent._strict_json(raw.decode('utf-8'))
            if not isinstance(envelope, dict) or set(envelope) != {'body', 'credential', 'timeout'}:
                raise ValueError
            timeout = envelope['timeout']
            if type(timeout) not in (int, float) or not 0 < timeout <= DEADLINE_SECONDS:
                raise ValueError
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            signal.setitimer(signal.ITIMER_REAL, min(remaining, timeout))
            result = exchange(envelope['timeout'], body=envelope['body'], key=envelope['credential'])
    except (ValueError, TypeError, OSError, RecursionError):
        pass
    finally:
        raw = envelope = None
        signal.setitimer(signal.ITIMER_REAL, 0)
    print(json.dumps(result, separators=(',', ':'), allow_nan=False), flush=True)
    return 0 if result['status'] == 'ok' else 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
