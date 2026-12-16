"""Pruebas del troceador (chunk_documento y _split_with_overlap).

    cd engine && .venv/bin/python -m pytest tests/test_troceador.py -q
    (sin pytest: .venv/bin/python -m tests.test_troceador)

Lecciones que dan forma a este archivo (16-dic-2026, todo salió de fallas reales):
  - el encabezado de artículo sólo se reconocía como "Artículo N" exacto;
  - las ventanas cortaban en un carácter fijo, a media palabra ("Secreta-|ría");
  - con overlap >= size el bucle no terminaba nunca.
"""
import random

from ai_justicia.corpus.models import Documento, Fuente
from ai_justicia.corpus.store import (
    CHUNK_OVERLAP_CHARS, CHUNK_TARGET_CHARS, _split_with_overlap, chunk_documento,
)


class Texto:
    """Texto de palabras únicas (w0 w1 …): cada ventana se localiza sin ambigüedad."""

    def __init__(self, n, relleno=True):
        rnd = random.Random(7)
        self.t = " ".join(f"w{i}" + "x" * (rnd.randrange(0, 12) if relleno else 0) for i in range(n))

    def posiciones(self, chunks):
        pos = [self.t.find(c) for c in chunks]
        assert all(p >= 0 for p in pos), "ventana que no está en el texto"
        assert all(p == self.t.rfind(c) for p, c in zip(pos, chunks)), "ventana ambigua"
        return pos

    def cortes_en_blanco(self, chunks):
        """Toda ventana salvo la última termina en blanco; toda ventana salvo la
        primera empieza tras un blanco (inicio de palabra)."""
        return (all(c[-1].isspace() for c in chunks[:-1])
                and all(self.t[p - 1].isspace() for p in self.posiciones(chunks)[1:]))

    def cubre(self, chunks):
        """Empieza en 0, en orden, sin huecos, termina al final."""
        if not chunks:
            return self.t == ""
        pos = self.posiciones(chunks)
        return (pos[0] == 0 and pos[-1] + len(chunks[-1]) == len(self.t)
                and all(0 <= b <= a + len(c) for a, b, c in zip(pos, pos[1:], chunks)))


def _chequear_ventanas(texto, size, overlap):
    ch = _split_with_overlap(texto.t, size, overlap)
    assert all(len(c) <= size for c in ch), "ventana más larga que size"
    assert len(ch) == len(set(ch)), "ventana repetida"
    assert texto.cubre(ch), "no cubre el texto"


def test_ventanas_no_cortan_palabras():
    for n in (1, 37, 1199, 1200, 1201, 2600, 5005, 12000, 40000):
        texto = Texto(n)
        ch = _split_with_overlap(texto.t, CHUNK_TARGET_CHARS, CHUNK_OVERLAP_CHARS)
        assert texto.cortes_en_blanco(ch), f"n={n}"
        _chequear_ventanas(texto, CHUNK_TARGET_CHARS, CHUNK_OVERLAP_CHARS)


def test_ventanas_cubren_con_cualquier_tamano_y_solape():
    # con size=10 over=12 la versión anterior no terminaba nunca
    for size, overlap in ((10, 2), (10, 4), (10, 5), (10, 9), (10, 12), (1200, 150)):
        _chequear_ventanas(Texto(900, relleno=False), size, overlap)


def test_sin_ningun_blanco_corta_duro_y_consolape():
    ch = _split_with_overlap("a" * 5000, 1200, 150)
    assert [len(c) for c in ch] == [1200] * 4 + [800]
    assert ch[0] + "".join(c[150:] for c in ch[1:]) == "a" * 5000


def test_corta_en_salto_de_linea():
    t = "\n".join("párrafo " + "palabra " * 300 for _ in range(12))
    ch = _split_with_overlap(t, 1200, 150)
    assert all(c[-1].isspace() for c in ch[:-1])
    assert all(t[t.find(c, 1) - 1].isspace() for c in ch[1:])


def _trocear(texto):
    return chunk_documento(Documento(fuente=Fuente.LEYES_BIBLIO, titulo="", texto=texto))


LEY = ("Ley de Prueba\n"
       + "".join(f"Artículo {i}. Es la disposición número {i} " + "texto " * 30 + "\n" for i in range(1, 40)))


def test_parte_por_articulo_en_cualquiera_de_sus_formas():
    # la línea del título queda como su propio chunk: 1 + 39
    for forma in ("Artículo ", "ARTÍCULO ", "Articulo ", "Art. "):
        ch = _trocear(LEY.replace("Artículo ", forma))
        assert len(ch) == 40, forma
        assert ch[0] == "Ley de Prueba", forma
        assert ch[7].startswith(f"{forma}7."), forma


def test_no_parte_en_prosa_que_menciona_un_articulo():
    # "el artículo 5" todo en minúsculas es prosa, no un encabezado: se trocea por ventanas
    texto = ("Introducción\n" + "la ley " * 300 + "\nel artículo 5 dice " + "texto " * 300
             + "\nen el artículo 6 se lee " + "texto " * 300)
    assert _trocear(texto) == _split_with_overlap(texto.strip(), CHUNK_TARGET_CHARS, CHUNK_OVERLAP_CHARS)


def test_articulo_largo_se_trocea_sin_cortar_palabras():
    ch = _trocear("Artículo 1. " + "fracción " * 4000 + "\nArtículo 2. corto")
    assert len(ch) > 5
    assert ch[-1] == "Artículo 2. corto"
    assert ch[0].startswith("Artículo 1. fracción")
    assert all(c.startswith("fracción") for c in ch[1:-1])
    assert all(c.endswith(" ") for c in ch[:-2])


def test_documento_corto_y_vacio():
    assert _trocear("hola") == ["hola"]
    assert _trocear("  ") == []
    assert _trocear("x" * CHUNK_TARGET_CHARS) == ["x" * CHUNK_TARGET_CHARS]


if __name__ == "__main__":
    fallos = 0
    for nombre, prueba in sorted((k, v) for k, v in globals().items() if k.startswith("test_")):
        try:
            prueba()
            print(f"ok    {nombre}")
        except AssertionError as e:
            fallos += 1
            print(f"FALLA {nombre}: {e}")
    raise SystemExit(1 if fallos else 0)
