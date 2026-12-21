#!/usr/bin/env python3
"""Tests del bot de chollos. Se ejecutan en CI y antes de cada tanda."""
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest

os.environ.setdefault("TELEGRAM_TOKEN", "")
os.environ.setdefault("TELEGRAM_CHAT_ID", "")

spec = importlib.util.spec_from_file_location(
    "bot", pathlib.Path(__file__).with_name("bot.py"))
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)


class TestNumeros(unittest.TestCase):
    def test_a_numero(self):
        self.assertEqual(bot.a_numero("1.299,99"), 1299.99)
        self.assertEqual(bot.a_numero("12,99"), 12.99)
        self.assertEqual(bot.a_numero("1.299"), 1299.0)
        self.assertIsNone(bot.a_numero("abc"))

    def test_euros(self):
        self.assertEqual(bot.euros(0), "GRATIS")
        self.assertIn("12,50", bot.euros(12.5))


class TestEnlaces(unittest.TestCase):
    def test_asin(self):
        self.assertEqual(bot.asin_de("https://www.amazon.es/dp/B0ABC12345"), "B0ABC12345")
        self.assertEqual(bot.asin_de("https://www.amazon.es/gp/product/B0ABC12345?x=1"),
                         "B0ABC12345")
        self.assertIsNone(bot.asin_de("https://www.amazon.es/sin-asin"))

    def test_limpiar_destino_quita_parametros(self):
        limpio = bot.limpiar_destino(
            "https://www.amazon.es/dp/B0ABC12345?tag=afiliado-21&ref=sr_1")
        self.assertEqual(limpio, "https://www.amazon.es/dp/B0ABC12345")


class TestPalabras(unittest.TestCase):
    def oferta(self, titulo):
        return {"titulo": titulo, "categorias": ["Juguetes, familia e hijos"]}

    def test_coincide_sin_acentos(self):
        self.assertTrue(bot.coincide_palabra("lego", self.oferta("LEGO Pokémon Ciudad")))
        self.assertTrue(bot.coincide_palabra("lego star wars", self.oferta("LEGO Star Wars")))
        self.assertFalse(bot.coincide_palabra("funko", self.oferta("LEGO City")))

    def test_vigiladas_norm_compat(self):
        estado = {"vigiladas": ["lego", {"q": "funko", "max": 20.0}]}
        norm = bot.vigiladas_norm(estado)
        self.assertEqual(norm[0], {"q": "lego", "max": None})
        self.assertEqual(norm[1]["max"], 20.0)

    def test_vigilar_con_tope(self):
        mensajes = []
        original = bot.telegram
        bot.telegram = lambda texto, **kw: mensajes.append(texto) or {"ok": True}
        try:
            estado = {}
            bot.vigilar_palabra(estado, "lego 40")
        finally:
            bot.telegram = original
        self.assertEqual(estado["vigiladas"], [{"q": "lego", "max": 40.0}])


class TestEstado(unittest.TestCase):
    def test_guardar_y_recuperar_tras_corrupcion(self):
        with tempfile.TemporaryDirectory() as d:
            original = bot.ESTADO
            bot.ESTADO = pathlib.Path(d) / "vistos.json"
            try:
                bot.guardar_estado({"vistos": [1], "prefs": {"umbral": 85}})
                bot.ESTADO.write_text("{corrupto", encoding="utf-8")
                rec = bot.cargar_estado()
            finally:
                bot.ESTADO = original
            self.assertEqual(rec["prefs"]["umbral"], 85)


class TestBackoff(unittest.TestCase):
    def test_intervalo_crece(self):
        self.assertEqual(bot.intervalo_revision({}), bot.REVISION_PRODUCTO)
        self.assertEqual(bot.intervalo_revision({"fallos": 1}), bot.REVISION_PRODUCTO * 2)
        self.assertEqual(bot.intervalo_revision({"fallos": 9}), bot.REVISION_PRODUCTO * 8)


if __name__ == "__main__":
    unittest.main()
