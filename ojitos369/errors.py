import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import smtplib

from .utils import print_line_center

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _TIENE_CRYPTO = True
except ImportError:
    AESGCM = None
    _TIENE_CRYPTO = False

_METODOS_HTTP = ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS')


def _b64url_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(texto):
    pad = '=' * (-len(texto) % 4)
    return base64.urlsafe_b64decode(texto + pad)


def _json_compacto(obj):
    return json.dumps(obj, separators=(',', ':'), ensure_ascii=False)


def _recortar(texto, maximo):
    return texto[-maximo:].encode('utf-8', 'replace').decode('utf-8')


def _extraer_ruta_metodo(extra):
    if not extra:
        return '', ''
    texto = str(extra)
    ruta = ''
    metodo = ''

    m = re.search(r'\b(' + '|'.join(_METODOS_HTTP) + r')\s+(/[^\s,;\]\)]*)', texto, re.IGNORECASE)
    if m:
        metodo = m.group(1).upper()
        ruta = m.group(2)
        return ruta, metodo

    m_met = re.search(r'(?:metodo|method)\s*[:=]\s*["\']?([A-Za-z]+)', texto, re.IGNORECASE)
    if m_met and m_met.group(1).upper() in _METODOS_HTTP:
        metodo = m_met.group(1).upper()

    m_rut = re.search(r'(?:ruta|path|url)\s*[:=]\s*["\']?(/[^\s,"\';\]\)]*)', texto, re.IGNORECASE)
    if m_rut:
        ruta = m_rut.group(1)

    return ruta, metodo


def _cifrar_sobre(clave_b64, kid, metodo, ruta, payload, ts=None, nonce_bytes=None):
    clave = _b64url_decode(clave_b64)
    if ts is None:
        ts = int(time.time())
    if nonce_bytes is None:
        nonce_bytes = os.urandom(12)
    n_b64 = _b64url_encode(nonce_bytes)
    plano = _json_compacto(payload).encode('utf-8')
    aad = '{}|{}|{}|{}'.format(kid, ts, metodo, ruta).encode('utf-8')
    ct = AESGCM(clave).encrypt(nonce_bytes, plano, aad)
    return {
        'v': 1,
        'kid': kid,
        'ts': ts,
        'n': n_b64,
        'c': _b64url_encode(ct),
    }


def _clave_hmac(clave):
    prk = hmac.new(b'\x00' * 32, clave, hashlib.sha256).digest()
    return hmac.new(prk, b'errores-hmac-v1\x01', hashlib.sha256).digest()


def _firmar_degradado(clave_b64, kid, payload, ts=None, nonce_bytes=None):
    clave = _b64url_decode(clave_b64)
    if ts is None:
        ts = int(time.time())
    if nonce_bytes is None:
        nonce_bytes = os.urandom(12)
    n_b64 = _b64url_encode(nonce_bytes)
    p_json = _json_compacto(payload)
    msg = '{}|{}|{}|{}'.format(kid, ts, n_b64, p_json).encode('utf-8')
    firma = hmac.new(_clave_hmac(clave), msg, hashlib.sha256).hexdigest()
    return {
        'v': 1,
        'kid': kid,
        'ts': ts,
        'n': n_b64,
        'enc': False,
        'p': payload,
        'firma': firma,
    }


_HILOS = threading.BoundedSemaphore(4)


def _abridor_sin_redirecciones():
    """Solo http(s) directo: una redirección del hub no debe llevar el POST a otro destino."""
    ab = urllib.request.OpenerDirector()
    for h in (
        urllib.request.ProxyHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    ):
        ab.add_handler(h)
    return ab


_ABRIDOR = _abridor_sin_redirecciones()


def _enviar_hub(url, kid, key, payload):
    try:
        if not _TIENE_CRYPTO and not url.lower().startswith('https://'):
            return
        if _TIENE_CRYPTO:
            sobre = _cifrar_sobre(key, kid, 'POST', '/api/ingest', payload)
        else:
            sobre = _firmar_degradado(key, kid, payload)
        data = _json_compacto(sobre).encode('utf-8')
        endpoint = url.rstrip('/') + '/api/ingest'
        req = urllib.request.Request(
            endpoint,
            data=data,
            headers={
                'Content-Type': 'application/json',
                'User-Agent': 'errores-cliente/1',
            },
            method='POST',
        )
        with _ABRIDOR.open(req, timeout=3) as resp:
            resp.read(1)
    except Exception:
        pass


def _enviar_limitado(sem, *args):
    try:
        _enviar_hub(*args)
    finally:
        sem.release()


def _es_negocio(exc, status=None):
    """Error de negocio (no un 500): status 4xx, o MYE (de la biblioteca o clase propia con ese nombre).

    Un status 5xx explícito siempre cuenta como inesperado."""
    if type(status) is int:
        if 400 <= status <= 499:
            return True
        if status >= 500:
            return False
    return exc is not None and (isinstance(exc, MYE) or exc.__class__.__name__.lower() == 'mye')


def reportar(name_project, error_texto, exc, extra='', status=None):
    try:
        if _es_negocio(exc, status):
            return
        url = os.environ.get('ERRORES_URL', '').strip()
        kid = os.environ.get('ERRORES_KID', '').strip()
        key = os.environ.get('ERRORES_KEY', '').strip()
        if not url or not kid or not key:
            return

        entorno = os.environ.get('ERRORES_ENTORNO', 'prod').strip() or 'prod'
        tipo = exc.__class__.__name__ if exc is not None else 'Exception'
        mensaje = str(exc) if exc is not None else ''
        extra_str = '' if extra is None else _recortar(str(extra), 4000)
        ruta, metodo = _extraer_ruta_metodo(extra_str)
        fecha = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

        payload = {
            'proyecto': os.environ.get('ERRORES_PROYECTO') or name_project or '',
            'entorno': entorno,
            'tipo': tipo,
            'mensaje': _recortar(mensaje, 4000),
            'traza': _recortar(str(error_texto or ''), 40000),
            'ruta': _recortar(ruta, 2000),
            'metodo': metodo,
            'extra': extra_str,
            'fecha': fecha,
        }
        if type(status) is int:
            payload['status'] = status

        sem = _HILOS
        if not sem.acquire(blocking=False):
            return  # ya hay 4 envíos en vuelo: se descarta, nunca se acumulan hilos
        try:
            threading.Thread(
                target=_enviar_limitado,
                args=(sem, url, kid, key, payload),
                daemon=True,
            ).start()
        except Exception:
            sem.release()
            raise
    except Exception:
        pass

class MYE(Exception):
    pass


class ErrorEmail:
    def __init__(self, message, email_settings, name_project='No hay nombre del projecto'):
        self.msg = MIMEMultipart()
        self.server = smtplib.SMTP_SSL(email_settings['smtp_server'])
        self.server.login(email_settings['user'], email_settings['password'])
        self.message = message
        self.sender = email_settings['sender']
        self.subject = f'ERROR EN {name_project}'
        self.receiver = email_settings['receiver']

    def send(self):
        self.msg['From'] = self.sender
        self.msg['Subject'] = self.subject
        if type(self.receiver) == str:
            self.receiver = self.receiver.replace(", ", ",").split(",")
        self.msg['To'] = ', '.join(self.receiver)

        self.msg.attach(MIMEText(self.message, 'plain'))
        self.server.sendmail(
            self.msg['From'], self.receiver, self.msg.as_string())
        self.server.quit()


class CatchErrors:
    def __init__(self, name_project: str = '', email_settings: dict = None, root_path: str = None):
        self.name_project = name_project
        self.email_settings = email_settings
        self.root_path = str(root_path)
        if not self.email_settings:
            self.email_available = False
        else:
            self.email_available = True

    def show_error(self, e: Exception, send_email: bool = False, root_path: str = None, extra: str = '', status: int = None) -> str:
        import os
        import datetime
        if root_path:
            self.root_path = str(root_path)

        com_path = '' if not self.root_path else self.root_path
        if com_path.endswith('/'):
            com_path = com_path[:-1]

        now = datetime.datetime.now()
        now = now.strftime("%d/%m/%Y %H:%M:%S")
        error_class = e.__class__.__name__
        info_exc = os.sys.exc_info()
        et, eo, et = info_exc
        errs = []
        errs.append(['file', 'line', 'function', 'code'])
        paths = []
        codes = []
        max_len = 0
        max_file = 0
        max_func = 0
        while (et):
            file = et.tb_frame.f_code.co_filename
            line = et.tb_lineno
            function_data = str(et.tb_frame).split()
            function_data = function_data[-1][:-1]
            
            class_data = et.tb_frame.f_locals
            class_data = class_data['self'] if 'self' in class_data else ''
            if class_data:
                class_data = str(class_data.__class__)
                class_data = class_data.split("'")[1]

            code_text = ''
            ant = ''
            aft = ''
            try:
                with open(file, 'r') as f:
                    Lines = f.readlines()
                    code_text = Lines[line - 1].replace('\n', '')
                    try:
                        ant = Lines[line - 2].replace('\n', '')
                    except:
                        ant = ''
                    try:
                        aft = Lines[line].replace('\n', '')
                    except:
                        aft = ''
            except:
                pass
            
            codes.append(
                f'{line - 1}: {ant}\n{line}: {code_text}\n{line + 1}: {aft}')

            # Validate root path
            p = file.split('/')[:-1]
            ac_path = '/'.join(p)
            if not self.root_path:
                if not com_path:
                    com_path = ac_path

                if ac_path != com_path and ac_path not in paths:
                    paths.append(ac_path)
                    ant = com_path.split('/')
                    new = []
                    for a, b in zip(p, ant):
                        if a != b:
                            break
                        else:
                            new.append(a)
                    com_path = '/'.join(new)

            code_text = code_text.replace('\n', '')
            max_len = max(len(code_text), max_len)
            max_file = max(len(file), max_file)
            max_func = max(len(function_data), max_func)
            errs.append([f'{file}:{line}', class_data, function_data, code_text])
            et = et.tb_next

        traceback = ''
        tb = ''
        max_file = max_file - len(com_path)

        i = 0
        for row in errs:
            p = row.pop(0)
            p = p.replace(com_path + '/', '')
            if i > 0:
                row[len(row) - 1] = codes[i-1]
                tb += 'file: {}\tclass: {}\tfunc: {}\tcode: \n{}\n\n'.format(
                    p, *row)
            else:
                tb += '\n'
            i += 1

        extra_raw = extra
        extra = f'Extra: {extra}\n' if extra else ''
        error = f'ERROR INFO\nTipo: {et}\nCommon Path: {com_path}\n{tb}\nError ({error_class}): {e}\n{extra}Fecha: {now}'
        # Solo los 500 van al hub (no MYE ni status 4xx), aunque el proyecto no mande correo.
        reportar(self.name_project, error, e, extra_raw, status)
        if send_email:
            if not self.email_available:
                return 'No hay configuración de email'
            email = ErrorEmail(error, self.email_settings, self.name_project)
            try:
                email.send()
            except:
                return 'Revise los datos del email'

        return error


class TryIt:
    def __init__(self, **kwargs):
        self.MYE = MYE
        self.ce = CatchErrors()
        self.send_email = None
        self.print_error = True

        for key, value in kwargs.items():
            setattr(self, key, value)
        
        self.try_it = self.tt

    def tt(self, func):
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except MYE as e:
                error = self.ce.show_error(e)
                if self.print_error:
                    print_line_center(error)
                return e
            except Exception as e:
                error = self.ce.show_error(e, send_email=self.send_email)
                if self.print_error:
                    print_line_center(error)
                return e

        return wrapper

