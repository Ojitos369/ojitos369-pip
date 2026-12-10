import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from ojitos369 import errors


class MYE(Exception):  # clase propia de un proyecto, no la de la biblioteca
    pass


class TestSolo500(unittest.TestCase):
    def _show(self, exc, **kw):
        ce = errors.CatchErrors('p')
        with mock.patch.object(errors, 'reportar', wraps=errors.reportar) as rep, \
                mock.patch.object(errors, '_enviar_hub') as env, \
                mock.patch.dict(os.environ, {'ERRORES_URL': 'http://x', 'ERRORES_KID': 'k', 'ERRORES_KEY': 'c'}):
            try:
                raise exc
            except Exception as e:
                ce.show_error(e, **kw)
            import time
            time.sleep(0.2)
            return env

    def test_mye_de_biblioteca_y_propio_no_reportan(self):
        self.assertFalse(self._show(errors.MYE('a')).called)
        self.assertFalse(self._show(MYE('a')).called)

    def test_status_4xx_no_reporta(self):
        self.assertFalse(self._show(KeyError('a'), status=404).called)

    def test_status_5xx_y_none_reportan(self):
        env = self._show(KeyError('a'), status=500)
        self.assertEqual(env.call_args[0][3]['status'], 500)
        env = self._show(KeyError('a'))
        self.assertNotIn('status', env.call_args[0][3])

    def test_5xx_manda_sobre_mye(self):
        self.assertTrue(self._show(MYE('a'), status=500).called)

    def test_correo_intacto_con_4xx(self):
        ce = errors.CatchErrors('p', {'x': 1})
        with mock.patch.object(errors, 'ErrorEmail') as em:
            try:
                raise KeyError('a')
            except KeyError as e:
                ce.show_error(e, send_email=True, status=404)
        em.return_value.send.assert_called_once()


if __name__ == '__main__':
    unittest.main()
